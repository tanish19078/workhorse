"""Optional local staging and explicit execution of a user-owned MOSS client."""

import argparse
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from urllib.parse import urljoin, urlsplit

from .imports import MAX_SOURCE_BYTES, load_manifest
from .io_utils import read_bounded, save_json, sha256_bytes

EXTENSIONS = {"python": ".py", "cpp": ".cpp", "java": ".java", "c": ".c"}
MOSS_LANGUAGES = {"python": "python", "cpp": "cc", "java": "java", "c": "c"}
digest = sha256_bytes


def prepare(manifest, output, baseline=None):
    """Snapshot UTF-8 exports using neutral filenames, grouped by task/language."""
    subs, bases = load_manifest(Path(manifest)), load_manifest(Path(baseline)) if baseline else []
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    plan = {"schema_version": 1, "groups": [],
            "notice": "Execution sends staged code to Stanford MOSS; result URLs expose copies of that code. MOSS scores do not establish plagiarism. No submission has been made by prepare."}
    for num, (task, lang) in enumerate(sorted({(s.task, s.language) for s in subs}), 1):
        group, folder = {"id": f"g{num:04d}", "task": task, "language": lang, "files": [], "baselines": []}, output / f"g{num:04d}"
        folder.mkdir()
        sel = [s for s in subs if (s.task, s.language) == (task, lang)]
        allowed = [s for s in bases if s.language == lang and s.task in (task, "*")]
        for kind, items, pfx in (("files", sel, "s"), ("baselines", allowed, "b")):
            for idx, item in enumerate(items, 1):
                name, raw = f"{pfx}{idx:06d}{EXTENSIONS[lang]}", item.source.encode("utf-8")
                (folder / name).write_bytes(raw)
                group[kind].append({"file": name, "sha256": digest(raw), **item.metadata()})
        plan["groups"].append(group)
    save_json(output / "plan.json", plan)
    return plan


def checked_group(plan_path, group_id):
    """Reject moved/tampered snapshots, traversal and mismatched file types."""
    plan_path = Path(plan_path).resolve(strict=True)
    plan = json.loads(read_bounded(plan_path, 10 * MAX_SOURCE_BYTES, "Plan exceeds 10 MiB"))
    if plan.get("schema_version") != 1 or not re.fullmatch(r"g\d{4}", group_id):
        raise ValueError("Invalid MOSS plan or group ID")
    matches = [g for g in plan["groups"] if g["id"] == group_id]
    if len(matches) != 1 or matches[0]["language"] not in EXTENSIONS:
        raise ValueError("Group must exist once with a supported MOSS language")
    group, folder, names = matches[0], plan_path.parent / group_id, set()
    for kind, pfx in (("files", "s"), ("baselines", "b")):
        for item in group[kind]:
            name = item["file"]
            if not re.fullmatch(pfx + r"\d{6}" + re.escape(EXTENSIONS[group["language"]]), name) or name in names:
                raise ValueError("Invalid or duplicate staged filename")
            names.add(name)
            path = folder / name
            if path.is_symlink() or not path.resolve(strict=True).is_relative_to(plan_path.parent):
                raise ValueError("Staged source escaped the plan folder")
            if digest(read_bounded(path, MAX_SOURCE_BYTES, "Staged source hash mismatch")) != item["sha256"]:
                raise ValueError("Staged source hash mismatch")
    return group, folder


def command(plan_path, group_id, client):
    group, folder = checked_group(plan_path, group_id)
    if len({s["author"] for s in group["files"]}) < 2:
        raise ValueError("MOSS batch requires at least two distinct authors")
    client = Path(client).resolve(strict=True)
    if not client.is_file():
        raise ValueError("Client must be the user-owned MOSS Perl script")
    argv = ["perl", str(client), "-l", MOSS_LANGUAGES[group["language"]]]
    for item in group["baselines"]:
        argv += ["-b", item["file"]]
    return argv + [s["file"] for s in group["files"]], folder


def result_url(url):
    p = urlsplit(url)
    if (p.scheme not in ("http", "https") or p.hostname != "moss.stanford.edu" or p.username or p.password
            or p.port not in (None, 80, 443) or not p.path.startswith("/results/") or p.query or p.fragment):
        raise ValueError("Expected a Stanford MOSS result URL")
    return url


class IndexParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.row, self.cell, self.text = [], None, None, []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.end_row(); self.row = []
        elif tag == "td" and self.row is not None:
            self.end_cell(); self.cell = {"text": "", "links": []}
        elif tag == "a" and self.cell is not None:
            self.cell["links"].append(dict(attrs).get("href", ""))

    def handle_data(self, data):
        self.text.append(data)
        if self.cell is not None:
            self.cell["text"] += data

    def end_cell(self):
        if self.cell is not None and self.row is not None:
            self.row.append(self.cell); self.cell = None

    def end_row(self):
        self.end_cell()
        if self.row is not None:
            self.rows.append(self.row); self.row = None

    def handle_endtag(self, tag):
        if tag == "td":
            self.end_cell()
        elif tag in ("tr", "table"):
            self.end_row()


def import_index(plan_path, group_id, html_path, url):
    """Parse a saved MOSS index locally; preserve directional percentages."""
    group, _ = checked_group(plan_path, group_id)
    result_url(url)
    if not urlsplit(url).path.endswith("/"):
        raise ValueError("Use the result directory URL with a trailing slash")
    raw = read_bounded(Path(html_path), 10 * MAX_SOURCE_BYTES, "MOSS HTML exceeds 10 MiB")
    parser = IndexParser()
    parser.feed(raw.decode("utf-8-sig"))
    heading = " ".join(parser.text)
    if not all(re.search(p, heading, re.I) for p in (r"File\s*1", r"File\s*2", r"Lines\s*Matched")):
        raise ValueError("Not a recognized MOSS result index")
    by_name, pairs, seen, excluded, base_dir = {s["file"]: s for s in group["files"]}, [], set(), 0, urlsplit(url).path.rstrip("/")
    for row in parser.rows:
        if not any("%" in c["text"] for c in row):
            continue
        if len(row) != 3:
            raise ValueError("Unrecognized MOSS result row")
        sides = []
        for cell in row[:2]:
            m = re.fullmatch(r"\s*(.*?)\s*\((\d+)%\)\s*", cell["text"])
            if not m or int(m[2]) > 100 or len(cell["links"]) != 1:
                raise ValueError("Invalid MOSS percentage or link")
            name = m[1].replace("\\", "/").rsplit("/", 1)[-1]
            if name not in by_name:
                raise ValueError("MOSS result references an unknown source")
            link = result_url(urljoin(url, cell["links"][0]))
            if urlsplit(link).path.rsplit("/", 1)[0] != base_dir:
                raise ValueError("MOSS match link escaped its result run")
            sides.append((by_name[name], int(m[2]), link))
        if not row[2]["text"].strip().isdigit():
            raise ValueError("Invalid MOSS matched line count")
        left, right = sides
        key = tuple(sorted((left[0]["id"], right[0]["id"])))
        if key[0] == key[1] or key in seen or left[2] != right[2]:
            raise ValueError("Duplicate, self, or inconsistent MOSS pair")
        seen.add(key)
        if left[0]["author"] == right[0]["author"]:
            excluded += 1; continue
        pairs.append({"left": left[0]["id"], "right": right[0]["id"], "left_sha256": left[0]["sha256"],
                      "right_sha256": right[0]["sha256"], "left_percent": left[1], "right_percent": right[1],
                      "matched_lines": int(row[2]["text"].strip()), "match_url": left[2], "category": "external_moss_signal"})
    return {"schema_version": 1, "tool": "MOSS", "group": group_id, "task": group["task"], "language": group["language"],
            "result_url": url, "index_sha256": digest(raw), "plan_sha256": digest(Path(plan_path).read_bytes()),
            "pairs": pairs, "same_author_excluded": excluded,
            "interpretation": "External similarity signals, not verdicts or independent votes. An empty result does not prove independent authorship. Inspect highlighted code and templates."}


def execute_submission(plan_path, group_id, client):
    """Claim a batch atomically before invoking the client; uncertainty blocks retry."""
    argv, folder = command(plan_path, group_id, client)
    receipt = folder / "submission.json"
    if receipt.exists():
        raise ValueError("This batch already has a submission receipt; do not submit it twice")
    prov = {"plan_sha256": digest(Path(plan_path).read_bytes()), "client_sha256": digest(Path(argv[1]).read_bytes()),
            "argv": argv, "attempted_at": datetime.now(timezone.utc).isoformat()}
    try:
        handle = (folder / "submission-attempt.json").open("x", encoding="utf-8")
    except FileExistsError as exc:
        raise ValueError("Batch has a pending or uncertain submission attempt; inspect it before any retry") from exc
    with handle:
        json.dump({"state": "reserved", **prov}, handle, indent=2); handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
    completed = subprocess.run(argv, cwd=folder, capture_output=True, text=True, timeout=120, check=True)
    urls = re.findall(r"https?://moss\.stanford\.edu/results/[^\s<>]+", completed.stdout)
    if not urls:
        raise ValueError("MOSS client returned no result URL; attempt retained for inspection")
    url = result_url(urls[-1])
    save_json(receipt, {"result_url": url, **prov}, exclusive=True)
    return url


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("manifest", type=Path); prep.add_argument("--baseline", type=Path); prep.add_argument("--output", type=Path, required=True)
    sm = sub.add_parser("submit")
    sm.add_argument("plan", type=Path); sm.add_argument("--group", required=True); sm.add_argument("--client", type=Path, required=True)
    sm.add_argument("--execute", action="store_true", help="Send this one batch to Stanford MOSS")
    imp = sub.add_parser("import")
    imp.add_argument("plan", type=Path); imp.add_argument("html", type=Path); imp.add_argument("--group", required=True)
    imp.add_argument("--result-url", required=True); imp.add_argument("--output", type=Path, required=True)
    args = p.parse_args(argv)
    try:
        if args.action == "prepare":
            plan = prepare(args.manifest, args.output, args.baseline)
            print(f"Prepared {len(plan['groups'])} local groups. No code sent.")
        elif args.action == "submit":
            argv_cmd, folder = command(args.plan, args.group, args.client)
            print("Working directory:", folder); print("Command:", shlex.join(argv_cmd))
            print("Execution sends source code to Stanford; anyone with the result URL can view it.")
            print(execute_submission(args.plan, args.group, args.client) if args.execute else "Dry run. Add --execute only to send this batch's sources to Stanford.")
        else:
            if args.output.exists():
                raise ValueError("Output already exists")
            report = import_index(args.plan, args.group, args.html, args.result_url)
            save_json(args.output, report, exclusive=True)
            print(f"Imported {len(report['pairs'])} external signals locally.")
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        p.exit(2, f"Error: {exc}\n")


if __name__ == "__main__":
    main()
