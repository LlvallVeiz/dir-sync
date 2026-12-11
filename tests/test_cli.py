"""CLI smoke tests: plan / sync / verify via main() and via subprocess."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dir_sync.cli import main  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class CliTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.src = self.root / "src"
        self.dst = self.root / "dst"
        self.src.mkdir()
        (self.src / "hello.txt").write_bytes(b"hello cli")
        (self.src / "sub").mkdir()
        (self.src / "sub" / "nested.txt").write_bytes(b"nested")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(self, *args: str) -> tuple[int, str]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main(list(args))
        return code, buffer.getvalue()


class TestCliMain(CliTestBase):
    def test_plan_prints_and_changes_nothing(self):
        code, out = self.run_cli("plan", str(self.src), str(self.dst))
        self.assertEqual(code, 0)
        self.assertIn("COPY", out)
        self.assertIn("hello.txt", out)
        self.assertFalse(self.dst.exists())

    def test_plan_json(self):
        code, out = self.run_cli("plan", str(self.src), str(self.dst), "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["counts"].get("copy"), 2)

    def test_sync_then_verify_round_trip(self):
        code, out = self.run_cli("sync", str(self.src), str(self.dst))
        self.assertEqual(code, 0)
        self.assertEqual((self.dst / "hello.txt").read_bytes(), b"hello cli")
        code, out = self.run_cli("verify", str(self.src), str(self.dst))
        self.assertEqual(code, 0)
        self.assertIn("verify: OK", out)

    def test_verify_failure_exit_code(self):
        self.run_cli("sync", str(self.src), str(self.dst))
        (self.dst / "hello.txt").write_bytes(b"tampered!")
        code, out = self.run_cli("verify", str(self.src), str(self.dst))
        self.assertEqual(code, 1)
        self.assertIn("MISMATCH", out)

    def test_sync_report_file_and_delete_flag(self):
        self.dst.mkdir()
        (self.dst / "stale.txt").write_bytes(b"stale")
        report_path = self.root / "report.json"
        code, _ = self.run_cli(
            "sync", str(self.src), str(self.dst),
            "--delete", "--report", str(report_path),
        )
        self.assertEqual(code, 0)
        self.assertFalse((self.dst / "stale.txt").exists())
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertTrue(payload["delete"])
        self.assertEqual(payload["counts"].get("delete"), 1)

    def test_sync_dry_run_via_cli(self):
        code, _ = self.run_cli("sync", str(self.src), str(self.dst), "--dry-run")
        self.assertEqual(code, 0)
        self.assertFalse(self.dst.exists())

    def test_safety_error_exit_code_2(self):
        code, _ = self.run_cli("sync", str(self.src), str(self.src / "inside"))
        self.assertEqual(code, 2)

    def test_verify_json(self):
        self.run_cli("sync", str(self.src), str(self.dst))
        code, out = self.run_cli("verify", str(self.src), str(self.dst), "--json")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])


class TestCliSubprocess(CliTestBase):
    def test_python_m_dir_sync(self):
        result = subprocess.run(
            [sys.executable, "-m", "dir_sync", "sync", str(self.src), str(self.dst)],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dst / "sub" / "nested.txt").read_bytes(), b"nested")
        result = subprocess.run(
            [sys.executable, "-m", "dir_sync", "verify", str(self.src), str(self.dst)],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
