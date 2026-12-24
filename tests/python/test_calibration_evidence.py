"""重开平铺标定档和已绑定档案的另一组会话，核对诊断证据与边界。"""

from copy import deepcopy
import json

from mirror_core import calibration as cal
from mirror_core.contracts import ContractError
from mirror_core.session import SessionPackage

from .test_calibration_profile import (
    BASE_DIR, TempCase, _dumps, _rewrite_full, _write, _zip, geometry_bytes, gray_session, measurement_doc,
    run_cli, with_capture_result,
)
from .util import FIXTURE, fixture_bytes, read_entries


def with_calibration(files):
    # 原档来源会话和使用档案的这次会话应当可以不同。
    changes = {name: None for name in read_entries(fixture_bytes()) if name.startswith("calibration/")}
    changes.update({"calibration/" + name: data for name, data in files.items()})
    return _rewrite_full(fixture_bytes(), changes, session_patch=lambda s: s.update(
        session_id="00000001-1111-4111-8111-222222222222"))


class CalibrationEvidenceTests(TempCase):
    def setUp(self):
        super().setUp()
        self.package = SessionPackage.open(FIXTURE)
        index, files = cal.build_profile(self.package, measurement_doc())
        self.docs = {k: json.loads(v) for k, v in files.items()}
        self.docs["index.json"] = index

    def variants(self, name, field, value):
        docs = deepcopy(self.docs)
        node = docs[name + ".json"]
        *parts, key = field.split(".")
        for part in parts:
            node = node[int(part) if isinstance(node, list) else part]
        if value is ...:
            del node[key]
        else:
            node[key] = value
        return {k: _dumps(doc) for k, doc in docs.items()}

    def check_rejected(self, files, message):
        for embedded in (False, True):
            with self.subTest(embedded=embedded):
                data = with_calibration(files) if embedded else _zip(files)
                path = _write(data, self.tmp / "review.zip")
                with self.assertRaisesRegex(ContractError, message):
                    (SessionPackage.open if embedded else cal.open_profile)(path)

    def test_missing_evidence_and_qualification_are_checked_from_entries(self):
        timing = "display_exposure_timing"
        condition = "applicable_conditions."
        for name, path, value in [
            ("index", condition + "missing_kinds", missing) for missing in (
                [], ["camera_intrinsics", "screen_extrinsics", "other"],
                ["camera_intrinsics"] * 2 + ["screen_extrinsics"], {}, ...,
            )
        ] + [
            ("index", condition + "quantitative_ready", True),
            ("index", condition + "quantitative_ready", 0),
            ("index", condition + "quantitative_ready", ...),
            ("gray_response", "usable_for_quantitative_phase", True),
            ("gray_response", "usable_for_quantitative_phase", 0),
            (timing, "display_stable_during_exposure", True),
            (timing, "display_stable_during_exposure", ...),
            ("screen_mapping", "qualification.validated", True),
            ("gray_response", "qualification.validated", "false"),
            ("gray_response", "m_per_px_x", .00015),
        ]:
            with self.subTest(name=name, path=path, value=value):
                self.check_rejected(self.variants(name, path, value), path.split(".")[-1])

    def test_swapped_source_or_stripped_entry_is_not_a_legacy_profile(self):
        for name, path, value in [
            ("screen_mapping", "created_utc", "2026-12-02T00:00:00Z"),
            ("display_exposure_timing", "source.generator", "other"),
            ("gray_response", "source.session_id", "another-run"),
            ("gray_response", "source", ...),
            ("gray_response", "operator", "另一位操作者"),
            ("gray_response", "calibration_id", ...),
        ]:
            with self.subTest(name=name, path=path):
                self.check_rejected(self.variants(name, path, value), path.split(".")[-1])
        docs = deepcopy(self.docs)
        docs["index.json"]["items"] = [i for i in docs["index.json"]["items"] if i["kind"] != "gray_response"]
        del docs["gray_response.json"]
        docs["index.json"]["applicable_conditions"]["missing_kinds"].append("gray_response")
        self.check_rejected({k: _dumps(v) for k, v in docs.items()}, "gray_response")
        for doc in self.docs.values():
            doc.pop("source", None)
        self.check_rejected({k: _dumps(v) for k, v in self.docs.items()}, "source")

    def test_clock_range_and_frame_references_match_the_recorded_attempts(self):
        timing = "display_exposure_timing"
        for key, value in (
            ("clock_domain_relation_verified", "false"), ("clock_domain_relation_verified", True),
            ("frames_total", 1), ("timestamp_sources", ["UNKNOWN"]), ("attempts", []),
            ("attempts.0.n_frames", 42), ("attempts.0.frames.1.frame_index", 0),
            ("attempts.0.frames.0.exposure_time_ns", "-1"), ("exposure_time_ns.min", 900000000),
            ("callback_wait_ns", {"min": 0, "max": 0}), ("attempts.0.frames.0.callback_wait_ns", ...),
        ):
            with self.subTest(field=key, value=value):
                self.check_rejected(self.variants(timing, key, value), timing)

    def test_gray_summary_requires_same_pixels_and_matching_unique_frames(self):
        for key, value in (
            ("roi.x1", 11), ("roi.height_px", 25), ("distinct_levels", 100), ("levels", [True]),
            ("points.0.n_frames", 2), ("points.0.frames.0.n_pixels", 128),
            ("points.0.frames.0.frame_index", 0), ("points.0.frames.0.pattern_id", "unrelated"),
            ("points.0.frames.0.attempt", "P123/A002"), ("points.0.frames.0.mean_y", 300),
            ("points.0.mean_y", 126.99), ("white_level_y", 700), ("contrast_y", 20),
            ("gamma_fit", {"gamma": -5, "rms_residual_y": 1}),
        ):
            with self.subTest(field=key):
                self.check_rejected(self.variants("gray_response", key, value), "gray_response")
        point = self.docs["gray_response.json"]["points"][0]
        point["n_frames"] = 2
        self.check_rejected(self.variants("gray_response", "points.0.frames", point["frames"] * 2), "gray_response")

    def test_very_long_exposure_and_negative_wait_preserve_integer_nanoseconds(self):
        timing = self.docs["display_exposure_timing.json"]
        ns = 2 ** 70
        frame = timing["attempts"][0]["frames"][0]
        frame.update(exposure_time_ns=str(ns), callback_wait_ns="-2")
        timing["exposure_time_ns"]["max"] = ns
        timing["callback_wait_meets_recipe_min_gap"] = False
        timing["callback_wait_ns"] = timing["attempts"][0]["callback_wait_ns"] = {"min": -2, "max": -2}
        files = {k: _dumps(v) for k, v in self.docs.items()}
        checked = cal.open_profile(_write(_zip(files), self.tmp / "exposure.zip"))
        self.assertIn("-2 ns", "\n".join(cal.summarize(checked)))
        self.check_rejected(self.variants("display_exposure_timing", "exposure_time_ns.max", ns + 1),
                            "exposure_time_ns")

    def test_fit_matches_exposure_and_recorded_gray_points(self):
        data = gray_session([0, 32, 64, 128, 192, 255], repeats=3, callbacks=True)
        profile = self.build(data)
        self.docs = {k: json.loads(v) for k, v in read_entries(profile.read_bytes()).items()}
        for field, value in (
            ("conditions", ...), ("conditions.camera_mode", "auto"), ("conditions.sensitivity_iso", -10),
            ("conditions.brightness", 0), ("conditions.exposure_time_ns", "900000000"),
            ("gamma", 1.8), ("a", 5), ("b", -10), ("rms_residual_y", 40),
        ):
            with self.subTest(field=field):
                self.check_rejected(self.variants("gray_response", "gamma_fit." + field, value), "gamma_fit")
        timing = self.docs["display_exposure_timing.json"]
        timing["exposure_known"] = False
        self.check_rejected(self.variants("display_exposure_timing", "attempts.0.frames.2.exposure_time_ns", None),
                            "gamma_fit")
        # 0、6、12 是同一图案。不能删掉一个曝光未知的重复而把另外两个拿去拟合。
        timing = self.docs["display_exposure_timing.json"]
        timing["attempts"][0]["frames"][12]["exposure_time_ns"] = None
        point = self.docs["gray_response.json"]["points"][0]
        point["frames"].pop()
        point["n_frames"] -= 1
        self.check_rejected({k: _dumps(v) for k, v in self.docs.items()}, "pattern_id")

    def test_non_gray_frames_do_not_have_to_match_the_fitted_exposure(self):
        # 使用完整配方和三次重复，条纹不参与灰阶统计。
        data = gray_session([0, 32, 64, 128, 192, 255], repeats=3, callbacks=True, fringes=True)
        entries = read_entries(data)
        stripe = next(p["pattern_id"] for p in json.loads(entries["recipe.json"])["patterns"] if p["kind"] == "fringe")
        attempt = json.loads(entries[f"{BASE_DIR}/attempt.json"])
        frame = next(f for f in attempt["frames"] if f["pattern_id"] == stripe)
        frame["exposure_time_ns"] = "7000000"
        data = _rewrite_full(data, {f"{BASE_DIR}/attempt.json": _dumps(attempt)})
        checked = cal.open_profile(self.build(data))
        self.assertIn("γ=2.", "\n".join(cal.summarize(checked)))
        self.docs = {k: json.loads(v) for k, v in checked["entries"].items()}
        timing = self.docs["display_exposure_timing.json"]
        timing["exposure_known"] = False
        timing["exposure_time_ns"]["max"] = 5000000
        timing["attempts"][0]["frames"][frame["frame_index"]]["exposure_time_ns"] = None
        files = {k: _dumps(v) for k, v in self.docs.items()}
        lines = cal.summarize(cal.open_profile(_write(_zip(files), self.tmp / "unknown.zip")))
        self.assertIn("γ=2.", "\n".join(lines))
        self.assertIn("1 帧曝光未知", "\n".join(lines))

    def test_observed_focus_cannot_be_fixed_while_missing_or_changing(self):
        data = with_capture_result(fixture_bytes(), lambda _, f: dict(f["capture_result"], focus_distance_diopters=0.0))
        self.docs = {k: json.loads(v) for k, v in read_entries(self.build(data).read_bytes()).items()}
        base = "applicable_conditions.observed_camera."
        for key, value in (("missing_frames", 18), ("distinct_values", 2), ("value", None),
                           ("observed_distinct_values", [.2]), ("observed_distinct_values", [0])):
            with self.subTest(key=key):
                files = self.variants("index", base + "fields.focus_distance_diopters." + key, value)
                self.check_rejected(files, "observed_camera")
        self.check_rejected(self.variants("index", base + "fixed", []), "observed_camera")
        self.check_rejected(self.variants("index", base + "status", "fixed"), "observed_camera")

    def test_camera_values_must_be_readable_on_device(self):
        data = with_capture_result(fixture_bytes(), lambda _, f: dict(
            f["capture_result"], distortion_correction_mode=0, crop_region_px=dict(left=0, top=0, width=64, height=48)))
        self.docs = {k: json.loads(v) for k, v in read_entries(self.build(data).read_bytes()).items()}
        base = "applicable_conditions.observed_camera.fields."
        for path, value in (("crop_region_px.value.width", 2**31), ("distortion_correction_mode.value", -2**31 - 1)):
            with self.subTest(path=path):
                self.check_rejected(self.variants("index", base + path, value), "observed_camera")

    def test_known_image_sizes_must_cover_the_same_roi(self):
        extra = {k: geometry_bytes(k) for k in cal.GEOMETRY_FILES}
        for use in (extra, {"camera_intrinsics": extra["camera_intrinsics"]}):
            saved = self.build(fixture_bytes(), geometry=use)
            self.docs = {k: json.loads(v) for k, v in read_entries(saved.read_bytes()).items()}
            for size in ([32, 48], [64, 28], [None, 48], [64.0, 48]):
                with self.subTest(size=size, kinds=tuple(use)):
                    self.check_rejected(self.variants("camera_intrinsics", "image_size_px", size), "image_size_px")
            if len(use) == 2:
                self.check_rejected(self.variants("camera_intrinsics", "image_size_px", [72, 48]), "image_size_px")

    def test_default_roi_agrees_with_known_image_dimensions(self):
        geometry = {"camera_intrinsics": geometry_bytes("camera_intrinsics")}
        self.build(fixture_bytes(), measurement_doc(roi_px=None), geometry)
        chosen = dict(x0=0, x1=32, y0=9, y1=33)
        path = self.build(fixture_bytes(), measurement_doc(roi_px=chosen), geometry)
        self.docs = {k: json.loads(v) for k, v in read_entries(path.read_bytes()).items()}
        default = cal.resolve_roi(None, 64, 48)["source"]
        self.check_rejected(self.variants("gray_response", "roi.source", default), "roi.source")

    def test_row_jump_and_clipping_must_be_possible_for_recorded_pixels(self):
        # 中央 24 行由 15 行 200、9 行 20 构成，只有一次相邻跳变。
        frame = bytes([200]) * 64 * 27 + bytes([20]) * 64 * 21
        data = _rewrite_full(gray_session([127]), {BASE_DIR + "/frames/0000.bin": frame})
        self.docs = {k: json.loads(v) for k, v in read_entries(self.build(data).read_bytes()).items()}
        prefix = "points.0.frames.0."
        self.check_rejected(self.variants("gray_response", prefix + "max_adjacent_row_jump_y", 0), "row")
        self.check_rejected(self.variants("gray_response", prefix + "std_y", 0), "std_y")
        self.docs["gray_response.json"]["points"][0]["frames"][0]["max_adjacent_row_jump_y"] = 0
        self.check_rejected(self.variants("gray_response", prefix + "row_mean_range_y", 0), "row_mean_range_y")
        data = gray_session([0, 255], repeats=3, clip=True)
        self.docs = {k: json.loads(v) for k, v in read_entries(self.build(data).read_bytes()).items()}
        for i, key in enumerate(("zero_fraction", "full_scale_fraction")):
            self.check_rejected(self.variants("gray_response", f"points.{i}.frames.0.{key}", .5), key)

    def test_wait_bounds_do_not_prove_an_impossible_submit_time(self):
        data = gray_session([127], callbacks=True)
        timing = dict(clock_domain_relation_verified=True, method="synthetic clock")
        path = self.build(data, measurement_doc(timing=timing))
        self.docs = {k: json.loads(v) for k, v in read_entries(path.read_bytes()).items()}
        kind, stamp = "display_exposure_timing", "attempts.0.frames.0.sensor_timestamp_ns"
        self.check_rejected(self.variants(kind, stamp, "0"), "exposure_after_request_submit")
        self.check_rejected(self.variants(kind, "recipe_wait_strategy.timeout_ns", "-9"), "timeout_ns")
        # 若发出缓冲区的时刻恰为 0，等待时长可以等于曝光时间戳。
        legal = self.variants(kind, stamp, "20000000")
        cal.open_profile(_write(_zip(legal), self.tmp / "equal.zip"))

    def test_frame_bounds_and_pattern_cycle(self):
        data = gray_session([0, 32, 64, 128, 192, 255], repeats=3, callbacks=True)
        self.docs = {k: json.loads(v) for k, v in read_entries(self.build(data).read_bytes()).items()}
        for key, value in (("attempts.0.capture_status", "aborted"), ("repeats", 999), ("repeats", 1),
                           ("attempts.0.frames.1.frame_duration_ns", "-9")):
            with self.subTest(key=key, value=value):
                self.check_rejected(self.variants("display_exposure_timing", key, value), "display_exposure_timing")
        for key, value in (("frames.0.max_y", 5), ("frames.0.min_y", -1), ("min_y", 0),
                           ("frames.0.max_jump_row_px", 9), ("frames.0.full_scale_fraction", 0.9),
                           ("frames.0.std_y", 190), ("frames.0.max_block_spread_y", 13),
                           ("frames.0.block_means_y_2x2", [[1, 1], [1, 1]]),
                           ("frames.0.max_adjacent_row_jump_y", -1), ("repeat_std_y", 30),
                           ("max_full_scale_fraction", 0.5), ("pooled_std_y", .8)):
            with self.subTest(key=key):
                self.check_rejected(self.variants("gray_response", "points.0." + key, value), "gray_response")
        self.check_rejected(self.variants("gray_response", "saturation.black_zero_fraction", .9), "saturation")

    def test_attempt_and_session_time_claims_have_frame_evidence(self):
        data = gray_session([0, 32, 64, 128, 192, 255], repeats=3, callbacks=True)
        self.docs = {k: json.loads(v) for k, v in read_entries(self.build(data).read_bytes()).items()}
        for field, value in (
            ("attempts.0.timestamp_sources", ["UNKNOWN"]), ("attempts.0.callback_wait_ns.min", 999999999),
            ("attempts.0.frames.1.sensor_timestamp_ns", "0"), ("attempts.0.frame_interval_ns.median", 1),
            ("attempts.0.frames.0.frame_index", 100), ("attempts.0.frame_interval_ns.max", 5),
            ("attempts.0.frames.1.exposure_after_request_submit", True),
            ("exposure_after_request_submit", True), ("callback_wait_meets_recipe_min_gap", True),
            ("exposure_known", False),
        ):
            with self.subTest(field=field):
                self.check_rejected(self.variants("display_exposure_timing", field, value), "display_exposure_timing")
        for key in ("frames_checked", "fields.focus_distance_diopters.missing_frames"):
            self.check_rejected(self.variants("index", "applicable_conditions.observed_camera." + key, 999),
                                "observed_camera")

    def test_extrinsic_size_uses_the_original_measurement_tolerance(self):
        extra = {"screen_extrinsics": geometry_bytes("screen_extrinsics", source={"session_id": "other"})}
        index, files = cal.build_profile(self.package, measurement_doc(), extra)
        self.docs = {k: json.loads(v) for k, v in files.items()}
        self.docs["index.json"] = index
        for field in ("width_m", "height_m"):
            with self.subTest(field=field):
                self.check_rejected(self.variants("screen_extrinsics", field, .9), field)
        allowed = self.variants("screen_extrinsics", "width_m", .2005)
        cal.open_profile(_write(_zip(allowed), self.tmp / "within.zip"))

    def test_legacy_structure_does_not_imply_verified_analysis(self):
        files = {k.removeprefix("calibration/"): v for k, v in read_entries(fixture_bytes()).items()
                 if k.startswith("calibration/")}
        legacy = json.loads(files["response.json"])
        legacy.update(roi={}, distinct_levels=1, levels=[127], black_level_y=0, white_level_y=700,
                      gamma_fit={"gamma": -5, "rms_residual_y": 0})
        files["response.json"] = _dumps(legacy)
        profile = cal.open_profile(_write(_zip(files), self.tmp / "legacy.zip"))
        lines = "\n".join(cal.summarize(profile))
        self.assertIn("来源未核对", lines)
        self.assertNotIn("γ=", lines)
        self.assertNotIn("白 700", lines)
        self.assertNotIn("残差来自", lines)

    def test_check_both_length_and_uncertainty_per_pixel(self):
        mapping = self.docs["screen_mapping.json"]
        for axis, expected, error in (("x", 156.25, .78125), ("y", 168.75, 1.25)):
            self.assertAlmostEqual(mapping[f"m_per_px_{axis}"] * 1e6, expected)
            self.assertAlmostEqual(mapping[f"uncertainty_m_per_px_{axis}"] * 1e6, error)
        for path, value in (
            ("m_per_px_x", .0009), ("m_per_px_y", False), ("uncertainty_m_per_px_y", .000002),
            ("uncertainty_m_per_px_x", -1), ("effective_luminous_width_m.error_estimate_m", .002),
            ("surface_height_px", 1280), ("surface_height_px", "800"), ("surface_width_px", 0),
            ("effective_luminous_height_m.value", .136), ("effective_luminous_height_m.tool", " "),
            ("rotation_at_measurement_deg", 90), ("rotation_at_capture_deg", False),
        ):
            with self.subTest(path=path):
                self.check_rejected(self.variants("screen_mapping", path, value), "screen_mapping.json")
        self.assertIsNone(mapping["rotation_at_measurement_deg"])

    def test_valid_partial_and_full_profiles_and_new_session(self):
        for kinds in ((), ("camera_intrinsics",), ("screen_extrinsics",), tuple(cal.GEOMETRY_FILES)):
            with self.subTest(kinds=kinds):
                extra = {k: geometry_bytes(k, source={"session_id": "other"}) for k in kinds}
                index, files = cal.build_profile(self.package, measurement_doc(), extra)
                index["items"].reverse()
                index["applicable_conditions"]["missing_kinds"].reverse()
                saved = cal.write_profile_zip(self.tmp / "profile.zip", index, files)
                checked = cal.open_profile(saved)
                embedded = _write(with_calibration(read_entries(saved.read_bytes())), self.tmp / "next.zip")
                self.assertNotEqual(SessionPackage.open(embedded).session_id, self.package.session_id)
                lines = "\n".join(cal.summarize(checked))
                self.assertIn(self.package.session_id, lines)
                self.assertIn("仅诊断", lines)
                self.assertIn("至少 6 级", lines)
                self.assertIn("仅检查数据包无需重采", lines)
                self.assertEqual("缺项: 无" in lines, len(kinds) == 2)

    def test_check_names_the_extent_of_the_configuration_comparison(self):
        saved = self.build(fixture_bytes())
        only = run_cli("check-calibration", str(saved))
        self.assertEqual(only.returncode, 0, only.stderr)
        self.assertIn("未提供目标配置", only.stdout)
        target = self.package.device["device_config_hash"]
        bound = run_cli("check-calibration", str(saved), "--device-config-hash", target)
        self.assertEqual(bound.returncode, 0, bound.stderr)
        self.assertIn("与本次提供的设备配置一致", bound.stdout)
        self.assertNotIn("未提供目标配置", bound.stdout)

    def test_cli_rejects_inconsistent_scale_before_showing_success_or_replacing_archive(self):
        files = self.variants("screen_mapping", "m_per_px_x", .0009)
        broken = _write(_zip(files), self.tmp / "broken.zip")
        result = run_cli("check-calibration", str(broken))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("m_per_px_x", result.stderr)
        self.assertNotIn("通过", result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        archive = self.build(fixture_bytes())
        previous = archive.read_bytes()
        with self.assertRaisesRegex(ContractError, "m_per_px_x"):
            cal.write_profile_zip(archive, json.loads(files.pop("index.json")), files)
        self.assertEqual(archive.read_bytes(), previous)
