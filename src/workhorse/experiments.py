"""Compare configuration behavior on one immutable, unlabeled source snapshot."""

from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

from . import __version__
from .compare import Options, compare
from .imports import load_manifest
from .io_utils import document_digest, sha256_text


def _inventory(submissions):
    return sorted(({**s.metadata(), "sha256": sha256_text(s.source)} for s in submissions), key=lambda r: r["id"])


def compare_configs(manifest: Path, options: Options = Options(), baseline: Path | None = None,
                    *, workers: int | str = 1, cache_path: Path | None = None):
    """Run fixed ablations on one loaded source snapshot; never infer accuracy."""
    options.validate()
    if options.normalization != "relationships" or not options.corpus_filter:
        raise ValueError("The selected configuration must use relationships and corpus filtering")
    submissions = load_manifest(manifest)
    baselines = load_manifest(baseline) if baseline else []
    inv, binv = _inventory(submissions), _inventory(baselines)
    presets = {"current": options, "no_corpus_filter": replace(options, corpus_filter=False),
               "legacy_no_corpus_filter": replace(options, normalization="legacy", corpus_filter=False)}
    runs, outcomes = {}, defaultdict(dict)
    extra = {"workers": workers, "cache_path": cache_path} if (workers != 1 or cache_path is not None) else {}
    for name, settings in presets.items():
        rep = compare(submissions, settings, baselines, **extra)
        runs[name] = {"options": rep["options"], "summary": rep["summary"], "groups": rep["groups"],
                      "retrieval_groups": rep["retrieval_groups"],
                      "analysis": [{"id": r["id"], "status": r["analysis_status"], "note": r["analysis_note"]} for r in rep["submissions"]]}
        for f in rep["findings"] + rep["additional_candidates"]:
            l, r = sorted((f["left"], f["right"]))
            outcomes[(f["task"], f["language"], l, r)][name] = {
                "category": f["category"], "containment": f["containment"], "shared_fingerprints": f["shared_fingerprints"]}
    pairs = [{"task": t, "language": lg, "left": l, "right": r,
              "outcomes": {n: st.get(n, {"category": "not_returned"}) for n in presets}}
             for (t, lg, l, r), st in sorted(outcomes.items())]
    transitions = {
        n: [{"from": a, "to": b, "pairs": c} for (a, b), c in sorted(
            Counter((p["outcomes"][n]["category"], p["outcomes"]["current"]["category"]) for p in pairs).items())]
        for n in presets if n != "current"
    }
    groups = defaultdict(Counter)
    for s in submissions:
        groups[(s.task, s.language)][s.author] += 1
    possible = sum((sum(a.values()) ** 2 - sum(n * n for n in a.values())) // 2 for a in groups.values())
    return {
        "schema_version": 1, "document_type": "configuration_comparison", "tool_version": __version__,
        "submissions": inv, "baseline_submissions": binv,
        "input_sha256": document_digest({"submissions": inv, "baselines": binv}),
        "possible_cross_author_pairs": possible, "runs": runs, "transitions_to_current": transitions, "pairs": pairs,
        "accuracy": {"precision": None, "recall": None, "false_positive_rate": None, "reason": "No independent ground-truth labels were supplied."},
        "interpretation": "These are configuration ablations within one tool version, not a release comparison. Fewer flags do not establish fewer false positives or preserved recall. not_returned means neither a strict flag nor a broad-only lead; it does not establish independent authorship or that detailed comparison occurred. Inspect short/declined sources, crowded postings, candidate budgets and retrieval diagnostics. Source hashes cover decoded UTF-8 text, not original file bytes. Pair counts include revisions; this command does not select one submission per author.",
    }
