"""mirror_cli 命令行行为测试（通过子进程调用真实入口）。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from .util import FIXTURE, fixture_bytes, read_entries, rewrite

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run(args: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    parts = [str(REPO_ROOT / "python")] + ([existing] if existing else [])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    # 子进程输出强制 UTF-8，避免依赖宿主控制台代码页
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-m", "mirror_cli", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=REPO_ROOT,
    )


class CliTests(unittest.TestCase):
    def test_validate_fixture_succeeds(self):
        result = _run(["validate", str(FIXTURE)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("契约校验通过", result.stdout)
        self.assertIn("synthetic", result.stdout)
        manifest = json.loads(read_entries(fixture_bytes())["session.json"])
        self.assertIn("device_config_hash: " + manifest["device"]["config_hash"], result.stdout)
        self.assertIn(manifest["recipe"]["recipe_id"], result.stdout)
        self.assertIn(manifest["calibration"]["calibration_id"], result.stdout)
        self.assertIn("合成样本仅供回归", result.stdout)

    def test_validate_corrupt_package_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.zip"
            bad.write_bytes(rewrite(fixture_bytes(), {"device.json": b"{ broken"}, fix_manifest=False))
            result = _run(["validate", str(bad)])
        self.assertEqual(result.returncode, 1)
        self.assertIn("契约校验失败", result.stderr)

    def test_conflicting_capture_cannot_export_success_and_suggests_recovery(self):
        data = fixture_bytes()
        session = json.loads(read_entries(data)["session.json"])
        session["patches"][0]["attempts"][0]["capture_status"] = "aborted"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "conflict.zip"
            path.write_bytes(rewrite(data, {"session.json": json.dumps(session).encode()}))
            for command in (["validate", str(path)], ["solve", str(path), "--output", tmp]):
                result = _run(command)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertRegex(result.stderr, r"attempts\[0\].*capture_status.*重新导出.*整组重采")
            self.assertFalse(list(Path(tmp).glob("*/report.zip")))

    def test_validate_missing_file_fails(self):
        result = _run(["validate", str(REPO_ROOT / "no" / "such.zip")])
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr)

    def test_make_sample_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "sample.zip"
            result = _run(["make-sample", "--output", str(out)])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(out.exists())
            check = _run(["validate", str(out)])
            self.assertEqual(check.returncode, 0, check.stderr)

    def test_solve_diagnostic_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = _run(["solve", str(FIXTURE), "--output", tmp])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("仅完成会话契约检查", result.stdout)
            self.assertEqual(len(list(Path(tmp).glob("*/report.zip"))), 1)
            self.assertFalse(list(Path(tmp).glob("*/result.json")))

    def test_workbench_rejects_public_bind(self):
        result = _run(["workbench", "--host", "0.0.0.0"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("127.0.0.1", result.stderr)


if __name__ == "__main__":
    unittest.main()
