import time
import unittest

from workhorse.compare import CorpusIndex, Options, compare
from workhorse.imports import Submission
from workhorse.tokens import fingerprints, fingerprints_from_values, normalize


BASE = """def solve(nums, limit):
    total = 0
    best = -1
    seen = {}
    for idx, val in enumerate(nums):
        cur = val * 3 + idx
        if cur > limit:
            cur = cur - limit
        if cur in seen:
            span = idx - seen[cur]
            if span > best:
                best = span
        else:
            seen[cur] = idx
        total += cur
    return total, best
"""


class PerformanceAndCacheTests(unittest.TestCase):
    def test_rolling_hash_winnowing_deterministic_and_tie_consistent(self):
        toks = normalize(BASE, "python")
        vals = [t.value for t in toks]
        fp1 = fingerprints(toks, k=9, window=4)
        fp2 = fingerprints_from_values(vals, k=9, window=4)
        self.assertEqual(fp1, fp2)
        self.assertTrue(fp1)
        # Uniform repeated tokens verify rightmost-minimum deque tie-breaking.
        rep = ["x"] * 20
        rfp = fingerprints_from_values(rep, k=4, window=5)
        self.assertEqual(len(rfp), 1)
        # First window [0..4] rightmost min is 4.
        self.assertEqual(next(iter(rfp.values())), 4)

    def test_cache_reflects_changed_source_text(self):
        a = Submission("a", "a", "t", "python", "a.py", BASE)
        b_same = Submission("b", "b", "t", "python", "b.py", BASE)
        b_diff = Submission("b", "b", "t", "python", "b.py", "def other():\n" + "\n".join(f"    z = {i}" for i in range(40)))
        r1 = compare([a, b_same])
        r2 = compare([a, b_diff])
        self.assertEqual(r1["summary"]["flagged_pairs"], 1)
        self.assertEqual(r2["summary"]["flagged_pairs"], 0)

    def test_corpus_index_matches_compare_and_reprojects_fast(self):
        subs = []
        for t in range(4):
            for a in range(10):
                src = BASE.replace("solve", f"f_{a%3}").replace("limit", f"cap_{a}") + f"\nres = {t * 100 + a}\n"
                if a % 2 == 0:
                    src = f"def helper_{a}(q):\n    return q + {a}\n\n" + src
                subs.append(Submission(f"t{t}_a{a}", f"auth_{a}", f"task_{t}", "python", f"{t}/{a}.py", src))
        index = CorpusIndex(subs)
        for th in (0.3, 0.5, 0.8):
            opts = Options(threshold=th)
            expected = compare(subs, opts)
            t0 = time.perf_counter()
            projected = index.project(opts, include_evidence=False)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            self.assertEqual(projected["summary"], expected["summary"])
            self.assertEqual(
                [(f["left"], f["right"], f["containment"]) for f in projected["findings"]],
                [(f["left"], f["right"], f["containment"]) for f in expected["findings"]],
            )
            self.assertEqual(
                [(f["left"], f["right"], f["containment"]) for f in projected["additional_candidates"]],
                [(f["left"], f["right"], f["containment"]) for f in expected["additional_candidates"]],
            )
            if th > 0.3:
                self.assertLess(elapsed_ms, 50.0)
