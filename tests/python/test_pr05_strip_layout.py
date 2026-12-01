"""PR-05：可打印条带模板、实测布局登记、扫描路径可见性检查及 CLI 链路。"""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from mirror_core import layout as layout_mod
from mirror_core import targets
from mirror_core import visibility as vis
from mirror_core.contracts import ContractError, SCHEMA_VERSION
from mirror_core.markers import (
    BUILTIN_CODES,
    BUILTIN_CODES_H4,
    builtin_family,
    check_code_table,
    generate_codes,
    load_codes_file,
    rotate_code,
    tag_matrix,
)
from mirror_core.transforms import Transform, rotation_from_axis_angle

REPO_ROOT = Path(__file__).resolve().parents[2]


def _meas(value, tool="steel ruler", err=0.0005):
    return {"measured": {"value": value, "tool": tool, "resolution_m": err, "error_estimate_m": err}}


def _measurement(template: dict, installation_id: str = "inst-01") -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "provenance": "device",
        "layout_name": "bench-A-01",
        "template": {"template_id": template["template_id"], "template_version": template["template_version"]},
        "print_scale": {"x": _meas(1.002), "y": _meas(0.998)},
        "strips": [
            {
                "strip_id": "left",
                "tag_side": {"horizontal_m": _meas(0.0301, "caliper", 0.0002), "vertical_m": _meas(0.0299, "caliper", 0.0002)},
                "seams": [{"seam_index": 1, "edge_gap_m": _meas(0.0315)}],
            },
            {"strip_id": "right", "tag_side": {"horizontal_m": "unknown", "vertical_m": "unknown"}},
        ],
        "strip_relations": {
            "center_separation_m": _meas(0.2015, "tape", 0.001),
            "longitudinal_origin_offset_m": "unknown",
            "relative_tilt": {"axis": [1, 0, 0], "angle_rad": 0.0175},
            "coplanarity": "not_coplanar",
        },
        "mirror_reference": {
            "T_M_L": Transform.from_pose("L", "M", ((1, 0, 0), (0, 1, 0), (0, 0, 1)), (0, -0.6, 0.012)).to_mapping(),
            "method": "钢尺：条带平面在玻璃前表面前方 12 mm",
            "glass_thickness": "unknown",
            "uncertainty": "unknown",
        },
        "installation": {"installation_id": installation_id, "installed_utc": "2026-11-22T01:00:00Z", "operator": "tester", "photos": []},
    }


class MarkerTests(unittest.TestCase):
    def test_builtin_tables_are_reproducible_and_rotation_safe(self) -> None:
        h5 = builtin_family("sofast16h5")
        h4 = builtin_family("sofast16h4")
        self.assertEqual(list(h5["codes"]), list(BUILTIN_CODES))
        self.assertEqual(list(h4["codes"]), list(BUILTIN_CODES_H4))
        self.assertEqual(list(generate_codes(4, min_distance=5, weight_range=(5, 11))), list(BUILTIN_CODES))
        check_code_table(BUILTIN_CODES, 4, 5)
        check_code_table(BUILTIN_CODES_H4, 4, 4)
        table = set(BUILTIN_CODES)
        for code in BUILTIN_CODES:
            for k in (1, 2, 3):
                self.assertNotIn(rotate_code(code, k, 4), table)
        self.assertEqual(len(BUILTIN_CODES), 39)
        self.assertEqual(h5["grid_size"], 6)
        self.assertEqual(h5["border_cells"], 1)

    def test_tag_matrix_has_black_border(self) -> None:
        m = tag_matrix(builtin_family(), 1)
        self.assertEqual([len(r) for r in m], [6] * 6)
        self.assertEqual(m[0], [1] * 6)
        self.assertEqual(m[5], [1] * 6)
        self.assertTrue(all(r[0] == 1 and r[5] == 1 for r in m))

    def test_external_codes_file_roundtrip_and_rejection(self) -> None:
        fam = builtin_family("sofast16h4")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "codes.json"
            p.write_text(json.dumps({"family": "custom", "grid_size": 6, "border_cells": 1, "bit_layout": fam["bit_layout"], "codes": fam["codes"][:10]}), encoding="utf-8")
            loaded = load_codes_file(p)
            self.assertEqual(loaded["codes"], fam["codes"][:10])
            self.assertEqual(loaded["family"], "custom")
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"family": "apriltag", "grid_size": 6, "border_cells": 1, "codes": [0, 1, 2]}), encoding="utf-8")
            with self.assertRaises(ContractError):
                load_codes_file(bad)


class TargetTests(unittest.TestCase):
    def test_bench_a_template_geometry_and_identity(self) -> None:
        tpl = targets.build_template("bench_A")
        self.assertEqual(tpl["page"]["size"], "A4")
        self.assertEqual(tpl["page"]["segment_mm"], 240.0)
        self.assertEqual((tpl["template_id"], tpl["template_version"]), ("bench_A", 1))
        left, right = tpl["strips"]
        self.assertEqual([m["tag_id"] for m in left["markers"]], list(range(7)))
        self.assertEqual([m["tag_id"] for m in right["markers"]], list(range(20, 27)))
        self.assertEqual(left["length_mm"], 420.0)
        self.assertEqual(left["page_count"], 2)
        # 接缝落在标记之间的空隙
        for seam in left["seams"]:
            self.assertNotIn(seam["s_mm"], [m["center_s_mm"] for m in left["markers"]])
            self.assertEqual(seam["nominal_edge_gap_mm"], 30.0)
        # 身份只靠 template_id + template_version 与语义字段，没有内容哈希
        self.assertNotIn("template_hash", json.dumps(tpl))
        self.assertEqual(targets.build_template("bench_A"), tpl)
        other = targets.build_template("bench_A", tags_per_strip=8)
        self.assertEqual(len(other["strips"][0]["markers"]), 8)
        self.assertIs(targets.validate_template(tpl), tpl)
        self.assertIs(targets.validate_template(other), other)

    def test_channel_b_uses_all_codes(self) -> None:
        tpl = targets.build_template("channel_B")
        ids = [m["tag_id"] for s in tpl["strips"] for m in s["markers"]]
        self.assertEqual(len(ids), 38)
        self.assertEqual(len(set(ids)), 38)
        self.assertEqual(tpl["strips"][0]["page_count"], 5)

    def test_paginate_rejects_seam_through_tag(self) -> None:
        with self.assertRaises(ContractError):
            targets.paginate(400.0, 240.0, [30.0, 90.0, 150.0, 210.0, 245.0, 330.0], 30.0)
        pages = targets.paginate(420.0, 240.0, [30.0, 90.0, 150.0, 210.0, 270.0], 30.0)
        self.assertEqual([(k, s, e) for k, s, e in pages], [(0, 0.0, 240.0), (1, 240.0, 420.0)])

    def test_write_reload_and_semantic_validation(self) -> None:
        tpl = targets.build_template("bench_A")
        with tempfile.TemporaryDirectory() as tmp:
            paths = targets.write_template(tpl, tmp)
            names = sorted(p.name for p in paths)
            self.assertIn("template.json", names)
            self.assertIn("template.pdf", names)
            self.assertTrue(any(n.endswith("_left_p01.svg") for n in names))
            loaded = targets.load_template(Path(tmp) / "template.json")
            self.assertEqual(loaded, tpl)
            doc = json.loads((Path(tmp) / "template.json").read_text(encoding="utf-8"))
            # 语义校验：重复标签 ID、负尺寸、越界标签 ID、缺失字段都会被拒绝
            broken = copy.deepcopy(doc)
            broken["strips"][1]["markers"][0]["tag_id"] = 0
            with self.assertRaisesRegex(ContractError, "重复"):
                targets.validate_template(broken)
            broken = copy.deepcopy(doc)
            broken["strip"]["tag_side_mm"] = -1.0
            with self.assertRaises(ContractError):
                targets.validate_template(broken)
            broken = copy.deepcopy(doc)
            broken["strips"][0]["markers"][0]["tag_id"] = len(broken["marker_family"]["codes"])
            with self.assertRaisesRegex(ContractError, "码表范围"):
                targets.validate_template(broken)
            broken = copy.deepcopy(doc)
            del broken["marker_family"]["codes"]
            with self.assertRaises(ContractError):
                targets.validate_template(broken)
            broken = copy.deepcopy(doc)
            del broken["template_version"]
            with self.assertRaises(ContractError):
                targets.validate_template(broken)

    def test_pdf_structure(self) -> None:
        tpl = targets.build_template("bench_A")
        data = (targets.write_pdf(targets.draw_template_pages(tpl)))
        self.assertTrue(data.startswith(b"%PDF-1.4"))
        self.assertIn(b"/MediaBox [0 0 595.276 841.890]", data)
        # xref 偏移必须指向对象
        xref = data.rfind(b"\nxref\n") + 1
        offsets = re.findall(rb"^(\d{10}) \d{5} n", data[xref:], flags=re.M)
        self.assertGreater(len(offsets), 8)
        for off in offsets:
            self.assertRegex(data[int(off):int(off) + 14], rb"^\d+ 0 obj", off)
        startxref = int(data[data.rfind(b"startxref") + 9:].split()[0])
        self.assertEqual(data[startxref:xref], b"")
        pages = len(re.findall(rb"/Type /Page[^s]", data))
        self.assertEqual(pages, 4)

    def test_pdf_pixels_with_pymupdf_if_available(self) -> None:
        try:
            import pymupdf  # type: ignore
        except Exception:  # pragma: no cover
            self.skipTest("pymupdf 不可用（可选工具）")
        tpl = targets.build_template("bench_A")
        tpl_dir = Path(tempfile.mkdtemp())
        try:
            paths = targets.write_template(tpl, tpl_dir, svg=False)
            doc = pymupdf.open(str([p for p in paths if p.suffix == ".pdf"][0]))
            self.assertEqual(doc.page_count, 4)
            rect = doc[0].rect
            self.assertAlmostEqual(rect.width, 595.28, delta=0.5)
            self.assertAlmostEqual(rect.height, 841.89, delta=0.5)
            text = doc[0].get_text()
            self.assertIn("CHECK X 100 mm", text)
            self.assertIn("SOFAST", text.upper())
            # 渲染第一页（灰度）：应有足够黑像素（边框、标记、检查线）
            pix = doc[0].get_pixmap(dpi=72, colorspace=pymupdf.csGRAY, alpha=False)
            dark = sum(1 for b in pix.samples if b < 128)
            self.assertGreater(dark, 2000)
        finally:
            doc.close()


class LayoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tpl = targets.build_template("bench_A")
        self.meas = _measurement(self.tpl)

    def test_build_layout_geometry(self) -> None:
        lay = layout_mod.build_layout(self.tpl, self.meas)
        self.assertEqual(lay["layout_id"], "bench-A-01--inst-01")
        self.assertEqual(lay["installation"]["installation_id"], "inst-01")
        # 与模板绑定：template_id + template_version + 可核对的标称字段，无哈希
        self.assertEqual((lay["template"]["template_id"], lay["template"]["template_version"]), ("bench_A", 1))
        self.assertEqual(lay["template"]["nominal"]["tag_side_mm"], 30.0)
        self.assertEqual(lay["template"]["nominal"]["page_size"], "A4")
        self.assertNotIn("hash", json.dumps(lay))
        left, right = lay["strips"]
        # 左条第 0 枚：顶端 15 mm + 半边 → s=30 mm，× y 缩放 0.998 → y=-0.02994
        c0 = left["markers"][0]["corners_layout_m"]
        self.assertAlmostEqual(c0[0][1], -(0.030 * 0.998) + 0.0299 / 2, places=5)
        self.assertAlmostEqual(c0[1][0] - c0[0][0], 0.0301, places=6)
        self.assertAlmostEqual(c0[2][1] - c0[1][1], -0.0299, places=6)
        # 接缝 1 实测 31.5 mm（标称 30）→ 接缝以下标记整体下移 1.5 mm
        c6 = left["markers"][6]["corners_layout_m"]
        self.assertAlmostEqual((c6[0][1] + c6[2][1]) / 2, -(0.390 * 0.998 + 0.0015), places=5)
        # 右条未实测边长 → "unknown"，而不是模板默认值
        self.assertEqual(right["markers"][0]["side_length_m"], "unknown")
        self.assertEqual(left["markers"][0]["side_length_m"]["measured"]["value"], 0.030)
        # 右条中点 x = +间距/2，左条 −间距/2
        self.assertAlmostEqual(right["T_L_S"]["translation_m"][0], 0.2015 / 2)
        self.assertAlmostEqual(left["T_L_S"]["translation_m"][0], -0.2015 / 2)
        # 右条绕 x 轴倾斜 0.0175 rad → 标记角点有 z 分量
        self.assertTrue(any(abs(c[2]) > 1e-5 for c in right["markers"][0]["corners_layout_m"]))
        self.assertFalse(lay["strip_relations"]["coplanar_assumption"])
        self.assertEqual(lay["strip_relations"]["longitudinal_origin_offset_m"], "unknown")
        self.assertIn("right.tag_side 未实测", " ".join(lay["measurement"]["assumptions"]))
        layout_mod.validate_layout_document(lay)

    def test_schema_validation_with_jsonschema_if_available(self) -> None:
        try:
            import jsonschema  # type: ignore
        except Exception:  # pragma: no cover
            self.skipTest("jsonschema 不可用（可选工具）")
        schema = json.loads((REPO_ROOT / "schemas" / "session" / "layout.schema.json").read_text(encoding="utf-8"))
        lay = layout_mod.build_layout(self.tpl, self.meas)
        jsonschema.validate(lay, schema)

    def test_registry_separates_installations_and_is_idempotent(self) -> None:
        lay = layout_mod.build_layout(self.tpl, self.meas)
        with tempfile.TemporaryDirectory() as tmp:
            p1, created1, _ = layout_mod.register_layout(lay, tmp)
            self.assertEqual(p1.name, "bench-A-01--inst-01.json")
            self.assertTrue(created1)
            before = p1.read_bytes()
            # 同一次重试：幂等，不重写文件
            p2, created2, idx2 = layout_mod.register_layout(lay, tmp)
            self.assertEqual((p2, created2), (p1, False))
            self.assertEqual(p1.read_bytes(), before)
            self.assertEqual(len(idx2["layouts"]), 1)
            self.assertEqual(layout_mod.load_registry(tmp)["layouts"][0]["installation_id"], "inst-01")
            self.assertEqual(layout_mod.load_layout(p1), lay)
            # 条带被移动却复用旧 installation_id → 拒绝，历史记录不被覆盖
            moved = copy.deepcopy(self.meas)
            moved["strip_relations"]["center_separation_m"] = _meas(0.2105, "tape", 0.001)
            with self.assertRaisesRegex(ContractError, "不覆盖历史"):
                layout_mod.register_layout(layout_mod.build_layout(self.tpl, moved), tmp)
            self.assertEqual(p1.read_bytes(), before)
            # 新的安装记录 → 新 layout_id，旧版本保留
            lay2 = layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-02"))
            p3, created3, idx3 = layout_mod.register_layout(lay2, tmp)
            self.assertEqual(p3.name, "bench-A-01--inst-02.json")
            self.assertTrue(created3)
            self.assertEqual([e["installation_id"] for e in idx3["layouts"]], ["inst-01", "inst-02"])
            self.assertTrue(p1.exists())
            # layout_id 与标识不一致（篡改）→ load_layout 拒绝
            bad = copy.deepcopy(lay)
            bad["layout_id"] = "bench-A-01--inst-09"
            with self.assertRaises(ContractError):
                layout_mod.load_layout(layout_mod.write_json(Path(tmp) / "bad.json", bad))

    def test_registry_index_is_derived_and_registration_is_concurrency_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            layout_mod.register_layout(layout_mod.build_layout(self.tpl, self.meas), tmp)
            # 索引只是派生缓存：损坏后按目录内记录重建
            (Path(tmp) / "index.json").write_text("{broken", encoding="utf-8")
            with self.assertRaises(ContractError):
                layout_mod.load_registry(tmp)
            self.assertEqual(len(layout_mod.load_registry(tmp, refresh=True)["layouts"]), 1)
            # 持锁进程消失留下的陈旧锁 → 自动清理后继续
            lock = Path(tmp) / layout_mod.LOCK_NAME
            lock.write_text("", encoding="utf-8")
            old = time.time() - 2 * layout_mod.LOCK_STALE_S
            os.utime(lock, (old, old))
            layout_mod.register_layout(layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-02")), tmp)
            self.assertFalse(lock.exists())
            self.assertEqual(len(layout_mod.load_registry(tmp)["layouts"]), 2)
            # 仍被持有的锁 → 等待超时后报契约错误，既有记录不受影响
            lock.write_text("", encoding="utf-8")
            with mock.patch.object(layout_mod, "LOCK_WAIT_S", 0.2):
                with self.assertRaisesRegex(ContractError, "锁"):
                    layout_mod.register_layout(layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-03")), tmp)
            lock.unlink()
            self.assertEqual(len(layout_mod.load_registry(tmp)["layouts"]), 2)
            # 并发登记不同安装记录：全部成功，索引一致，无临时文件/锁残留
            results: list[str] = []

            def worker(i: int) -> None:
                lay = layout_mod.build_layout(self.tpl, _measurement(self.tpl, f"inst-{i:02d}"))
                results.append(layout_mod.register_layout(lay, tmp)[0].name)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4, 10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(results), 6)
            self.assertEqual(len(layout_mod.load_registry(tmp)["layouts"]), 8)
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name.endswith((".tmp", ".lock"))]
            self.assertEqual(leftovers, [])

    def test_rejects_mismatched_template_and_bad_values(self) -> None:
        wrong = _measurement(self.tpl)
        wrong["template"]["template_version"] = 2
        with self.assertRaisesRegex(ContractError, "template_version"):
            layout_mod.build_layout(self.tpl, wrong)
        # installation_id / layout_name 必须是受限标识（会拼成文件路径）
        bad_id = _measurement(self.tpl, "../../etc")
        with self.assertRaisesRegex(ContractError, "installation_id"):
            layout_mod.build_layout(self.tpl, bad_id)
        bad_name = _measurement(self.tpl)
        bad_name["layout_name"] = ".hidden"
        with self.assertRaisesRegex(ContractError, "layout_name"):
            layout_mod.build_layout(self.tpl, bad_name)
        m = copy.deepcopy(self.meas)
        m["print_scale"]["x"] = _meas(1.25)
        with self.assertRaises(ContractError):
            layout_mod.build_layout(self.tpl, m)
        m = copy.deepcopy(self.meas)
        m["strips"][0]["seams"][0]["seam_index"] = 7
        with self.assertRaises(ContractError):
            layout_mod.build_layout(self.tpl, m)
        m = copy.deepcopy(self.meas)
        del m["strips"][1]
        with self.assertRaises(ContractError):
            layout_mod.build_layout(self.tpl, m)

    def test_measured_pose_expresses_non_coplanar_strip(self) -> None:
        m = copy.deepcopy(self.meas)
        R = rotation_from_axis_angle([0, 1, 0], 0.05)
        m["strips"][1]["pose"] = {"T_L_S": Transform.from_pose("S_RIGHT", "L", R, (0.1, 0.004, 0.01)).to_mapping()}
        m["strips"][0]["pose"] = {"T_L_S": Transform.from_pose("S_LEFT", "L", ((1, 0, 0), (0, 1, 0), (0, 0, 1)), (-0.10075, 0.0, 0.0)).to_mapping()}
        m["strip_relations"]["relative_tilt"] = "unknown"
        lay = layout_mod.build_layout(self.tpl, m)
        self.assertEqual(lay["strips"][1]["pose_source"], "measured_pose")
        self.assertAlmostEqual(lay["strips"][1]["T_L_S"]["translation_m"][2], 0.01)
        self.assertAlmostEqual(lay["strip_relations"]["relative_tilt"]["angle_rad"], 0.05, places=6)
        self.assertAlmostEqual(lay["strip_relations"]["longitudinal_origin_offset_m"], 0.004)
        m["strips"][1]["pose"]["T_L_S"]["from_frame"] = "S_LEFT"
        with self.assertRaises(ContractError):
            layout_mod.build_layout(self.tpl, m)

    def test_transform_inverse_compose(self) -> None:
        T = Transform.from_pose("C", "L", rotation_from_axis_angle([0, 0, 1], 0.3), (0.1, -0.2, 0.5))
        p = (0.3, 0.4, 1.0)
        back = T.inverse().apply_point(T.apply_point(p))
        for a, b in zip(back, p):
            self.assertAlmostEqual(a, b, places=9)
        comp = Transform.from_pose("L", "M", ((1, 0, 0), (0, 1, 0), (0, 0, 1)), (0, 0, 0)).compose(T)
        self.assertEqual((comp.from_frame, comp.to_frame), ("C", "M"))
        self.assertAlmostEqual(comp.apply_point(p)[2], T.apply_point(p)[2], places=9)
        with self.assertRaises(ContractError):
            T.compose(comp)


class VisibilityTests(unittest.TestCase):
    CAM = vis.CameraModel.from_mapping({"camera_id": "0", "source": "estimated", "width_px": 1920, "height_px": 1080, "hfov_deg": 60})

    def _layout(self) -> dict:
        return layout_mod.build_layout(targets.build_template("bench_A"), _measurement(targets.build_template("bench_A")))

    def test_facing_transform_geometry(self) -> None:
        T = vis.facing_transform("C", "L", 0.1, 0.2, 0.5)
        # L 点 (0.1, 0.2, 0)（光轴上）应投影到主点
        u = T.inverse().apply_point((0.1, 0.2, 0.0))
        self.assertAlmostEqual(u[2], 0.5)
        self.assertAlmostEqual(u[0], 0.0)
        # L 的 +y（向上）对应 C 的 −y（图像上方）
        v = T.inverse().apply_point((0.1, 0.3, 0.0))
        self.assertLess(v[1], 0)

    def test_statuses_and_feedback(self) -> None:
        lay = self._layout()
        good = vis.raster_stations(-0.2, 0.2, 0.1, 0.0, 0.6)
        report = vis.evaluate_path(lay, self.CAM, good)
        self.assertEqual(report["summary"]["status"], "ok")
        self.assertTrue(report["camera_model_is_estimate"])
        self.assertGreaterEqual(report["summary"]["worst_min_tag_px"], 30)
        self.assertIn("估计", report["disclaimer"])
        close = vis.evaluate_path(lay, self.CAM, vis.raster_stations(-0.2, 0.2, 0.1, 0.0, 0.35))
        self.assertEqual(close["summary"]["status"], "insufficient")
        codes = {i["code"] for st in close["stations"] for i in st["issues"]}
        self.assertIn("single_side_only", codes)
        far = vis.evaluate_path(lay, self.CAM, vis.raster_stations(-0.2, 0.2, 0.1, 0.0, 3.0))
        self.assertEqual(far["summary"]["status"], "degraded")
        self.assertIn("tag_too_small", {i["code"] for st in far["stations"] for i in st["issues"]})
        for st in far["stations"]:
            self.assertIsNotNone(st["focus_note"]["virtual_screen_approx_m"])

    def test_m_frame_path(self) -> None:
        lay = self._layout()
        # T_M_L 平移 (0,-0.6,0.012)：镜面在 L 原点前方 12 mm；M 系下相机 z=0.6 等价于 L 系 0.588
        stations = [{"station_id": "m0", "frame": "M", "T": vis.facing_transform("C", "M", 0.0, -0.6, 0.612).to_mapping()}]
        rep = vis.evaluate_path(lay, self.CAM, stations)
        self.assertEqual(rep["stations"][0]["status"], "ok")
        self.assertAlmostEqual(rep["stations"][0]["focus_note"]["camera_to_mirror_plane_m"], 0.612)
        with self.assertRaises(ContractError):
            vis.evaluate_path(lay, self.CAM, [])
        with self.assertRaises(ContractError):
            vis.evaluate_path(lay, self.CAM, [{"frame": "D", "T": vis.facing_transform("C", "D", 0, 0, 0.6).to_mapping()}])

    def test_camera_model_validation(self) -> None:
        with self.assertRaises(ContractError):
            vis.CameraModel.from_mapping({"width_px": 640, "height_px": 480})
        with self.assertRaises(ContractError):
            vis.CameraModel.from_mapping({"width_px": 640, "height_px": 480, "fx_px": 500, "source": "guess"})
        cam = vis.CameraModel.from_mapping({"width_px": 640, "height_px": 480, "fx_px": 554.3, "source": "calibrated"})
        self.assertAlmostEqual(cam.hfov_deg, 60.0, delta=0.1)
        self.assertFalse(vis.evaluate_path(self._layout(), cam, vis.raster_stations(0, 0, 0.1, 0, 0.6))["camera_model_is_estimate"])


class CliPr05Tests(unittest.TestCase):
    def test_template_register_check_visibility_chain(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "python"), PYTHONUTF8="1")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)

            def run(*args):
                r = subprocess.run([sys.executable, "-m", "mirror_cli", *args], cwd=REPO_ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
                return r

            r = run("template", "--preset", "channel_B", "--output", str(tmp / "tpl"), "--no-svg")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("template_id", r.stdout)
            self.assertNotIn("template_hash", r.stdout)
            self.assertTrue((tmp / "tpl" / "template.pdf").exists())
            tpl = targets.load_template(tmp / "tpl" / "template.json")
            meas = _measurement(tpl)
            (tmp / "meas.json").write_text(json.dumps(meas, ensure_ascii=False, indent=2), encoding="utf-8")
            r = run("register", "--template", str(tmp / "tpl" / "template.json"), "--measurement", str(tmp / "meas.json"), "--output", str(tmp / "layouts"))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("布局已登记", r.stdout)
            lay_file = tmp / "layouts" / "bench-A-01--inst-01.json"
            self.assertTrue(lay_file.exists())
            # 同一次重试：幂等、退出 0
            r = run("register", "--template", str(tmp / "tpl" / "template.json"), "--measurement", str(tmp / "meas.json"), "--output", str(tmp / "layouts"))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("幂等", r.stdout)
            r = run("check", str(lay_file))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("inst-01", r.stdout)
            (tmp / "cam.json").write_text(json.dumps({"width_px": 1280, "height_px": 720, "hfov_deg": 65, "source": "nominal"}), encoding="utf-8")
            r = run("visibility", "--layout", str(lay_file), "--camera", str(tmp / "cam.json"), "--distance", "0.6", "--output", str(tmp / "vis.json"))
            self.assertIn(r.returncode, (0, 1))
            report = json.loads((tmp / "vis.json").read_text(encoding="utf-8"))
            self.assertEqual(report["layout_id"], json.loads(lay_file.read_text(encoding="utf-8"))["layout_id"])
            # 单侧不可见 → 非零退出
            r = run("visibility", "--layout", str(lay_file), "--camera", str(tmp / "cam.json"), "--distance", "0.3", "--x-min", "-0.15", "--x-max", "-0.15", "--x-step", "0.1")
            self.assertEqual(r.returncode, 1)
            self.assertIn("INSUFFICIENT", r.stdout)
            # 坏测量 → 契约错误、退出 1、无 traceback
            (tmp / "bad.json").write_text(json.dumps({**meas, "template": {"template_id": "other", "template_version": 1}}), encoding="utf-8")
            r = run("register", "--template", str(tmp / "tpl" / "template.json"), "--measurement", str(tmp / "bad.json"), "--output", str(tmp / "layouts2"))
            self.assertEqual(r.returncode, 1)
            self.assertIn("template.template_id", r.stderr)
            self.assertFalse((tmp / "layouts2" / "bench-A-01--inst-01.json").exists())
            self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
