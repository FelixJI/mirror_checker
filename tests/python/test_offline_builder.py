"""离线包必须来自真实检出中的一个提交，且不能覆盖已有输出。"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import build_offline

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "build_offline.py"


def _run(*args, cwd=ROOT, no_git=False):
    env = dict(os.environ, PATH="") if no_git else os.environ
    return subprocess.run(
        [sys.executable, "-B", "-I", "-S", *args], cwd=cwd, env=env,
        capture_output=True, encoding="utf-8", timeout=30,
    )


class OfflineBuilderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.output = self.directory / "镜面 检查.pyz"

    def test_committed_runtime_only_and_standalone_help(self):
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        result = _run(SCRIPT, "--output", self.output)
        self.assertEqual(result.returncode, 0, result.stderr)
        for message in (commit, "仅含已提交", "Python 3.11+", str(self.output), "--help"):
            self.assertIn(message, result.stdout)

        paths = subprocess.check_output([
            "git", "ls-tree", "-rz", "--name-only", commit, "--", "python/mirror_cli", "python/mirror_core",
        ], cwd=ROOT, encoding="utf-8")
        expected = {
            name.removeprefix("python/") for name in paths.split("\0")
            if name.endswith((".py", ".js", ".html"))
        }
        expected.update({"__main__.py", "LICENSE", "mirror_core/_offline.json", "mirror_core/requirements-lock.txt"})
        with zipfile.ZipFile(self.output) as archive:
            self.assertCountEqual(archive.namelist(), expected)
            self.assertEqual(json.loads(archive.read("mirror_core/_offline.json")), {
                "format": "mirror_checker.offline/1", "code_commit": commit,
                "members": sorted(expected - {"mirror_core/_offline.json"}),
            })
            for name, target in (
                ("offline_main.py", "__main__.py"),
                ("requirements-lock.txt", "mirror_core/requirements-lock.txt"),
                ("mirror_cli/workbench.html", "mirror_cli/workbench.html"),
                ("mirror_core/jobs.py", "mirror_core/jobs.py"),
            ):
                data = subprocess.check_output(
                    ["git", "cat-file", "--filters", f"{commit}:python/{name}"], cwd=ROOT,
                )
                self.assertEqual(archive.read(target), data)

        moved = self.directory / "离线 电脑" / "运行.pyz"
        moved.parent.mkdir()
        self.output.rename(moved)
        help_result = _run(moved, "--help", cwd=moved.parent, no_git=True)
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        for command in ("workbench", "station", "solve"):
            self.assertIn(command, help_result.stdout)

    def test_no_git(self):
        result = _run(SCRIPT, "--output", self.output, no_git=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Git", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.output.exists())

    def test_parent_checkout_is_not_a_source(self):
        with patch.object(build_offline, "ROOT", ROOT / "tests"):
            with self.assertRaisesRegex(ValueError, "上层仓库"):
                build_offline.build(self.output)
        self.assertFalse(self.output.exists())

    def test_existing_file_untouched(self):
        self.output.write_bytes(b"keep")
        result = _run(SCRIPT, "--output", self.output)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("已存在", result.stderr)
        self.assertEqual(self.output.read_bytes(), b"keep")

    def test_hard_link_untouched(self):
        target = self.directory / "existing"
        target.write_bytes(b"keep")
        try:
            os.link(target, self.output)
        except PermissionError:
            self.skipTest("当前权限不允许创建硬链接")
        with self.assertRaises(FileExistsError):
            build_offline.build(self.output)
        self.assertTrue(self.output.samefile(target))
        self.assertEqual(target.read_bytes(), b"keep")

    def test_dangling_link_untouched(self):
        target = self.directory / "missing"
        try:
            self.output.symlink_to(target)
        except OSError as exc:
            if not isinstance(exc, PermissionError) and getattr(exc, "winerror", None) != 1314:
                raise
            self.skipTest("当前权限不允许创建符号链接")
        with self.assertRaises(FileExistsError):
            build_offline.build(self.output)
        self.assertTrue(self.output.is_symlink())
        self.assertFalse(target.exists())

    def test_write_failure_leaves_no_package(self):
        with patch.object(os, "fsync", side_effect=OSError("写入失败")):
            with self.assertRaisesRegex(OSError, "写入失败"):
                build_offline.build(self.output)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_file_created_during_build_wins(self):
        with patch.object(os, "fsync", side_effect=lambda fd: self.output.write_bytes(b"keep")):
            with self.assertRaises(FileExistsError):
                build_offline.build(self.output)
        self.assertEqual(self.output.read_bytes(), b"keep")
