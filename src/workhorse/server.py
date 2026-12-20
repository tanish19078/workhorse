"""Zero-dependency interactive local/cloud web app for live Workhorse review."""

from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .compare import CorpusIndex, Options, PRESETS, options_for_preset, resolve_workers
from .imports import MAX_UPLOAD_BYTES, load_directory, load_manifest, load_zip_bytes
from .io_utils import document_digest, save_json, sha256_bytes, sha256_text
from .packets import build_packet_bytes
from .reviews import STATES, is_sqlite_workspace, load_reviews, pair_key, upsert_review_sqlite

_MAX_JSON_BYTES = 1_048_576


def _one(params: dict, key: str, default=None):
    v = params.get(key, default)
    return v[0] if isinstance(v, list) and v else v


def _bool(val, default: bool) -> bool:
    if val in (None, ""):
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean value: {val}")


def _parse_options(params: dict) -> Options:
    preset = str(_one(params, "preset", "balanced") or "balanced").strip()
    overrides = {}
    for key, caster in (
        ("threshold", float), ("min_tokens", int), ("min_shared", int), ("min_retained", int),
        ("min_jaccard", float), ("min_rarity", float), ("min_match_tokens", int),
        ("k", int), ("window", int), ("common_fraction", float),
        ("max_candidates", int), ("max_posting", int),
    ):
        raw = _one(params, key)
        if raw not in (None, ""):
            overrides[key] = caster(raw)
    raw_norm = _one(params, "normalization")
    if raw_norm not in (None, ""):
        overrides["normalization"] = str(raw_norm)
    for bkey in ("corpus_filter", "broad_retrieval", "ignore_imports"):
        raw = _one(params, bkey)
        if raw not in (None, ""):
            overrides[bkey] = _bool(raw, True)
    return options_for_preset(preset, **overrides)


class WorkhorseSession:
    """Thread-safe in-memory corpus projection engine and review workspace store."""

    def __init__(self, target: Path | None = None, *, baseline: Path | None = None,
                 workspace: Path | None = None, workers: int | str = 1, cache_path: Path | None = None):
        self.workers = resolve_workers(workers)
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self._lock = threading.Lock()
        self.workspace_path = Path(workspace).resolve() if workspace else None
        self._use_sqlite = bool(self.workspace_path and is_sqlite_workspace(self.workspace_path))
        self.reviews = (load_reviews(self.workspace_path) if (self.workspace_path and self.workspace_path.exists())
                        else {"schema_version": 1, "pairs": {}})
        self.target = Path(target).resolve(strict=True) if target is not None else None
        subs = (load_directory(self.target) if self.target.is_dir() else load_manifest(self.target)) if self.target else []
        bases = load_manifest(baseline) if baseline else []
        self._set_corpus(subs, bases)

    def _set_corpus(self, submissions: list, baselines: list) -> None:
        index = CorpusIndex(submissions, baselines, workers=self.workers, cache_path=self.cache_path)
        meta = {s.id: {**s.metadata(), "sha256": sha256_text(s.source)} for s in submissions}
        default_report = index.project(Options(), include_evidence=False)
        self.submissions, self.baselines, self.index = submissions, baselines, index
        self._meta, self._default_report, self._pair_keys = meta, default_report, {}

    def _pkey(self, left_id: str, right_id: str) -> str:
        cache_k = (left_id, right_id) if left_id <= right_id else (right_id, left_id)
        key = self._pair_keys.get(cache_k)
        if key is None:
            key = pair_key(self._meta[left_id], self._meta[right_id])
            self._pair_keys[cache_k] = key
        return key

    def load_upload_zip(self, data: bytes) -> dict:
        subs = load_zip_bytes(data)
        with self._lock:
            self._set_corpus(subs, self.baselines)
        return self.meta()

    def load_baseline_zip(self, data: bytes) -> dict:
        bases = load_zip_bytes(data)
        with self._lock:
            self._set_corpus(self.submissions, bases)
        return self.meta()

    def meta(self) -> dict:
        with self._lock:
            subs, bases, default_rep = self.submissions, self.baselines, self._default_report
            reviewed = sum(1 for x in self.reviews["pairs"].values() if x["status"] != "unreviewed")
        return {
            "version": __version__, "submissions": len(subs), "baselines": len(bases),
            "groups": default_rep["groups"], "tasks": sorted({s.task for s in subs}),
            "languages": sorted({s.language for s in subs}),
            "declined_sources": [{"id": s["id"], "note": s["analysis_note"]} for s in default_rep["submissions"] if s["analysis_status"] == "declined"],
            "default_options": dict(Options().__dict__), "presets": PRESETS,
            "workspace_configured": self.workspace_path is not None,
            "workspace_backend": "sqlite" if self._use_sqlite else ("json" if self.workspace_path else "memory"),
            "reviewed_pairs": reviewed, "states": list(STATES), "interpretation": default_rep["interpretation"],
        }

    def project(self, params: dict) -> dict:
        opts, q = _parse_options(params), str(_one(params, "q", "")).strip().lower()
        task_f, lang_f = str(_one(params, "task", "")).strip(), str(_one(params, "language", "")).strip()
        cat_f, status_f, sort_by = str(_one(params, "category", "all")).strip(), str(_one(params, "status", "all")).strip(), str(_one(params, "sort", "containment")).strip()
        offset, limit = max(0, int(_one(params, "offset", 0))), min(200, max(1, int(_one(params, "limit", 50))))
        t0 = time.perf_counter()
        with self._lock:
            index, meta_map, pkeys, rmap = self.index, self._meta, self._pair_keys, dict(self.reviews["pairs"])
        rep = index.project(opts, include_evidence=False)
        rows = []
        for f in rep["findings"] + rep["additional_candidates"]:
            cat = f.get("category", "review_flag")
            if (cat_f not in ("all", "") and cat != cat_f) or (task_f and f["task"] != task_f) or (lang_f and f["language"] != lang_f):
                continue
            lid, rid = f["left"], f["right"]
            lm, rm = meta_map[lid], meta_map[rid]
            ck = (lid, rid) if lid <= rid else (rid, lid)
            key = pkeys.get(ck)
            if key is None:
                key = pair_key(lm, rm)
                pkeys[ck] = key
            rev = rmap.get(key)
            st = rev["status"] if rev else "unreviewed"
            if (status_f not in ("all", "") and st != status_f) or (q and q not in f"{lm['author']} {rm['author']} {lid} {rid} {f['task']}".lower()):
                continue
            rows.append({"key": key, "left": lid, "right": rid, "left_author": lm["author"], "right_author": rm["author"],
                         "task": f["task"], "language": f["language"], "category": cat, "evidence_normalization": f["evidence_normalization"],
                         "containment": f["containment"], "jaccard": f["jaccard"], "shared_fingerprints": f["shared_fingerprints"],
                         "signals": f["signals"], "status": st, "note": rev["note"] if rev else ""})
        sk = {
            "jaccard": lambda r: (-r["jaccard"], -r["containment"], r["left"], r["right"]),
            "shared": lambda r: (-r["shared_fingerprints"], -r["containment"], r["left"], r["right"]),
            "distinctive": lambda r: (-r["signals"]["distinctive_score"], -r["containment"], r["left"], r["right"]),
            "rarity": lambda r: (-r["signals"]["rarity_weighted_containment"], -r["containment"], r["left"], r["right"]),
        }.get(sort_by, lambda r: (-r["containment"], -r["shared_fingerprints"], r["left"], r["right"]))
        rows.sort(key=sk)
        return {"summary": rep["summary"], "groups": rep["groups"], "options": rep["options"], "total_matched": len(rows),
                "offset": offset, "limit": limit, "projection_ms": round((time.perf_counter() - t0) * 1000, 3), "pairs": rows[offset:offset + limit]}

    def pair_detail(self, left_id: str, right_id: str, params: dict) -> dict:
        with self._lock:
            index, meta_map = self.index, self._meta
        f = index.pair_evidence(left_id, right_id, _parse_options(params))
        lm, rm = meta_map[f["left"]], meta_map[f["right"]]
        with self._lock:
            key = self._pkey(f["left"], f["right"])
            rev = self.reviews["pairs"].get(key)
        return {"key": key, "left_meta": lm, "right_meta": rm, "finding": f,
                "review": rev or {"left": f["left"], "right": f["right"], "category": f["category"],
                                  "evidence_normalization": f["evidence_normalization"],
                                  "source_hashes": {f["left"]: lm["sha256"], f["right"]: rm["sha256"]},
                                  "status": "unreviewed", "note": "", "contrary_evidence": "", "history": []}}

    def record_decision(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("Expected a JSON object")
        lid, rid = str(payload.get("left", "")).strip(), str(payload.get("right", "")).strip()
        status, note, reviewer = str(payload.get("status", "")).strip(), str(payload.get("note", "")), str(payload.get("reviewer", "")).strip()
        contrary, cat, evn = str(payload.get("contrary_evidence", "")), str(payload.get("category", "review_flag")).strip(), str(payload.get("evidence_normalization", "relationships")).strip()
        if status not in STATES or not reviewer or (status != "unreviewed" and not note.strip()):
            raise ValueError("Valid status and reviewer required; explained/investigate require a note")
        if cat not in ("review_flag", "broad_candidate") or evn not in ("relationships", "legacy", "raw"):
            raise ValueError("Invalid comparison category or normalization")
        entry = {"status": status, "note": note.strip(), "reviewer": reviewer, "contrary_evidence": contrary.strip(), "recorded_at": datetime.now(timezone.utc).isoformat()}
        with self._lock:
            if lid not in self._meta or rid not in self._meta or lid == rid:
                raise ValueError("Unknown submission pair")
            lm, rm = self._meta[lid], self._meta[rid]
            key = self._pkey(lid, rid)
            pmeta = {"left": lid, "right": rid, "category": cat, "evidence_normalization": evn,
                     "source_hashes": {lid: lm["sha256"], rid: rm["sha256"]}}
            if self._use_sqlite and self.workspace_path is not None:
                updated = upsert_review_sqlite(self.workspace_path, key, pmeta, entry)
                self.reviews["pairs"][key] = updated
                return {"key": key, "review": json.loads(json.dumps(updated))}
            item = self.reviews["pairs"].setdefault(key, {**pmeta, "status": "unreviewed", "note": "", "contrary_evidence": "", "history": []})
            item.update({k: entry[k] for k in ("status", "note", "contrary_evidence")})
            item["history"].append(entry)
            if self.workspace_path is not None:
                save_json(self.workspace_path, self.reviews)
            return {"key": key, "review": json.loads(json.dumps(item))}

    def build_packet(self, payload: dict) -> bytes:
        if not isinstance(payload, dict) or not isinstance(payload.get("keys"), list) or not all(isinstance(k, str) for k in payload["keys"]):
            raise ValueError("keys must be a list of pair keys")
        with self._lock:
            index = self.index
            rcopy = load_reviews(self.workspace_path) if (self._use_sqlite and self.workspace_path and self.workspace_path.exists()) else json.loads(json.dumps(self.reviews))
        rep = index.project(_parse_options(payload.get("options") if isinstance(payload.get("options"), dict) else {}), include_evidence=True)
        ws_digest = document_digest(rcopy) if self._use_sqlite else sha256_bytes(json.dumps(rcopy, sort_keys=True).encode("utf-8"))
        data, _ = build_packet_bytes(rep, rcopy, payload["keys"], document_digest(rep), ws_digest)
        return data


_SPA_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Workhorse · Interactive Review</title><style>
:root{--bg:#f4f6fa;--card:#fff;--ink:#182235;--muted:#5b667a;--line:#d8dfeb;--accent:#2357a0;--flag:#b42318;--broad:#9a6700;--ok:#067647}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--ink)}
header{background:var(--card);border-bottom:1px solid var(--line);padding:12px 18px;display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between}
h1{margin:0;font-size:19px}main{max-width:1360px;margin:0 auto;padding:16px 18px}
.notice{background:#fff3cf;border-left:4px solid #a77816;padding:10px 12px;border-radius:6px;margin-bottom:12px;font-size:13px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin-bottom:12px}
.stat,.panel{background:var(--card);border:1px solid var(--line);border-radius:9px;padding:12px;margin-bottom:12px}.stat strong{display:block;font-size:21px}.stat{margin:0}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}input,select,textarea,button{font:inherit;padding:6px 9px;border:1px solid #aeb8c9;border-radius:6px;background:#fff;color:var(--ink)}
button{cursor:pointer;background:#f8faff}button.primary{background:var(--accent);color:#fff;border-color:var(--accent)}button:disabled{opacity:.45;cursor:default}
.layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.05fr);gap:12px;align-items:start}@media(max-width:960px){.layout{grid-template-columns:1fr}}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{padding:7px 8px;border-bottom:1px solid #e6ebf2;text-align:left}tr.pair{cursor:pointer}tr.pair:hover{background:#f0f5ff}tr.pair.sel{background:#e4eeff}
.badge{display:inline-block;padding:2px 7px;border-radius:99px;font-size:11px;font-weight:600}.b-flag,.b-investigate{background:#fee4e2;color:var(--flag)}
.b-broad{background:#fef0c7;color:var(--broad)}.b-unreviewed{background:#eaecf0;color:#344054}.b-explained{background:#d1fadf;color:var(--ok)}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:10px}@media(max-width:680px){.cols{grid-template-columns:1fr}}
pre{font:12px/1.4 ui-monospace,monospace;background:#eef1f7;padding:9px;border-radius:6px;white-space:pre-wrap;overflow-wrap:anywhere;margin:5px 0}
.muted{color:var(--muted);font-size:12px}label{font-size:12px;color:var(--muted);display:flex;flex-direction:column;gap:2px}textarea{width:100%;min-height:54px}.err{color:var(--flag);font-size:12.5px}
</style></head><body>
<header><div><h1>Workhorse</h1><div class="muted">Interactive local similarity review · judgments stay separate from scores</div></div>
<div class="row"><span id="perf" class="muted"></span>
<input id="zipIn" type="file" accept=".zip" hidden><input id="baseIn" type="file" accept=".zip" hidden>
<button id="upZip">Upload export (.zip)</button><button id="upBase">Upload baselines (.zip)</button>
<button id="dlPacket" class="primary" disabled>Export selected packet (.zip)</button></div></header>
<main><div id="notice" class="notice"></div>
<div id="authBar" class="panel row" hidden><label style="flex:1">Access token<input id="tokenInput" type="password" placeholder="Bearer token"></label><button id="tokenSave" class="primary">Connect</button></div>
<div class="stats" id="stats"></div>
<div class="panel"><div class="row" style="margin-bottom:8px">
<label>Preset<select id="preset"><option value="balanced">Balanced</option><option value="strict">Strict (fewer FPs)</option><option value="high-precision">High precision</option></select></label>
<label style="min-width:155px">Threshold: <span id="thVal">50%</span><input id="threshold" type="range" min="0" max="1" step="0.01" value="0.5"></label>
<label>Min shared<input id="minShared" type="number" min="1" max="50" value="3" style="width:64px"></label>
<label>Min retained<input id="minRetained" type="number" min="1" max="50" value="1" style="width:64px"></label>
<label>Min match tok<input id="minMatch" type="number" min="0" max="500" value="0" style="width:72px"></label>
<label>Min Jaccard<input id="minJaccard" type="number" min="0" max="1" step="0.05" value="0" style="width:68px"></label>
<label>Min rarity<input id="minRarity" type="number" min="0" max="1" step="0.05" value="0" style="width:68px"></label>
<label>Common frac<input id="commonFrac" type="number" min="0.1" max="1" step="0.05" value="0.8" style="width:68px"></label>
<label>Norm<select id="norm"><option value="relationships">relationships</option><option value="legacy">legacy</option><option value="raw">raw</option></select></label>
<label style="flex-direction:row;align-items:center;gap:4px;padding-top:14px"><input id="ignoreImports" type="checkbox"> Ignore imports</label>
<label style="flex-direction:row;align-items:center;gap:4px;padding-top:14px"><input id="broad" type="checkbox" checked> Broad pass</label>
<label style="flex-direction:row;align-items:center;gap:4px;padding-top:14px"><input id="corpusFilter" type="checkbox" checked> Corpus filter</label>
</div><div class="row">
<label style="flex:1;min-width:170px">Search<input id="q" type="search" placeholder="Submission, author, or task"></label>
<label>Task<select id="task"><option value="">All tasks</option></select></label><label>Language<select id="lang"><option value="">All languages</option></select></label>
<label>Category<select id="cat"><option value="all">All categories</option><option value="review_flag">Review flag</option><option value="broad_candidate">Broad lead</option></select></label>
<label>Status<select id="status"><option value="all">All states</option><option value="unreviewed">Unreviewed</option><option value="explained">Explained</option><option value="investigate">Investigate</option></select></label>
<label>Sort<select id="sort"><option value="containment">Containment</option><option value="distinctive">Distinctive</option><option value="rarity">Rarity</option><option value="shared">Shared fp</option><option value="jaccard">Jaccard</option></select></label>
</div><div id="err" class="err"></div></div>
<div class="layout"><div class="panel"><div class="row" style="justify-content:space-between;margin-bottom:6px"><span id="pageInfo" class="muted"></span>
<div class="row"><button id="prev">Prev</button><button id="next">Next</button></div></div>
<div style="overflow:auto"><table><thead><tr><th></th><th>Pair</th><th>Task</th><th>Score</th><th>Category</th><th>Status</th></tr></thead><tbody id="tbody"></tbody></table></div></div>
<div class="panel" id="detail"><p class="muted">Select a pair to inspect matched excerpts and record a review decision.</p></div></div></main>
<script>(()=>{const $=id=>document.getElementById(id),el=(t,x,c)=>{const n=document.createElement(t);if(x!=null)n.textContent=x;if(c)n.className=c;return n;};
let tok=sessionStorage.getItem("wh_token")||"";if(location.hash.startsWith("#token=")){tok=decodeURIComponent(location.hash.slice(7));sessionStorage.setItem("wh_token",tok);history.replaceState(null,"",location.pathname+location.search);}
let off=0,lim=50,sel=null,chk=new Set(),subCount=0,defaults={},presets={},rev=localStorage.getItem("wh_reviewer")||"";
const api=async(p,o={})=>{const r=await fetch(p,{...o,headers:{...(o.body instanceof Blob?{"Content-Type":"application/zip"}:{"Content-Type":"application/json"}),...(tok?{Authorization:"Bearer "+tok}:{}),...(o.headers||{})}});if(r.status===401){$("authBar").hidden=false;throw new Error("Authentication required");}if(!r.ok){let m=r.statusText;try{m=(await r.json()).error||m;}catch{}throw new Error(m);}return r;};
const cp=()=>({threshold:$("threshold").value,min_shared:$("minShared").value,min_retained:$("minRetained").value,min_match_tokens:$("minMatch").value,min_jaccard:$("minJaccard").value,min_rarity:$("minRarity").value,common_fraction:$("commonFrac").value,normalization:$("norm").value,ignore_imports:$("ignoreImports").checked?"1":"0",broad_retrieval:$("broad").checked?"1":"0",corpus_filter:$("corpusFilter").checked?"1":"0"});
const qs=o=>new URLSearchParams(o).toString(),upBtn=()=>{$("dlPacket").disabled=!chk.size;$("dlPacket").textContent=chk.size?`Export ${chk.size} selected packet(s) (.zip)`:"Export selected packet (.zip)";};
function applyPresetUI(name){const o={...defaults,...(presets[name]||{})};$("threshold").value=o.threshold;$("thVal").textContent=Math.round(o.threshold*100)+"%";$("minShared").value=o.min_shared;$("minRetained").value=o.min_retained;$("minMatch").value=o.min_match_tokens;$("minJaccard").value=o.min_jaccard;$("minRarity").value=o.min_rarity;$("commonFrac").value=o.common_fraction;$("norm").value=o.normalization;$("ignoreImports").checked=!!o.ignore_imports;$("broad").checked=!!o.broad_retrieval;$("corpusFilter").checked=!!o.corpus_filter;}
function applyMeta(m){subCount=m.submissions;defaults=m.default_options||{};presets=m.presets||{};$("notice").textContent=m.interpretation;$("task").replaceChildren(new Option("All tasks",""));m.tasks.forEach(t=>$("task").append(new Option(t,t)));$("lang").replaceChildren(new Option("All languages",""));m.languages.forEach(l=>$("lang").append(new Option(l,l)));}
async function loadMeta(){applyMeta(await(await api("/api/meta")).json());}
async function refresh(){try{$("err").textContent="";const d=await(await api("/api/project?"+qs({...cp(),q:$("q").value,task:$("task").value,language:$("lang").value,category:$("cat").value,status:$("status").value,sort:$("sort").value,offset:String(off),limit:String(lim)}))).json();
$("perf").textContent=`Projected in ${d.projection_ms} ms`;const s=d.summary;$("stats").replaceChildren();for(const[v,l]of[[s.submissions,"submissions"],[s.groups,"groups"],[s.flagged_pairs,"flags"],[s.additional_candidates,"broad leads"],[s.candidate_pairs+s.broad_candidate_pairs,"candidate visits"],[d.total_matched,"shown"]]){const c=el("div",null,"stat");c.append(el("strong",String(v)),el("span",l,"muted"));$("stats").append(c);}
const pg=Math.floor(d.offset/d.limit)+1,ps=Math.max(1,Math.ceil(d.total_matched/d.limit));$("pageInfo").textContent=`${d.total_matched} pairs · Page ${pg}/${ps}`;$("prev").disabled=d.offset===0;$("next").disabled=d.offset+d.limit>=d.total_matched;
const tb=$("tbody");tb.replaceChildren();if(!d.pairs.length){const tr=el("tr"),td=el("td",subCount===0?"No export loaded yet — click Upload export (.zip) above.":"No pairs match.");td.colSpan=6;tr.append(td);tb.append(tr);return;}
for(const r of d.pairs){const tr=el("tr",null,"pair"+(sel&&sel.left===r.left&&sel.right===r.right?" sel":"")),t0=el("td"),cb=el("input");cb.type="checkbox";cb.checked=chk.has(r.key);cb.onclick=e=>{e.stopPropagation();cb.checked?chk.add(r.key):chk.delete(r.key);upBtn();};t0.append(cb);
const t1=el("td");t1.append(el("div",r.left+" \u2194 "+r.right),el("div",r.left_author+" \u2194 "+r.right_author,"muted"));
const t4=el("td");t4.append(el("span",r.category==="broad_candidate"?"broad":"flag","badge "+(r.category==="broad_candidate"?"b-broad":"b-flag")));
const t5=el("td");t5.append(el("span",r.status,"badge b-"+r.status));tr.append(t0,t1,el("td",r.task+" \u00b7 "+r.language),el("td",`${(r.containment*100).toFixed(1)}% (${r.shared_fingerprints})`),t4,t5);tr.onclick=()=>openPair(r.left,r.right);tb.append(tr);}}catch(e){$("err").textContent=e.message;}}
async function openPair(left,right){sel={left,right};try{const d=await(await api("/api/pair?"+qs({...cp(),left,right}))).json(),f=d.finding,rv=d.review,p=$("detail");p.replaceChildren();
p.append(el("h2",f.left+" \u2194 "+f.right),el("p",`${d.left_meta.author} \u2194 ${d.right_meta.author} · ${f.task} · ${f.language} · ${f.category} (${f.evidence_normalization})`,"muted"),el("p",`Containment ${(f.containment*100).toFixed(1)}% · Jaccard ${(f.jaccard*100).toFixed(1)}% · Raw ${(f.signals.raw_containment*100).toFixed(1)}% · Rarity ${(f.signals.rarity_weighted_containment*100).toFixed(1)}% · Distinctive ${(f.signals.distinctive_score*100).toFixed(1)}% · Longest span ${f.signals.longest_representative_span} tok`));
if(f.cautions.length){const u=el("ul");f.cautions.forEach(c=>u.append(el("li",c,"muted")));p.append(u);}
for(const sp of f.evidence){const dt=el("details");dt.open=true;dt.append(el("summary",`${sp.tokens} matching normalized tokens`));const cs=el("div",null,"cols");for(const sd of["left","right"]){const c=el("div");c.append(el("div",`Lines ${sp[sd].start_line}\u2013${sp[sd].end_line}`,"muted"),el("pre",sp[sd].excerpt));cs.append(c);}dt.append(cs);p.append(dt);}
const fm=el("div");fm.style.cssText="margin-top:12px;border-top:1px solid var(--line);padding-top:10px";fm.append(el("h3","Human review decision"));
const st=el("select");["unreviewed","explained","investigate"].forEach(s=>st.append(new Option(s,s)));st.value=rv.status;
const ri=el("input");ri.placeholder="Reviewer ID";ri.value=rev;const ni=el("textarea");ni.placeholder="Explanation";ni.value=rv.note||"";const ci=el("textarea");ci.placeholder="Contrary evidence";ci.value=rv.contrary_evidence||"";const ms=el("span",null,"muted"),sb=el("button","Save review","primary");
sb.onclick=async()=>{try{rev=ri.value.trim();localStorage.setItem("wh_reviewer",rev);await api("/api/review",{method:"POST",body:JSON.stringify({left:f.left,right:f.right,status:st.value,reviewer:rev,note:ni.value,contrary_evidence:ci.value,category:f.category,evidence_normalization:f.evidence_normalization})});ms.textContent="Saved.";refresh();openPair(f.left,f.right);}catch(e){ms.textContent=e.message;}};
const r1=el("div",null,"row"),r2=el("div",null,"row");r1.append(el("label","Status"),st,el("label","Reviewer"),ri);r2.style.marginTop="6px";r2.append(sb,ms);fm.append(r1,el("label","Note"),ni,el("label","Contrary evidence"),ci,r2);
if(rv.history&&rv.history.length){const hd=el("details");hd.append(el("summary",`History (${rv.history.length})`));rv.history.forEach(h=>hd.append(el("p",`${h.recorded_at} · ${h.reviewer} · ${h.status}: ${h.note}`,"muted")));fm.append(hd);}p.append(fm);}catch(e){$("err").textContent=e.message;}}
async function uploadFile(path,input){const file=input.files[0];if(!file)return;input.value="";try{$("err").textContent="";$("perf").textContent="Uploading...";const m=await(await api(path,{method:"POST",body:file})).json();chk.clear();sel=null;off=0;upBtn();applyMeta(m);$("detail").replaceChildren(el("p","Select a pair to inspect matched excerpts and record a review decision.","muted"));await refresh();}catch(e){$("perf").textContent="";$("err").textContent=e.message;}}
$("upZip").onclick=()=>$("zipIn").click();$("upBase").onclick=()=>$("baseIn").click();$("zipIn").onchange=()=>uploadFile("/api/upload",$("zipIn"));$("baseIn").onchange=()=>uploadFile("/api/baseline",$("baseIn"));
$("dlPacket").onclick=async()=>{try{const r=await api("/api/packet",{method:"POST",body:JSON.stringify({keys:[...chk],options:cp()})}),u=URL.createObjectURL(await r.blob()),a=el("a");a.href=u;a.download="workhorse-packet.zip";a.click();URL.revokeObjectURL(u);}catch(e){$("err").textContent=e.message;}};
$("tokenSave").onclick=()=>{tok=$("tokenInput").value.trim();sessionStorage.setItem("wh_token",tok);$("authBar").hidden=true;boot();};
let tm=null;const sch=()=>{off=0;clearTimeout(tm);tm=setTimeout(refresh,60);};$("threshold").oninput=()=>{$("thVal").textContent=Math.round($("threshold").value*100)+"%";sch();};
$("preset").onchange=()=>{applyPresetUI($("preset").value);sch();};
["minShared","minRetained","minMatch","minJaccard","minRarity","commonFrac","norm","ignoreImports","broad","corpusFilter","task","lang","cat","status","sort"].forEach(i=>$(i).onchange=sch);$("q").oninput=sch;$("prev").onclick=()=>{off=Math.max(0,off-lim);refresh();};$("next").onclick=()=>{off+=lim;refresh();};
async function boot(){try{await loadMeta();await refresh();}catch(e){$("err").textContent=e.message;}}boot();})();</script></body></html>"""


def create_server(target: Path | None = None, *, baseline: Path | None = None, workspace: Path | None = None,
                  host: str = "127.0.0.1", port: int = 8765, token: str | None = None,
                  workers: int | str = 1, cache_path: Path | None = None) -> tuple[ThreadingHTTPServer, WorkhorseSession]:
    """Create a configured ThreadingHTTPServer and session (use port=0 in tests)."""
    session = WorkhorseSession(target, baseline=baseline, workspace=workspace, workers=workers, cache_path=cache_path)
    expected = token if token is not None else (os.environ.get("WORKHORSE_TOKEN") or None)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args): return

        def _send(self, code: int, ctype: str, body: bytes, extra: dict | None = None):
            self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items(): self.send_header(k, v)
            self.end_headers(); self.wfile.write(body)

        def _json(self, code: int, obj: dict):
            self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

        def _auth(self, query: dict) -> bool:
            if not expected: return True
            h = self.headers.get("Authorization", "")
            sup = h[7:].strip() if h.startswith("Bearer ") else (query["token"][0] if "token" in query else "")
            return bool(sup) and hmac.compare_digest(sup, expected)

        def _read_body(self, limit: int) -> bytes:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > limit:
                raise OverflowError(f"Request body exceeds {limit // (1024 * 1024)} MiB")
            return self.rfile.read(length) if length else b""

        def do_GET(self):
            p = urlsplit(self.path); q = parse_qs(p.query)
            if p.path == "/": return self._send(200, "text/html; charset=utf-8", _SPA_HTML.encode("utf-8"))
            if p.path == "/api/health":
                return self._json(200, {"status": "ok", "version": __version__, "submissions": len(session.submissions), "groups": len(session._default_report["groups"])})
            if p.path.startswith("/api/") and not self._auth(q): return self._json(401, {"error": "Unauthorized"})
            try:
                if p.path == "/api/meta": self._json(200, session.meta())
                elif p.path == "/api/project": self._json(200, session.project(q))
                elif p.path == "/api/pair": self._json(200, session.pair_detail(q.get("left", [""])[0], q.get("right", [""])[0], q))
                else: self._json(404, {"error": "Not found"})
            except (ValueError, KeyError) as exc: self._json(400, {"error": str(exc)})

        def do_POST(self):
            p = urlsplit(self.path); q = parse_qs(p.query)
            if p.path.startswith("/api/") and not self._auth(q): return self._json(401, {"error": "Unauthorized"})
            try:
                if p.path == "/api/upload":
                    self._json(200, session.load_upload_zip(self._read_body(MAX_UPLOAD_BYTES)))
                elif p.path == "/api/baseline":
                    self._json(200, session.load_baseline_zip(self._read_body(MAX_UPLOAD_BYTES)))
                elif p.path == "/api/review":
                    raw = self._read_body(_MAX_JSON_BYTES)
                    self._json(200, session.record_decision(json.loads(raw.decode("utf-8")) if raw else {}))
                elif p.path == "/api/packet":
                    raw = self._read_body(_MAX_JSON_BYTES)
                    data = session.build_packet(json.loads(raw.decode("utf-8")) if raw else {})
                    self._send(200, "application/zip", data, {"Content-Disposition": 'attachment; filename="workhorse-packet.zip"'})
                else: self._json(404, {"error": "Not found"})
            except OverflowError as exc: self._json(413, {"error": str(exc)})
            except (ValueError, KeyError, json.JSONDecodeError) as exc: self._json(400, {"error": str(exc)})

    return ThreadingHTTPServer((host, port), Handler), session
