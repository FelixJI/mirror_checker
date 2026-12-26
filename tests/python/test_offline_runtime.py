"""从真实提交构建便携程序，再从无 Git 的单独目录验证登记、重开和版本拒绝。"""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

from mirror_core.jobs import Jobs


ROOT = Path(__file__).resolve().parents[2]


class OfflineRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        root = Path(scratch.name)
        cls.folder = root / "复核 电脑"
        cls.folder.mkdir()
        cls.kit = cls.folder / "镜面 检查.pyz"
        subprocess.run([sys.executable, "-B", ROOT / "build_offline.py", "--output", cls.kit],
                       cwd=ROOT, check=True, capture_output=True, timeout=60)

    def cli(self, *args, exe=None, code=0):
        result = subprocess.run(
            [sys.executable, "-I", "-B", exe or self.kit, *args], cwd=self.folder,
            env={**os.environ, "PATH": "", "PYTHONPATH": ""}, timeout=60,
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + result.stderr

    def test_offline_reports_and_checkout_share_the_same_conditions(self):
        src, directory = self.folder / "圆柱.zip", self.folder / "历史"
        self.cli("station", "--case", "cylinder_pos", "--output", src)
        self.cli("solve", src, "--output", directory, "--eye", "0.6", "--target", "2")
        saved = Jobs(directory)
        first, = saved.list()
        self.assertEqual(first["input"]["code_commit"], saved.commit)
        self.assertEqual(first["input"]["dependency_lock_sha256"], saved.lock)
        self.assertEqual(saved.submit(src.read_bytes(), .6, 2.), first["job_id"])
        self.cli("solve", src, "--output", directory, "--eye", "1", "--target", "2")
        reopened = Jobs(directory)
        current, old = reopened.list()
        self.assertEqual(old, first)
        pair = reopened.compare(old["job_id"], current["job_id"])
        self.assertEqual(pair["changes"], ["eye_distance_m"])
        for task in (old, current):
            path = directory / task["job_id"] / "report.zip"
            with ZipFile(path) as output:
                report = json.loads(output.read("report.json"))
            self.assertEqual(report["status"], "synthetic")
            self.assertEqual(report["input"], task["input"])
            self.assertFalse(report["quantitative"])

    def test_session_check_and_printed_assets_are_available(self):
        src = self.folder / "演练.zip"
        out = self.folder / "检查"
        self.cli("make-sample", "--output", src)
        message = self.cli("solve", src, "--output", out)
        self.assertIn(f'python "{self.kit}" workbench', message)
        job, = Jobs(out).list()
        self.assertEqual(Jobs(out).report(job["job_id"])["status"], "inspection_only")
        self.assertFalse((out / job["job_id"] / "result.json").exists())
        self.cli("template", "--output", "表单")
        page = (self.folder / "表单" / "measurement-form.html").read_text(encoding="utf-8")
        self.assertIn("bench_A", page)
        self.assertNotIn("%%MODEL%%", page)

    def test_resume_only_under_original_runtime(self):
        directory = self.folder / "分版续算"
        src = self.folder / "续算.zip"
        self.cli("station", "--case", "plane", "--output", src)
        saved = Jobs(directory)
        alternate = Jobs(directory)
        alternate.commit = "1" * 40
        other_lock = Jobs(directory)
        other_lock.lock = "2" * 64
        data = src.read_bytes()
        old = alternate.submit(data)
        pending = other_lock.submit(data)
        ready = saved.submit(data)
        with closing(sqlite3.connect(saved.db)) as db, db:
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (pending,))
        initial = saved.list()
        self.assertEqual(saved.recover(), [ready])
        saved.process(ready)
        self.assertEqual(saved.list()[1:], initial[1:])
        view = saved.list(summaries=True)
        self.assertEqual([row["job_id"] for row in view if row.get("needs_original_runtime")], [pending, old])
        for owner, key in ((alternate, old), (other_lock, pending)):
            self.assertEqual(owner.recover(), [key])
            owner.process(key)
        self.assertTrue(all(row["status"] == "succeeded" for row in saved.list()))
        self.assertFalse(any(row.get("needs_original_runtime") for row in saved.list(summaries=True)))

    def test_incomplete_page_or_print_form_stops_before_writing(self):
        with ZipFile(self.kit) as original:
            for part, cmd in (("mirror_core/measurement_form.js", "template"),
                              ("mirror_cli/workbench.html", "workbench")):
                with self.subTest(part=part):
                    broken = self.folder / "残缺.pyz"
                    dest = self.folder / "不应写入"
                    with ZipFile(broken, "w") as out:
                        for name in original.namelist():
                            if name != part:
                                out.writestr(name, original.read(name))
                    flag = "--output" if cmd == "template" else "--directory"
                    msg = self.cli(cmd, flag, dest, exe=broken, code=1)
                    self.assertIn("完整", msg)
                    self.assertFalse(dest.exists())

    def test_invalid_compressed_member_reports_recovery_before_any_output(self):
        broken = self.folder / "压缩错误.pyz"
        dest = self.folder / "损坏版本"
        src = self.folder / "损坏测试.zip"
        self.cli("station", "--case", "plane", "--output", src)
        with ZipFile(self.kit) as kit:
            for part, args in (
                ("mirror_core/_offline.json", ("solve", src, "--output")),
                ("mirror_core/runtime.py", ("workbench", "--directory")),
                ("mirror_cli/workbench.html", ("workbench", "--directory")),
                ("mirror_core/measurement_form.js", ("template", "--output")),
            ):
                with self.subTest(part=part):
                    member = kit.getinfo(part)
                    data = bytearray(self.kit.read_bytes())
                    # 跳过 ZIP 本地文件头，将第一个 DEFLATE 块类型设为保留值。
                    data[member.header_offset + 30 + len(member.filename) + len(member.extra)] |= 6
                    broken.write_bytes(data)
                    message = self.cli(*args, dest, exe=broken, code=1)
                    self.assertIn("完整的离线", message)
                    self.assertFalse(dest.exists())

    def test_partial_kit_cannot_borrow_packages_from_pythonpath(self):
        src = self.folder / "借用.zip"
        self.cli("station", "--case", "plane", "--output", src)
        directory = self.folder / "借用待办"
        jobs = Jobs(directory)
        pending = jobs.submit(src.read_bytes())
        before = jobs.list()
        broken = self.folder / "借用.pyz"
        for package in ("mirror_core", "mirror_cli"):
            with ZipFile(self.kit) as original, ZipFile(broken, "w") as out:
                for name in original.namelist():
                    if name != f"{package}/__init__.py":
                        out.writestr(name, original.read(name))
            for external in (self.kit, ROOT / "python"):
                with self.subTest(package=package, external=external):
                    result = subprocess.run(
                        [sys.executable, "-B", "-S", broken, "solve", src, "--output", directory],
                        cwd=self.folder, env={**os.environ, "PYTHONPATH": str(external)},
                        capture_output=True, timeout=60, text=True, encoding="utf-8",
                    )
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(package, result.stderr)
                    self.assertIn("完整的离线", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(jobs.recover(), [pending])
                    self.assertEqual(jobs.list(), before)

    def test_partial_or_unknown_kit_cannot_change_a_job(self):
        with ZipFile(self.kit) as original:
            files = {name: original.read(name) for name in original.namelist()}
        info = "mirror_core/_offline.json"
        # 保留待恢复记录不动。版本不足时甚至不应认领这个已有任务。
        directory = self.folder / "待恢复"
        saved = Jobs(directory)
        src = self.folder / "待恢复.zip"
        self.cli("station", "--case", "plane", "--output", src)
        job = saved.submit(src.read_bytes())
        before = saved.list()
        for field, value in ((info, None), (info, b'{"format":"mirror_checker.offline/1","code_commit":"?"}'),
                             ("mirror_core/runtime.py", None),
                             ("mirror_core/observation.py", None),
                             ("mirror_core/requirements-lock.txt", None)):
            with self.subTest(field=field, value=value):
                broken = self.folder / "缺失.pyz"
                with ZipFile(broken, "w") as out:
                    for name, data in files.items():
                        content = value if name == field else data
                        if content is not None:
                            out.writestr(name, content)
                msg = self.cli("solve", src, "--output", directory, exe=broken, code=1)
                self.assertIn("版本", msg)
                self.assertIn(".pyz", msg)
                self.assertEqual(saved.recover(), [job])
                self.assertEqual(saved.list(), before)
