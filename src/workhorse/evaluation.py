"""Evaluate review flags against explicit labels without treating them as verdicts."""

from dataclasses import dataclass, replace
import json
from pathlib import Path

from .compare import Options, compare
from .imports import Submission
from .io_utils import read_bounded, sha256_bytes, sha256_text

_MAX_BYTES = 10 * 1024 * 1024


@dataclass(frozen=True)
class BenchmarkSnapshot:
    """Immutable bytes used for both scoring and reported provenance."""
    raw: bytes

    def __post_init__(self):
        if not isinstance(self.raw, bytes) or len(self.raw) > _MAX_BYTES:
            raise ValueError("Benchmark snapshot must contain at most 10 MiB of bytes")

    @classmethod
    def read(cls, path):
        return cls(read_bounded(Path(path), _MAX_BYTES, "Benchmark exceeds 10 MiB"))

    @property
    def sha256(self):
        return sha256_bytes(self.raw)


def load_cases(source) -> list[dict]:
    snap = source if isinstance(source, BenchmarkSnapshot) else BenchmarkSnapshot.read(source)
    doc = json.loads(snap.raw)
    cases = doc.get("cases") if isinstance(doc, dict) and doc.get("schema_version") == 1 else None
    if not isinstance(cases, list) or not cases:
        raise ValueError("Expected a nonempty version 1 labeled benchmark")
    seen, tsplit, fsplit, ssplit = set(), {}, {}, {}
    req = ("id", "task", "language", "left", "right", "label", "split", "provenance")
    for c in cases:
        if not isinstance(c, dict) or any(not isinstance(c.get(k), str) or not c[k].strip() for k in req):
            raise ValueError("Benchmark cases require identifiers, code, labels, split and provenance")
        if c["id"] in seen or c["split"] not in ("development", "holdout"):
            raise ValueError("Duplicate case ID or invalid split")
        if c["label"] not in ("shared_origin", "independent", "allowed", "ambiguous", "insufficient"):
            raise ValueError("Unknown benchmark label")
        if c["language"] not in ("python", "java", "c", "cpp"):
            raise ValueError("Unsupported benchmark language")
        if "baseline" in c and not isinstance(c["baseline"], str):
            raise ValueError("Benchmark baseline must be source text")
        seen.add(c["id"])
        if tsplit.setdefault(c["task"], c["split"]) != c["split"]:
            raise ValueError("Task appears in both development and holdout splits")
        if (fam := c.get("source_family")) is not None:
            if not isinstance(fam, str) or not fam.strip():
                raise ValueError("Source family must be a nonempty string")
            if fsplit.setdefault(fam.strip(), c["split"]) != c["split"]:
                raise ValueError("Source family crosses development and holdout splits")
        for side in ("left", "right"):
            if ssplit.setdefault((c["language"], sha256_text(c[side].replace("\r\n", "\n").strip())), c["split"]) != c["split"]:
                raise ValueError("Identical source crosses development and holdout splits")
    return cases


def _rate(n: int, d: int):
    return n / d if d else None


def evaluate(path: Path, options: Options = Options(), *, splits=("development", "holdout"), normalizations=("legacy", "relationships")) -> dict:
    options.validate()
    if not splits or any(s not in ("development", "holdout") for s in splits) or len(set(splits)) != len(splits):
        raise ValueError("Select distinct development/holdout splits")
    if not normalizations or any(n not in ("legacy", "relationships") for n in normalizations) or len(set(normalizations)) != len(normalizations):
        raise ValueError("Select distinct supported evaluation normalizations")
    snap = path if isinstance(path, BenchmarkSnapshot) else BenchmarkSnapshot.read(path)
    cases, results = load_cases(snap), []
    for norm in normalizations:
        for split in splits:
            cts = {k: 0 for k in ("true_positive", "false_positive", "true_negative", "false_negative", "insufficient_cases", "insufficient_flagged", "ambiguous_cases", "ambiguous_flagged")}
            rcts = {k: 0 for k in ("true_positive", "false_positive", "true_negative", "false_negative", "ambiguous_retrieved", "insufficient_retrieved")}
            details = []
            for c in cases:
                if c["split"] != split:
                    continue
                subs = [Submission(s, s, c["task"], c["language"], s, c[s]) for s in ("left", "right")]
                base = [Submission("base", "base", c["task"], c["language"], "base", c["baseline"])] if c.get("baseline") else []
                rep = compare(subs, replace(options, normalization=norm), base)
                fl, ret, lbl = bool(rep["findings"]), bool(rep["findings"] or rep.get("additional_candidates")), c["label"]
                if lbl in ("insufficient", "ambiguous"):
                    cts[f"{lbl}_cases"] += 1; cts[f"{lbl}_flagged"] += fl; rcts[f"{lbl}_retrieved"] += ret
                else:
                    pos = lbl == "shared_origin"
                    cts[("true_positive" if fl else "false_negative") if pos else ("false_positive" if fl else "true_negative")] += 1
                    rcts[("true_positive" if ret else "false_negative") if pos else ("false_positive" if ret else "true_negative")] += 1
                details.append({"id": c["id"], "label": lbl, "flagged": fl, "retrieved": ret,
                                "retrieval_category": "review_flag" if fl else "broad_candidate" if ret else "none",
                                "provenance": c["provenance"], "containment": rep["findings"][0]["containment"] if fl else None})
            tp, fp, tn, fn = (cts[k] for k in ("true_positive", "false_positive", "true_negative", "false_negative"))
            rtp, rfp, rtn, rfn = (rcts[k] for k in ("true_positive", "false_positive", "true_negative", "false_negative"))
            results.append({"normalization": norm, "split": split, "counts": cts, "retrieval_counts": rcts,
                            "retrieval_precision": _rate(rtp, rtp + rfp), "retrieval_recall": _rate(rtp, rtp + rfn), "retrieval_false_positive_rate": _rate(rfp, rfp + rtn),
                            "precision": _rate(tp, tp + fp), "recall": _rate(tp, tp + fn), "false_positive_rate": _rate(fp, fp + tn), "cases": details})
    return {"schema_version": 1, "benchmark_sha256": snap.sha256, "options": dict(options.__dict__), "results": results,
            "interpretation": "Labels describe known construction provenance, not disciplinary findings. Synthetic results do not estimate real-world accuracy. Null metrics have no denominator. The published fixtures have been inspected and are regression diagnostics, not a fresh blind holdout. Do not tune on the holdout split; use separate real problem datasets before calibration."}
