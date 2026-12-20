"""Load explicitly exported submissions without contacting external services."""

import csv
from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from .io_utils import read_bounded, save_json, write_text_atomic

LANGUAGES = {"python": "python", "py": "python", "python3": "python", "java": "java", "c": "c", "cpp": "cpp", "c++": "cpp"}
MAX_SOURCE_BYTES = 1_048_576
EXTENSIONS = {".py": "python", ".java": "java", ".c": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp"}


@dataclass(frozen=True)
class Submission:
    id: str; author: str; task: str; language: str; path: str; source: str
    submitted_at: str = ""; url: str = ""; verdict: str = ""

    def metadata(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k != "source"}


def _read_source(source_path: Path, label: str) -> str:
    source = read_bounded(source_path, MAX_SOURCE_BYTES, f"{label}: source exceeds 1 MiB").decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if not source.strip():
        raise ValueError(f"{label}: empty source")
    if source.lstrip().lower().startswith(("<!doctype html", "<html", "<head", "<body")):
        raise ValueError(f"{label}: HTML page found instead of source code; check the export")
    return source


def load_manifest(path: Path) -> list[Submission]:
    """Read JSON or CSV. Source paths must resolve beneath the manifest folder."""
    path = Path(path).resolve(strict=True)
    text = read_bounded(path, 10 * MAX_SOURCE_BYTES, "Manifest exceeds the 10 MiB limit").decode("utf-8-sig")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        rows = list(csv.DictReader(text.splitlines()))
    elif suffix == ".json":
        rows = json.loads(text)
    else:
        raise ValueError("Manifest must be .json or .csv")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Manifest must contain a nonempty list of submissions")
    result, seen, req = [], set(), ("id", "author", "task", "language", "path")
    for number, row in enumerate(rows, 1):
        lbl = f"Row {number}"
        if not isinstance(row, dict) or any(not isinstance(row.get(k), str) or not row[k].strip() for k in req):
            raise ValueError(f"{lbl}: required nonempty strings: {', '.join(req)}")
        vals = {k: row[k].strip() for k in req}
        if vals["id"] in seen:
            raise ValueError(f"{lbl}: duplicate submission ID {vals['id']}")
        seen.add(vals["id"])
        lang = LANGUAGES.get(vals["language"].lower())
        if lang is None:
            raise ValueError(f"{lbl}: unsupported language {vals['language']}")
        rel = Path(vals["path"])
        if rel.is_absolute():
            raise ValueError(f"{lbl}: source path must be relative")
        src_path = (path.parent / rel).resolve(strict=True)
        if not src_path.is_relative_to(path.parent) or not src_path.is_file():
            raise ValueError(f"{lbl}: source must be a file beneath the manifest folder")
        opt = {k: row.get(k, "") for k in ("submitted_at", "url", "verdict")}
        if any(not isinstance(v, str) for v in opt.values()):
            raise ValueError(f"{lbl}: optional fields must be strings")
        opt = {k: v.strip() for k, v in opt.items()}
        if opt["url"] and ((p := urlsplit(opt["url"])).scheme not in ("https", "http") or not p.netloc):
            raise ValueError(f"{lbl}: URL must be an HTTP(S) URL")
        result.append(Submission(**{**vals, "language": lang, "path": rel.as_posix()}, source=_read_source(src_path, lbl), **opt))
    return result


def _scan_rows(root: Path, base_dir: Path):
    items = []
    for path in sorted(root.glob("*/*/*")):
        lang = EXTENSIONS.get(path.suffix.lower())
        if lang is None:
            continue
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise ValueError("Export contains a source outside its folder or a non-file")
        if not resolved.is_relative_to(base_dir):
            raise ValueError("Place the manifest at the export root")
        rel = path.relative_to(root)
        items.append(({"id": rel.as_posix(), "task": rel.parts[0], "author": rel.parts[1],
                       "language": lang, "path": path.relative_to(base_dir).as_posix()}, resolved))
    if not items:
        raise ValueError("No supported sources found; use task/author/source.ext")
    return items


def load_directory(root: Path) -> list[Submission]:
    """Scan task/author/source.ext exports directly into memory."""
    root = Path(root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Export path must be a directory")
    return [Submission(**row, source=_read_source(res, row["id"])) for row, res in _scan_rows(root, root)]


def create_manifest(root: Path, output: Path) -> int:
    """Index task/author/source.ext exports, without rewriting source files."""
    root, output = Path(root).resolve(strict=True), Path(output).resolve()
    if not root.is_dir() or not output.is_relative_to(root):
        raise ValueError("Manifest destination must be inside the export folder")
    if output.suffix.lower() != ".json":
        raise ValueError("Generated manifest must use .json")
    if output.exists():
        raise ValueError("Manifest destination already exists")
    rows = [row for row, _ in _scan_rows(root, output.parent)]
    fd, tmp = tempfile.mkstemp(suffix=".json", dir=output.parent)
    os.close(fd)
    temp_path = Path(tmp)
    try:
        save_json(temp_path, rows)
        load_manifest(temp_path)
        write_text_atomic(output, temp_path.read_text(encoding="utf-8"), exclusive=True)
    finally:
        temp_path.unlink(missing_ok=True)
    return len(rows)
