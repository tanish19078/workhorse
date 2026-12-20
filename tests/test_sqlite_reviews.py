from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from workhorse.cli import main
from workhorse.compare import compare
from workhorse.imports import Submission
from workhorse.packets import export_packet
from workhorse.reviews import init_reviews, load_reviews, record_review


class SqliteWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        src = "\n".join(f"value += {i}" for i in range(25))
        self.report = compare([Submission(i, i, "q", "python", i + ".py", src) for i in ("a", "b")])
        self.report_path = self.root / "report.json"
        self.report_path.write_text(json.dumps(self.report), encoding="utf-8")
        self.ws = self.root / "reviews.sqlite"
        self.assertEqual(init_reviews(self.report_path, self.ws), 1)
        self.key = next(iter(load_reviews(self.ws)["pairs"]))

    def test_existing_sqlite_workspace_not_overwritten(self):
        with self.assertRaises(FileExistsError):
            init_reviews(self.report_path, self.ws)

    def test_cli_workflow_and_packet_with_sqlite(self):
        pkt = self.root / "packet.zip"
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["review-list", str(self.ws)]), 0)
            self.assertIn(self.key, out.getvalue())
            self.assertEqual(main([
                "review-note", str(self.ws), self.key, "--status", "investigate",
                "--reviewer", "rev-1", "--note", "shared constants", "--contrary-evidence", "small task",
            ]), 0)
            self.assertEqual(main(["packet", str(self.report_path), str(self.ws), "--pair", self.key, "--output", str(pkt)]), 0)
        with zipfile.ZipFile(pkt) as zf:
            for line in zf.read("SHA256SUMS").decode("utf-8").splitlines():
                digest, name = line.split("  ", 1)
                self.assertEqual(hashlib.sha256(zf.read(name)).hexdigest(), digest)
            meta = json.loads(zf.read("review.json"))
            self.assertEqual(meta["pairs"][self.key]["status"], "investigate")

    def test_concurrent_writers_preserve_full_history(self):
        def worker(idx: int):
            for step in range(5):
                record_review(self.ws, self.key, "investigate", f"note-{idx}-{step}", f"rev-{idx}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))
        item = load_reviews(self.ws)["pairs"][self.key]
        self.assertEqual(len(item["history"]), 40)
        self.assertEqual(item["status"], "investigate")

    def test_export_packet_rejects_unreviewed_sqlite_pair(self):
        with self.assertRaisesRegex(ValueError, "record an explanation"):
            export_packet(self.report_path, self.ws, [self.key], self.root / "empty.zip")
