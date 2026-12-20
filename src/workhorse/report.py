"""Self-contained review reports; dual static and excerpt-pooled virtualized modes."""

from html import escape
import json
from pathlib import Path
from urllib.parse import urlsplit

from .io_utils import document_digest, write_text_atomic

_VIRTUAL_THRESHOLD = 150
_STYLE = (
    "body{font:15px/1.55 system-ui,sans-serif;background:#f5f6fa;color:#182235;margin:0}"
    "main{max-width:1120px;margin:32px auto;padding:0 20px}h1{font-size:34px;margin:0 0 8px}"
    "h2{font-size:20px;margin:0 0 6px}a{color:#285ca6}.notice{padding:14px 16px;background:#fff1cf;border-left:4px solid #a77816}"
    ".stats{display:flex;gap:24px;flex-wrap:wrap;margin:20px 0}.stats strong{font-size:26px;display:block}"
    "article{background:#fff;border:1px solid #dae0ea;border-radius:10px;padding:20px;margin:16px 0}"
    "input,select,button{font:inherit;padding:9px 12px;border:1px solid #a8b4c4;border-radius:7px;background:#fff}"
    ".controls,.pager{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:10px 0}.controls input{flex:1;min-width:220px}"
    ".pager button:disabled{opacity:.45;cursor:default}.columns{display:grid;grid-template-columns:1fr 1fr;gap:14px}.columns>div{min-width:0}"
    "pre{font:12.5px/1.45 ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere;background:#eef1f7;padding:12px;border-radius:7px}"
    "summary{cursor:pointer;font-weight:600}.muted{color:#596579}table{width:100%;border-collapse:collapse;font-size:14px}"
    "th,td{text-align:left;border-bottom:1px solid #cdd6e4;padding:8px}.tablewrap{overflow:auto}[hidden]{display:none}"
    "@media(max-width:720px){.columns{grid-template-columns:1fr}main{padding:0 12px}}"
    "@media print{input,label,.controls,.pager{display:none}article{break-inside:avoid}body{background:#fff}}"
)


def _safe_json(obj) -> str:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
            .replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def _safe_url(url: str) -> str:
    p = urlsplit(url)
    return url if p.scheme in ("http", "https") and p.netloc else ""


def _link(item):
    label, url = escape(item["id"]), _safe_url(item.get("url", ""))
    return f'<a href="{escape(url, quote=True)}" rel="noreferrer">{label}</a>' if url else label


def _function_block(pair):
    if pair is None:
        return '<p class="muted">No eligible exact function match was reported for this pair.</p>'
    blocks = []
    for match in pair["matches"]:
        cols = []
        for side in ("left", "right"):
            frag = match[side]
            note = '<p class="muted">Function excerpt truncated to 6,000 characters.</p>' if frag.get("excerpt_truncated") else ""
            cols.append(f'<div><p><strong>{escape(frag["name"])}</strong> · Lines {frag["start_line"]}–{frag["end_line"]}</p>'
                        f'<p class="muted">External names: {escape(", ".join(frag["external_names"]) or "none recorded")}</p>'
                        f'<pre>{escape(frag.get("excerpt", "Excerpt unavailable in this older sidecar."))}</pre>{note}</div>')
        blocks.append(f'<details><summary>{match["normalized_tokens"]} identical normalized function tokens</summary><div class="columns">{"".join(cols)}</div></details>')
    return f'<h3>Function supporting evidence</h3><p>{pair["total_matches"]} matching function combinations; showing {len(pair["matches"])}. Original pair category retained.</p>{"".join(blocks)}'


def _chrome(report: dict, notice: str, body: str, script: str) -> str:
    s = report["summary"]
    rows = "".join("<tr>" + "".join(f"<td>{escape(str(g[k]))}</td>" for k in (
        "task", "language", "submissions", "short_sources", "excluded_common_fingerprints", "excluded_crowded_fingerprints", "candidate_pairs"
    )) + "</tr>" for g in report["groups"])
    declined = "".join(f'<li>{escape(x["id"] + ": " + x.get("analysis_note", ""))}</li>'
                       for x in report["submissions"] if x.get("analysis_status") == "declined")
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>Workhorse · source review</title><style>{_STYLE}</style></head><body><main>'
        f'<p class="muted">WORKHORSE / LOCAL REVIEW</p><h1>Source similarity review</h1>'
        f'<p class="notice">{escape(report["interpretation"])}</p>'
        f'<div class="stats"><div><strong>{s["submissions"]}</strong>submissions</div><div><strong>{s["groups"]}</strong>task/language groups</div>'
        f'<div><strong>{s["flagged_pairs"]}</strong>review flags</div><div><strong>{s.get("additional_candidates", 0)}</strong>broad-only leads</div></div>'
        f'{notice}{body}<h2>Coverage and exclusions</h2><div class="tablewrap"><table><thead><tr>'
        f'<th>Task</th><th>Language</th><th>Sources</th><th>Short sources</th><th>Common hashes</th><th>Crowded hashes</th><th>Candidates</th>'
        f'</tr></thead><tbody>{rows}</tbody></table></div><h2>Declined analyses</h2><ul>{declined}</ul>'
        f'<details><summary>Reproducible settings</summary><pre>{escape(json.dumps(report["options"], sort_keys=True, indent=2))}</pre></details>'
        f'<p class="muted">Scores measure distinct retained token fingerprints. Containment divides by the smaller set; Jaccard divides by the union. '
        f'Neither score is a probability. Review exports contain source excerpts and author identifiers; share only with authorized reviewers.</p></main>{script}</body></html>'
    )


def _render_virtual(report: dict, items: dict, all_pairs: list[dict]) -> str:
    pool: dict[str, int] = {}
    def intern(text: str):
        clipped, trunc = (text[:6000], 1) if len(text) > 6000 else (text, 0)
        return pool.setdefault(clipped, len(pool)), trunc
    pairs_out = []
    for f in all_pairs:
        ev = []
        for sp in f["evidence"]:
            li, lt = intern(sp["left"]["excerpt"])
            ri, rt = intern(sp["right"]["excerpt"])
            ev.append([sp["tokens"], sp["left"]["start_line"], sp["left"]["end_line"], li, lt,
                       sp["right"]["start_line"], sp["right"]["end_line"], ri, rt])
        pairs_out.append({
            "l": f["left"], "r": f["right"], "t": f["task"], "lg": f["language"],
            "c": f["containment"], "j": f["jaccard"], "s": f["shared_fingerprints"],
            "cat": f.get("category", "review_flag"),
            "n": f.get("evidence_normalization", report["options"].get("normalization", "legacy")),
            "sig": f.get("signals", {}), "cau": f.get("cautions", []), "ev": ev,
        })
    payload = {
        "subs": {sid: [s["author"], _safe_url(s.get("url", "")), s.get("submitted_at") or "unknown"] for sid, s in items.items()},
        "excerpts": list(pool),
        "pairs": pairs_out,
    }
    body = (
        '<div class="controls"><input id="search" type="search" placeholder="Search submission, author, or task" autocomplete="off">'
        '<select id="cat"><option value="all">All categories</option><option value="review_flag">Review flags</option>'
        '<option value="broad_candidate">Broad-only leads</option></select>'
        '<select id="sort"><option value="c">Containment</option><option value="s">Shared fingerprints</option><option value="j">Jaccard</option></select></div>'
        '<div class="pager"><button id="prev">Prev</button><span id="pageinfo" aria-live="polite"></span><button id="next">Next</button></div>'
        '<p class="muted">Virtualized report: 25 pairs per page with pooled excerpts (full JSON in report.json).</p><div id="cards"></div>'
    )
    script = (
        f'<script id="wh-data" type="application/json">{_safe_json(payload)}</script>'
        '<script>(()=>{const D=JSON.parse(document.getElementById("wh-data").textContent),PAGE=25;let page=0,F=[];'
        'const el=(t,tx,c)=>{const n=document.createElement(t);if(tx!=null)n.textContent=tx;if(c)n.className=c;return n;};'
        'const lk=id=>{const u=(D.subs[id]||[])[1];if(!u)return document.createTextNode(id);const a=el("a",id);a.href=u;a.rel="noreferrer";return a;};'
        'const qE=document.getElementById("search"),cE=document.getElementById("cat"),sE=document.getElementById("sort"),'
        'cards=document.getElementById("cards"),info=document.getElementById("pageinfo"),prev=document.getElementById("prev"),next=document.getElementById("next");'
        'function draw(){const P=Math.max(1,Math.ceil(F.length/PAGE));page=Math.max(0,Math.min(page,P-1));'
        'info.textContent=F.length+" pairs matched · Page "+(page+1)+" / "+P;prev.disabled=page===0;next.disabled=page>=P-1;cards.replaceChildren();'
        'const sl=F.slice(page*PAGE,(page+1)*PAGE);if(!sl.length){cards.append(el("p","No pairs matched your filter.","empty"));return;}'
        'for(const f of sl){const L=D.subs[f.l]||["","","unknown"],R=D.subs[f.r]||["","","unknown"],a=el("article"),h=el("h2");'
        'h.append(lk(f.l),document.createTextNode(" \\u2194 "),lk(f.r));a.append(h);'
        'const cp=el("p");cp.append(el("strong",f.cat==="broad_candidate"?"Broad candidate \\u2014 not a review flag":"Review flag"),document.createTextNode(" \\u00b7 Evidence normalization: "+f.n));a.append(cp);'
        'a.append(el("p",L[0]+" \\u2194 "+R[0]+" \\u00b7 "+f.t+" \\u00b7 "+f.lg));'
        'a.append(el("p","Containment "+(f.c*100).toFixed(1)+"% \\u00b7 Jaccard "+(f.j*100).toFixed(1)+"% \\u00b7 "+f.s+" shared fingerprints","metrics"));'
        'if(f.sig&&f.sig.raw_containment!=null)a.append(el("p","Original-token containment "+(f.sig.raw_containment*100).toFixed(1)+"% \\u00b7 Rarity-weighted containment "+(f.sig.rarity_weighted_containment*100).toFixed(1)+"% \\u00b7 "+f.sig.rarity_basis_authors+" authors in rarity baseline"));'
        'if(f.cau&&f.cau.length){const u=el("ul");for(const x of f.cau)u.append(el("li",x));a.append(u);}a.append(el("p","Submitted: "+L[2]+" / "+R[2]));'
        'for(const sp of f.ev){const d=el("details");d.append(el("summary",sp[0]+" matching normalized tokens"));const cs=el("div",null,"columns");'
        'for(const [s1,e1,ix,tr] of [[sp[1],sp[2],sp[3],sp[4]],[sp[5],sp[6],sp[7],sp[8]]]){const v=el("div");v.append(el("p","Lines "+s1+"\\u2013"+e1),el("pre",D.excerpts[ix]));'
        'if(tr)v.append(el("p","Preview truncated; full excerpt is in report.json.","muted"));cs.append(v);}d.append(cs);a.append(d);}cards.append(a);}}'
        'function run(){const q=qE.value.toLowerCase().trim(),ct=cE.value,sk=sE.value;'
        'F=D.pairs.filter(f=>(ct==="all"||f.cat===ct)&&(!q||((D.subs[f.l]||[""])[0]+" "+(D.subs[f.r]||[""])[0]+" "+f.l+" "+f.r+" "+f.t).toLowerCase().includes(q)));'
        'F.sort((a,b)=>(b[sk]-a[sk])||(a.l<b.l?-1:a.l>b.l?1:0)||(a.r<b.r?-1:a.r>b.r?1:0));page=0;draw();}'
        'qE.oninput=run;cE.onchange=run;sE.onchange=run;prev.onclick=()=>{page--;draw();};next.onclick=()=>{page++;draw();};run();})();</script>'
    )
    return _chrome(report, "", body, script)


def render_html(report: dict, function_evidence=None) -> str:
    items = {s["id"]: s for s in report["submissions"]}
    all_pairs = report["findings"] + report.get("additional_candidates", [])
    fp_map, notice = {}, ""
    if function_evidence is not None:
        if function_evidence.get("report_content_sha256") != document_digest(report):
            raise ValueError("Function evidence provenance does not match the review")
        cands = {(f["left"], f["right"]): f for f in all_pairs}
        for pair in function_evidence["pairs"]:
            key = pair["left"], pair["right"]
            if key not in cands or key in fp_map or pair["category"] != cands[key].get("category", "review_flag"):
                raise ValueError("Function evidence pair/category does not match the review")
            fp_map[key] = pair
        notes = "".join(f'<li>{escape(n["id"] + ": " + n["reason"])}</li>' for n in function_evidence["declined_functions"])
        notice = f'<details open><summary>Function evidence scope and exclusions</summary><p>{escape(function_evidence["interpretation"])}</p><ul>{notes}</ul></details>'
    elif len(all_pairs) > _VIRTUAL_THRESHOLD:
        return _render_virtual(report, items, all_pairs)

    cards = []
    for f in all_pairs:
        left, right = items[f["left"]], items[f["right"]]
        ev = []
        for sp in f["evidence"]:
            cols = []
            for side in ("left", "right"):
                blk, txt = sp[side], sp[side]["excerpt"]
                note = "<p>Preview truncated; full excerpt is in report.json.</p>" if len(txt) > 6000 else ""
                cols.append(f'<div><p>Lines {blk["start_line"]}–{blk["end_line"]}</p><pre>{escape(txt[:6000])}</pre>{note}</div>')
            ev.append(f'<details open><summary>{sp["tokens"]} matching normalized tokens</summary><div class="columns">{"".join(cols)}</div></details>')
        sig = f.get("signals", {})
        diag = (f'<p>Original-token containment {sig["raw_containment"]:.1%} · Rarity-weighted containment '
                f'{sig["rarity_weighted_containment"]:.1%} · {sig["rarity_basis_authors"]} authors in rarity baseline</p>') if sig else ""
        search = escape(" ".join(str(x) for x in (left["author"], right["author"], left["id"], right["id"], f["task"])).lower(), quote=True)
        lbl = "Broad candidate — not a review flag" if f.get("category") == "broad_candidate" else "Review flag"
        fn_html = _function_block(fp_map.get((f["left"], f["right"]))) if function_evidence is not None else ""
        cards.append(
            f'<article data-search="{search}"><h2>{_link(left)} ↔ {_link(right)}</h2>'
            f'<p><strong>{lbl}</strong> · Evidence normalization: {escape(f.get("evidence_normalization", report["options"].get("normalization", "legacy")))}</p>'
            f'<p>{escape(left["author"])} ↔ {escape(right["author"])} · {escape(f["task"])} · {escape(f["language"])}</p>'
            f'<p class="metrics">Containment {f["containment"]:.1%} · Jaccard {f["jaccard"]:.1%} · {f["shared_fingerprints"]} shared fingerprints</p>'
            f'{diag}<ul>{"".join(f"<li>{escape(c)}</li>" for c in f.get("cautions", []))}</ul>'
            f'<p>Submitted: {escape(left.get("submitted_at") or "unknown")} / {escape(right.get("submitted_at") or "unknown")}</p>'
            f'{fn_html}{"".join(ev)}<p class="muted">Representative spans can include adjacent template code. Compare the original files and alternative explanations before drawing conclusions.</p></article>'
        )
    body = ('<label for="search">Filter by submission, author, or task</label><input id="search" type="search" placeholder="Search this report" autocomplete="off">'
            f'<p id="visible" aria-live="polite"></p>{"".join(cards) or "<p class=empty>No pairs met the selected review thresholds.</p>"}')
    script = ('<script>const i=document.getElementById("search"),c=[...document.querySelectorAll("article")];'
              'function f(){const q=i.value.toLowerCase().trim();let n=0;for(const k of c){k.hidden=!k.dataset.search.includes(q);if(!k.hidden)n++;}'
              'document.getElementById("visible").textContent=n+" review pairs shown";}i.addEventListener("input",f);f();</script>')
    return _chrome(report, notice, body, script)


def write_reports(report: dict, directory: Path, force: bool = False):
    """Check destinations before writing; replace individual files atomically."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    outputs = {directory / "report.json": json.dumps(report, ensure_ascii=False, indent=2) + "\n",
               directory / "report.html": render_html(report)}
    if not force and any(p.exists() for p in outputs):
        raise ValueError("Report files already exist; choose another folder or pass --force")
    for path, content in outputs.items():
        write_text_atomic(path, content)
