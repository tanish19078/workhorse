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
from workhorse.compare import Options, compare
from workhorse.imports import MAX_UPLOAD_BYTES, Submission, load_zip_bytes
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


def _make_zip(entries: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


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

    def _start_server(self, target, **kwargs):
        server, session = create_server(target, host="127.0.0.1", port=0, **kwargs)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))
        return f"http://127.0.0.1:{port}", session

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
        base, _ = self._start_server(self.export, workspace=workspace, token="secret-tok")
        auth = {"Authorization": "Bearer secret-tok"}

        with urlopen(f"{base}/api/health", timeout=5) as resp:
            health = json.loads(resp.read())
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["submissions"], 2)

        with urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertIn("Workhorse", html)
            self.assertIn("/api/upload", html)

        with self.assertRaises(HTTPError) as ctx:
            urlopen(f"{base}/api/meta", timeout=5)
        self.assertEqual(ctx.exception.code, 401)

        with urlopen(Request(f"{base}/api/meta", headers=auth), timeout=5) as resp:
            meta = json.loads(resp.read())
            self.assertEqual(meta["tasks"], ["window-score"])
            self.assertEqual(meta["languages"], ["python"])

        with urlopen(Request(f"{base}/api/project?threshold=0.5&limit=10", headers=auth), timeout=5) as resp:
            proj = json.loads(resp.read())
            self.assertEqual(proj["total_matched"], 1)
            pair = proj["pairs"][0]
            self.assertEqual(pair["status"], "unreviewed")

        with urlopen(Request(f"{base}/api/pair?left={pair['left']}&right={pair['right']}&threshold=0.5", headers=auth), timeout=5) as resp:
            detail = json.loads(resp.read())
            self.assertIn("score", detail["finding"]["evidence"][0]["left"]["excerpt"])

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
            self.assertEqual(json.loads(resp.read())["review"]["status"], "investigate")
        self.assertTrue(workspace.exists())
        self.assertEqual(json.loads(workspace.read_text(encoding="utf-8"))["pairs"][pair["key"]]["status"], "investigate")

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

    def test_standalone_serve_zip_upload_baseline_and_sqlite(self):
        workspace = self.root / "ws.sqlite"
        base, _ = self._start_server(None, workspace=workspace)

        with urlopen(f"{base}/api/meta", timeout=5) as resp:
            meta = json.loads(resp.read())
            self.assertEqual(meta["submissions"], 0)
            self.assertEqual(meta["workspace_backend"], "sqlite")

        # Upload wrapped folder ZIP.
        wrapped = _make_zip({
            "myexport/window-score/amber/sol.py": SOURCE_A,
            "myexport/window-score/birch/sol.py": SOURCE_B,
            "__MACOSX/._ignore": "ignored",
        })
        req = Request(f"{base}/api/upload", data=wrapped, headers={"Content-Type": "application/zip"}, method="POST")
        with urlopen(req, timeout=5) as resp:
            self.assertEqual(json.loads(resp.read())["submissions"], 2)

        with urlopen(f"{base}/api/project?threshold=0.5", timeout=5) as resp:
            proj = json.loads(resp.read())
            self.assertEqual(proj["total_matched"], 1)
            pair = proj["pairs"][0]

        # Save decision into SQLite workspace and download verified packet.
        rv_body = json.dumps({
            "left": pair["left"], "right": pair["right"],
            "status": "explained", "reviewer": "bob", "note": "checked template",
            "category": pair["category"], "evidence_normalization": pair["evidence_normalization"],
        }).encode("utf-8")
        with urlopen(Request(f"{base}/api/review", data=rv_body, headers={"Content-Type": "application/json"}, method="POST"), timeout=5) as resp:
            self.assertEqual(json.loads(resp.read())["review"]["status"], "explained")
        self.assertTrue(workspace.exists())

        pkt_body = json.dumps({"keys": [pair["key"]], "options": {"threshold": 0.5}}).encode("utf-8")
        with urlopen(Request(f"{base}/api/packet", data=pkt_body, headers={"Content-Type": "application/json"}, method="POST"), timeout=5) as resp:
            with zipfile.ZipFile(io.BytesIO(resp.read())) as archive:
                for line in archive.read("SHA256SUMS").decode("utf-8").splitlines():
                    digest, name = line.split("  ", 1)
                    self.assertEqual(hashlib.sha256(archive.read(name)).hexdigest(), digest)

        # Upload manifest-based baseline matching SOURCE_A -> filters pair to 0 flags.
        base_zip = _make_zip({
            "wrap/manifest.json": json.dumps([
                {"id": "tpl", "author": "staff", "task": "window-score", "language": "python", "path": "tpl.py"},
            ]),
            "wrap/tpl.py": SOURCE_A,
        })
        with urlopen(Request(f"{base}/api/baseline", data=base_zip, headers={"Content-Type": "application/zip"}, method="POST"), timeout=5) as resp:
            self.assertEqual(json.loads(resp.read())["baselines"], 1)
        with urlopen(f"{base}/api/project?threshold=0.5", timeout=5) as resp:
            self.assertEqual(json.loads(resp.read())["total_matched"], 0)

    def test_zip_security_rejections(self):
        with self.assertRaisesRegex(ValueError, "Unsafe path"):
            load_zip_bytes(_make_zip({"../escape.py": SOURCE_A}))
        with self.assertRaisesRegex(ValueError, "HTML page"):
            load_zip_bytes(_make_zip({"t/a/s.py": "<!DOCTYPE html><html>blocked</html>"}))
        # Single-task ZIP (depth 3, shared task folder) must not strip the task name.
        single_task = load_zip_bytes(_make_zip({"task1/a/s.py": SOURCE_A, "task1/b/s.py": SOURCE_B}))
        self.assertEqual([s.task for s in single_task], ["task1", "task1"])
        with self.assertRaisesRegex(ValueError, "exceeds 25 MiB"):
            load_zip_bytes(b"0" * (MAX_UPLOAD_BYTES + 1))
        # Reject symlink inside ZIP.
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo("t/a/link.py")
            info.external_attr = 0o120777 << 16
            zf.writestr(info, "/etc/passwd")
        with self.assertRaisesRegex(ValueError, "symlinks"):
            load_zip_bytes(buf.getvalue())

    def test_virtualized_large_report_escapes_script_injection(self):
        evil = 'x = "</script><script>alert(1)</script>"\n' + "\n".join(f"val += {i}" for i in range(25))
        subs = [Submission(f"s{i:02d}", f"a{i:02d}", "t", "python", f"s{i}.py", evil) for i in range(18)]
        report = compare(subs, Options(corpus_filter=False))
        self.assertGreater(len(report["findings"]), 150)
        html = render_html(report)
        self.assertIn('id="wh-data"', html)
        self.assertNotIn("</script><script>alert(1)</script>", html)
        self.assertIn("\\u003c/script\\u003e", html)
