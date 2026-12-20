"""Exact normalized Python function matches for already retrieved review pairs."""

import argparse
import ast
from pathlib import Path
import platform
import symtable

from . import __version__
from .imports import load_manifest
from .io_utils import document_digest, save_json, sha256_text, write_text_atomic
from .reviews import load_report
from .tokens import normalize


def functions(source, min_tokens=30):
    if min_tokens < 1:
        raise ValueError("Minimum function tokens must be positive")
    tree, accepted, declined, lines = ast.parse(source), [], [], source.splitlines(keepends=True)
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = node.args.posonlyargs + node.args.args + node.args.kwonlyargs + [p for p in (node.args.vararg, node.args.kwarg) if p]
        if (node.decorator_list or node.args.defaults or any(node.args.kw_defaults) or node.returns
                or any(p.annotation for p in params) or any(isinstance(n, (ast.Global, ast.Nonlocal)) for n in ast.walk(node))
                or getattr(node, "type_params", [])):
            declined.append({"name": node.name, "line": node.lineno, "reason": "Function has contextual declarations, defaults, annotations, or decorators"})
            continue
        seg = "".join(lines[node.lineno - 1:node.end_lineno])
        try:
            tokens = tuple(t.value for t in normalize(seg, "python"))
            table = symtable.symtable(seg, "<function>", "exec").get_children()[0]
        except (ValueError, SyntaxError):
            declined.append({"name": node.name, "line": node.lineno, "reason": "Function binding analysis declined"})
            continue
        if len(tokens) >= min_tokens:
            accepted.append({"name": node.name, "start_line": node.lineno, "end_line": node.end_lineno,
                             "tokens": tokens, "external_names": sorted(n for n in table.get_identifiers() if table.lookup(n).is_global())})
    return accepted, declined


def analyze(manifest, report_path, baseline=None, min_tokens=30, *, include_report=False):
    subs = {s.id: s for s in load_manifest(Path(manifest))}
    report, rdigest = load_report(Path(report_path), with_digest=True)
    for meta in report["submissions"]:
        item = subs.get(meta["id"])
        if item is None or sha256_text(item.source) != meta["sha256"] or any(getattr(item, k) != meta[k] for k in ("task", "language", "author")):
            raise ValueError("Function evidence source does not match report provenance")
    excluded, bsrc = {}, []
    for base in load_manifest(Path(baseline)) if baseline else ():
        bsrc.append({**base.metadata(), "sha256": sha256_text(base.source)})
        if base.language == "python":
            excluded.setdefault(base.task, set()).update(f["tokens"] for f in functions(base.source, min_tokens)[0])
    cache, declines, pairs = {}, [], []

    def excerpt(frag, item):
        txt = "\n".join(item.source.splitlines()[frag["start_line"] - 1:frag["end_line"]])
        return {**{k: v for k, v in frag.items() if k != "tokens"}, "excerpt": txt[:6000], "excerpt_truncated": len(txt) > 6000}

    def get_frags(item):
        if item.id not in cache:
            try:
                cache[item.id], notes = functions(item.source, min_tokens)
                declines.extend({"id": item.id, **n} for n in notes)
            except SyntaxError:
                cache[item.id] = []
                declines.append({"id": item.id, "reason": "Invalid Python source"})
        return cache[item.id]

    for cand in report["findings"] + report.get("additional_candidates", []):
        left, right = subs[cand["left"]], subs[cand["right"]]
        if left.language != "python" or right.language != "python":
            continue
        allowed = excluded.get(left.task, set()) | excluded.get("*", set())
        ridx = {}
        for frag in get_frags(right):
            ridx.setdefault(frag["tokens"], []).append(frag)
        matches, total = [], 0
        for a in get_frags(left):
            if a["tokens"] in allowed:
                continue
            comp = ridx.get(a["tokens"], ())
            total += len(comp)
            matches.extend({"left": excerpt(a, left), "right": excerpt(b, right), "normalized_tokens": len(a["tokens"])}
                           for b in comp[:max(0, 5 - len(matches))])
        if matches:
            pairs.append({"left": left.id, "right": right.id, "category": cand.get("category", "review_flag"),
                          "matches": matches, "total_matches": total})
    result = {"schema_version": 1, "tool_version": __version__, "python_version": platform.python_version(),
              "baseline_sources": bsrc, "report_sha256": rdigest, "report_content_sha256": document_digest(report),
              "min_tokens": min_tokens, "pairs": pairs, "declined_functions": declines,
              "interpretation": "Exact binding-normalized function excerpts; original pair categories are unchanged. Canonical algorithms can match independently. External names and surrounding module context still require review. Only top-level Python functions in already retrieved pairs are inspected; absence is not an assessment. Allowed complete functions are excluded only when --baseline is supplied; partial boilerplate is not removed."}
    return (result, report) if include_report else result


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest", type=Path); p.add_argument("report", type=Path)
    p.add_argument("--baseline", type=Path); p.add_argument("--min-tokens", type=int, default=30)
    p.add_argument("--output", type=Path, required=True); p.add_argument("--html", type=Path, help="Write a combined review with function excerpts")
    args = p.parse_args(argv)
    try:
        outs = [args.output] + ([args.html] if args.html else [])
        if len({x.resolve() for x in outs}) != len(outs) or any(x.exists() for x in outs):
            raise ValueError("Output paths must be distinct and must not already exist")
        result, report = analyze(args.manifest, args.report, args.baseline, args.min_tokens, include_report=True)
        html = None
        if args.html:
            from .report import render_html
            html = render_html(report, function_evidence=result)
        save_json(args.output, result, exclusive=True)
        if args.html:
            write_text_atomic(args.html, html, exclusive=True)
        print(f"Added function evidence for {len(result['pairs'])} retrieved pairs; categories unchanged.")
    except (ValueError, OSError, KeyError, SyntaxError) as exc:
        p.exit(2, f"Error: {exc}\n")


if __name__ == "__main__":
    main()
