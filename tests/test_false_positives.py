from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.request import urlopen

from workhorse.cli import main
from workhorse.compare import Options, compare, options_for_preset
from workhorse.evaluation import evaluate
from workhorse.imports import Submission
from workhorse.server import create_server
from workhorse.tokens import normalize

DEMO_MANIFEST = Path(__file__).resolve().parents[1] / "examples/demo/manifest.json"
BENCHMARK = Path(__file__).resolve().parents[1] / "examples/benchmark/cases.json"


class FalsePositiveReductionTests(unittest.TestCase):
    def _vals(self, code: str, lang: str, *, ignore_imports: bool = False):
        return [t.value for t in normalize(code, lang, "relationships", ignore_imports=ignore_imports)]

    def test_cpp_stdlib_preserved_without_breaking_var_renaming(self):
        bfs = "queue<int> q; q.push_back(1); sort(a, b); return min(x, y);"
        dfs = "stack<int> s; s.push_back(1); reverse(a, b); return max(x, y);"
        self.assertNotEqual(self._vals(bfs, "cpp"), self._vals(dfs, "cpp"))
        self.assertIn("queue", self._vals(bfs, "cpp"))
        self.assertIn("sort", self._vals(bfs, "cpp"))
        self.assertIn("min", self._vals(bfs, "cpp"))
        # Plain variables named `min` or `count` still rename-normalize to V0.
        a = "int min = 0; min += 5; return min;"
        b = "int best = 0; best += 5; return best;"
        self.assertEqual(self._vals(a, "cpp"), self._vals(b, "cpp"))

    def test_java_stdlib_and_ignore_imports_reduce_boilerplate_match(self):
        j1 = """package demo;
import java.util.*;
import java.io.*;
class A {
    public static void main(String[] args) {
        Scanner sc = new Scanner(System.in);
        ArrayList<Integer> arr = new ArrayList<>();
        arr.add(sc.nextInt());
        Collections.sort(arr);
        System.out.println(arr.get(0));
    }
}
"""
        j2 = """package demo;
import java.util.*;
import java.io.*;
class B {
    public static void main(String[] args) {
        Scanner sc = new Scanner(System.in);
        TreeSet<Integer> arr = new TreeSet<>();
        arr.add(sc.nextInt());
        System.out.println(arr.first());
    }
}
"""
        bal = compare([Submission("a", "a", "t", "java", "a.java", j1),
                       Submission("b", "b", "t", "java", "b.java", j2)], Options(threshold=0.45))
        strict = compare([Submission("a", "a", "t", "java", "a.java", j1),
                          Submission("b", "b", "t", "java", "b.java", j2)],
                         options_for_preset("strict", threshold=0.45))
        self.assertFalse(strict["findings"])
        self.assertLessEqual(strict["summary"]["flagged_pairs"], bal["summary"]["flagged_pairs"])
        # Confirm ignore_imports strips C++, Java, and Python imports while preserving yield/raise from + line numbers.
        cpp = "#include <bits/stdc++.h>\nusing namespace std;\nint f() { return 1; }\n"
        self.assertNotIn("include", self._vals(cpp, "cpp", ignore_imports=True))
        self.assertNotIn("namespace", self._vals(cpp, "cpp", ignore_imports=True))
        self.assertEqual(normalize(cpp, "cpp", ignore_imports=True)[0].line, 3)

        py = (
            "import os\n"
            "from collections import (\n"
            "    Counter,\n"
            "    deque,\n"
            ")\n"
            "def gen(xs):\n"
            "    yield from xs\n"
            "def boom(e):\n"
            "    raise ValueError('bad') from e\n"
        )
        toks = normalize(py, "python", ignore_imports=True)
        vals = [t.value for t in toks]
        self.assertNotIn("Counter", vals)
        self.assertNotIn("os", vals)
        self.assertIn("yield", vals)
        self.assertIn("from", vals)
        self.assertEqual(toks[0].line, 6)

    def test_asymmetric_low_jaccard_wrapper_flagged_with_caution_and_filtered(self):
        shared_io = "\n".join(f"item_{i} = raw_val[{i}] * {i + 3} + 7" for i in range(18))
        short_sub = Submission("s", "s", "t", "python", "s.py", shared_io + "\nprint(item_0)\n")
        extra = "\n".join(f"extra_{i} = {i * 11} + (extra_{i - 1} if {i} > 0 else 1)" for i in range(60))
        long_sub = Submission("l", "l", "t", "python", "l.py", shared_io + "\n" + extra + "\n")
        bal = compare([short_sub, long_sub], Options())
        self.assertEqual(len(bal["findings"]), 1)
        self.assertTrue(any("Asymmetric match" in c for c in bal["findings"][0]["cautions"]))
        self.assertLess(bal["findings"][0]["jaccard"], 0.25)
        filtered = compare([short_sub, long_sub], Options(min_jaccard=0.3))
        self.assertFalse(filtered["findings"])

    def test_semi_common_boilerplate_filtered_while_copied_pair_kept(self):
        boiler = "\n".join(f"buf_{i} = (data[{i}] + {i + 2}) * 3" for i in range(14)) + "\n"
        subs = []
        # 6 of 10 authors share boilerplate (60% -> slips under 80% corpus filter).
        for idx in range(6):
            unique = "\n".join(f"uniq_{idx}_{j} = {idx * 17 + j * 5}" for j in range(6))
            subs.append(Submission(f"b{idx}", f"b{idx}", "t", "python", f"b{idx}.py", boiler + unique + "\n"))
        # 2 authors share a distinctive copied algorithm (20% of authors).
        copied = """def solve_special(nums, cap):
    acc = 11
    best = -99
    for idx, val in enumerate(nums):
        step = (val * 13 + idx * 7) ^ 31
        if step > cap:
            acc += step - cap
        else:
            acc -= step * 3
        if acc > best:
            best = acc
    return best
"""
        subs.append(Submission("c1", "c1", "t", "python", "c1.py", copied))
        subs.append(Submission("c2", "c2", "t", "python", "c2.py", copied.replace("solve_special", "compute_x").replace("acc", "total").replace("step", "cur")))
        # 2 unrelated authors so corpus has 10 authors total.
        for idx in range(2):
            other = "\n".join(f"alt_{idx}_{j} = ({j} ** 2) + {idx * 29 + 3}" for j in range(18))
            subs.append(Submission(f"u{idx}", f"u{idx}", "t", "python", f"u{idx}.py", other))

        bal = compare(subs, Options())
        strict = compare(subs, options_for_preset("strict"))
        bal_pairs = {frozenset((f["left"], f["right"])) for f in bal["findings"]}
        strict_pairs = {frozenset((f["left"], f["right"])) for f in strict["findings"]}
        self.assertGreater(len(bal_pairs), 1)
        self.assertEqual(strict_pairs, {frozenset(("c1", "c2"))})

    def test_template_stripped_tiny_remainder_filtered_by_min_retained(self):
        template = "\n".join(f"tpl_{i} = vals[{i}] + {i}" for i in range(25)) + "\n"
        tail = "out = x + 17\nprint(out)\n"
        subs = [
            Submission("a", "a", "t", "python", "a.py", template + tail),
            Submission("b", "b", "t", "python", "b.py", template + tail),
        ]
        base = [Submission("base", "staff", "t", "python", "base.py", template)]
        bal = compare(subs, Options(), baselines=base)
        strict = compare(subs, options_for_preset("strict"), baselines=base)
        self.assertEqual(len(bal["findings"]), 1)
        self.assertLess(bal["findings"][0]["signals"]["min_retained_fingerprints"], 6)
        self.assertFalse(strict["findings"])

    def test_min_match_tokens_filters_scattered_micro_matches(self):
        a = "x = 1 + 2\n" + "p = a + b + c\n" * 6 + "k = 9\n" + "q = d + e + f\n" * 6 + "m = 7\n"
        b = "x = 1 + 2\n" + "p = a + b + c\n" * 6 + "k = 88\n" + "q = d + e + f\n" * 6 + "m = 99\n"
        # Short contiguous span rejected by high min_match_tokens while genuine longer block passes.
        low_guard = compare([Submission("a", "a", "t", "python", "a.py", a),
                             Submission("b", "b", "t", "python", "b.py", b)], Options(min_match_tokens=0))
        self.assertTrue(low_guard["findings"])
        longest = low_guard["findings"][0]["signals"]["longest_representative_span"]
        high_guard = compare([Submission("a", "a", "t", "python", "a.py", a),
                              Submission("b", "b", "t", "python", "b.py", b)], Options(min_match_tokens=longest + 1))
        self.assertFalse(high_guard["findings"])

    def test_presets_keep_renamed_copy_recall_and_drop_factorial_broad_lead(self):
        cpp_a = """#include <bits/stdc++.h>
using namespace std;
int solve(vector<int>& nums, int limit) {
    int total = 0, best = -1;
    for (int i = 0; i < (int)nums.size(); i++) {
        int val = nums[i] * 13 + i * 5;
        if (val > limit) total += val - limit;
        else total -= val * 3;
        if (total > best) best = total;
    }
    return best;
}
"""
        cpp_b = cpp_a.replace("nums", "arr").replace("limit", "cap").replace("total", "acc").replace("best", "ans").replace("val", "cur")
        for preset in ("strict", "high-precision"):
            opts = options_for_preset(preset)
            # Demo Python renamed copy stays flagged.
            from workhorse.imports import load_manifest
            self.assertEqual(len(compare(load_manifest(DEMO_MANIFEST), opts)["findings"]), 1)
            # Renamed C++ copy stays flagged.
            self.assertEqual(len(compare([Submission("a", "a", "t", "cpp", "a.cpp", cpp_a),
                                          Submission("b", "b", "t", "cpp", "b.cpp", cpp_b)], opts)["findings"]), 1)
        # Benchmark: strict eliminates the independent-factorial broad false positive.
        ev_strict = evaluate(BENCHMARK, options_for_preset("strict"), splits=("holdout",), normalizations=("relationships",))
        hold = ev_strict["results"][0]
        self.assertEqual(hold["counts"]["false_positive"], 0)
        self.assertEqual(hold["retrieval_counts"]["false_positive"], 0)

    def test_cli_preset_and_server_distinctive_sort(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "strict-out"
            with redirect_stdout(io.StringIO()):
                code = main(["scan", str(DEMO_MANIFEST), "--preset", "strict", "--output", str(out)])
            self.assertEqual(code, 0)
            rep = json.loads((out / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep["summary"]["flagged_pairs"], 1)
            self.assertTrue(rep["options"]["ignore_imports"])
            self.assertEqual(rep["options"]["min_retained"], 6)

        server, _ = create_server(DEMO_MANIFEST, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))
        url = f"http://127.0.0.1:{server.server_address[1]}"
        with urlopen(f"{url}/api/project?preset=strict&sort=distinctive", timeout=5) as resp:
            proj = json.loads(resp.read())
            self.assertEqual(proj["total_matched"], 1)
            self.assertIn("distinctive_score", proj["pairs"][0]["signals"])
            self.assertTrue(proj["options"]["ignore_imports"])
