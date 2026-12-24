"""PR-06 / H05：PC 标定档生成（mirror_core.calibration）与 CLI 失败路径测试。"""

from __future__ import annotations

import copy
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from mirror_core import calibration as cal
from mirror_core import sample
from mirror_core.canonical import canonical_sha256, hash_object_excluding, sha256_hex
from mirror_core.contracts import ContractError
from mirror_core.session import SessionPackage

from .util import FIXTURE, fixture_bytes, read_entries

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_DIR = f"patches/{sample.PATCH_ID}/attempts/{sample.ATTEMPT_ID}"


def _dumps(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"


def _write(data: bytes, path: Path) -> Path:
    path.write_bytes(data)
    return path


def measurement_doc(provenance="synthetic", **overrides) -> dict:
    doc = {
        "schema_version": "1.0.0",
        "provenance": provenance,
        "calibration_id": "cal-synthetic-0001",
        "operator": "测试操作者",
        "created_utc": "2026-12-01T08:00:00Z",
        "roi_px": {"x0": 16, "y0": 12, "x1": 48, "y1": 36},
        "screen": {
            "effective_luminous": {
                "width_m": {"measured": {"value": 0.2, "tool": "钢直尺", "resolution_m": 0.0005, "error_estimate_m": 0.001}},
                "height_m": {"measured": {"value": 0.135, "tool": "钢直尺", "resolution_m": 0.0005, "error_estimate_m": 0.001}},
            }
        },
        "timing": {"clock_domain_relation_verified": False},
    }
    doc.update(overrides)
    return doc


def _render_solid(level: int, gamma: float, clip: bool) -> bytes:
    w, h = sample.FRAME_W, sample.FRAME_H
    if clip and level in (0, 255):
        return bytes([level]) * (w * h)
    pixels = bytearray(w * h)
    base = round(16 + 219 * (level / 255.0) ** gamma)
    for y in range(h):
        for x in range(w):
            pixels[y * w + x] = max(0, min(255, base + ((x + y) % 3) - 1))
    return bytes(pixels)


def gray_session(levels, *, gamma=2.2, repeats=1, clip=False, fringes=False, callbacks=False) -> bytes:
    """在范例包基础上构造只含指定灰阶（可附条纹/掩膜）的合成会话（帧数不超过范例包）。"""
    entries = read_entries(fixture_bytes())
    recipe = json.loads(entries["recipe.json"])
    fixture_patterns = {p["pattern_id"]: p for p in recipe["patterns"]}
    patterns = []
    order = 1
    if fringes:
        for p in recipe["patterns"]:
            if p["kind"] != "gray":
                patterns.append(dict(p, display_order=order))
                order += 1
    for level in levels:
        solid = {"pattern_id": f"gray-{level:03d}", "kind": "black" if level == 0 else "white" if level == 255 else "gray", "display_order": order}
        if solid["kind"] == "gray":
            solid["level"] = level
        patterns.append(solid)
        order += 1
    sequence = sorted(patterns, key=lambda p: p["display_order"]) * repeats
    recipe["patterns"] = patterns
    recipe["repeats"] = repeats
    recipe.pop("recipe_hash")
    recipe["recipe_hash"] = hash_object_excluding(recipe, "recipe_hash")
    changes = {"recipe.json": _dumps(recipe)}
    frames = []
    for i, pattern in enumerate(sequence):
        name = f"frames/{i:04d}.bin"
        if pattern["kind"] in ("black", "white", "gray"):
            level = 0 if pattern["kind"] == "black" else 255 if pattern["kind"] == "white" else pattern["level"]
            data = _render_solid(level, gamma, clip)
        else:
            data = sample._frame_bytes(fixture_patterns[pattern["pattern_id"]])
        changes[f"{BASE_DIR}/{name}"] = data
        record = {
            "frame_index": i,
            "pattern_id": pattern["pattern_id"],
            "file": name,
            "format": "raw8",
            "width_px": sample.FRAME_W,
            "height_px": sample.FRAME_H,
            "sensor_timestamp_ns": str(sample.BASE_TIMESTAMP_NS + i * sample.FRAME_GAP_NS),
            "exposure_time_ns": str(sample.EXPOSURE_NS),
            "timestamp_source": "REALTIME",
            "capture_result": {"sensor_sensitivity_iso": 100, "ae_state": "LOCKED"},
        }
        if callbacks:
            ts = sample.BASE_TIMESTAMP_NS + i * sample.FRAME_GAP_NS
            post = ts + 40_000_000 if callbacks == "late" else ts - 40_000_000
            record["surface_buffer_post_elapsed_realtime_ns"] = str(post)
            record["request_submit_elapsed_realtime_ns"] = str(post + 20_000_000)
        frames.append(record)
    existing = [n for n in entries if n.startswith(f"{BASE_DIR}/frames/")]
    for name in existing[len(sequence):]:
        changes[name] = None
    attempt = json.loads(entries[f"{BASE_DIR}/attempt.json"])
    attempt["expected_frames"] = [f["pattern_id"] for f in frames]
    attempt["frames"] = frames
    attempt["recipe_hash"] = recipe["recipe_hash"]
    changes[f"{BASE_DIR}/attempt.json"] = _dumps(attempt)
    observations = json.loads(entries[f"{BASE_DIR}/observations.json"])
    observations["imu"]["segments"][0]["t_end_ns"] = str(sample.BASE_TIMESTAMP_NS + len(frames) * sample.FRAME_GAP_NS)
    changes[f"{BASE_DIR}/observations.json"] = _dumps(observations)
    return _rewrite_full(fixture_bytes(), changes, session_patch=lambda s: s["recipe"].update(recipe_hash=recipe["recipe_hash"]))


def _rewrite_full(data: bytes, changes: dict[str, bytes | None], *, session_patch=None) -> bytes:
    """替换/删除条目，并按包内全部文件重建 session.json 清单（支持新增帧）。"""
    entries = read_entries(data)
    for name, content in changes.items():
        if content is None:
            entries.pop(name, None)
        else:
            entries[name] = content
    session = json.loads(entries["session.json"])
    if session_patch:
        session_patch(session)
    session["files"] = [
        {"path": name, "sha256": sha256_hex(content), "size_bytes": len(content)}
        for name, content in sorted(entries.items())
        if name != "session.json"
    ]
    entries["session.json"] = _dumps(session)
    return _zip(entries)


def device_provenance(data: bytes) -> bytes:
    """用纯合成帧模拟设备格式的无档诊断包。单改顶层来源另有拒绝测试。"""
    entries = read_entries(data)
    device = json.loads(entries["device.json"])
    recipe = json.loads(entries["recipe.json"])
    attempt = json.loads(entries[f"{BASE_DIR}/attempt.json"])
    device["provenance"] = "device"
    recipe.update(provenance="device", applicable_calibration_id=None)
    recipe["recipe_hash"] = hash_object_excluding(recipe, "recipe_hash")
    attempt.update(calibration_id=None, recipe_hash=recipe["recipe_hash"])

    def patch(session):
        session.update(provenance="device", support_status="diagnostic", layout={"present": False},
                       calibration={"present": False, "calibration_id": None})
        session["recipe"]["recipe_hash"] = recipe["recipe_hash"]

    changes = {name: None for name in entries if name.startswith("calibration/")}
    changes.update({"device.json": _dumps(device), "recipe.json": _dumps(recipe),
                    f"{BASE_DIR}/attempt.json": _dumps(attempt), "layout.json": None})
    return _rewrite_full(data, changes, session_patch=patch)


def geometry_bytes(kind, *, provenance="synthetic", status="synthetic", device_hash=None, image_size=None, width_m=0.2, height_m=0.135, **extra) -> bytes:
    session = SessionPackage.open(FIXTURE)
    stream = session.device["camera"]["stream"]
    doc = {
        "schema_version": "1.0.0",
        "device_config_hash": device_hash or session.device["device_config_hash"],
        "provenance": provenance,
        "status": status,
        "image_size_px": image_size or [stream["width_px"], stream["height_px"]],
        "max_pose_rms_px": 0.05,
        "kind": kind,
    }
    if kind == "camera_intrinsics":
        doc.update(
            {
                "camera_matrix_px": [[500.0, 0.0, 32.0], [0.0, 500.0, 24.0], [0.0, 0.0, 1.0]],
                "pixel_origin": "top_left_pixel_corner",
                "distortion_model": "brown_conrady",
                "distortion_order": ["k1", "k2", "p1", "p2", "k3"],
                "distortion_coefficients": [-0.1, 0.04, 0.002, -0.003, 0.0],
                "fixed_zero": ["k3", "skew"],
                "board_source": "synthetic/measured-grid",
                "views": [
                    {"pose_id": f"board-{i}", "source": f"synthetic/board/{i}/Y", "split": "fit" if i < 3 else "holdout", "rms_px": 0.001 * (i + 1)}
                    for i in range(4)
                ],
                "observability_ratio": 0.5,
            }
        )
    else:
        doc.update(
            {
                "T_C_D": {
                    "from_frame": "D",
                    "to_frame": "C",
                    "convention": "T_A_B",
                    "rotation": [[-1.0, 0.0, 0.0], [0.0, -1.0, 0.0], [0.0, 0.0, 1.0]],
                    "translation_m": [0.013, 0.073, -0.003],
                },
                "screen_axes": "center; x right, y up, z toward viewer",
                "width_m": width_m,
                "height_m": height_m,
                "display_measurement_source": "synthetic/emitting-area",
                "views": [
                    {
                        "pose_id": f"mirror-{i}",
                        "source": f"synthetic/mirror/{i}/Y",
                        "split": "fit" if i < 3 else "holdout",
                        "rms_px": 0.002 * (i + 1),
                        "reference_plane": {"source": f"synthetic/metrology/plane-{i}", "unit_normal_C": [0.0, 0.0, 1.0], "offset_m": 0.44 + 0.02 * i},
                    }
                    for i in range(4)
                ],
                "independent_center_distance": {"source": "synthetic/baseline", "distance_m": 0.0742, "tolerance_m": 0.0002},
                "center_distance_error_m": abs(math.hypot(0.013, 0.073, -0.003) - 0.0742),
            }
        )
    doc.update(extra)
    return _dumps(doc)


class TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def build(self, session: bytes, measurement=None, geometry=None, name="cal.zip", roi_override=None) -> Path:
        session_path = _write(session, self.tmp / "session.zip")
        package = SessionPackage.open(session_path)
        index, files = cal.build_profile(package, measurement or measurement_doc(), geometry, roi_override=roi_override)
        return cal.write_profile_zip(self.tmp / name, index, files)


class BuildProfileTests(TempCase):
    def test_flat_zip_binds_existing_device_hash_and_is_synthetic_only(self):
        path = self.build(fixture_bytes())
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            self.assertEqual(names[0], "index.json")
            self.assertFalse(any("/" in n for n in names), names)
            entries = {n: zf.read(n) for n in names}
        index = json.loads(entries["index.json"])
        fixture = SessionPackage.open(FIXTURE)
        self.assertEqual(index["applicable_conditions"]["device_config_hash"], fixture.device["device_config_hash"])
        self.assertEqual(index["schema_version"], "1.0.0")
        self.assertEqual(index["provenance"], "synthetic")
        self.assertFalse(index["applicable_conditions"]["quantitative_ready"])
        self.assertEqual(index["applicable_conditions"]["missing_kinds"], ["camera_intrinsics", "screen_extrinsics"])
        self.assertEqual({i["kind"] for i in index["items"]}, {"screen_mapping", "gray_response", "display_exposure_timing"})
        self.assertTrue(all(i["status"] == "synthetic" for i in index["items"]))
        for item in index["items"]:
            doc = json.loads(entries[item["file"]])
            self.assertEqual(doc["status"], "synthetic")
            self.assertEqual(doc["device_config_hash"], fixture.device["device_config_hash"])
            self.assertFalse(doc["qualification"]["validated"])
            self.assertEqual(doc["source"]["session_id"], fixture.session_id)
            self.assertNotIn("session_zip_sha256", doc["source"])
            self.assertNotIn("sha256", item)
        source_device = index["applicable_conditions"]["source_device"]
        for key in ("device_id", "model", "android"):
            self.assertEqual(source_device[key], fixture.device[key])
        try:
            import jsonschema
        except ImportError:
            jsonschema = None
        if jsonschema is not None:
            schema = json.loads((REPO_ROOT / "schemas/session/calibration-index.schema.json").read_text(encoding="utf-8"))
            jsonschema.validate(index, schema)

    def test_three_level_diagnostic_does_not_claim_gamma_or_stability(self):
        session = gray_session([0, 128, 255], fringes=True, callbacks=True)
        path = self.build(session)
        profile = cal.open_profile(path)
        entries = profile["entries"]
        gray = json.loads(entries["gray_response.json"])
        self.assertEqual(gray["levels"], [0, 128, 255])
        self.assertEqual(gray["distinct_levels"], 3)
        self.assertIsNone(gray["gamma_fit"])
        self.assertFalse(gray["usable_for_quantitative_phase"])
        self.assertTrue(any("不足 6 级" in r for r in gray["qualification"]["reasons"]))
        self.assertTrue(any("只有 1 帧" in r for r in gray["qualification"]["reasons"]))
        self.assertAlmostEqual(gray["black_level_y"], 15, delta=1.5)
        self.assertAlmostEqual(gray["white_level_y"], 235, delta=1.5)
        timing = json.loads(entries["display_exposure_timing.json"])
        self.assertEqual(timing["display_stable_during_exposure"], "unknown")
        self.assertFalse(timing["clock_domain_relation_verified"])
        self.assertIsNone(timing["exposure_after_request_submit"])
        self.assertEqual(timing["callback_wait_ns"], {"min": 20_000_000, "max": 20_000_000})
        self.assertTrue(timing["callback_wait_meets_recipe_min_gap"] is False)  # 20 ms < 配方 min_gap 80 ms
        self.assertTrue(any("未被遵守" in r for r in timing["qualification"]["reasons"]))
        self.assertTrue(any("未验证两域映射" in r for r in timing["qualification"]["reasons"]))
        mapping = json.loads(entries["screen_mapping.json"])
        self.assertAlmostEqual(mapping["m_per_px_x"], 0.2 / 1280)
        self.assertAlmostEqual(mapping["uncertainty_m_per_px_y"], 0.001 / 800)

    def test_gamma_fit_requires_six_levels_and_stays_preliminary(self):
        levels = [0, 32, 64, 96, 128, 160, 192, 224, 255]
        session = gray_session(levels, gamma=2.2, repeats=2)
        path = self.build(session)
        gray = json.loads(cal.open_profile(path)["entries"]["gray_response.json"])
        self.assertEqual(gray["distinct_levels"], 9)
        self.assertIsNotNone(gray["gamma_fit"])
        self.assertAlmostEqual(gray["gamma_fit"]["gamma"], 2.2, delta=0.03)
        self.assertLess(gray["gamma_fit"]["rms_residual_y"], 1.0)
        self.assertTrue(all(p["repeat_std_y"] == 0 for p in gray["points"]))
        self.assertFalse(gray["qualification"]["validated"])
        self.assertTrue(any("无留出检查" in r for r in gray["qualification"]["reasons"]))
        self.assertEqual(json.loads(cal.open_profile(path)["entries"]["gray_response.json"])["status"], "synthetic")

    def test_device_provenance_session_yields_preliminary_items(self):
        session = device_provenance(gray_session([0, 128, 255], fringes=True))
        path = self.build(session, measurement_doc("device"))
        profile = cal.open_profile(path, device_config_hash=SessionPackage.open(FIXTURE).device["device_config_hash"])
        self.assertEqual(profile["index"]["provenance"], "device")
        self.assertTrue(all(s == "preliminary" for s in profile["statuses"].values()))

    def test_reproducible_bytes_and_session_embedding(self):
        first = self.build(fixture_bytes(), name="a.zip")
        second = self.build(fixture_bytes(), name="b.zip")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        # 平铺条目整体放入 calibration/ 后应能被 1.0 会话校验器读取
        entries = read_entries(fixture_bytes())
        changes = {n: None for n in entries if n.startswith("calibration/")}
        for name, data in read_entries(first.read_bytes()).items():
            changes[f"calibration/{name}"] = data
        SessionPackage.open(_write(_rewrite_full(fixture_bytes(), changes), self.tmp / "embedded.zip"))

    def test_default_roi_and_clip_warning(self):
        doc = measurement_doc()
        doc.pop("roi_px")
        session = gray_session([0, 255], clip=True)
        path = self.build(session, doc)
        gray = json.loads(cal.open_profile(path)["entries"]["gray_response.json"])
        self.assertTrue(gray["roi"]["source"].startswith("default_center_half"))
        self.assertEqual(gray["saturation"], {"black_zero_fraction": 1.0, "white_full_scale_fraction": 1.0})
        self.assertTrue(any("白端可能截止" in r for r in gray["qualification"]["reasons"]))
        self.assertTrue(any("操作者未指定" in r for r in gray["qualification"]["reasons"]))


class GeometryImportTests(TempCase):
    def test_geometry_items_are_forwarded_verbatim_with_real_fields(self):
        intr = geometry_bytes("camera_intrinsics")
        ext = geometry_bytes("screen_extrinsics")
        path = self.build(fixture_bytes(), geometry={"camera_intrinsics": intr, "screen_extrinsics": ext})
        profile = cal.open_profile(path)
        self.assertEqual(profile["entries"]["camera_intrinsics.json"], intr)
        self.assertEqual(profile["entries"]["screen_extrinsics.json"], ext)
        self.assertEqual(profile["statuses"]["screen_extrinsics"], "synthetic")
        self.assertEqual(profile["index"]["applicable_conditions"]["missing_kinds"], [])
        self.assertFalse(profile["index"]["applicable_conditions"]["quantitative_ready"])
        summary = cal.geometry_summary(ext)
        self.assertIsNone(summary["parameter_uncertainty"])
        self.assertEqual(summary["views"]["holdout_count"], 1)
        self.assertEqual(summary["views"]["fit_count"], 3)
        self.assertEqual(summary["views"]["max_rms_px_holdout"], 0.008)
        self.assertEqual(summary["views"]["holdout_pose_ids"], ["mirror-3"])
        self.assertEqual((summary["provenance"], summary["status"]), ("synthetic", "synthetic"))
        self.assertEqual((summary["screen"]["T_C_D"]["from_frame"], summary["screen"]["T_C_D"]["to_frame"]), ("D", "C"))
        self.assertAlmostEqual(summary["screen"]["translation_norm_m"], math.sqrt(0.013**2 + 0.073**2 + 0.003**2))
        camera = cal.geometry_summary(intr)["camera"]
        self.assertEqual((camera["fx"], camera["fy"], camera["cx"], camera["cy"]), (500.0, 500.0, 32.0, 24.0))
        self.assertEqual(camera["distortion_coefficients"]["k3"], 0.0)
        lines = "\n".join(cal.summarize(profile))
        self.assertIn("参数不确定度未知（旧几何条目未记录）", lines)
        self.assertIn("几何条目 screen_extrinsics: status=synthetic，图像 64×48 px，视图 fit 3 / holdout 1，留出最大 RMS 0.0080 px（上限 0.05）", lines)
        self.assertIn("K fx=500.0 fy=500.0 cx=32.0 cy=24.0 px，brown_conrady", lines)
        self.assertIn("安卓不可导入：provenance=synthetic", lines)

    def test_geometry_item_rejections(self):
        package = SessionPackage.open(FIXTURE)
        measurement = cal.parse_measurement(measurement_doc())
        path = self.tmp / "item.json"

        def mutated(kind, change, **kw):
            doc = json.loads(geometry_bytes(kind, **kw))
            change(doc)
            return _dumps(doc)

        def drop(key):
            return lambda doc: doc.pop(key)

        cases = {  # label: (bytes, 期望错误片段, 以哪种 kind 加载)
            "validated": (geometry_bytes("camera_intrinsics", status="validated"), "validated", "camera_intrinsics"),
            "preliminary-in-synthetic": (geometry_bytes("camera_intrinsics", status="preliminary"), "preliminary", "camera_intrinsics"),
            "provenance": (geometry_bytes("camera_intrinsics", provenance="device"), "provenance", "camera_intrinsics"),
            "hash": (geometry_bytes("camera_intrinsics", device_hash="0" * 64), "device_config_hash", "camera_intrinsics"),
            "kind": (geometry_bytes("screen_extrinsics"), "kind=", "camera_intrinsics"),
            "no-hash": (_dumps({"schema_version": "1.0.0", "kind": "camera_intrinsics", "provenance": "synthetic", "status": "synthetic"}), "device_config_hash", "camera_intrinsics"),
            "no-kind": (mutated("camera_intrinsics", drop("kind")), "kind", "camera_intrinsics"),
            "no-schema": (mutated("camera_intrinsics", drop("schema_version")), "schema_version", "camera_intrinsics"),
            "resolution": (mutated("camera_intrinsics", lambda d: d.update(image_size_px=[1280, 960])), "image_size_px", "camera_intrinsics"),
            "no-holdout": (mutated("camera_intrinsics", lambda d: d["views"][-1].update(split="fit")), "split=['holdout']", "camera_intrinsics"),
            "rms-over-limit": (mutated("camera_intrinsics", lambda d: d["views"][0].update(rms_px=0.5)), "rms_px=0.5", "camera_intrinsics"),
            "no-views": (mutated("camera_intrinsics", drop("views")), "views", "camera_intrinsics"),
            "bad-k": (mutated("camera_intrinsics", lambda d: d["camera_matrix_px"][0].__setitem__(0, -500.0)), "fx=-500", "camera_intrinsics"),
            "principal-point": (mutated("camera_intrinsics", lambda d: d["camera_matrix_px"][0].__setitem__(2, 900.0)), "主点", "camera_intrinsics"),
            "k3-not-zero": (mutated("camera_intrinsics", lambda d: d["distortion_coefficients"].__setitem__(4, 0.1)), "k3=0", "camera_intrinsics"),
            "coeff-count": (mutated("camera_intrinsics", lambda d: d["distortion_coefficients"].pop()), "一一对应", "camera_intrinsics"),
            "pixel-origin": (mutated("camera_intrinsics", lambda d: d.update(pixel_origin="center")), "pixel_origin", "camera_intrinsics"),
            "frames": (mutated("screen_extrinsics", lambda d: d["T_C_D"].update(from_frame="C", to_frame="D")), "from_frame=D", "screen_extrinsics"),
            "rotation": (mutated("screen_extrinsics", lambda d: d["T_C_D"].update(rotation=[[1.0, 0.1, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])), "正交", "screen_extrinsics"),
            "screen-size": (geometry_bytes("screen_extrinsics", width_m=0.216), "width_m=0.216", "screen_extrinsics"),
            "plane": (mutated("screen_extrinsics", lambda d: d["views"][0].pop("reference_plane")), "reference_plane", "screen_extrinsics"),
            "distance": (mutated("screen_extrinsics", lambda d: d.update(center_distance_error_m=0.001)), "超过容差", "screen_extrinsics"),
            "forged-distance": (mutated("screen_extrinsics", lambda d: d["T_C_D"].update(translation_m=[1, 0, 0])), "平移模", "screen_extrinsics"),
            "fit-count": (mutated("camera_intrinsics", lambda d: d["views"].pop(0)), "3 个独立", "camera_intrinsics"),
            "split-type": (mutated("camera_intrinsics", lambda d: d["views"][0].update(split=[])), "split=", "camera_intrinsics"),
        }
        for label, (data, needle, kind) in cases.items():
            with self.subTest(label):
                _write(data, path)
                with self.assertRaises(ContractError) as ctx:
                    cal.validate_geometry_doc(json.loads(cal.read_geometry_file(path)), kind, str(path), package, measurement)
                self.assertIn(needle, str(ctx.exception))
        # build_profile 的字节入口同样核对
        bad = json.loads(geometry_bytes("camera_intrinsics"))
        bad["views"] = []
        with self.assertRaisesRegex(ContractError, "views"):
            cal.build_profile(package, measurement_doc(), {"camera_intrinsics": _dumps(bad)})
        with self.assertRaises(ContractError):
            cal.build_profile(package, measurement_doc(), {"camera_pose": geometry_bytes("camera_intrinsics")})

    def test_device_geometry_for_device_session(self):
        session = device_provenance(gray_session([0, 128, 255], fringes=True))
        intr = geometry_bytes("camera_intrinsics", provenance="device", status="preliminary")
        ext = geometry_bytes("screen_extrinsics", provenance="device", status="preliminary")
        path = self.build(session, measurement_doc("device"), {"camera_intrinsics": intr, "screen_extrinsics": ext})
        profile = cal.open_profile(path)
        self.assertEqual(
            profile["statuses"],
            {"camera_intrinsics": "preliminary", "screen_extrinsics": "preliminary", "screen_mapping": "preliminary", "gray_response": "preliminary", "display_exposure_timing": "preliminary"},
        )
        self.assertTrue(cal.android_importability(profile)[0])
        # 真机会话配 synthetic 几何条目：来源隔离拒绝，不能把几何数据标成另一来源
        with self.assertRaisesRegex(ContractError, "来源隔离"):
            cal.build_profile(SessionPackage.open(_write(session, self.tmp / "s.zip")), measurement_doc("device"), {"camera_intrinsics": geometry_bytes("camera_intrinsics")})


class FailurePathTests(TempCase):
    def test_complete_session_and_indexed_attempt_required(self):
        self.assertIn("完整会话", self.build_expect(
            _rewrite_full(fixture_bytes(), {}, session_patch=lambda s: s.update(capture_status="aborted"))
        ))
        # 读包也会拦截索引冲突。独立覆盖已打开后的内存改动，确保标定前置检查不退化。
        package = SessionPackage.open(FIXTURE)
        package.session["patches"][0]["attempts"][0]["capture_status"] = "collecting"
        with self.assertRaisesRegex(ContractError, "完整会话"):
            cal.build_profile(package, measurement_doc())

    def test_calibration_rejects_reused_raw_path_or_non_increasing_sensor_time(self):
        session = gray_session([0, 128, 255])
        name = f"{BASE_DIR}/attempt.json"
        for fault, message in (("path", "重复引用原始文件"), ("equal", "必须严格递增"), ("reverse", "必须严格递增")):
            with self.subTest(fault=fault):
                attempt = json.loads(read_entries(session)[name])
                first, second, _ = attempt["frames"]
                if fault == "path":
                    second["file"] = first["file"]
                else:
                    second["sensor_timestamp_ns"] = str(int(first["sensor_timestamp_ns"]) - (fault == "reverse"))
                data = _rewrite_full(session, {name: _dumps(attempt)})
                path = _write(data, self.tmp / "conflict.zip")
                with self.assertRaisesRegex(ContractError, message):
                    SessionPackage.open(path)
                package = SessionPackage.open(_write(session, self.tmp / "source.zip"))
                package.attempts[0]["frames"] = attempt["frames"]
                with self.assertRaisesRegex(ContractError, message):
                    cal.build_profile(package, measurement_doc())

    def test_gamma_uses_recorded_device_and_camera_results(self):
        levels = [0, 32, 64, 128, 192, 255]
        package = SessionPackage.open(_write(gray_session(levels), self.tmp / "source.zip"))
        package.session["provenance"] = "device"
        package.recipe["camera"].update(mode="manual", ae_locked=True)
        config = package.device["device_config"]
        config.update(camera_request={"mode": "manual"}, display={"brightness_mode": "window_override", "brightness_value": 1.0})
        package.recipe["display"]["brightness_setting"] = 1.0
        for f in package.attempts[0]["frames"]:
            f["capture_result"] = {"sensitivity_iso": 100, "ae_mode": 0, "ae_state": 0}
        def gray():
            return cal.analyze_gray_response(package, None)
        self.assertEqual(gray()["gamma_fit"]["conditions"]["sensitivity_iso"], 100)
        first = package.attempts[0]["frames"][0]
        for obj, key, value in (
            (config["display"], "brightness_mode", "automatic"),
            (config["display"], "brightness_value", None),
            (package.recipe["camera"], "mode", "auto"),
            (first, "exposure_time_ns", "1"),
            (first["capture_result"], "ae_mode", 1),
            (first["capture_result"], "sensitivity_iso", 101),
            (first["capture_result"], "sensitivity_iso", None),
        ):
            with self.subTest(key=key, value=value), mock.patch.dict(obj, {key: value}):
                result = gray()
                self.assertIsNone(result["gamma_fit"])
                self.assertEqual(result["levels"], levels)

    def test_timing_requires_realtime_and_complete_callback_coverage(self):
        session = gray_session([0, 255], callbacks=True)
        package = SessionPackage.open(_write(session, self.tmp / "timing.zip"))
        package.recipe["wait_strategy"]["min_gap_ns"] = "1"
        measure = {"clock_domain_relation_verified": True, "method": "操作员说明"}
        frames = package.attempts[0]["frames"]
        frames[0]["timestamp_source"] = "UNKNOWN"
        timing = cal.analyze_timing(package, measure)
        self.assertFalse(timing["clock_domain_relation_verified"])
        self.assertIsNone(timing["exposure_after_request_submit"])
        self.assertIsNone(timing["attempts"][0]["frame_interval_ns"])
        frames[0]["timestamp_source"] = "REALTIME"
        del frames[0]["surface_buffer_post_elapsed_realtime_ns"]
        timing = cal.analyze_timing(package, measure)
        self.assertIsNone(timing["callback_wait_meets_recipe_min_gap"])
        self.assertIs(timing["exposure_after_request_submit"], True)
        del frames[1]["request_submit_elapsed_realtime_ns"]
        timing = cal.analyze_timing(package, measure)
        self.assertIsNone(timing["exposure_after_request_submit"])
        frames[0]["request_submit_elapsed_realtime_ns"] = str(int(frames[0]["sensor_timestamp_ns"]) + 1)
        frames[1]["timestamp_source"] = "UNKNOWN"
        timing = cal.analyze_timing(package, measure)
        self.assertIs(timing["exposure_after_request_submit"], False)
        self.assertIs(timing["attempts"][0]["frames"][0]["exposure_after_request_submit"], False)
        self.assertIsNone(timing["callback_wait_meets_recipe_min_gap"])
        self.assertEqual(timing["display_stable_during_exposure"], "unknown")

    def test_black_white_row_transition_is_traceable(self):
        session = gray_session([0, 255])
        pixels = bytes([200]) * (sample.FRAME_W * 24) + bytes([20]) * (sample.FRAME_W * (sample.FRAME_H - 24))
        session = _rewrite_full(session, {f"{BASE_DIR}/frames/0001.bin": pixels})
        entries = cal.open_profile(self.build(session))["entries"]
        row = json.loads(entries["gray_response.json"])["points"][1]["frames"][0]
        self.assertEqual((row["frame_index"], row["max_jump_row_px"], row["max_adjacent_row_jump_y"]), (1, 24, 180))

    def build_expect(self, session, measurement=None, **kw):
        session_path = _write(session, self.tmp / "session.zip")
        package = SessionPackage.open(session_path)
        with self.assertRaises(ContractError) as ctx:
            cal.build_profile(package, measurement if measurement is not None else measurement_doc(), **kw)
        return str(ctx.exception)

    def test_top_level_origin_cannot_relabel_synthetic_capture(self):
        data = _rewrite_full(fixture_bytes(), {}, session_patch=lambda s: s.update(provenance="device"))
        with self.assertRaisesRegex(ContractError, "device.json.*provenance.*重新导出"):
            SessionPackage.open(_write(data, self.tmp / "mixed.zip"))
        package = SessionPackage.open(FIXTURE)
        package.session["provenance"] = "device"
        with self.assertRaisesRegex(ContractError, "provenance"):
            cal.build_profile(package, measurement_doc("device"))

    def test_extreme_sensor_time_is_ordered_but_not_silently_truncated_for_calibration(self):
        data = gray_session([0, 128, 255])
        name = f"{BASE_DIR}/attempt.json"
        attempt = json.loads(read_entries(data)[name])
        for i, frame in enumerate(attempt["frames"]):
            frame["sensor_timestamp_ns"] = str(i + 1) + "0" * 5000
        source = _rewrite_full(data, {name: _dumps(attempt)})
        package = SessionPackage.open(_write(source, self.tmp / "source.zip"))
        self.assertEqual(package.attempts[0]["frames"][2]["sensor_timestamp_ns"], "3" + "0" * 5000)
        with self.assertRaisesRegex(ContractError, "attempt.json.*sensor_timestamp_ns.*重新导出") as error:
            cal.build_profile(package, measurement_doc())
        self.assertNotIn("set_int_max_str_digits", str(error.exception))

    def test_provenance_isolation(self):
        message = self.build_expect(fixture_bytes(), measurement_doc("device"))
        self.assertIn("来源隔离", message)
        message = self.build_expect(device_provenance(fixture_bytes()), measurement_doc("synthetic"))
        self.assertIn("来源隔离", message)

    def test_roi_bounds_and_minimum_size(self):
        doc = measurement_doc(roi_px={"x0": 0, "y0": 0, "x1": 64, "y1": 48})
        self.assertIn("超出帧", self.build_expect(fixture_bytes(), measurement_doc(roi_px={"x0": 60, "y0": 0, "x1": 70, "y1": 48})))
        self.assertIn("至少 8 像素", self.build_expect(fixture_bytes(), measurement_doc(roi_px={"x0": 0, "y0": 0, "x1": 4, "y1": 4})))
        self.assertIn("x0<x1", self.build_expect(fixture_bytes(), measurement_doc(roi_px={"x0": 40, "y0": 0, "x1": 10, "y1": 4})))
        self.assertIn("整数像素", self.build_expect(fixture_bytes(), measurement_doc(roi_px={"x0": 1.5, "y0": 0, "x1": 10, "y1": 4})))
        self.assertIn("超出帧", self.build_expect(fixture_bytes(), doc, roi_override={"x0": 0, "y0": 0, "x1": 100, "y1": 10}))
        self.assertEqual(doc["roi_px"], {"x0": 0, "y0": 0, "x1": 64, "y1": 48})

    def test_screen_measurement_required_with_uncertainty(self):
        doc = measurement_doc()
        del doc["screen"]
        self.assertIn("screen 实测记录", self.build_expect(fixture_bytes(), doc))
        doc = measurement_doc()
        doc["screen"]["effective_luminous"]["width_m"] = "unknown"
        self.assertIn("缺少实测值", self.build_expect(fixture_bytes(), doc))
        doc = measurement_doc()
        del doc["screen"]["effective_luminous"]["height_m"]["measured"]["error_estimate_m"]
        self.assertIn("缺少 error_estimate_m", self.build_expect(fixture_bytes(), doc))
        doc = measurement_doc()
        del doc["screen"]["effective_luminous"]["width_m"]["measured"]["tool"]
        self.assertIn("缺少 tool", self.build_expect(fixture_bytes(), doc))
        doc = measurement_doc()
        doc["screen"]["effective_luminous"]["width_m"]["measured"]["value"] = 0.216
        self.assertIn("配置冲突", self.build_expect(fixture_bytes(), doc))

    def test_rotation_and_operator_and_timing_rules(self):
        doc = measurement_doc()
        doc["screen"]["rotation_at_measurement_deg"] = 90
        self.assertIn("显示方向", self.build_expect(fixture_bytes(), doc))
        doc = measurement_doc(operator="")
        self.assertIn("operator", self.build_expect(fixture_bytes(), doc))
        doc = measurement_doc()
        doc["screen"]["rotation_at_measurement_deg"] = 45
        self.assertIn("0/90/180/270", self.build_expect(fixture_bytes(), doc))
        doc = measurement_doc(timing={"clock_domain_relation_verified": True})
        self.assertIn("timing.method", self.build_expect(fixture_bytes(), doc))
        doc = measurement_doc(timing={"clock_domain_relation_verified": "yes"})
        self.assertIn("布尔", self.build_expect(fixture_bytes(), doc))

    def test_verified_clock_domain_compares_submit_order(self):
        doc = measurement_doc(timing={"clock_domain_relation_verified": True, "method": "同时记录 elapsedRealtime 与 REALTIME 的 LED 闪烁"})
        session = gray_session([128], callbacks="late")
        path = self.build(session, doc)
        timing = json.loads(cal.open_profile(path)["entries"]["display_exposure_timing.json"])
        # 回调域提交时刻晚于传感器时间戳：按声明的方法比较得到 False，并被标记为不合格证据
        self.assertFalse(timing["exposure_after_request_submit"])
        self.assertTrue(any("曝光早于请求提交" in r for r in timing["qualification"]["reasons"]))
        self.assertEqual(timing["display_stable_during_exposure"], "unknown")

    def test_session_without_solid_frames_is_rejected(self):
        session = gray_session([], fringes=True)
        self.assertIn("没有黑/白/灰 solid 帧", self.build_expect(session))


    def test_cli_geometry_dir_import_and_rejections(self):
        session = _write(fixture_bytes(), self.tmp / "session.zip")
        measure = _write(_dumps(measurement_doc()), self.tmp / "measure.json")
        geo = self.tmp / "geometry"
        geo.mkdir()
        output = self.tmp / "c.zip"
        result = run_cli("calibrate", str(session), "--measurement", str(measure), "--output", str(output), "--geometry-dir", str(geo))
        self.assertEqual(result.returncode, 1)
        self.assertIn("缺少几何工具输出", result.stderr)
        self.assertFalse(output.exists())
        intr = geometry_bytes("camera_intrinsics")
        ext = geometry_bytes("screen_extrinsics")
        (geo / "camera_intrinsics.json").write_bytes(intr)
        (geo / "screen_extrinsics.json").write_bytes(ext)
        report = self.tmp / "report.json"
        result = run_cli(
            "calibrate", str(session), "--measurement", str(measure), "--output", str(output), "--geometry-dir", str(geo), "--report", str(report), "--require-geometry"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("缺项: 无", result.stdout)
        self.assertIn("几何条目 camera_intrinsics: status=synthetic，图像 64×48 px，视图 fit 3 / holdout 1，留出最大 RMS 0.0040 px", result.stdout)
        self.assertIn("几何条目 screen_extrinsics: status=synthetic，图像 64×48 px，视图 fit 3 / holdout 1", result.stdout)
        self.assertIn("安卓不可导入：provenance=synthetic", result.stdout)
        with zipfile.ZipFile(output) as zf:
            self.assertEqual(zf.read("camera_intrinsics.json"), intr)
            self.assertEqual(zf.read("screen_extrinsics.json"), ext)
        geometry = json.loads(report.read_text(encoding="utf-8"))["geometry"]
        self.assertEqual(geometry["screen_extrinsics"]["views"]["holdout_count"], 1)
        self.assertEqual(geometry["screen_extrinsics"]["views"]["max_rms_px_holdout"], 0.008)
        self.assertEqual((geometry["screen_extrinsics"]["provenance"], geometry["screen_extrinsics"]["status"]), ("synthetic", "synthetic"))
        self.assertEqual(geometry["camera_intrinsics"]["camera"]["fx"], 500.0)
        # validated 几何条目：拒绝下发，既有输出原样保留，目录内无半写的临时文件
        before = output.read_bytes()
        (geo / "camera_intrinsics.json").write_bytes(geometry_bytes("camera_intrinsics", status="validated"))
        result = run_cli("calibrate", str(session), "--measurement", str(measure), "--output", str(output), "--geometry-dir", str(geo))
        self.assertEqual(result.returncode, 1)
        self.assertIn("validated", result.stderr)
        self.assertEqual(output.read_bytes(), before)
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.endswith(".tmp")], [])
        result = run_cli(
            "calibrate", str(session), "--measurement", str(measure), "--output", str(output), "--camera-intrinsics", str(geo / "camera_intrinsics.json"), "--geometry-dir", str(geo)
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("不能与", result.stderr)
        result = run_cli(
            "calibrate",
            str(session),
            "--measurement",
            str(measure),
            "--output",
            str(output),
            "--screen-extrinsics",
            str(geo / "screen_extrinsics.json"),
            "--camera-intrinsics",
            str(geo / "screen_extrinsics.json"),
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("kind=", result.stderr)


class OpenProfileTests(TempCase):
    def test_tampered_profiles_are_rejected(self):
        good = read_entries(self.build(fixture_bytes()).read_bytes())
        index = json.loads(good["index.json"])
        cases = {
            "missing-item": {**good, "gray_response.json": None},
            "unregistered": {**good, "extra.json": _dumps({"x": 1})},
            "bad-hash": {**good, "index.json": _dumps({**index, "applicable_conditions": {"device_config_hash": "abc"}})},
            "bad-status": {**good, "index.json": _dumps({**index, "items": [{"kind": "gray_response", "status": "final", "file": "gray_response.json"}]})},
            "dup-kind": {**good, "index.json": _dumps({**index, "items": index["items"] + [{"kind": "gray_response", "status": "synthetic", "file": "gray_response.json"}]})},
            "unsafe-file": {**good, "index.json": _dumps({**index, "items": [{"kind": "gray_response", "status": "synthetic", "file": "../gray_response.json"}]})},
            "bad-json-item": {**good, "gray_response.json": b"{not json"},
            "array-item": {**good, "gray_response.json": b"[1, 2]"},
        }
        for label, changes in cases.items():
            with self.subTest(label):
                entries = {k: v for k, v in changes.items() if v is not None}
                path = _write(_zip(entries), self.tmp / f"{label}.zip")
                with self.assertRaises(ContractError):
                    cal.open_profile(path)

    def test_archive_limits_and_unsafe_entries(self):
        """与安卓导入器同限：条目数/单文件/总量上限、目录条目、不安全文件名、重名、损坏、条目正文与索引一致。"""
        good = list(read_entries(self.build(fixture_bytes()).read_bytes()).items())
        bomb = io.BytesIO()
        with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in good:
                zf.writestr(name, data)
            zf.writestr("big.json", b" " * (2 << 20))  # 声明 2 MiB：读取前即拒绝
        cases = {
            "too-many": _zip_raw(good + [(f"extra{i}.json", b"{}") for i in range(cal.MAX_ENTRIES)]),
            "oversized-index": _zip_raw([("index.json", b" " * (cal.MAX_ENTRY_BYTES + 1))] + good[1:]),
            "declared-bomb": bomb.getvalue(),
            "nested": _zip_raw(good + [("calibration/index.json", good[0][1])]),
            "parent": _zip_raw(good + [("../evil.json", b"{}")]),
            "leading-dot": _zip_raw(good + [(".hidden.json", b"{}")]),
            "newline": _zip_raw(good + [("a.json\n", b"{}")]),
            "backslash": _zip_raw(good + [("sub\\evil.json", b"{}")]),
            "directory": _zip_raw(good + [("calibration/", b"")]),
            "duplicate": _zip_raw(good + [("index.json", good[0][1])]),
            "not-zip": b"PK\x03\x04garbage" * 10,
            "truncated": good[0][1][:50],
        }
        needles = {
            "too-many": "条目数",
            "oversized-index": "单文件上限",
            "declared-bomb": "单文件上限",
            "nested": "安全文件名",
            "parent": "安全文件名",
            "leading-dot": "安全文件名",
            "newline": "安全文件名",
            "backslash": "安全文件名",
            "directory": "目录条目",
            "duplicate": "重名",
            "not-zip": "不是 ZIP 文件",
            "truncated": "不是 ZIP 文件",
        }
        for label, data in cases.items():
            with self.subTest(label):
                path = _write(data, self.tmp / f"{label}.zip")
                with self.assertRaises(ContractError) as ctx:
                    cal.open_profile(path)
                self.assertIn(needles[label], str(ctx.exception))
        # 不信任头部声明：有界读取在超出上限处拒绝
        with self.assertRaisesRegex(ContractError, "上限"):
            cal._read_bounded(io.BytesIO(b"x" * 100), 10, "test: entry")
        self.assertEqual(cal._read_bounded(io.BytesIO(b"x" * 10), 10, "test: entry"), b"x" * 10)

    def test_item_body_must_match_index(self):
        good = read_entries(self.build(fixture_bytes()).read_bytes())
        body = json.loads(good["gray_response.json"])
        cases = {
            "status": {**good, "gray_response.json": _dumps({**body, "status": "validated"})},
            "provenance": {**good, "gray_response.json": _dumps({**body, "provenance": "device"})},
            "kind": {**good, "gray_response.json": _dumps({**body, "kind": "screen_mapping"})},
            "body-config": {**good, "gray_response.json": _dumps({**body, "device_config_hash": "f" * 64})},
        }
        for label, entries in cases.items():
            with self.subTest(label):
                with self.assertRaisesRegex(ContractError, "不一致（档案损坏）"):
                    cal.open_profile(_write(_zip(entries), self.tmp / f"{label}.zip"))

    def test_legacy_1_0_calibration_content_is_accepted_with_boundary(self):
        """旧版 1.0 calibration/ 内容平铺后同样可核对；适用边界由 provenance/status 决定并明示。"""
        entries = read_entries(fixture_bytes())
        legacy = {n[len("calibration/") :]: d for n, d in entries.items() if n.startswith("calibration/")}
        path = _write(_zip(legacy), self.tmp / "legacy.zip")
        profile = cal.open_profile(path, device_config_hash=SessionPackage.open(FIXTURE).device["device_config_hash"])
        self.assertEqual(
            profile["statuses"],
            {"camera_intrinsics": "synthetic", "screen_mapping": "synthetic", "gray_response": "synthetic", "display_exposure_timing": "synthetic"},
        )
        lines = "\n".join(cal.summarize(profile))
        self.assertIn("缺项: 索引未声明 missing_kinds（1.0 旧版索引）", lines)
        self.assertIn("非几何工具输出，旧版条目", lines)
        self.assertIn("无 PR-06 分析字段", lines)
        self.assertIn("安卓不可导入：provenance=synthetic", lines)
        self.assertFalse(cal.android_importability(profile)[0])
        # 旧版 device/preliminary 档案：结构核对通过，安卓适用；含 validated 则明示不可导入
        old_index = json.loads(legacy["index.json"])
        old_index["provenance"] = "device"
        for item in old_index["items"]:
            item["status"] = "preliminary"
        legacy["index.json"] = _dumps(old_index)
        for name in ("camera_intrinsics.json", "screen_mapping.json", "response.json", "timing.json"):
            doc = json.loads(legacy[name])
            doc.update(provenance="device", status="preliminary")
            legacy[name] = _dumps(doc)
        profile = cal.open_profile(_write(_zip(legacy), self.tmp / "legacy_device.zip"))
        self.assertTrue(cal.android_importability(profile)[0])
        out_of_range = json.loads(legacy["index.json"])
        out_of_range["applicable_conditions"]["source_device"] = {
            "device_id": "android-test", "android": {"sdk_int": 2147483648},
        }
        for raw in (b"2147483648", b"2147483648e0"):
            with self.subTest(sdk=raw):
                invalid = _zip({**legacy, "index.json": _dumps(out_of_range).replace(b"2147483648", raw)})
                tested = cal.open_profile(_write(invalid, self.tmp / "invalid_sdk.zip"))
                self.assertFalse(cal.android_importability(tested)[0])
                self.assertIn("sdk_int", cal.summarize(tested)[-1])
        old_index["items"][0]["status"] = "validated"
        legacy["index.json"] = _dumps(old_index)
        legacy["camera_intrinsics.json"] = _dumps({**json.loads(legacy["camera_intrinsics.json"]), "status": "validated"})
        profile = cal.open_profile(_write(_zip(legacy), self.tmp / "legacy_validated.zip"))
        self.assertFalse(cal.android_importability(profile)[0])
        self.assertIn("validated 由 PR-12 授予", cal.android_importability(profile)[1])
        result = run_cli("check-calibration", str(self.tmp / "legacy_validated.zip"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("注意: 含 validated 条目", result.stdout)
        self.assertIn("安卓不可导入", result.stdout)

    def test_wrong_device_hash_is_reported(self):
        path = self.build(fixture_bytes())
        with self.assertRaises(ContractError) as ctx:
            cal.open_profile(path, device_config_hash="f" * 64)
        self.assertIn("不匹配", str(ctx.exception))
        self.assertTrue(cal.open_profile(path)["statuses"])

    def test_cli_roundtrip_and_failure_exit_codes(self):
        session = _write(fixture_bytes(), self.tmp / "session.zip")
        measure = _write(_dumps(measurement_doc()), self.tmp / "measure.json")
        output = self.tmp / "cal.zip"

        result = run_cli("calibrate", str(session), "--measurement", str(measure), "--output", str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("不授予定量检测资格", result.stdout)
        self.assertIn("缺项: camera_intrinsics, screen_extrinsics", result.stdout)
        self.assertIn("安卓不可导入：provenance=synthetic", result.stdout)
        result = run_cli("calibrate", str(session), "--measurement", str(measure), "--output", str(output), "--require-geometry")
        self.assertEqual(result.returncode, 1)
        self.assertIn("缺几何条目", result.stderr)
        result = run_cli("check-calibration", str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run_cli("check-calibration", str(output), "--device-config-hash", "0" * 64)
        self.assertEqual(result.returncode, 1)
        self.assertIn("不匹配", result.stderr)
        result = run_cli("check-calibration", str(self.tmp / "missing.zip"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("无法读取", result.stderr)
        # ROI 覆盖与错误格式
        result = run_cli("calibrate", str(session), "--measurement", str(measure), "--output", str(output), "--roi", "0,0,64,48")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ROI [0,64)×[0,48)", result.stdout)
        result = run_cli("calibrate", str(session), "--measurement", str(measure), "--output", str(output), "--roi", "0,0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--roi", result.stderr)
        result = run_cli("calibrate", str(session), "--measurement", str(_write(_dumps(measurement_doc("device")), self.tmp / "d.json")), "--output", str(output))
        self.assertEqual(result.returncode, 1)
        self.assertIn("来源隔离", result.stderr)


class WriteSafetyTests(TempCase):
    def test_unrepresentable_exposure_or_wait_never_publishes_a_profile(self):
        data = device_provenance(fixture_bytes())
        name = f"{BASE_DIR}/attempt.json"
        session = _write(data, self.tmp / "capture.zip")
        measure = _write(_dumps(measurement_doc("device")), self.tmp / "measurement.json")
        existing = self.tmp / "saved.zip"
        fresh = self.tmp / "new.zip"
        report = self.tmp / "report.json"

        def calibrate(path):
            return run_cli("calibrate", str(session), "--measurement", str(measure),
                           "--output", str(path), "--report", str(report))

        self.assertEqual(calibrate(existing).returncode, 0)
        previous, previous_report = existing.read_bytes(), report.read_bytes()
        huge = "1" + "0" * 399
        post = "surface_buffer_post_elapsed_realtime_ns"
        submit = "request_submit_elapsed_realtime_ns"
        for field, changes in (("exposure_time_ns", {"exposure_time_ns": huge}),
                               (post, {post: huge, submit: "3"}), (submit, {post: "2", submit: huge})):
            attempt = json.loads(read_entries(data)[name])
            attempt["frames"][2].update(changes)
            session.write_bytes(_rewrite_full(data, {name: _dumps(attempt)}))
            self.assertEqual(SessionPackage.open(session).total_frames, 18)
            for dest in (existing, fresh):
                with self.subTest(field=field, output=dest.name):
                    result = calibrate(dest)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(existing.read_bytes(), previous)
                    self.assertEqual(report.read_bytes(), previous_report)
                    self.assertFalse(fresh.exists())
                    self.assertIn(name, result.stderr)
                    self.assertIn("frames[2]", result.stderr)
                    self.assertIn(field, result.stderr)
                    self.assertIn("重新导出", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

    def test_solid_exposure_error_locates_the_attempt_and_frame(self):
        data = gray_session([0, 32, 64, 128, 192, 255])
        package = SessionPackage.open(_write(data, self.tmp / "gray.zip"))
        package.attempts[0]["frames"][4]["exposure_time_ns"] = "1" + "0" * 5000
        with self.assertRaisesRegex(ContractError, r"attempt.json.*frames\[4\].exposure_time_ns.*重新导出"):
            cal.analyze_gray_response(package, None)

    def test_unreadable_summary_is_rejected_before_replacing_a_valid_archive(self):
        package = SessionPackage.open(FIXTURE)
        index, files = cal.build_profile(package, measurement_doc())
        path = cal.write_profile_zip(self.tmp / "saved.zip", index, files)
        previous = path.read_bytes()
        body = json.loads(files["screen_mapping.json"])
        body["m_per_px_x"] = {}
        with self.assertRaisesRegex(ContractError, "screen_mapping.json"):
            cal.write_profile_zip(path, index, {**files, "screen_mapping.json": _dumps(body)})
        self.assertEqual(path.read_bytes(), previous)
        self.assertFalse(list(self.tmp.glob("*.tmp")))

    def test_cli_preflights_all_input_and_output_aliases(self):
        session = _write(fixture_bytes(), self.tmp / "session.zip")
        measure = _write(_dumps(measurement_doc()), self.tmp / "measure.json")
        geometry = _write(geometry_bytes("screen_extrinsics"), self.tmp / "ext.json")
        output = _write(b"existing output", self.tmp / "out.zip")
        args = ["calibrate", str(session), "--measurement", str(measure), "--screen-extrinsics", str(geometry)]
        for target, report in [(session, None), (measure, None), (geometry, None), (output, output),
                               (output, session), (output, measure), (output, geometry)]:
            with self.subTest(target=target, report=report):
                result = run_cli(*args, "--output", str(target), *(["--report", str(report)] if report else []))
                self.assertEqual(result.returncode, 1)
                self.assertIn("输出路径冲突", result.stderr)
                self.assertEqual(output.read_bytes(), b"existing output")
        for link in (os.link, os.symlink):
            with self.subTest(link=link.__name__):
                alias = self.tmp / link.__name__
                try:
                    link(geometry, alias)
                except OSError as exc:
                    if not isinstance(exc, PermissionError) and getattr(exc, "winerror", None) != 1314:
                        raise
                    self.skipTest(f"当前 Windows 权限不允许 {link.__name__}: {exc}")
                for target, report in ((alias, output), (output, alias)):
                    result = run_cli(*args, "--output", str(target), "--report", str(report))
                    self.assertIn("输出路径冲突", result.stderr)
                    self.assertEqual(result.returncode, 1)
                self.assertEqual(output.read_bytes(), b"existing output")
        self.assertEqual(session.read_bytes(), fixture_bytes())
        self.assertEqual(geometry.read_bytes(), geometry_bytes("screen_extrinsics"))
        self.assertEqual(measure.read_bytes(), _dumps(measurement_doc()))

    def test_cli_fails_cleanly_for_malformed_measurement_and_profile_summary(self):
        profile = self.build(fixture_bytes())
        session = self.tmp / "session.zip"
        measure = _write(_dumps({"schema_version": "1.0.0"}), self.tmp / "measurement.json")
        ext = _write(geometry_bytes("screen_extrinsics"), self.tmp / "ext.json")
        result = run_cli("calibrate", str(session), "--measurement", str(measure), "--output", str(profile), "--screen-extrinsics", str(ext))
        self.assertIn("measurement.json", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        entries = read_entries(profile.read_bytes())
        body = json.loads(entries["screen_mapping.json"])
        body["m_per_px_x"] = {}
        entries["screen_mapping.json"] = _dumps(body)
        result = run_cli("check-calibration", str(_write(_zip(entries), profile)))
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("通过", result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("screen_mapping.json", result.stderr)

    def test_failed_write_keeps_existing_output_and_leaves_no_partial_file(self):
        session = _write(fixture_bytes(), self.tmp / "session.zip")
        package = SessionPackage.open(session)
        index, files = cal.build_profile(package, measurement_doc())
        output = cal.write_profile_zip(self.tmp / "cal.zip", index, files)
        before = output.read_bytes()
        leftovers = lambda: [p.name for p in self.tmp.iterdir() if p.name != output.name and p.suffix == ".tmp"]
        # 1) 条目集与索引不一致：写之前拒绝
        with self.assertRaises(ContractError):
            cal.write_profile_zip(output, index, {k: v for k, v in files.items() if k != "gray_response.json"})
        self.assertEqual(output.read_bytes(), before)
        self.assertEqual(leftovers(), [])
        # 2) 回读自检失败（条目损坏）：不替换既有输出，临时文件清理
        with self.assertRaises(ContractError):
            cal.write_profile_zip(output, index, {**files, "gray_response.json": b"{broken"})
        self.assertEqual(output.read_bytes(), before)
        self.assertEqual(leftovers(), [])
        # 3) 替换失败（目标被占用）：既有输出不变，错误明示
        with mock.patch.object(cal.os, "replace", side_effect=PermissionError("locked")):
            with self.assertRaisesRegex(ContractError, "既有输出未改动"):
                cal.write_profile_zip(output, index, files)
        self.assertEqual(output.read_bytes(), before)
        self.assertEqual(leftovers(), [])
        # 4) 输出路径是目录
        (self.tmp / "dir.zip").mkdir()
        with self.assertRaises(ContractError):
            cal.write_profile_zip(self.tmp / "dir.zip", index, files)
        # 成功写出后目标被完整替换，字节可复现
        self.assertEqual(cal.write_profile_zip(output, index, files).read_bytes(), before)
        self.assertEqual(leftovers(), [])


def _zip(entries: dict[str, bytes]) -> bytes:
    return _zip_raw(list(entries.items()))


def _zip_raw(pairs: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in pairs:
            zf.writestr(name, data)
    return buffer.getvalue()


def run_cli(*args):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT / "python"), env.get("PYTHONPATH", "")])
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([sys.executable, "-m", "mirror_cli", *args], cwd=REPO_ROOT, env=env, capture_output=True, text=True, encoding="utf-8")


def hd_diagnostic_session(levels=(0, 128, 255)) -> bytes:
    """1280×960 的合成诊断会话（support_status=diagnostic，无标定/布局），供与几何模块组合测试。"""
    entries = read_entries(fixture_bytes())
    w, h = 1280, 960
    device = json.loads(entries["device.json"])
    recipe = json.loads(entries["recipe.json"])
    attempt = json.loads(entries[f"{BASE_DIR}/attempt.json"])
    device["camera"]["stream"].update(width_px=w, height_px=h)
    device["display"]["effective_luminous"] = {"present": False}
    device["device_config"].update(stream_width_px=w, stream_height_px=h)
    device["device_config_hash"] = canonical_sha256(device["device_config"])
    recipe["applicable_calibration_id"] = None
    recipe["applicable_device_config_hash"] = device["device_config_hash"]
    recipe["patterns"] = [
        {"pattern_id": f"gray-{level:03d}", "kind": "black" if level == 0 else "white" if level == 255 else "gray", "display_order": i + 1, "level": level}
        for i, level in enumerate(levels)
    ]
    recipe["repeats"] = 1
    recipe["recipe_hash"] = hash_object_excluding(recipe, "recipe_hash")
    changes = {"recipe.json": _dumps(recipe), "device.json": _dumps(device)}
    for name in [n for n in entries if n.startswith(f"{BASE_DIR}/frames/")]:
        changes[name] = None
    for name in [n for n in entries if n.startswith("calibration/")] + ["layout.json"]:
        changes[name] = None
    frames = []
    for i, pattern in enumerate(recipe["patterns"]):
        level = 0 if pattern["kind"] == "black" else 255 if pattern["kind"] == "white" else pattern["level"]
        name = f"frames/{i:04d}.bin"
        changes[f"{BASE_DIR}/{name}"] = bytes([level]) * (w * h)
        frames.append(
            {
                "frame_index": i,
                "pattern_id": pattern["pattern_id"],
                "file": name,
                "format": "raw8",
                "width_px": w,
                "height_px": h,
                "sensor_timestamp_ns": str(sample.BASE_TIMESTAMP_NS + i * sample.FRAME_GAP_NS),
                "exposure_time_ns": str(sample.EXPOSURE_NS),
                "timestamp_source": "REALTIME",
                "capture_result": {"sensor_sensitivity_iso": 100, "ae_state": "LOCKED"},
            }
        )
    attempt.update(expected_frames=[f["pattern_id"] for f in frames], frames=frames, calibration_id=None)
    attempt["device_config_hash"] = device["device_config_hash"]
    attempt["recipe_hash"] = recipe["recipe_hash"]
    changes[f"{BASE_DIR}/attempt.json"] = _dumps(attempt)
    observations = json.loads(entries[f"{BASE_DIR}/observations.json"])
    observations["imu"]["segments"][0]["t_end_ns"] = str(sample.BASE_TIMESTAMP_NS + len(frames) * sample.FRAME_GAP_NS)
    changes[f"{BASE_DIR}/observations.json"] = _dumps(observations)

    def patch(s):
        s.update(support_status="diagnostic", calibration={"present": False, "calibration_id": None}, layout={"present": False})
        s["device"]["config_hash"] = device["device_config_hash"]
        s["recipe"]["recipe_hash"] = recipe["recipe_hash"]

    return _rewrite_full(fixture_bytes(), changes, session_patch=patch)


try:
    import cv2  # noqa: F401
    import numpy  # noqa: F401

    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False


@unittest.skipUnless(HAS_CV2, "需要可选的 OpenCV/NumPy")
class CombinedGeometryModuleTests(TempCase):
    """用几何 Owner 的真实模块与测试夹具（tests/python/test_calibration_geometry.synthetic_observations）跑组合 CLI。"""

    def test_real_geometry_output_round_trips_through_calibrate_cli(self):
        from mirror_core.calibration_geometry import main as geometry_main
        from . import test_calibration_geometry as geometry_fixture

        session = _write(hd_diagnostic_session(), self.tmp / "session.zip")
        package = SessionPackage.open(session)
        self.assertEqual((package.device["camera"]["stream"]["width_px"], package.device["camera"]["stream"]["height_px"]), (1280, 960))
        observations, _, center = geometry_fixture.synthetic_observations()
        fx_budget = {"status": "reported", "unit": "px", "basis": "standard_uncertainty", "source": "synthetic/budget#fx", "value": 0.25}
        observations["board"]["parameter_uncertainty"] = {"fx": fx_budget}
        observations["device_config_hash"] = package.device["device_config_hash"]
        for model in ("board", "screen"):
            for row in observations[model]["views"]:
                row["device_config_hash"] = package.device["device_config_hash"]
        obs = _write(_dumps(observations), self.tmp / "observations.json")
        geometry_dir = self.tmp / "geometry"
        self.assertEqual(geometry_main(["--input", str(obs), "--output-dir", str(geometry_dir)]), 0)
        self.assertEqual(sorted(p.name for p in geometry_dir.iterdir()), ["camera_intrinsics.json", "screen_extrinsics.json"])
        self.assertEqual(json.loads((geometry_dir / "screen_extrinsics.json").read_text(encoding="utf-8"))["kind"], "screen_extrinsics")
        # 实测输入：有效发光尺寸取观测所用的 0.185×0.123（±0.001）
        doc = measurement_doc()
        doc["roi_px"] = {"x0": 320, "y0": 240, "x1": 960, "y1": 720}
        doc["screen"]["effective_luminous"] = {
            "width_m": {"measured": {"value": 0.185, "tool": "钢直尺（合成）", "resolution_m": 0.0005, "error_estimate_m": 0.001}},
            "height_m": {"measured": {"value": 0.123, "tool": "钢直尺（合成）", "resolution_m": 0.0005, "error_estimate_m": 0.001}},
        }
        measure = _write(_dumps(doc), self.tmp / "measure.json")
        report, output = self.tmp / "report.json", self.tmp / "cal.zip"
        result = run_cli(
            "calibrate", str(session), "--measurement", str(measure), "--output", str(output), "--geometry-dir", str(geometry_dir), "--report", str(report), "--require-geometry"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("缺项: 无", result.stdout)
        self.assertIn("几何条目 camera_intrinsics: status=synthetic，图像 1280×960 px，视图 fit 5 / holdout 1", result.stdout)
        self.assertIn("几何条目 screen_extrinsics: status=synthetic，图像 1280×960 px，视图 fit 3 / holdout 1", result.stdout)
        self.assertIn("fx=0.25 px (standard_uncertainty)", result.stdout)
        self.assertIn("未知 rx, ry, rz, tx, ty, tz", result.stdout)
        self.assertIn("安卓不可导入：provenance=synthetic", result.stdout)
        with zipfile.ZipFile(output) as zf:
            for name in ("camera_intrinsics.json", "screen_extrinsics.json"):
                self.assertEqual(zf.read(name), (geometry_dir / name).read_bytes())  # 原样转发
        geometry = json.loads(report.read_text(encoding="utf-8"))["geometry"]
        for kind in geometry:
            self.assertEqual((geometry[kind]["provenance"], geometry[kind]["status"]), ("synthetic", "synthetic"))
            self.assertLess(geometry[kind]["views"]["max_rms_px_holdout"], 0.05)
        camera = geometry["camera_intrinsics"]
        self.assertEqual(camera["parameter_uncertainty"]["fx"], fx_budget)
        self.assertEqual(camera["views"]["fit_count"], 5)
        for key, expected in (("fx", 802), ("fy", 791), ("cx", 641.4), ("cy", 472.8)):
            self.assertAlmostEqual(camera["camera"][key], expected, delta=0.01)
        self.assertEqual(camera["camera"]["distortion_coefficients"]["k3"], 0.0)
        screen = geometry["screen_extrinsics"]
        raw = json.loads((geometry_dir / "screen_extrinsics.json").read_bytes())
        self.assertEqual(screen["parameter_uncertainty"], raw["parameter_uncertainty"])
        self.assertEqual(screen["screen"]["rotation_uncertainty_convention"], raw["rotation_uncertainty_convention"])
        for key, value in (("parameter_uncertainty", {}), ("rotation_uncertainty_convention", "Euler XYZ")):
            with self.subTest(key=key), self.assertRaisesRegex(ContractError, "parameter_uncertainty"):
                cal.build_profile(package, doc, {"screen_extrinsics": _dumps({**raw, key: value})})
        self.assertEqual(screen["views"]["holdout_pose_ids"], ["mirror-3"])
        self.assertAlmostEqual(screen["screen"]["translation_norm_m"], math.sqrt(sum(c * c for c in center)), delta=3e-5)
        self.assertLess(abs(screen["screen"]["center_distance_error_m"]), 0.0002)
        self.assertEqual(screen["screen"]["width_m"], 0.185)
        # 几何解算所用屏幕尺寸与实测输入不一致（0.2 vs 0.185±0.001）：拒绝，不生成档案
        wrong = measurement_doc()
        wrong["screen"]["effective_luminous"]["width_m"]["measured"]["value"] = 0.2
        result = run_cli("calibrate", str(session), "--measurement", str(_write(_dumps(wrong), self.tmp / "wrong.json")), "--output", str(output), "--geometry-dir", str(geometry_dir))
        self.assertEqual(result.returncode, 1)
        self.assertIn("width_m=0.185 m 与实测输入 0.2±0.001 m 不一致", result.stderr)
        # 几何解算的图像分辨率与会话相机流不一致：拒绝
        other = _write(fixture_bytes(), self.tmp / "small.zip")
        result = run_cli("calibrate", str(other), "--measurement", str(measure), "--output", str(output), "--geometry-dir", str(geometry_dir))
        self.assertEqual(result.returncode, 1)
        self.assertIn("device_config_hash", result.stderr)  # 先在配置绑定处拒绝（不同会话）
        # 组合档案的 observed_camera：1280×960 诊断会话的 capture_result 未写入焦点/裁切/校正 → 待复核而非已匹配
        observed = json.loads(report.read_text(encoding="utf-8"))["index"]["applicable_conditions"]["observed_camera"]
        self.assertEqual(observed["frames_checked"], 3)
        self.assertEqual(observed["status"], "diagnostic_review")


def with_capture_result(data: bytes, per_frame) -> bytes:
    """按帧改写 attempt.frames[*].capture_result（per_frame(i, frame) -> dict | None），重建清单。"""
    entries = read_entries(data)
    attempt = json.loads(entries[f"{BASE_DIR}/attempt.json"])
    for i, frame in enumerate(attempt["frames"]):
        frame["capture_result"] = per_frame(i, frame)
    return _rewrite_full(data, {f"{BASE_DIR}/attempt.json": _dumps(attempt)})


class ObservedCameraTests(TempCase):
    """§5.2 同焦/裁切/几何处理：observed_camera 只记录各帧一致可读的固定值，缺失/不一致标 diagnostic_review。"""

    FIXED = {"focus_distance_diopters": 0.0, "distortion_correction_mode": 0, "crop_region_px": {"left": 0, "top": 0, "width": 1280, "height": 800}}

    def test_missing_fields_are_excluded_as_diagnostic_review(self):
        path = self.build(fixture_bytes())  # 夹具 capture_result 只有 ISO/AE
        observed = cal.open_profile(path)["index"]["applicable_conditions"]["observed_camera"]
        self.assertEqual(observed["frames_checked"], 18)
        self.assertEqual(observed["fixed"], [])
        self.assertEqual(observed["diagnostic_review"], list(cal.OBSERVED_CAMERA_FIELDS))
        self.assertEqual(observed["status"], "diagnostic_review")
        for name in cal.OBSERVED_CAMERA_FIELDS:
            self.assertIsNone(observed["fields"][name]["value"])
            self.assertEqual(observed["fields"][name]["status"], "diagnostic_review")
            self.assertIn("都没有", observed["fields"][name]["reason"])
        lines = "\n".join(cal.summarize(cal.open_profile(path)))
        self.assertIn("相机实际状态（18 帧 CaptureResult）", lines)
        self.assertIn("焦点距离 待复核", lines)
        self.assertIn("不得视为已匹配", lines)
        self.assertNotIn("固定=", lines.split("相机实际状态")[1].split("\n")[0])

    def test_consistent_values_are_recorded_fixed(self):
        session = with_capture_result(fixture_bytes(), lambda i, f: {**f["capture_result"], **self.FIXED})
        path = self.build(session)
        observed = cal.open_profile(path)["index"]["applicable_conditions"]["observed_camera"]
        self.assertEqual(observed["fixed"], list(cal.OBSERVED_CAMERA_FIELDS))
        self.assertEqual(observed["diagnostic_review"], [])
        self.assertEqual(observed["fields"]["focus_distance_diopters"], {"status": "fixed", "value": 0.0})
        self.assertEqual(observed["fields"]["distortion_correction_mode"], {"status": "fixed", "value": 0})
        self.assertEqual(observed["fields"]["crop_region_px"]["value"], self.FIXED["crop_region_px"])
        self.assertEqual(observed["status"], "fixed")
        lines = "\n".join(cal.summarize(cal.open_profile(path)))
        self.assertIn("焦点距离 固定=0.0", lines)
        self.assertIn("畸变校正模式 固定=0", lines)
        self.assertIn("裁切区域 固定={left=0, top=0, width=1280, height=800}", lines)
        self.assertNotIn("待复核字段", lines)
        gray = json.loads(cal.open_profile(path)["entries"]["gray_response.json"])
        self.assertTrue(any("已记为固定条件" in r for r in gray["qualification"]["reasons"]))
        self.assertEqual(cal.open_profile(path)["index"]["applicable_conditions"]["device_config_hash"], SessionPackage.open(FIXTURE).device["device_config_hash"])

    def test_inconsistent_or_partially_missing_values_are_not_treated_as_matched(self):
        # 帧间焦点变化：排除并标待复核，记录不同值数
        session = with_capture_result(fixture_bytes(), lambda i, f: {**f["capture_result"], **self.FIXED, "focus_distance_diopters": 0.0 if i % 2 == 0 else 0.12})
        observed = cal.open_profile(self.build(session))["index"]["applicable_conditions"]["observed_camera"]
        focus = observed["fields"]["focus_distance_diopters"]
        self.assertEqual(focus["status"], "diagnostic_review")
        self.assertIsNone(focus["value"])
        self.assertEqual((focus["distinct_values"], focus["observed_distinct_values"], focus["missing_frames"]), (2, [0.0, 0.12], 0))
        self.assertIn("帧间不一致", focus["reason"])
        self.assertEqual(observed["fixed"], ["distortion_correction_mode", "crop_region_px"])
        self.assertEqual(observed["diagnostic_review"], ["focus_distance_diopters"])
        gray = json.loads(cal.open_profile(self.build(session))["entries"]["gray_response.json"])
        self.assertTrue(any("待复核" in r for r in gray["qualification"]["reasons"]))
        # 部分帧缺失裁切：同样排除
        session = with_capture_result(fixture_bytes(), lambda i, f: {**f["capture_result"], **self.FIXED, "crop_region_px": self.FIXED["crop_region_px"] if i < 17 else None})
        observed = cal.open_profile(self.build(session))["index"]["applicable_conditions"]["observed_camera"]
        crop = observed["fields"]["crop_region_px"]
        self.assertEqual((crop["status"], crop["value"], crop["missing_frames"]), ("diagnostic_review", None, 1))
        # capture_result 整体缺失（旧采集端）：三字段都待复核
        session = with_capture_result(fixture_bytes(), lambda i, f: None)
        observed = cal.open_profile(self.build(session))["index"]["applicable_conditions"]["observed_camera"]
        self.assertEqual(observed["status"], "diagnostic_review")
        self.assertTrue(all(f["missing_frames"] == 18 for f in observed["fields"].values()))

    def test_open_profile_rejects_observed_camera_that_claims_unresolved_fields(self):
        good = read_entries(self.build(fixture_bytes()).read_bytes())
        index = json.loads(good["index.json"])
        observed = index["applicable_conditions"]["observed_camera"]
        fixed = copy.deepcopy(observed)
        fixed["fields"]["focus_distance_diopters"] = {"status": "fixed", "value": None}  # 不允许：fixed 必须有值
        fixed["fixed"], fixed["diagnostic_review"] = ["focus_distance_diopters"], ["distortion_correction_mode", "crop_region_px"]
        review = copy.deepcopy(observed)
        review["fields"]["focus_distance_diopters"] = {"status": "diagnostic_review", "value": 0.0}  # 不允许：待复核不得带值
        bogus = copy.deepcopy(observed)
        bogus["fields"]["focus_distance_diopters"]["status"] = "matched"
        lists = copy.deepcopy(observed)
        lists["fixed"] = ["focus_distance_diopters"]
        cases = {
            "fixed-null": (fixed, "必须带固定值"),
            "review-value": (review, "不得当作已匹配"),
            "bogus-status": (bogus, "fixed 或 diagnostic_review"),
            "lists": (lists, "不一致（档案损坏）"),
        }
        for label, (oc, needle) in cases.items():
            with self.subTest(label):
                data = {**good, "index.json": _dumps({**index, "applicable_conditions": {**index["applicable_conditions"], "observed_camera": oc}})}
                with self.assertRaisesRegex(ContractError, needle):
                    cal.open_profile(_write(_zip(data), self.tmp / f"{label}.zip"))
        # 旧版 1.0 索引没有 observed_camera：照常打开，不臆造
        legacy = {**good, "index.json": _dumps({k: v for k, v in index.items() if k != "applicable_conditions"} | {"applicable_conditions": {"device_config_hash": index["applicable_conditions"]["device_config_hash"]}})}
        self.assertNotIn("observed_camera", cal.open_profile(_write(_zip(legacy), self.tmp / "legacy.zip"))["index"]["applicable_conditions"])


if __name__ == "__main__":
    unittest.main()
