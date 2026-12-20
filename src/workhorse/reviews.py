"""Human judgments stored separately from computed scores (JSON or SQLite WAL)."""

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import sqlite3

from .io_utils import document_digest, read_bounded, save_json, sha256_bytes

STATES = ("unreviewed", "explained", "investigate")
MAX_REPORT_BYTES = 50 * 1024 * 1024
_HEX64 = re.compile(r"[a-f0-9]{64}")
_SQLITE_SUFFIXES = (".sqlite", ".sqlite3", ".db")
_SQLITE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);",
    "CREATE TABLE IF NOT EXISTS pairs ("
    "pair_key TEXT PRIMARY KEY, left_id TEXT NOT NULL, right_id TEXT NOT NULL, "
    "category TEXT NOT NULL, evidence_normalization TEXT NOT NULL, source_hashes TEXT NOT NULL, "
    "status TEXT NOT NULL, note TEXT NOT NULL, contrary_evidence TEXT NOT NULL);",
    "CREATE TABLE IF NOT EXISTS history ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, pair_key TEXT NOT NULL REFERENCES pairs(pair_key), "
    "status TEXT NOT NULL, note TEXT NOT NULL, reviewer TEXT NOT NULL, "
    "contrary_evidence TEXT NOT NULL, recorded_at TEXT NOT NULL);",
)


def is_sqlite_workspace(path: Path) -> bool:
    return Path(path).suffix.lower() in _SQLITE_SUFFIXES


def _connect_sqlite(path: Path, *, init_schema: bool = False) -> sqlite3.Connection:
    path = Path(path)
    if init_schema:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    if init_schema:
        for stmt in _SQLITE_SCHEMA:
            conn.execute(stmt)
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1')")
    return conn


def _unit(v) -> bool:
    return type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1


def _nint(v) -> bool:
    return type(v) is int and v >= 0


def read_json_snapshot(path: Path):
    data = read_bounded(path, MAX_REPORT_BYTES, "Review data exceeds 50 MiB")
    doc = json.loads(data)
    if not isinstance(doc, dict) or doc.get("schema_version") != 1:
        raise ValueError("Expected a version 1 Workhorse document")
    return doc, sha256_bytes(data)


def read_json(path: Path) -> dict:
    return read_json_snapshot(path)[0]


def load_report(path: Path, *, with_digest: bool = False):
    report, digest = read_json_snapshot(path)
    if not isinstance(report.get("submissions"), list) or not isinstance(report.get("findings"), list):
        raise ValueError("Invalid Workhorse report")
    ids = set()
    for item in report["submissions"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("sha256"), str):
            raise ValueError("Report submissions need IDs and source hashes")
        if not _HEX64.fullmatch(item["sha256"]):
            raise ValueError("Invalid source hash in report")
        if any(not isinstance(item.get(f), str) for f in ("author", "task", "language", "path")):
            raise ValueError("Report submission missing required field")
        if any(f in item and not isinstance(item[f], str) for f in ("url", "submitted_at", "verdict")):
            raise ValueError("Invalid report submission optional field")
        if item.get("analysis_status", "analyzed") not in ("analyzed", "declined") or not isinstance(item.get("analysis_note", ""), str):
            raise ValueError("Invalid submission analysis diagnostics")
        if item["id"] in ids:
            raise ValueError("Duplicate report submission ID")
        ids.add(item["id"])
    additional = report.get("additional_candidates", [])
    if not isinstance(additional, list):
        raise ValueError("Invalid additional candidate list")
    seen_pairs = set()
    for f in report["findings"] + additional:
        if not isinstance(f, dict) or f.get("left") not in ids or f.get("right") not in ids:
            raise ValueError("Report finding refers to an unknown submission")
        if f["left"] == f["right"] or (pair := frozenset((f["left"], f["right"]))) in seen_pairs:
            raise ValueError("Duplicate or self comparison pair in report")
        seen_pairs.add(pair)
        if f.get("category", "review_flag") not in ("review_flag", "broad_candidate"):
            raise ValueError("Invalid comparison category")
        if f.get("evidence_normalization", "legacy") not in ("legacy", "relationships", "raw"):
            raise ValueError("Invalid evidence normalization")
        if not all(_unit(f.get(k)) for k in ("containment", "jaccard")):
            raise ValueError("Invalid finding score")
        if any(not isinstance(f.get(k), str) for k in ("task", "language")) or not _nint(f.get("shared_fingerprints")):
            raise ValueError("Invalid finding metadata or count")
        if not isinstance(f.get("evidence"), list):
            raise ValueError("Finding must contain an evidence list")
        if "cautions" in f and (not isinstance(f["cautions"], list) or any(not isinstance(n, str) for n in f["cautions"])):
            raise ValueError("Invalid finding cautions")
        if "signals" in f:
            sig = f["signals"]
            if not isinstance(sig, dict) or not all(_unit(sig.get(k)) for k in ("raw_containment", "rarity_weighted_containment")):
                raise ValueError("Invalid comparison signal score")
            if "distinctive_score" in sig and not _unit(sig["distinctive_score"]):
                raise ValueError("Invalid comparison signal score")
            if not all(_nint(sig.get(k)) for k in ("rarity_basis_authors", "longest_representative_span")):
                raise ValueError("Invalid comparison signal count")
            if any(k in sig and not _nint(sig[k]) for k in ("total_matched_tokens", "min_retained_fingerprints")):
                raise ValueError("Invalid comparison signal count")
        for blk in f["evidence"]:
            if not isinstance(blk, dict) or type(blk.get("tokens")) is not int or blk["tokens"] < 1:
                raise ValueError("Invalid evidence token count")
            for side in ("left", "right"):
                sp = blk.get(side)
                if not isinstance(sp, dict) or not isinstance(sp.get("excerpt"), str):
                    raise ValueError("Invalid evidence excerpt")
                if any(type(sp.get(k)) is not int for k in ("start_line", "end_line")) or not 1 <= sp["start_line"] <= sp["end_line"]:
                    raise ValueError("Invalid evidence line range")
    summary = report.get("summary")
    if not isinstance(report.get("interpretation"), str) or not isinstance(report.get("options"), dict):
        raise ValueError("Report needs interpretation and options")
    if not isinstance(summary, dict) or not all(_nint(summary.get(k)) for k in ("submissions", "groups", "candidate_pairs", "flagged_pairs")):
        raise ValueError("Invalid report summary")
    if summary["submissions"] != len(ids) or summary["flagged_pairs"] != len(report["findings"]):
        raise ValueError("Report summary does not match its contents")
    if not _nint(summary.get("additional_candidates", 0)) or summary.get("additional_candidates", 0) != len(additional):
        raise ValueError("Additional candidate summary does not match its contents")
    if any(f.get("category", "review_flag") != "review_flag" for f in report["findings"]):
        raise ValueError("Broad candidates must remain separate from review flags")
    if any(f.get("category") != "broad_candidate" for f in additional):
        raise ValueError("Additional candidates require an explicit broad category")
    groups = report.get("groups")
    if not isinstance(groups, list) or any(
        not isinstance(g, dict) or any(not isinstance(g.get(k), str) for k in ("task", "language"))
        or not all(_nint(g.get(k)) for k in ("submissions", "short_sources", "excluded_common_fingerprints", "excluded_crowded_fingerprints", "candidate_pairs"))
        for g in groups
    ):
        raise ValueError("Invalid report groups")
    return (report, digest) if with_digest else report


def pair_key(left: dict, right: dict) -> str:
    return sha256_bytes(json.dumps(sorted([(left["id"], left["sha256"]), (right["id"], right["sha256"])]), separators=(",", ":")).encode())[:24]


def init_reviews(report_path: Path, output: Path) -> int:
    output = Path(output)
    report = load_report(report_path)
    subs = {item["id"]: item for item in report["submissions"]}
    pairs = {
        pair_key(subs[f["left"]], subs[f["right"]]): {
            "left": f["left"], "right": f["right"],
            "category": f.get("category", "review_flag"),
            "evidence_normalization": f.get("evidence_normalization", "legacy"),
            "source_hashes": {f["left"]: subs[f["left"]]["sha256"], f["right"]: subs[f["right"]]["sha256"]},
            "status": "unreviewed", "note": "", "contrary_evidence": "", "history": [],
        }
        for f in report["findings"] + report.get("additional_candidates", [])
    }
    if is_sqlite_workspace(output):
        if output.exists():
            raise FileExistsError(f"Review workspace already exists: {output}")
        conn = _connect_sqlite(output, init_schema=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany(
                    "INSERT INTO pairs(pair_key, left_id, right_id, category, evidence_normalization, "
                    "source_hashes, status, note, contrary_evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(k, v["left"], v["right"], v["category"], v["evidence_normalization"],
                      json.dumps(v["source_hashes"]), v["status"], v["note"], v["contrary_evidence"])
                     for k, v in pairs.items()],
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return len(pairs)
    save_json(output, {"schema_version": 1, "pairs": pairs}, exclusive=True)
    return len(pairs)


def _load_sqlite_reviews(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"Review workspace not found: {path}")
    conn = _connect_sqlite(path, init_schema=False)
    try:
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        except sqlite3.OperationalError as exc:
            raise ValueError("Expected a version 1 Workhorse SQLite workspace") from exc
        if not row or row[0] != "1":
            raise ValueError("Expected a version 1 Workhorse SQLite workspace")
        pairs: dict[str, dict] = {}
        for k, lid, rid, cat, evn, shashes, st, note, contrary in conn.execute(
            "SELECT pair_key, left_id, right_id, category, evidence_normalization, "
            "source_hashes, status, note, contrary_evidence FROM pairs"
        ):
            if st not in STATES:
                raise ValueError("Invalid review pair")
            pairs[k] = {
                "left": lid, "right": rid, "category": cat, "evidence_normalization": evn,
                "source_hashes": json.loads(shashes), "status": st, "note": note,
                "contrary_evidence": contrary, "history": [],
            }
        for k, st, note, reviewer, contrary, recorded_at in conn.execute(
            "SELECT pair_key, status, note, reviewer, contrary_evidence, recorded_at FROM history ORDER BY id ASC"
        ):
            if k in pairs:
                pairs[k]["history"].append({
                    "status": st, "note": note, "reviewer": reviewer,
                    "contrary_evidence": contrary, "recorded_at": recorded_at,
                })
        return {"schema_version": 1, "pairs": pairs}
    finally:
        conn.close()


def load_reviews(path: Path) -> dict:
    path = Path(path)
    if is_sqlite_workspace(path):
        return _load_sqlite_reviews(path)
    reviews = read_json(path)
    if not isinstance(reviews.get("pairs"), dict):
        raise ValueError("Expected a review workspace with pairs")
    for key, item in reviews["pairs"].items():
        if (not isinstance(key, str) or not isinstance(item, dict) or item.get("status") not in STATES
                or not isinstance(item.get("history"), list) or not isinstance(item.get("source_hashes"), dict)
                or any(not isinstance(item.get(f), str) for f in ("left", "right", "note", "contrary_evidence"))):
            raise ValueError("Invalid review pair")
    return reviews


def upsert_review_sqlite(path: Path, key: str, pair_meta: dict, entry: dict) -> dict:
    """Atomically upsert a pair decision and append history in SQLite WAL mode."""
    conn = _connect_sqlite(Path(path), init_schema=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT OR IGNORE INTO pairs(pair_key, left_id, right_id, category, evidence_normalization, "
                "source_hashes, status, note, contrary_evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (key, pair_meta["left"], pair_meta["right"], pair_meta["category"],
                 pair_meta["evidence_normalization"], json.dumps(pair_meta["source_hashes"]),
                 "unreviewed", "", ""),
            )
            conn.execute(
                "UPDATE pairs SET status = ?, note = ?, contrary_evidence = ? WHERE pair_key = ?",
                (entry["status"], entry["note"], entry["contrary_evidence"], key),
            )
            conn.execute(
                "INSERT INTO history(pair_key, status, note, reviewer, contrary_evidence, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (key, entry["status"], entry["note"], entry["reviewer"], entry["contrary_evidence"], entry["recorded_at"]),
            )
            prow = conn.execute(
                "SELECT left_id, right_id, category, evidence_normalization, source_hashes, status, note, contrary_evidence "
                "FROM pairs WHERE pair_key = ?",
                (key,),
            ).fetchone()
            hrows = conn.execute(
                "SELECT status, note, reviewer, contrary_evidence, recorded_at FROM history WHERE pair_key = ? ORDER BY id ASC",
                (key,),
            ).fetchall()
            conn.execute("COMMIT")
            return {
                "left": prow[0], "right": prow[1], "category": prow[2], "evidence_normalization": prow[3],
                "source_hashes": json.loads(prow[4]), "status": prow[5], "note": prow[6], "contrary_evidence": prow[7],
                "history": [{"status": r[0], "note": r[1], "reviewer": r[2], "contrary_evidence": r[3], "recorded_at": r[4]} for r in hrows],
            }
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def record_review(path: Path, key: str, status: str, note: str, reviewer: str, contrary_evidence: str = ""):
    if status not in STATES:
        raise ValueError(f"Unknown status; choose {', '.join(STATES)}")
    if not reviewer.strip() or (status != "unreviewed" and not note.strip()):
        raise ValueError("Reviewer is required; explained/investigate states require a note")
    path = Path(path)
    entry = {"status": status, "note": note.strip(), "reviewer": reviewer.strip(),
             "contrary_evidence": contrary_evidence.strip(), "recorded_at": datetime.now(timezone.utc).isoformat()}
    if is_sqlite_workspace(path):
        if not path.exists():
            raise FileNotFoundError(f"Review workspace not found: {path}")
        conn = _connect_sqlite(path, init_schema=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE pairs SET status = ?, note = ?, contrary_evidence = ? WHERE pair_key = ?",
                    (entry["status"], entry["note"], entry["contrary_evidence"], key),
                )
                if cur.rowcount == 0:
                    raise ValueError("Unknown pair key; use review-list to find the pair")
                conn.execute(
                    "INSERT INTO history(pair_key, status, note, reviewer, contrary_evidence, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (key, entry["status"], entry["note"], entry["reviewer"], entry["contrary_evidence"], entry["recorded_at"]),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return
    reviews = load_reviews(path)
    if key not in reviews["pairs"]:
        raise ValueError("Unknown pair key; use review-list to find the pair")
    item = reviews["pairs"][key]
    item.update({k: entry[k] for k in ("status", "note", "contrary_evidence")})
    item["history"].append(entry)
    save_json(path, reviews)
