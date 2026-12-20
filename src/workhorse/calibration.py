"""Bounded development-only threshold comparison; never changes defaults."""

import argparse
from dataclasses import replace
import math
from pathlib import Path

from . import __version__
from .compare import Options
from .evaluation import BenchmarkSnapshot, evaluate
from .io_utils import save_json


def sweep(path, thresholds, options=Options(), max_false_positives=0):
    """Evaluate a user-selected grid, leaving holdout outcomes uncomputed."""
    thresholds = list(thresholds)
    if (not 1 <= len(thresholds) <= 20 or len(set(thresholds)) != len(thresholds)
            or any(type(t) not in (float, int) or not math.isfinite(t) or not 0 <= t <= 1 for t in thresholds)):
        raise ValueError("Choose 1–20 distinct finite thresholds in [0, 1]")
    if type(max_false_positives) is not int or max_false_positives < 0:
        raise ValueError("False-positive budget must be a nonnegative integer")
    options.validate()
    snap, rows = BenchmarkSnapshot.read(path), []
    for th in sorted(thresholds):
        ev = evaluate(snap, replace(options, threshold=th), splits=("development",), normalizations=("relationships",))
        r = ev["results"][0]
        c, rc = r["counts"], r["retrieval_counts"]
        if not (c["true_positive"] + c["false_negative"]) or not (c["false_positive"] + c["true_negative"]):
            raise ValueError("Calibration requires labeled positive and negative development cases")
        rows.append({"threshold": th, "strict_counts": c, "retrieval_counts": rc,
                     "strict_recall": r["recall"], "strict_precision": r["precision"],
                     "retrieval_recall": r["retrieval_recall"], "retrieval_precision": r["retrieval_precision"],
                     "strict_within_fp_budget": c["false_positive"] <= max_false_positives,
                     "retrieval_within_fp_budget": rc["false_positive"] <= max_false_positives,
                     "strict_review_pairs": sum(x["flagged"] for x in r["cases"]),
                     "all_review_pairs": sum(x["retrieved"] for x in r["cases"]), "cases": r["cases"]})
    return {"schema_version": 1, "tool_version": __version__, "benchmark_sha256": ev["benchmark_sha256"],
            "base_options": dict(options.__dict__), "normalization": "relationships", "scored_split": "development",
            "holdout_scored": False, "max_false_positives": max_false_positives, "rows": rows,
            "interpretation": "Development-only diagnostic sweep; defaults are unchanged. Full benchmark split integrity is validated, but holdout outcomes are never computed. FP budgets count labeled pairs, not estimated population rates. Review totals include ambiguous/insufficient cases. Select settings before evaluating a genuinely unseen problem/source-family set. Published synthetic cases cannot certify real-world accuracy."}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("benchmark", type=Path); p.add_argument("--thresholds", type=float, nargs="+", required=True)
    p.add_argument("--max-false-positives", type=int, default=0); p.add_argument("--output", type=Path, required=True)
    args = p.parse_args(argv)
    try:
        if args.output.exists():
            raise ValueError("Output already exists")
        report = sweep(args.benchmark, args.thresholds, max_false_positives=args.max_false_positives)
        save_json(args.output, report, exclusive=True, allow_nan=False)
        print(f"Compared {len(report['rows'])} thresholds on development cases only. Defaults unchanged.")
    except (ValueError, OSError, TypeError) as exc:
        p.exit(2, f"Error: {exc}\n")


if __name__ == "__main__":
    main()
