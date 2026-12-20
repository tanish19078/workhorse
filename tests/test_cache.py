from pathlib import Path
import sqlite3
import tempfile
import unittest

from workhorse.cache import AnalysisCache, make_cache_key
from workhorse.compare import Options, _ANALYSIS_CACHE, compare, resolve_workers
from workhorse.imports import Submission
from workhorse.tokens import _SHINGLE_CACHE, _TOK_BYTES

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


class CacheAndParallelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache_path = self.root / "analysis.sqlite"

    def _clear_mem(self):
        _ANALYSIS_CACHE.clear()
        _TOK_BYTES.clear()
        _SHINGLE_CACHE.clear()

    def test_persistent_cache_roundtrip_and_eviction(self):
        cache = AnalysisCache(self.cache_path, max_entries=2)
        items = {
            "k1": ("s1", ["a"], ["NAME"], ["a"], [1], "", {1: 0}, {2: 0}),
            "k2": ("s2", ["b"], ["NAME"], ["b"], [1], "", {3: 0}, {4: 0}),
        }
        cache.put_many(items)
        self.assertEqual(set(cache.get_many(["k1", "k2"]).keys()), {"k1", "k2"})
        # Inserting a third item evicts the oldest entry.
        cache.put_many({"k3": ("s3", ["c"], ["NAME"], ["c"], [1], "", {5: 0}, {6: 0})})
        remaining = cache.get_many(["k1", "k2", "k3"])
        self.assertEqual(len(remaining), 2)
        self.assertIn("k3", remaining)

    def test_cache_key_isolates_parameters(self):
        k1 = make_cache_key("abc", "python", 9, 4, True, True)
        k2 = make_cache_key("abc", "python", 10, 4, True, True)
        k3 = make_cache_key("abc", "cpp", 9, 4, True, True)
        self.assertNotEqual(k1, k2)
        self.assertNotEqual(k1, k3)

    def test_corrupt_cache_blob_recovers_cleanly(self):
        subs = [
            Submission("a", "a", "t", "python", "a.py", BASE),
            Submission("b", "b", "t", "python", "b.py", BASE.replace("total", "acc")),
        ]
        compare(subs, Options(), cache_path=self.cache_path)
        conn = sqlite3.connect(self.cache_path)
        try:
            conn.execute("UPDATE analysis_cache SET payload = ?", (b"not-valid-zlib",))
            conn.commit()
        finally:
            conn.close()
        self._clear_mem()
        rep = compare(subs, Options(), cache_path=self.cache_path)
        self.assertEqual(rep["summary"]["flagged_pairs"], 1)

    def test_multi_worker_and_disk_cache_match_single_worker(self):
        subs = []
        for t in range(4):
            for a in range(20):
                src = BASE.replace("solve", f"fn_{a % 4}").replace("limit", f"cap_{a}") + f"\nx_{t}_{a} = {t * 100 + a}\n"
                if a % 3 == 0:
                    src = f"def extra_{a}(v):\n    return v + {a}\n\n" + src
                subs.append(Submission(f"t{t}_a{a}", f"auth_{a}", f"task_{t}", "python", f"{t}/{a}.py", src))
        self.assertEqual(len(subs), 80)
        self._clear_mem()
        expected = compare(subs, Options())
        self._clear_mem()
        parallel = compare(subs, Options(), workers=2, cache_path=self.cache_path)
        self.assertTrue(self.cache_path.exists())
        self._clear_mem()
        from_disk = compare(subs, Options(), workers=1, cache_path=self.cache_path)
        for candidate in (parallel, from_disk):
            self.assertEqual(candidate["summary"], expected["summary"])
            self.assertEqual(candidate["findings"], expected["findings"])
            self.assertEqual(candidate["additional_candidates"], expected["additional_candidates"])

    def test_resolve_workers_validation(self):
        self.assertEqual(resolve_workers(2), 2)
        self.assertGreaterEqual(resolve_workers("auto"), 1)
        for bad in (0, -1, "nope"):
            with self.assertRaises(ValueError):
                resolve_workers(bad)
