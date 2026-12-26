"""``mirror_cli simulate`` 子命令行为测试(子进程调用真实入口)。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run(args: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    parts = [str(REPO_ROOT / "python")] + ([existing] if existing else [])
    env["PYTHONPATH"] = os.pathsep.join(parts)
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


def _simulate(case: str, output: Path) -> subprocess.CompletedProcess:
    return _run(["simulate", "--case", case, "--output", str(output)])


class SimulateCommandTest(unittest.TestCase):
    def test_simulate_exports_and_passes_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            result = _run(["simulate", "--case", "cylinder_neg", "--output", str(output)])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("合成案例已执行并导出", result.stdout)
            for name in ("case.json", "forward.json", "replay.json", "verify.json"):
                self.assertTrue((output / name).is_file(), msg=name)
            verify = json.loads(
                (output / "verify.json").read_text(encoding="utf-8")
            )
            self.assertTrue(verify["all_passed"])
            self.assertEqual(verify["case"], "cylinder_neg")

    def test_simulate_deterministic_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "run1"
            out2 = Path(tmp) / "run2"
            first = _run(["simulate", "--case", "tilted_plane", "--output", str(out1)])
            second = _run(["simulate", "--case", "tilted_plane", "--output", str(out2)])
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(second.returncode, 0, second.stderr)
            for name in ("case.json", "forward.json", "replay.json", "verify.json"):
                self.assertEqual(
                    (out1 / name).read_bytes(),
                    (out2 / name).read_bytes(),
                    msg=f"{name} 应字节级确定",
                )

    def test_retry_reuses_files_and_other_case_cannot_replace_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            (output / "notes.txt").write_bytes(b"keep")
            first = _simulate("plane", output)
            self.assertEqual(first.returncode, 0, first.stderr)
            for path in output.iterdir():
                os.utime(path, (1000000000, 1000000000))

            def snapshot():
                return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.iterdir()}

            before = snapshot()
            self.assertEqual(before["notes.txt"][0], b"keep")
            retry = _simulate("plane", output)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(snapshot(), before)
            conflict = _simulate("saddle", output)
            self.assertEqual(conflict.returncode, 1)
            self.assertIn("新目录", conflict.stderr)
            self.assertEqual(snapshot(), before)

    def test_partial_or_conflicting_last_file_blocks_all_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            output.mkdir()
            reference = Path(tmp) / "plane"
            first = _simulate("plane", reference)
            self.assertEqual(first.returncode, 0, first.stderr)
            for content in ((reference / "verify.json").read_bytes(), b"truncated"):
                with self.subTest(size=len(content)):
                    (output / "verify.json").write_bytes(content)
                    result = _simulate("plane", output)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("新目录", result.stderr)
                    self.assertEqual({p.name: p.read_bytes() for p in output.iterdir()},
                                     {"verify.json": content})

    def test_identical_hard_link_is_not_a_reusable_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            first = _simulate("plane", output)
            self.assertEqual(first.returncode, 0, first.stderr)
            target = output / "replay.json"
            original = target.read_bytes()
            alias = Path(tmp) / "archive"
            os.link(target, alias)
            result = _simulate("plane", output)
            self.assertEqual(result.returncode, 1)
            self.assertTrue(alias.samefile(target))
            self.assertEqual(alias.read_bytes(), original)

    def test_dangling_symlink_cannot_redirect_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            output.mkdir()
            target = Path(tmp) / "outside"
            alias = output / "verify.json"
            try:
                alias.symlink_to(target)
            except OSError as exc:
                if sys.platform == "win32" and exc.winerror in (5, 1314):
                    self.skipTest("当前 Windows 不允许创建符号链接")
                raise
            result = _simulate("plane", output)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(list(output.iterdir()), [alias])
            self.assertTrue(alias.is_symlink())
            self.assertFalse(target.exists())

    def test_competing_cases_publish_one_consistent_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "out"
            names = ["plane", "saddle"]
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda case: _simulate(case, output), names))
            codes = [result.returncode for result in results]
            self.assertCountEqual(codes, [0, 1], [result.stderr for result in results])
            winner = names[codes.index(0)]
            self.assertIn("新目录", results[codes.index(1)].stderr)
            for name in ("case.json", "forward.json", "replay.json", "verify.json"):
                self.assertEqual(json.loads((output / name).read_bytes())["case"], winner, name)

    def test_unknown_case_fails_with_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = _run(["simulate", "--case", "nope", "--output", str(Path(tmp) / "o")])
            self.assertEqual(result.returncode, 1)
            self.assertIn("未知合成案例", result.stderr)


if __name__ == "__main__":
    unittest.main()
