"""Load explicitly exported submissions without contacting external services."""

import csv
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path, PurePosixPath
import tempfile
from urllib.parse import urlsplit
import zipfile

from .io_utils import read_bounded, save_json, write_text_atomic

LANGUAGES = {"python": "python", "py": "python", "python3": "python", "java": "java", "c": "c", "cpp": "cpp", "c++": "cpp"}
MAX_SOURCE_BYTES = 1_048_576
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_UNCOMPRESSED_ZIP_BYTES = 50 * 1024 * 1024
MAX_ZIP_FILES = 5_000
EXTENSIONS = {".py": "python", ".java": "java", ".c": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp"}


@dataclass(frozen=True)
class Submission:
    id: str; author: str; task: str; language: str; path: str; source: str
    submitted_at: str = ""; url: str = ""; verdict: str = ""

    def metadata(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k != "source"}


def _decode_source(raw: bytes, label: str) -> str:
    if len(raw) > MAX_SOURCE_BYTES:
        raise ValueError(f"{label}: source exceeds 1 MiB")
    source = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if not source.strip():
        raise ValueError(f"{label}: empty source")
    if source.lstrip().lower().startswith(("<!doctype html", "<html", "<head", "<body")):
        raise ValueError(f"{label}: HTML page found instead of source code; check the export")
    return source


def _read_source(source_path: Path, label: str) -> str:
    return _decode_source(read_bounded(source_path, MAX_SOURCE_BYTES, f"{label}: source exceeds 1 MiB"), label)


def _validate_row(row, number: int, seen: set[str]):
    lbl = f"Row {number}"
    req = ("id", "author", "task", "language", "path")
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
    opt = {k: row.get(k, "") for k in ("submitted_at", "url", "verdict")}
    if any(not isinstance(v, str) for v in opt.values()):
        raise ValueError(f"{lbl}: optional fields must be strings")
    opt = {k: v.strip() for k, v in opt.items()}
    if opt["url"] and ((p := urlsplit(opt["url"])).scheme not in ("https", "http") or not p.netloc):
        raise ValueError(f"{lbl}: URL must be an HTTP(S) URL")
    return lbl, {**vals, "language": lang}, rel, opt


def _parse_manifest_rows(text: str, suffix: str) -> list:
    if suffix == ".csv":
        rows = list(csv.DictReader(text.splitlines()))
    elif suffix == ".json":
        rows = json.loads(text)
    else:
        raise ValueError("Manifest must be .json or .csv")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Manifest must contain a nonempty list of submissions")
    return rows


def load_manifest(path: Path) -> list[Submission]:
    """Read JSON or CSV. Source paths must resolve beneath the manifest folder."""
    path = Path(path).resolve(strict=True)
    text = read_bounded(path, 10 * MAX_SOURCE_BYTES, "Manifest exceeds the 10 MiB limit").decode("utf-8-sig")
    rows = _parse_manifest_rows(text, path.suffix.lower())
    result, seen = [], set()
    for number, row in enumerate(rows, 1):
        lbl, vals, rel, opt = _validate_row(row, number, seen)
        src_path = (path.parent / rel).resolve(strict=True)
        if not src_path.is_relative_to(path.parent) or not src_path.is_file():
            raise ValueError(f"{lbl}: source must be a file beneath the manifest folder")
        result.append(Submission(**{**vals, "path": rel.as_posix()}, source=_read_source(src_path, lbl), **opt))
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


def load_zip_bytes(data: bytes) -> list[Submission]:
    """Safely load a ZIP export (manifest or task/author/source.ext) in memory."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("ZIP upload exceeds 25 MiB limit")
    if not data:
        raise ValueError("Empty ZIP upload")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("Uploaded file is not a valid ZIP archive") from exc
    files: dict[str, bytes] = {}
    total_read = 0
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError("ZIP archive must not contain symlinks")
            norm = info.filename.replace("\\", "/")
            if not norm or norm.startswith("/") or ":" in norm:
                raise ValueError(f"Invalid path inside ZIP: {info.filename}")
            parts = PurePosixPath(norm).parts
            if not parts or any(p in ("", "..", ".") for p in parts):
                raise ValueError(f"Unsafe path inside ZIP: {info.filename}")
            if parts[0] == "__MACOSX":
                continue
            if len(files) >= MAX_ZIP_FILES:
                raise ValueError(f"ZIP archive exceeds {MAX_ZIP_FILES} files")
            posix = "/".join(parts)
            is_manifest = parts[-1].lower() in ("manifest.json", "manifest.csv")
            per_limit = 10 * MAX_SOURCE_BYTES if is_manifest else MAX_SOURCE_BYTES
            buf = bytearray()
            with zf.open(info, "r") as stream:
                while chunk := stream.read(64 * 1024):
                    buf.extend(chunk)
                    total_read += len(chunk)
                    if len(buf) > per_limit:
                        raise ValueError(f"ZIP member exceeds size limit: {posix}")
                    if total_read > MAX_UNCOMPRESSED_ZIP_BYTES:
                        raise ValueError("ZIP uncompressed contents exceed 50 MiB limit")
            files[posix] = bytes(buf)
    if not files:
        raise ValueError("ZIP archive contains no files")
    split_keys = {k: k.split("/") for k in files}
    first_dirs = {parts[0] for parts in split_keys.values()}
    if len(first_dirs) == 1 and all(len(parts) > 1 for parts in split_keys.values()):
        has_wrapped_manifest = any(len(parts) == 2 and parts[1].lower() in ("manifest.json", "manifest.csv") for parts in split_keys.values())
        if has_wrapped_manifest or all(len(parts) >= 4 for parts in split_keys.values()):
            files = {"/".join(parts[1:]): content for k, content in files.items() for parts in (split_keys[k],)}
    for mname in ("manifest.json", "manifest.csv"):
        if mname in files:
            rows = _parse_manifest_rows(files[mname].decode("utf-8-sig"), Path(mname).suffix)
            result, seen = [], set()
            for number, row in enumerate(rows, 1):
                lbl, vals, rel, opt = _validate_row(row, number, seen)
                rel_posix = PurePosixPath(rel.as_posix())
                if any(p in ("..", ".") for p in rel_posix.parts):
                    raise ValueError(f"{lbl}: source path must stay inside the ZIP")
                key = "/".join(rel_posix.parts)
                if key not in files:
                    raise ValueError(f"{lbl}: missing source in ZIP: {key}")
                result.append(Submission(**{**vals, "path": key}, source=_decode_source(files[key], lbl), **opt))
            return result
    result = []
    for key in sorted(files):
        parts = key.split("/")
        if len(parts) != 3:
            continue
        lang = EXTENSIONS.get(Path(parts[2]).suffix.lower())
        if lang is None:
            continue
        result.append(Submission(id=key, task=parts[0], author=parts[1], language=lang, path=key, source=_decode_source(files[key], key)))
    if not result:
        raise ValueError("No supported sources found in ZIP; use manifest.json/.csv or task/author/source.ext")
    return result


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
