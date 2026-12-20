"""Summarize the imported dataset and explicitly missing expected cells."""

from collections import Counter, defaultdict

from .imports import Submission
from .io_utils import sha256_text


def coverage(submissions: list[Submission], tasks: list[str] | None = None, authors: list[str] | None = None) -> dict:
    exp_t = sorted(set(tasks or [s.task for s in submissions]))
    exp_a = sorted(set(authors or [s.author for s in submissions]))
    by_cell, hashes = defaultdict(list), defaultdict(list)
    for s in submissions:
        by_cell[(s.task, s.author)].append(s)
        hashes[sha256_text(s.source)].append(s.id)
    cells = [
        {"task": t, "author": a, "imported": len(sel), "ids": [s.id for s in sel],
         "languages": dict(sorted(Counter(s.language for s in sel).items())),
         "verdicts": dict(sorted(Counter(s.verdict or "unknown" for s in sel).items())),
         "timestamps_missing": sum(not s.submitted_at for s in sel)}
        for t in exp_t for a in exp_a for sel in (by_cell.get((t, a), ()),)
    ]
    return {
        "schema_version": 1, "submissions": len(submissions), "cells": cells,
        "missing_cells": [c for c in cells if c["imported"] == 0],
        "duplicate_source_groups": [ids for ids in hashes.values() if len(ids) > 1],
        "unexpected_ids": [s.id for s in submissions if s.task not in exp_t or s.author not in exp_a],
        "interpretation": "Missing cells mean no source was imported for that task/author; they do not prove that no submission exists on the original platform. Duplicate source hashes include revisions and are not misconduct findings.",
    }
