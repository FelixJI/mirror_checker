"""用实际命令和独立的原始帧对照，验证标定记录、成对输出与只读复算。"""

from contextlib import redirect_stderr, redirect_stdout
from functools import reduce
import io
import json
import math
from operator import add
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mirror_core import calibration as cal
from mirror_core.session import SessionPackage

from .test_calibration_profile import (
    BASE_DIR, _dumps, _rewrite_full, _write, geometry_bytes, gray_session, measurement_doc, run_cli,
)
from .util import fixture_bytes, read_entries


class CalibrationReportTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.src = _write(fixture_bytes(), self.root / "演练 输入.zip")
        self.measured = _write(_dumps(measurement_doc(roi_px=None)), self.root / "实测.json")
        self.archive = self.root / "标定.zip"
        self.report = self.root / "随附报告.json"

    def command(self, *args, status=0):
        result = run_cli(*(str(a) for a in args))
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        if status and "--require-geometry" not in args:
            self.assertNotIn("校验通过", result.stdout)
            self.assertNotIn("标定档已生成", result.stdout)
        return result.stdout + result.stderr

    def create(self, *options, status=0, output=None, report=None):
        return self.command("calibrate", self.src, "--measurement", self.measured, "--output",
                            output or self.archive, "--report", report or self.report, *options, status=status)

    def check(self, *options, status=0, replay=False):
        given = ("--session", self.src, "--measurement", self.measured) if replay else ()
        return self.command("check-calibration", self.archive, "--report", self.report,
                            *given, *options, status=status)

    def test_wrong_report_even_with_same_session_and_time(self):
        self.create()
        original = self.report.read_bytes()
        other, side = self.root / "左上.zip", self.root / "左上.json"
        self.create("--roi", "0,0,16,16", output=other, report=side)
        self.assertNotEqual(json.loads(original), json.loads(side.read_bytes()))
        text = self.check()
        self.assertIn("未重读原帧", text)
        self.assertIn("默认", text)
        self.report.write_bytes(side.read_bytes())
        self.assertIn("roi", self.check(status=1).lower())
        self.archive = other
        text = self.check(replay=True)
        self.assertIn("命令行", text)
        self.assertIn("复算一致", text)
        self.assertNotIn("未重读", text)
        self.assertNotIn("未重做拟合", text)

    def test_gamma_replay_distinguishes_refit_from_readback(self):
        self.src.write_bytes(gray_session((0, 32, 64, 96, 128, 160, 192, 224, 255)))
        self.create()
        self.assertIn("未搜索最优 γ", self.check())
        replayed = self.check(replay=True)
        self.assertIn("重新搜索 γ", replayed)
        self.assertNotIn("未搜索最优 γ", replayed)
        self.assertIn("独立留出帧", replayed)

    def test_moved_archive_and_measurement_without_explicit_time(self):
        reading = measurement_doc(roi_px={"x0": 8, "y0": 8, "x1": 32, "y1": 24})
        reading.pop("created_utc", None)
        self.measured.write_bytes(_dumps(reading))
        self.create()
        original = (self.archive.read_bytes(), self.report.read_bytes())
        dest = self.root / "异地 复核"
        dest.mkdir()
        for name in ("archive", "report", "measured", "src"):
            p = getattr(self, name)
            setattr(self, name, p.rename(dest / p.name))
        self.assertIn("测量记录", self.check())
        self.assertIn("复算一致", self.check(replay=True))
        self.assertEqual((self.archive.read_bytes(), self.report.read_bytes()), original)
        reading["roi_px"]["x0"] = 9
        self.measured.write_bytes(_dumps(reading))
        self.assertIn("roi", self.check(replay=True, status=1).lower())
        self.assertEqual((self.archive.read_bytes(), self.report.read_bytes()), original)

    def test_replaced_source_after_validation_never_mixes_manifest_and_frames(self):
        from mirror_cli.__main__ import main

        original = gray_session((0, 128, 255))
        field = BASE_DIR + "/frames/0000.bin"
        replaced = _rewrite_full(original, {field: bytes([42]) * len(read_entries(original)[field])})
        SessionPackage.open(_write(replaced, self.root / "另一批.zip"))
        analyze = cal.analyze_gray_response

        def swap(package, roi):
            self.src.write_bytes(replaced)
            return analyze(package, roi)

        for replay in (False, True):
            self.src.write_bytes(original)
            if replay:
                self.create()
                saved = (self.archive.read_bytes(), self.report.read_bytes())
                args = ["check-calibration", self.archive, "--session", self.src]
            else:
                args = ["calibrate", self.src, "--output", self.archive]
            args.extend(["--report", self.report, "--measurement", self.measured])
            out, err = io.StringIO(), io.StringIO()
            with patch.object(cal, "analyze_gray_response", swap), redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(main(list(map(str, args))), 1)
            self.assertIn("0000.bin", err.getvalue())
            self.assertIn("重试", err.getvalue())
            self.assertEqual(out.getvalue(), "")
            if replay:
                self.assertEqual((self.archive.read_bytes(), self.report.read_bytes()), saved)
            else:
                self.assertFalse(self.archive.exists())
                self.assertFalse(self.report.exists())

    def test_replay_identifies_changed_pixel_even_outside_roi(self):
        self.create()
        data = self.src.read_bytes()
        before = SessionPackage.open(self.src)
        field = BASE_DIR + "/frames/0000.bin"
        frame = bytearray(read_entries(data)[field])
        frame[0] ^= 1
        self.src.write_bytes(_rewrite_full(data, {field: bytes(frame)}))
        after = SessionPackage.open(self.src)
        self.assertEqual(before.session_id, after.session_id)
        self.assertEqual(cal.build_profile(before, measurement_doc(roi_px=None)),
                         cal.build_profile(after, measurement_doc(roi_px=None)))
        self.assertIn("0000.bin", self.check(replay=True, status=1))
        self.assertIn("未重读原帧", self.check())

    def test_report_and_geometry_are_bound_and_read_only(self):
        geo = self.root / "几何"
        geo.mkdir()
        for kind, name in cal.GEOMETRY_FILES.items():
            _write(geometry_bytes(kind), geo / name)
        self.create("--geometry-dir", geo, "--require-geometry")
        self.assertIn("未重新求解", self.check(replay=True))
        self.assertIn("复算一致", self.check("--geometry-dir", geo, replay=True))
        original = json.loads(self.report.read_bytes())
        original["geometry"]["screen_extrinsics"]["screen"]["width_m"] = 1.0
        self.report.write_bytes(_dumps(original))
        self.assertIn("width_m", self.check(status=1))
        original["geometry"]["screen_extrinsics"]["screen"]["width_m"] = 0.2
        self.report.write_bytes(_dumps(original))
        changed = geometry_bytes("screen_extrinsics", width_m=.2005)
        _write(changed, geo / cal.GEOMETRY_FILES["screen_extrinsics"])
        self.assertIn("width_m", self.check("--geometry-dir", geo, replay=True, status=1))

    def test_incomplete_and_conflicting_outputs_never_replace_completed_pair(self):
        self.create()
        before = (self.archive.read_bytes(), self.report.read_bytes())
        self.create("--roi", "0,0,16,16", report=self.root / "不存在" / "r.json", status=1)
        self.create("--roi", "0,0,16,16", status=1)
        self.assertEqual((self.archive.read_bytes(), self.report.read_bytes()), before)
        self.create()
        self.assertEqual((self.archive.read_bytes(), self.report.read_bytes()), before)
        self.assertIn("缺几何条目", self.create("--require-geometry", status=1))
        self.assertIn("复算一致", self.check(replay=True))

    def test_no_assumed_input_and_no_silent_fallback_to_old_report(self):
        self.create()
        original = json.loads(self.report.read_bytes())
        self.check("--session", self.src, status=1)
        self.check("--measurement", self.measured, status=1)
        self.command("check-calibration", self.archive, "--session", self.src,
                     "--measurement", self.measured, status=1)
        self.src.unlink()
        self.assertIn("未重读原帧", self.check())
        for field, value in (("session_id", "another"), ("format", "xx"), ("geometry", []),
                             ("entries", {}), ("summary", {"quantitative": True})):
            with self.subTest(field=field):
                self.report.write_bytes(_dumps(dict(original, **{field: value})))
                self.assertIn(field, self.check(status=1))
        self.report.write_bytes(_dumps({k: original[k] for k in ("session_id", "source_session", "geometry", "index")}))
        self.check(status=1)

    def test_resume_recovers_original_time_from_either_completed_file(self):
        reading = measurement_doc()
        reading.pop("created_utc")
        self.measured.write_bytes(_dumps(reading))
        self.create()
        before = self.archive.read_bytes(), self.report.read_bytes()
        self.archive.unlink()
        self.create()
        self.assertEqual((self.archive.read_bytes(), self.report.read_bytes()), before)
        self.report.unlink()
        self.create()
        self.assertEqual((self.archive.read_bytes(), self.report.read_bytes()), before)
        self.assertIn("复算一致", self.check(replay=True))

    def test_ambiguous_measurement_is_not_silently_used(self):
        original = self.measured.read_bytes()
        self.create()
        self.measured.write_bytes(b'{"roi_px":{"x0":8,"x1":16,"y0":8,"y1":16},' + original.lstrip()[1:])
        self.assertIn("roi_px", self.check(replay=True, status=1))
        self.assertIn("roi_px", self.create(status=1))

    def test_effective_settings_version_and_report_are_checked(self):
        self.create("--roi", "2,2,25,21")
        original = json.loads(self.report.read_bytes())
        self.assertEqual(original["summary"]["roi"]["width_px"], 23)
        self.assertFalse(original["summary"]["quantitative"])
        self.assertTrue(original["summary"]["next"])
        self.assertIn("measurement", original["summary"])
        self.assertNotIn(str(self.root), json.dumps(original, ensure_ascii=False))
        for target, key, value in [
            ((), "source_session", "../other.zip"),
            (("summary",), "quantitative", True),
            (("summary",), "code_commit", "0" * 40),
            (("entries", "gray_response"), "black_level_y", 0),
            (("entries", "display_exposure_timing"), "frames_total", True),
            (("index", "applicable_conditions", "replay"), "algorithm", "other/2"),
        ]:
            edited = json.loads(json.dumps(original))
            obj = edited
            for part in target:
                obj = obj[part]
            obj[key] = value
            self.report.write_bytes(_dumps(edited))
            with self.subTest(key=key):
                self.assertIn(key, self.check(status=1))
        self.report.write_bytes(b'{"format": "other",' + _dumps(original).lstrip()[1:])
        self.assertIn("format", self.check(status=1))

    def test_gamma_replay_does_not_depend_on_interpreter_float_sum(self):
        points = [{"level": x, "mean_y": round(16 + 220 * (x / 255) ** 2.2)}
                  for x in (0, 32, 64, 96, 128, 160, 192, 224, 255)]
        with patch.object(cal, "sum", lambda values: reduce(add, values, 0), create=True):
            sequential = cal.fit_gamma(points)
        with patch.object(cal, "sum", math.fsum, create=True):
            self.assertEqual(cal.fit_gamma(points), sequential)

    def test_legacy_translation_norm_replays_both_historical_sums_only(self):
        package = SessionPackage.open(self.src)
        kind = "screen_extrinsics"
        doc = json.loads(geometry_bytes(kind))
        doc["T_C_D"]["translation_m"] = [0.0128, 0.073, -0.003]
        doc["center_distance_error_m"] = abs(0.07417438911106716 - 0.0742)
        geometry = _dumps(doc)
        index, files = cal.build_profile(package, measurement_doc(), {kind: geometry})
        cal.write_profile_zip(self.archive, index, files)
        summary = cal.geometry_summary(geometry)
        for norm, status in ((0.07417438911106716, 0), (0.07417438911106718, 0), (0.07417, 1)):
            summary["screen"]["translation_norm_m"] = norm
            self.report.write_bytes(_dumps(dict(index=index, geometry={kind: summary}, source_session="old.zip",
                                               session_id=package.session_id)))
            with self.subTest(norm=norm):
                self.check(status=status)

    def test_legacy_report_can_only_compare_fields_that_were_kept(self):
        package = SessionPackage.open(self.src)
        index, files = cal.build_profile(package, measurement_doc())
        cal.write_profile_zip(self.archive, index, files)
        self.report.write_bytes(_dumps(dict(index=index, geometry={}, source_session="former.zip",
                                           session_id=package.session_id)))
        limited = self.check()
        self.assertIn("旧版报告", limited)
        self.assertIn("ROI", limited)
        self.check(replay=True, status=1)
        self.command("check-calibration", self.archive)
