"""Persistent content-addressed SQLite analysis cache (WAL mode, zlib+JSON)."""

import json
from pathlib import Path
import sqlite3
import sys
import time
import zlib

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS analysis_cache ("
    "cache_key TEXT PRIMARY KEY, payload BLOB NOT NULL, last_used INTEGER NOT NULL)"
)
_INDEX = "CREATE INDEX IF NOT EXISTS idx_analysis_cache_used ON analysis_cache(last_used)"


def make_cache_key(sha: str, lang: str, k: int, window: int, need_rel: bool, need_leg: bool,
                   ignore_imports: bool = False) -> str:
    """Build a versioned key isolated by Python minor release for symtable safety."""
    return (f"v2:py{sys.version_info[0]}.{sys.version_info[1]}:{sha}:{lang}:{k}:{window}:"
            f"{int(need_rel)}:{int(need_leg)}:{int(ignore_imports)}")


def _encode(entry: tuple) -> bytes:
    # entry = (sha, rel_vals, leg_vals, raw_vals, lines, declined, rel_fp, leg_fp)
    sha, rel_vals, leg_vals, raw_vals, lines, declined, rel_fp, leg_fp = entry
    raw = json.dumps(
        [sha, rel_vals, leg_vals, raw_vals, lines, declined, list(rel_fp.items()), list(leg_fp.items())],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return zlib.compress(raw, level=1)


def _decode(blob: bytes) -> tuple:
    arr = json.loads(zlib.decompress(blob).decode("utf-8"))
    if not isinstance(arr, list) or len(arr) != 8:
        raise ValueError("Invalid cache entry")
    sha, rel_vals, leg_vals, raw_vals, lines, declined, rel_pairs, leg_pairs = arr
    return (
        sha, rel_vals, leg_vals, raw_vals, lines, declined,
        {int(h): int(pos) for h, pos in rel_pairs},
        {int(h): int(pos) for h, pos in leg_pairs},
    )


class AnalysisCache:
    """Thread- and process-safe disk cache storing tokenized/winnowed submissions."""

    def __init__(self, path: Path, max_entries: int = 50_000):
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("Cache max_entries must be a positive integer")
        self.path = Path(path)
        self.max_entries = max_entries

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(_SCHEMA)
        conn.execute(_INDEX)
        return conn

    def get_many(self, keys: list[str]) -> dict[str, tuple]:
        if not keys or not self.path.exists():
            return {}
        found: dict[str, tuple] = {}
        conn = self._connect()
        try:
            now = int(time.time())
            hits = []
            for start in range(0, len(keys), 500):
                chunk = keys[start:start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT cache_key, payload FROM analysis_cache WHERE cache_key IN ({placeholders})",
                    chunk,
                ).fetchall()
                for ckey, blob in rows:
                    try:
                        found[ckey] = _decode(blob)
                        hits.append(ckey)
                    except (ValueError, TypeError, zlib.error, json.JSONDecodeError, UnicodeDecodeError):
                        continue
            if hits:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.executemany(
                        "UPDATE analysis_cache SET last_used = ? WHERE cache_key = ?",
                        [(now, k) for k in hits],
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        finally:
            conn.close()
        return found

    def put_many(self, items: dict[str, tuple]) -> None:
        if not items:
            return
        now = int(time.time())
        rows = [(k, _encode(v), now) for k, v in items.items()]
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO analysis_cache(cache_key, payload, last_used) VALUES (?, ?, ?)",
                    rows,
                )
                total = conn.execute("SELECT COUNT(*) FROM analysis_cache").fetchone()[0]
                overflow = total - self.max_entries
                if overflow > 0:
                    conn.execute(
                        "DELETE FROM analysis_cache WHERE cache_key IN "
                        "(SELECT cache_key FROM analysis_cache ORDER BY last_used ASC, cache_key ASC LIMIT ?)",
                        (overflow,),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
