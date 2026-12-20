from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

from workhorse.cli import main
from workhorse.compare import compare
from workhorse.imports import Submission
from workhorse.report import render_html
from workhorse.server import create_server


SOURCE_A = """def score(values):
    result = 0
    previous = -7
    for value in values:
        if value > previous:
            result += value * 13
        else:
            result -= value * 3
        previous = value
    return result
print(score([1, 5, 2]))
"""

SOURCE_B = SOURCE_A.replace("score", "assess").replace("values", "items").replace("result", "total").replace("previous", "last").replace("value", "item")


class ServerAndScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.export = self.root / "export"
        for author, code in (("amber", SOURCE_A), ("birch", SOURCE_B)):
            folder = self.export / "window-score" / author
            folder.mkdir(parents=True)
            (folder / "sol.py").write_text(code, encoding="utf-8")

    def test_scan_directory_without_manifest(self):
        out = self.root / "report"
        with redirect_stdout(io.StringIO()):
            code = main(["scan", str(self.export), "--output", str(out)])
        self.assertEqual(code, 0)
        report = json.loads((out / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["summary"]["flagged_pairs"], 1)
        self.assertTrue((out / "report.html").is_file())

    def test_interactive_server_workflow_and_auth(self):
        workspace = self.root / "reviews.json"
        server, _ = create_server(self.export, workspace=workspace, host="127.0.0.1", port=0, token="secret-tok")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))
        base = f"http://127.0.0.1:{port}"
        auth = {"Authorization": "Bearer secret-tok"}

        # Health endpoint stays accessible without auth token.
        with urlopen(f"{base}/api/health", timeout=5) as resp:
            health = json.loads(resp.read())
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["submissions"], 2)

        # HTML SPA loads.
        with urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertIn("Workhorse", html)
            self.assertIn("/api/project", html)

        # Auth protects API endpoints.
        with self.assertRaises(HTTPError) as ctx:
            urlopen(f"{base}/api/meta", timeout=5)
        self.assertEqual(ctx.exception.code, 401)

        # Meta returns dataset details.
        with urlopen(Request(f"{base}/api/meta", headers=auth), timeout=5) as resp:
            meta = json.loads(resp.read())
            self.assertEqual(meta["tasks"], ["window-score"])
            self.assertEqual(meta["languages"], ["python"])

        # Project with threshold=0.5 flags 1 pair; threshold=1.0 still flags identical renamed pair.
        with urlopen(Request(f"{base}/api/project?threshold=0.5&limit=10", headers=auth), timeout=5) as resp:
            proj = json.loads(resp.read())
            self.assertEqual(proj["total_matched"], 1)
            pair = proj["pairs"][0]
            self.assertEqual(pair["status"], "unreviewed")

        # Pair detail returns on-demand line evidence.
        with urlopen(Request(f"{base}/api/pair?left={pair['left']}&right={pair['right']}&threshold=0.5", headers=auth), timeout=5) as resp:
            detail = json.loads(resp.read())
            self.assertTrue(detail["finding"]["evidence"])
            self.assertIn("score", detail["finding"]["evidence"][0]["left"]["excerpt"])

        # Record a review decision and verify disk persistence.
        body = json.dumps({
            "left": pair["left"], "right": pair["right"],
            "status": "investigate", "reviewer": "alice",
            "note": "<script>alert(1)</script> check constants",
            "contrary_evidence": "none yet",
            "category": pair["category"],
            "evidence_normalization": pair["evidence_normalization"],
        }).encode("utf-8")
        req = Request(f"{base}/api/review", data=body, headers={**auth, "Content-Type": "application/json"}, method="POST")
        with urlopen(req, timeout=5) as resp:
            saved = json.loads(resp.read())
            self.assertEqual(saved["review"]["status"], "investigate")
        self.assertTrue(workspace.exists())
        self.assertEqual(json.loads(workspace.read_text(encoding="utf-8"))["pairs"][pair["key"]]["status"], "investigate")

        # Export verified ZIP evidence packet.
        pkt_body = json.dumps({"keys": [pair["key"]], "options": {"threshold": 0.5}}).encode("utf-8")
        pkt_req = Request(f"{base}/api/packet", data=pkt_body, headers={**auth, "Content-Type": "application/json"}, method="POST")
        with urlopen(pkt_req, timeout=5) as resp:
            self.assertEqual(resp.headers.get("Content-Type"), "application/zip")
            zip_bytes = resp.read()
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            self.assertNotIn(b"<script>alert(1)</script>", archive.read("report.html"))
            for line in archive.read("SHA256SUMS").decode("utf-8").splitlines():
                digest, name = line.split("  ", 1)
                self.assertEqual(hashlib.sha256(archive.read(name)).hexdigest(), digest)

    def test_virtualized_large_report_escapes_script_injection(self):
        # 18 authors -> 153 pairs (> 150 virtual threshold).
        evil = 'x = "</script><script>alert(1)</script>"\n' + "\n".join(f"val += {i}" for i in range(25))
        subs = [Submission(f"s{i:02d}", f"a{i:02d}", "t", "python", f"s{i}.py", evil) for i in range(18)]
        report = compare(subs, baselines=None)
        from workhorse.compare import Options
        report = compare(subs, Options(corpus_filter=False))
        self.assertGreater(len(report["findings"]), 150)
        html = render_html(report)
        self.assertIn('id="wh-data"', html)
        self.assertNotIn("</script><script>alert(1)</script>", html)
        self.assertIn("\\u003c/script\\u003e", html)
