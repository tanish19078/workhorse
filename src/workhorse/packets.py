"""Package reviewed pairs with provenance and integrity hashes; no transmission."""

from datetime import datetime, timezone
from html import escape
import io
import json
from pathlib import Path
import zipfile

from . import __version__
from .io_utils import document_digest, sha256_bytes
from .report import render_html
from .reviews import is_sqlite_workspace, load_report, load_reviews, pair_key

_README = (
    "Workhorse review packet\n\nSelected reviewed pairs only. Similarity is not a plagiarism finding.\n"
    "Review notes and contrary evidence are in review.json and report.html.\n"
    "Full original source files are not included; hashes identify the decoded UTF-8 sources.\n"
    "Group coverage and candidate counts describe the full original comparison run.\n"
    "SHA256SUMS verifies packet members, not authenticity or reviewer identity.\n"
    "This packet contains source excerpts and author/reviewer identifiers. Share only with authorized reviewers.\n"
)


def build_packet_bytes(report: dict, reviews: dict, keys: list[str], report_sha256: str, workspace_sha256: str) -> tuple[bytes, int]:
    if not keys or len(set(keys)) != len(keys):
        raise ValueError("Choose one or more distinct review pair keys")
    subs = {item["id"]: item for item in report["submissions"]}
    findings = {pair_key(subs[f["left"]], subs[f["right"]]): f for f in report["findings"] + report.get("additional_candidates", [])}
    selected, notes = [], {}
    for key in keys:
        if key not in reviews["pairs"] or key not in findings:
            raise ValueError("Pair is missing or stale; initialize reviews from the current report")
        item, f = reviews["pairs"][key], findings[key]
        expected = {sid: subs[sid]["sha256"] for sid in (f["left"], f["right"])}
        if item["source_hashes"] != expected or {item["left"], item["right"]} != set(expected):
            raise ValueError("Review hashes do not match the current report")
        if item["status"] == "unreviewed" or not item["note"].strip() or not item["history"]:
            raise ValueError("Review the selected pair and record an explanation before export")
        selected.append(f)
        notes[key] = item
    ids = {f[s] for f in selected for s in ("left", "right")}
    flags = [f for f in selected if f.get("category", "review_flag") == "review_flag"]
    broad = [f for f in selected if f.get("category") == "broad_candidate"]
    pkt = {**report, "submissions": [s for s in report["submissions"] if s["id"] in ids], "findings": flags, "additional_candidates": broad,
           "summary": {**report["summary"], "submissions": len(ids), "flagged_pairs": len(flags), "additional_candidates": len(broad)},
           "packet_scope": "Selected reviewed pairs only. Group diagnostics refer to the original full run."}
    meta = {"schema_version": 1, "exporter_version": __version__, "created_at": datetime.now(timezone.utc).isoformat(),
            "report_sha256": report_sha256, "workspace_sha256": workspace_sha256, "pairs": notes}
    ann = "".join(f'<article><h3>{escape(k)} · {escape(v["status"])}</h3><p>{escape(v["note"])}</p>'
                  f'<p>Contrary evidence: {escape(v["contrary_evidence"] or "None recorded; absence is not proof.")}</p></article>'
                  for k, v in notes.items())
    html = render_html(pkt).replace("</main>", f'<section><h2>Human review notes</h2><p>Group diagnostics describe the original full run.</p>{ann}</section></main>')
    encoded = {name: text.encode("utf-8") for name, text in (
        ("report.json", json.dumps(pkt, ensure_ascii=False, indent=2)),
        ("report.html", html),
        ("review.json", json.dumps(meta, ensure_ascii=False, indent=2)),
        ("README.txt", _README),
    )}
    encoded["SHA256SUMS"] = "".join(f"{sha256_bytes(d)}  {n}\n" for n, d in encoded.items()).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in encoded.items():
            zf.writestr(name, content)
    return buf.getvalue(), len(selected)


def export_packet(report_path: Path, workspace_path: Path, keys: list[str], output: Path) -> int:
    if output.suffix.lower() != ".zip":
        raise ValueError("Packet destination must use .zip")
    workspace_path = Path(workspace_path)
    report, digest = load_report(report_path, with_digest=True)
    reviews = load_reviews(workspace_path)
    ws_digest = document_digest(reviews) if is_sqlite_workspace(workspace_path) else sha256_bytes(workspace_path.read_bytes())
    data, count = build_packet_bytes(report, reviews, keys, digest, ws_digest)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as handle:
        handle.write(data)
    return count
