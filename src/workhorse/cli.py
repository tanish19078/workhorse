"""Command-line entry point for local exports and interactive review."""

import argparse
import json
import os
from pathlib import Path
import sys
import webbrowser

from . import __version__
from .compare import Options, compare, options_for_preset
from .coverage import coverage
from .evaluation import evaluate
from .experiments import compare_configs
from .imports import create_manifest, load_directory, load_manifest
from .io_utils import save_json
from .packets import export_packet
from .report import write_reports
from .reviews import STATES, init_reviews, load_reviews, record_review


def _add_perf_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cache", type=Path, default=None, help="SQLite analysis cache path (or set WORKHORSE_CACHE)")
    p.add_argument("--workers", default="1", help="Worker processes for cold parsing (integer or 'auto')")


def _add_compare_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--output", type=Path, default=Path("reports"))
    p.add_argument("--baseline", type=Path, help="Manifest of known allowed templates")
    p.add_argument("--preset", choices=("balanced", "strict", "high-precision"), default="balanced",
                   help="Precision profile; explicit flags override preset defaults")
    p.add_argument("--threshold", type=float, default=None, help="Minimum containment (default: 0.5)")
    p.add_argument("--normalization", choices=("relationships", "raw", "legacy"), default=None)
    p.add_argument("--no-broad-retrieval", dest="broad_retrieval", action="store_false", default=None)
    p.add_argument("--min-tokens", type=int, default=None); p.add_argument("--min-shared", type=int, default=None)
    p.add_argument("--min-retained", type=int, default=None, help="Minimum distinct retained fingerprints on smaller file")
    p.add_argument("--min-jaccard", type=float, default=None, help="Minimum Jaccard similarity in [0, 1]")
    p.add_argument("--min-rarity", type=float, default=None, help="Minimum rarity-weighted containment in [0, 1]")
    p.add_argument("--min-match-tokens", type=int, default=None, help="Minimum longest contiguous matched span in tokens")
    p.add_argument("--ignore-imports", action="store_true", default=None, help="Strip import/include/package/using boilerplate")
    p.add_argument("--k", type=int, default=None); p.add_argument("--window", type=int, default=None)
    p.add_argument("--common-fraction", type=float, default=None)
    p.add_argument("--max-candidates", type=int, default=None); p.add_argument("--max-posting", type=int, default=None)
    p.add_argument("--no-corpus-filter", dest="corpus_filter", action="store_false", default=None)
    p.add_argument("--force", action="store_true", help="Replace existing report files")
    _add_perf_options(p)


def _cache_arg(args) -> Path | None:
    env = os.environ.get("WORKHORSE_CACHE")
    return args.cache if args.cache is not None else (Path(env) if env else None)


def main(argv=None):
    p = argparse.ArgumentParser(description="Compare exported source files locally for human review.")
    p.add_argument("--version", action="version", version=__version__)
    cmd = p.add_subparsers(dest="command", required=True)
    ix = cmd.add_parser("index"); ix.add_argument("directory", type=Path); ix.add_argument("--manifest", default="manifest.json")
    cmd.add_parser("validate").add_argument("manifest", type=Path)
    cov = cmd.add_parser("coverage"); cov.add_argument("manifest", type=Path)
    cov.add_argument("--task", action="append"); cov.add_argument("--author", action="append"); cov.add_argument("--output", type=Path)
    ev = cmd.add_parser("evaluate"); ev.add_argument("benchmark", type=Path); ev.add_argument("--threshold", type=float, default=0.5); ev.add_argument("--output", type=Path)
    exp = cmd.add_parser("compare-configs"); exp.add_argument("manifest", type=Path); exp.add_argument("--baseline", type=Path)
    exp.add_argument("--threshold", type=float, default=0.5); exp.add_argument("--max-candidates", type=int, default=100_000); exp.add_argument("--output", type=Path)
    _add_perf_options(exp)
    rv = cmd.add_parser("review"); rv.add_argument("manifest", type=Path); _add_compare_options(rv)
    sc = cmd.add_parser("scan"); sc.add_argument("target", type=Path); _add_compare_options(sc)
    sv = cmd.add_parser("serve"); sv.add_argument("target", type=Path, nargs="?", default=None); sv.add_argument("--baseline", type=Path)
    sv.add_argument("--workspace", type=Path); sv.add_argument("--host", default="127.0.0.1"); sv.add_argument("--port", type=int, default=8765)
    sv.add_argument("--token", default=None); sv.add_argument("--open", action="store_true"); _add_perf_options(sv)
    ri = cmd.add_parser("review-init"); ri.add_argument("report", type=Path); ri.add_argument("--output", type=Path, required=True)
    rl = cmd.add_parser("review-list"); rl.add_argument("workspace", type=Path); rl.add_argument("--status", choices=STATES)
    rn = cmd.add_parser("review-note"); rn.add_argument("workspace", type=Path); rn.add_argument("pair")
    rn.add_argument("--status", choices=STATES, required=True); rn.add_argument("--note", default="")
    rn.add_argument("--reviewer", required=True); rn.add_argument("--contrary-evidence", default="")
    pk = cmd.add_parser("packet"); pk.add_argument("report", type=Path); pk.add_argument("workspace", type=Path)
    pk.add_argument("--pair", action="append", required=True); pk.add_argument("--output", type=Path, required=True)
    args = p.parse_args(argv)
    try:
        c = args.command
        if c == "compare-configs":
            if args.output and args.output.exists():
                raise ValueError("Output already exists")
            res = compare_configs(args.manifest, Options(threshold=args.threshold, max_candidates=args.max_candidates),
                                  args.baseline, workers=args.workers, cache_path=_cache_arg(args))
            save_json(args.output, res, exclusive=True) if args.output else print(json.dumps(res, indent=2))
            if args.output:
                print(f"Configuration comparison saved to {args.output}")
            return 0
        if c == "evaluate":
            res = evaluate(args.benchmark, Options(threshold=args.threshold))
            save_json(args.output, res, exclusive=True) if args.output else print(json.dumps(res, indent=2))
            if args.output:
                print(f"Evaluation saved to {args.output}")
            return 0
        if c == "packet":
            print(f"Exported {export_packet(args.report, args.workspace, args.pair, args.output)} reviewed pairs to {args.output}"); return 0
        if c == "review-init":
            print(f"Created review workspace: {init_reviews(args.report, args.output)} pairs in {args.output}"); return 0
        if c == "review-list":
            for k, item in load_reviews(args.workspace)["pairs"].items():
                if args.status is None or item["status"] == args.status:
                    print(f"{k}\t{item['status']}\t{item.get('category', 'review_flag')}\t{item['left']} ↔ {item['right']}")
            return 0
        if c == "review-note":
            record_review(args.workspace, args.pair, args.status, args.note, args.reviewer, args.contrary_evidence)
            print(f"Recorded {args.status} for {args.pair}"); return 0
        if c == "index":
            dest = args.directory / args.manifest
            print(f"Indexed {create_manifest(args.directory, dest)} sources: {dest}"); return 0
        if c == "serve":
            from .server import create_server
            ws = args.workspace
            if ws is None and args.target is not None:
                ws = (args.target if args.target.is_dir() else args.target.parent) / "reviews.json"
            tok = args.token if args.token is not None else (os.environ.get("WORKHORSE_TOKEN") or None)
            server, session = create_server(args.target, baseline=args.baseline, workspace=ws, host=args.host,
                                            port=args.port, token=tok, workers=args.workers, cache_path=_cache_arg(args))
            url = f"http://{args.host}:{server.server_address[1]}/"
            ws_note = f"workspace={ws}" if ws is not None else "workspace=in-memory"
            print(f"Workhorse interactive review ({len(session.submissions)} submissions, {ws_note}) at {url}" + (" (token auth)" if tok else ""))
            if args.open:
                webbrowser.open(url)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\nStopping server.")
            finally:
                server.server_close()
            return 0
        subs = (load_directory(t) if (t := args.target.resolve(strict=True)).is_dir() else load_manifest(t)) if c == "scan" else load_manifest(args.manifest)
        if c == "coverage":
            res = coverage(subs, args.task, args.author)
            save_json(args.output, res, exclusive=True) if args.output else print(json.dumps(res, ensure_ascii=False, indent=2))
            if args.output:
                print(f"Coverage saved to {args.output}")
            return 0
        if c == "validate":
            print(f"Valid export: {len(subs)} submissions"); return 0
        overrides = {k: getattr(args, k) for k in Options.__dataclass_fields__ if getattr(args, k) is not None}
        opts = options_for_preset(args.preset, **overrides)
        rep = compare(subs, opts, load_manifest(args.baseline) if args.baseline else [],
                      workers=args.workers, cache_path=_cache_arg(args))
        write_reports(rep, args.output, args.force)
        print(f"Reviewed {len(subs)} submissions; {rep['summary']['flagged_pairs']} pairs met review thresholds.")
        print(f"Additional broad-only leads: {rep['summary']['additional_candidates']}")
        print(f"Reports: {args.output / 'report.html'} and {args.output / 'report.json'}")
        print(rep["interpretation"])
        return 0
    except (OSError, ValueError) as exc:
        print(f"workhorse: {exc}", file=sys.stderr)
        return 2
