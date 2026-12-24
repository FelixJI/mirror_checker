"""同一打印批次可重试，旧打印件和填写资料不能被新批次替换。"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mirror_core import targets
from mirror_core.contracts import ContractError
from mirror_core.markers import builtin_family


class TemplateOutputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.bench = targets.build_template("bench_A")

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.folder.iterdir()}

    def assert_conflict(self, template, *, svg=True):
        before = self.snapshot()
        with self.assertRaisesRegex(ContractError, "新目录"):
            targets.write_template(template, self.folder, svg=svg)
        self.assertEqual(self.snapshot(), before)

    def test_same_batch_retry_preserves_records_and_unrelated_files(self):
        (self.folder / "template_notes.svg").write_bytes(b"notes")
        paths = targets.write_template(self.bench, self.folder)
        self.assertEqual([p.name for p in paths[:3]], ["template.json", "template.pdf", "template-reference.json"])
        self.assertEqual(sum(p.suffix == ".svg" for p in paths), 4)
        self.assertEqual((self.folder / "template_notes.svg").read_bytes(), b"notes")
        (self.folder / "measurement.json").write_bytes(b"handwritten")
        (self.folder / "measurement-draft.json").write_bytes(b"unfinished")
        before = self.snapshot()
        self.assertEqual(targets.write_template(self.bench, self.folder), paths)
        self.assertEqual(self.snapshot(), before)
        self.assert_conflict(targets.build_template("bench_A", page_size="A3"))
        self.assert_conflict(targets.build_template("bench_A", family=builtin_family("sofast16h4")), svg=False)
        self.assert_conflict(self.bench, svg=False)

    def test_shorter_batch_cannot_leave_old_pages(self):
        targets.write_template(targets.build_template("channel_B"), self.folder)
        self.assertEqual(len(list(self.folder.glob("*.svg"))), 10)
        self.assert_conflict(self.bench)

    def test_no_svg_batch_will_not_silently_gain_pages(self):
        paths = targets.write_template(self.bench, self.folder, svg=False)
        self.assertEqual(targets.write_template(self.bench, self.folder, svg=False), paths)
        self.assert_conflict(self.bench)

    def test_orphaned_or_modified_files_are_never_replaced(self):
        for name in ("template.pdf", "Template_LEFT_p05.SVG", "measurement-form.html", "measurement.json",
                     "measurement-draft.json", "measurement-draft (1).json"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                orphan = Path(tmp) / name
                orphan.write_bytes(b"keep")
                with self.assertRaisesRegex(ContractError, "新目录"):
                    targets.write_template(self.bench, tmp, svg=False)
                self.assertEqual(list(Path(tmp).iterdir()), [orphan])
                self.assertEqual(orphan.read_bytes(), b"keep")
        targets.write_template(self.bench, self.folder)
        (self.folder / "template_right_p02.svg").write_bytes(b"edited")
        self.assert_conflict(self.bench)

    def test_interrupted_svg_batch_is_not_a_complete_no_svg_batch(self):
        original = Path.open

        def interrupt(path, mode="r", *args, **kwargs):
            if path.suffix == ".svg" and "r" not in mode:
                self.assert_conflict(self.bench, svg=False)
                raise OSError("模拟中断")
            return original(path, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", interrupt), self.assertRaisesRegex(ContractError, "模拟中断"):
            targets.write_template(self.bench, self.folder)
        self.assert_conflict(self.bench)
        self.assert_conflict(self.bench, svg=False)

    def test_competing_writer_after_preflight_cannot_be_overwritten(self):
        original = Path.open
        winner = None

        def race(path, mode="r", *args, **kwargs):
            nonlocal winner
            if winner is None and "r" not in mode:
                winner = {}
                targets.write_template(targets.build_template("channel_B"), self.folder)
                winner = self.snapshot()
            return original(path, mode, *args, **kwargs)

        with mock.patch.object(Path, "open", race), self.assertRaisesRegex(ContractError, "新目录"):
            targets.write_template(self.bench, self.folder)
        self.assertEqual(self.snapshot(), winner)
