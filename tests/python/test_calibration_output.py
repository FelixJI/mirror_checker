"""标定 ZIP 与报告只有在各自回读成功后才能成对交付。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mirror_core import calibration as cal
from mirror_core.calibration_output import publish_pair
from mirror_core.contracts import ContractError
from mirror_core.session import SessionPackage

from .test_calibration_profile import measurement_doc
from .util import FIXTURE

PUBLISH = "rename" if os.name == "nt" else "link"


class CalibrationOutputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.profile = self.folder / "archive" / "profile.zip"
        self.report = self.folder / "report.json"
        package = SessionPackage.open(FIXTURE)
        self.index, self.files = cal.build_profile(package, measurement_doc())
        self.data = json.dumps({"index": self.index}).encode()

    def publish(self):
        return publish_pair(self.profile, self.report, self.index, self.files, self.data)

    def test_separate_folders_return_summary_of_readable_pair(self):
        output, lines = self.publish()
        self.assertEqual(output, self.profile)
        profile = cal.open_profile(output)
        self.assertEqual(profile["index"], self.index)
        self.assertEqual(lines, cal.summarize(profile))
        self.assertEqual(self.report.read_bytes(), self.data)

    def test_complete_pair_and_either_matching_survivor_are_reusable(self):
        self.publish()
        expected = self.profile.read_bytes()
        for missing in (None, self.profile, self.report):
            with self.subTest(missing=missing):
                if missing is not None:
                    missing.unlink()
                untouched = [p for p in (self.profile, self.report) if p != missing]
                for p in untouched:
                    os.utime(p, (1000000000, 1000000000))
                self.publish()
                self.assertEqual(self.profile.read_bytes(), expected)
                self.assertEqual(self.report.read_bytes(), self.data)
                for p in untouched:
                    self.assertEqual(p.stat().st_mtime, 1000000000)

    def test_zip_publish_failure_keeps_complete_report_for_retry(self):
        def interrupt(source, target):
            if target == self.profile:
                raise OSError("模拟 ZIP 发布中断")
            return publish(source, target)

        publish = getattr(os, PUBLISH)
        with mock.patch.object(os, PUBLISH, interrupt), self.assertRaisesRegex(
            ContractError, "模拟 ZIP 发布中断.*重试"
        ) as caught:
            self.publish()
        self.assertIn(str(self.report), str(caught.exception))
        self.assertIn(str(self.profile), str(caught.exception))
        self.assertEqual(self.report.read_bytes(), self.data)
        self.assertEqual(list(self.profile.parent.iterdir()), [])
        self.publish()
        self.assertEqual(cal.open_profile(self.profile)["index"], self.index)

    def test_conflicting_destinations_fail_before_creating_either_path(self):
        for archive, report in (
            ("result", "result"),
            ("report/archive.zip", "report"),
            ("archive.zip", "archive.zip/report"),
            ("missing/zip", "missing/report"),
        ):
            with self.subTest(archive=archive, report=report):
                self.profile, self.report = self.folder / archive, self.folder / report
                with self.assertRaises(ContractError):
                    self.publish()
                self.assertEqual(list(self.folder.iterdir()), [])

    def test_concurrent_report_change_during_zip_publish_cannot_report_success(self):
        publish = getattr(os, PUBLISH)

        def race(source, target):
            if target == self.profile:
                self.report.write_bytes(b"other report")
            publish(source, target)

        with mock.patch.object(os, PUBLISH, race), self.assertRaisesRegex(ContractError, "保留"):
            self.publish()
        self.assertEqual(self.report.read_bytes(), b"other report")

    def test_corrupted_staged_zip_is_not_paired_with_good_report(self):
        replace = os.replace

        def truncate(source, target):
            replace(source, target)
            Path(target).write_bytes(b"truncated")

        with mock.patch.object(os, "replace", truncate), self.assertRaises(ContractError):
            self.publish()
        self.assertFalse(self.report.exists())
        self.assertFalse(self.profile.exists())

    @unittest.skipUnless(os.name == "nt", "Windows 文件名别名")
    def test_windows_trailing_dot_alias_cannot_receive_report_in_zip_place(self):
        self.profile = self.folder / "archive.zip"
        self.report = self.folder / "archive.zip."
        with self.assertRaises(ContractError):
            self.publish()
        self.assertFalse(self.profile.exists())

    def test_competing_creator_wins_without_replacement_or_rollback(self):
        publish = getattr(os, PUBLISH)

        def compete(source, target):
            if target == winner:
                target.write_bytes(b"concurrent writer")
            publish(source, target)

        for winner in (self.report, self.profile):
            with self.subTest(winner=winner), mock.patch.object(os, PUBLISH, compete):
                with self.assertRaisesRegex(ContractError, "保留"):
                    self.publish()
                self.assertEqual(winner.read_bytes(), b"concurrent writer")
                if winner == self.report:
                    self.assertFalse(self.profile.exists())
                    winner.unlink()
                else:
                    self.assertEqual(self.report.read_bytes(), self.data)

    def test_changed_roi_and_missing_report_directory_preserve_existing_pair(self):
        self.publish()
        original = self.profile.read_bytes()
        index, files = cal.build_profile(
            SessionPackage.open(FIXTURE), measurement_doc(), roi_override=cal.parse_roi_cli("0,0,16,16")
        )
        for report in (self.report, self.folder / "missing" / "report.json"):
            with self.subTest(report=report):
                with self.assertRaises(ContractError):
                    publish_pair(self.profile, report, index, files, json.dumps({"index": index}).encode())
                self.assertEqual(self.profile.read_bytes(), original)
                self.assertEqual(self.report.read_bytes(), self.data)

    def test_partial_file_or_directory_never_gets_a_partner(self):
        for existing, missing in ((self.profile, self.report), (self.report, self.profile)):
            with self.subTest(existing=existing):
                existing.parent.mkdir(exist_ok=True)
                existing.write_bytes(b"partial")
                with self.assertRaises(ContractError):
                    self.publish()
                self.assertEqual(existing.read_bytes(), b"partial")
                self.assertFalse(missing.exists())
                existing.unlink()
                existing.mkdir()
                with self.assertRaises(ContractError):
                    self.publish()
                self.assertTrue(existing.is_dir())
                self.assertFalse(missing.exists())
                existing.rmdir()

    def test_existing_link_to_matching_report_is_not_reused(self):
        source = self.folder / "source.json"
        source.write_bytes(self.data)
        for link in (os.link, os.symlink):
            with self.subTest(link=link.__name__):
                self.report = self.folder / link.__name__
                try:
                    link(source, self.report)
                except OSError as exc:
                    if os.name != "nt" or exc.winerror not in (5, 1314):
                        raise
                    self.skipTest(f"当前 Windows 权限不允许 {link.__name__}")
                with self.assertRaises(ContractError):
                    self.publish()
                self.assertTrue(self.report.samefile(source))
                self.assertEqual(source.read_bytes(), self.data)
                self.assertFalse(self.profile.exists())

    def test_wrong_device_fails_before_report_publish(self):
        with self.assertRaisesRegex(ContractError, "device_config_hash"):
            publish_pair(self.profile, self.report, self.index, self.files, self.data, device_config_hash="other")
        self.assertFalse(self.report.exists())
        self.assertFalse(self.profile.exists())

    def test_truncated_staged_report_is_not_published(self):
        read = Path.read_bytes

        def short_read(path):
            data = read(path)
            return data[:-1] if path.suffix == ".json" and path != self.report else data

        with mock.patch.object(Path, "read_bytes", short_read), self.assertRaisesRegex(ContractError, "回读"):
            self.publish()
        self.assertFalse(self.report.exists())
        self.assertFalse(self.profile.exists())

    def test_immediately_replaced_report_stops_zip_publish(self):
        publish = getattr(os, PUBLISH)

        def race(source, target):
            publish(source, target)
            if target == self.report:
                self.report.write_bytes(b"concurrent change")

        with mock.patch.object(os, PUBLISH, race), self.assertRaises(ContractError):
            self.publish()
        self.assertEqual(self.report.read_bytes(), b"concurrent change")
        self.assertFalse(self.profile.exists())
