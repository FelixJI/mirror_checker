"""PR-05：可打印条带模板、实测布局登记、扫描路径可见性检查及 CLI 链路。"""

from __future__ import annotations

import copy
import errno
import json
import math
import os
import re
import shutil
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


# 子进程：持锁 sleep（模拟慢写或崩溃的登记者）
_LOCK_HOLDER_SNIPPET = """
import sys, time
from pathlib import Path
from mirror_core import layout as L
with L._registry_lock(Path(sys.argv[1])):
    print("locked", flush=True)
    time.sleep(float(sys.argv[2]))
"""

# 子进程：按给定的 installation_id 登记一个布局
_REGISTER_SNIPPET = """
import json, sys
from pathlib import Path
from mirror_core import layout as L, targets
meas = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
meas["installation"]["installation_id"] = sys.argv[2]
L.register_layout(L.build_layout(targets.build_template("bench_A"), meas), sys.argv[3])
"""


def _measurement(template: dict, installation_id: str = "inst-01") -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "provenance": "device",
        "layout_name": "bench-A-01",
        "template": targets.template_reference(template),
        "print_scale": {"x": _meas(1.002), "y": _meas(0.998)},
        "strips": [
            {
                "strip_id": "left",
                "tag_side": {"horizontal_m": _meas(0.0301, "caliper", 0.0002), "vertical_m": _meas(0.0299, "caliper", 0.0002)},
                "seams": [{"seam_index": 1, "edge_gap_m": _meas(0.0315)}],
            },
            {"strip_id": "right", "tag_side": {"horizontal_m": "unknown", "vertical_m": "unknown"}, "tags": {"20": {"vertical_m": _meas(0.0311, "caliper", 0.0001)}}},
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
    def test_code_bits_are_msb_top_left_row_major(self) -> None:
        from mirror_core.markers import code_bits

        self.assertEqual(code_bits(1, 4)[3][3], 1)
        self.assertEqual(sum(sum(r) for r in code_bits(1, 4)), 1)
        self.assertEqual(code_bits(1 << 15, 4)[0][0], 1)
        self.assertEqual(code_bits(0x8001, 4), [[1, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 1]])
        # 与 OpenCV bytesList 一致：第 2 行第 3 列（索引 6）对应位 1 << (15 - 6)
        self.assertEqual(code_bits(1 << 9, 4)[1][2], 1)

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
        # 19 枚：2 × 15 mm 端距 + 30 mm 边长 + 18 × 60 mm 节距 = 1140 mm
        self.assertEqual(tpl["strips"][0]["length_mm"], 1140.0)
        # 角点顺序：左上、右上、右下、左下（L 系 y 向上；s 向下 → 左上 y 最大）
        for strip in tpl["strips"]:
            for mk in strip["markers"]:
                c = mk["corners_layout_mm"]
                self.assertEqual(c[0][0], c[3][0])
                self.assertEqual(c[1][0], c[2][0])
                self.assertGreater(c[0][1], c[3][1])
                self.assertEqual(c[0][1], c[1][1])
                self.assertEqual(c[2][1], c[3][1])
        self.assertIn("角点顺序：左上、右上、右下、左下", tpl["layout_frame"]["description"])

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

    def test_labels_after_white_marker_cells_are_printed_in_black(self) -> None:
        pages = targets.draw_template_pages(targets.build_template("bench_A"))
        for page in pages:
            stream = targets.page_to_pdf_content(page).splitlines()
            self.assertTrue(any(b"1 1 1 rg" in line for line in stream))
            labels = [line for line in stream if b"Tj ET" in line]
            self.assertTrue(any(b"ID " in line for line in labels))
            self.assertTrue(all(line.startswith(b"0 0 0 rg BT ") for line in labels))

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
        # 角点顺序：左上、右上、右下、左下（y 向上）
        self.assertEqual(c0[0][0], c0[3][0])
        self.assertEqual(c0[1][0], c0[2][0])
        self.assertGreater(c0[0][1], c0[2][1])
        # 接缝 1 实测 31.5 mm；应有边距按缩放后中心与实测边长：60 mm × 0.998 − 29.9 mm = 29.98 mm
        # → 接缝以下标记整体下移 1.52 mm
        delta = 0.0315 - (0.060 * 0.998 - 0.0299)
        self.assertAlmostEqual(delta, 0.00152, places=7)
        c6 = left["markers"][6]["corners_layout_m"]
        self.assertAlmostEqual((c6[0][1] + c6[2][1]) / 2, -(0.390 * 0.998 + delta), places=6)
        # 右条未实测边长 → "unknown"，而不是模板默认值
        self.assertEqual(right["markers"][1]["side_length_m"], "unknown")
        side0 = left["markers"][0]["side_length_m"]["measured"]
        self.assertAlmostEqual(side0["value"], 0.030, places=6)
        # 原始测量记录（工具/分辨率/误差估计）随派生均值一起保留
        self.assertEqual(side0["horizontal"]["tool"], "caliper")
        self.assertEqual(side0["vertical"]["error_estimate_m"], 0.0002)
        self.assertEqual(side0["horizontal"]["resolution_m"], 0.0002)
        self.assertEqual(side0["tool"], "caliper")
        self.assertEqual(side0["error_estimate_m"], 0.0002)
        # 右条条带级未实测但逐枚覆盖：覆盖值及其元数据保留，另一轴回到标称 × 缩放并标注非实测
        side20 = right["markers"][0]["side_length_m"]["measured"]
        self.assertAlmostEqual(side20["vertical_m"], 0.0311, places=6)
        self.assertEqual(side20["value"], 0.0311)
        self.assertEqual(side20["vertical"]["tool"], "caliper")
        self.assertEqual(side20["vertical"]["error_estimate_m"], 0.0001)
        self.assertIn("非实测", side20["horizontal"]["source"])
        self.assertAlmostEqual(side20["horizontal_m"], 0.030 * 1.002, places=7)
        self.assertNotIn("tool", side20)
        # 右条中点 x = +间距/2，左条 −间距/2
        self.assertAlmostEqual(right["T_L_S"]["translation_m"][0], 0.2015 / 2)
        self.assertAlmostEqual(left["T_L_S"]["translation_m"][0], -0.2015 / 2)
        # 纵向高差未实测 → 两条顶端等高、关系保持 "unknown"
        self.assertEqual(left["T_L_S"]["translation_m"][1], 0.0)
        self.assertEqual(lay["strip_relations"]["longitudinal_origin_offset_m"], "unknown")
        # 右条绕 x 轴倾斜 0.0175 rad → 标记角点有 z 分量
        self.assertTrue(any(abs(c[2]) > 1e-5 for c in right["markers"][0]["corners_layout_m"]))
        self.assertFalse(lay["strip_relations"]["coplanar_assumption"])
        self.assertIn("right.tag_side 未实测", " ".join(lay["measurement"]["assumptions"]))
        layout_mod.validate_layout_document(lay)

    def test_perfectly_scaled_print_has_zero_seam_correction(self) -> None:
        # 等比放大 1% 的打印：实测边长与边距都 = 标称 × 1.01 → 接缝修正量必须为 0
        m = _measurement(self.tpl)
        m["print_scale"] = {"x": _meas(1.01), "y": _meas(1.01)}
        m["strip_relations"]["relative_tilt"] = "unknown"
        m["strip_relations"]["coplanarity"] = "unknown"
        for i in (0, 1):
            m["strips"][i]["tag_side"] = {"horizontal_m": _meas(0.0303), "vertical_m": _meas(0.0303)}
        m["strips"][0]["seams"] = [{"seam_index": 1, "edge_gap_m": _meas(0.0303)}]
        lay = layout_mod.build_layout(self.tpl, m)
        nominal = {mk["tag_id"]: mk["center_s_mm"] / 1000.0 for s in self.tpl["strips"] for mk in s["markers"]}
        for strip in lay["strips"]:
            for mk in strip["markers"]:
                center_y = (mk["corners_layout_m"][0][1] + mk["corners_layout_m"][2][1]) / 2
                self.assertAlmostEqual(center_y, -nominal[mk["tag_id"]] * 1.01, places=6)

    def test_longitudinal_offset_enters_geometry_differentially(self) -> None:
        m = copy.deepcopy(self.meas)
        m["strip_relations"]["longitudinal_origin_offset_m"] = _meas(0.004)
        m["strip_relations"]["relative_tilt"] = "unknown"
        m["strip_relations"]["coplanarity"] = "unknown"
        lay = layout_mod.build_layout(self.tpl, m)
        left, right = lay["strips"]
        # L 原点取两条顶端的中点：左条顶端 y=−2 mm、右条 +2 mm（右 − 左 = 4 mm）
        self.assertAlmostEqual(left["T_L_S"]["translation_m"][1], -0.002, places=9)
        self.assertAlmostEqual(right["T_L_S"]["translation_m"][1], 0.002, places=9)
        self.assertAlmostEqual(lay["strip_relations"]["longitudinal_origin_offset_m"], 0.004, places=9)
        self.assertNotIn("longitudinal_origin_offset 未知", " ".join(lay["measurement"]["assumptions"]))

        def center_y(strip):
            c = strip["markers"][0]["corners_layout_m"]
            return (c[0][1] + c[2][1]) / 2

        self.assertAlmostEqual(center_y(right) - center_y(left), 0.004, places=9)

    def test_schema_validation_with_jsonschema_if_available(self) -> None:
        try:
            import jsonschema  # type: ignore
        except Exception:  # pragma: no cover
            self.skipTest("jsonschema 不可用（可选工具）")
        schema = json.loads((REPO_ROOT / "schemas" / "session" / "layout.schema.json").read_text(encoding="utf-8"))
        lay = layout_mod.build_layout(self.tpl, self.meas)
        jsonschema.validate(lay, schema)
        self.meas["mirror_reference"]["glass_thickness"] = _meas(0.005, "caliper")
        jsonschema.validate(layout_mod.build_layout(self.tpl, self.meas), schema)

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

    def test_registry_retries_transient_windows_index_denial(self) -> None:
        second = layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-02"))
        with tempfile.TemporaryDirectory() as tmp:
            layout_mod.register_layout(layout_mod.build_layout(self.tpl, self.meas), tmp)
            index = Path(tmp) / "index.json"
            denied = PermissionError(errno.EACCES, "access denied")
            denied.winerror = 5
            real_replace = os.replace

            def deny_once(src, dst):
                self.assertEqual(Path(dst), index)
                if replace.call_count == 1:
                    raise denied
                real_replace(src, dst)

            with mock.patch.object(layout_mod.os, "replace", side_effect=deny_once) as replace:
                _, created, result = layout_mod.register_layout(second, tmp)
            self.assertTrue(created)
            self.assertGreater(replace.call_count, 1)
            self.assertEqual([row["installation_id"] for row in result["layouts"]], ["inst-01", "inst-02"])
            self.assertEqual(json.loads(index.read_bytes()), result)
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_registry_waits_for_shared_index_read_before_retrying_replace(self) -> None:
        older = layout_mod.build_layout(self.tpl, self.meas)
        second = layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-02"))
        with tempfile.TemporaryDirectory() as tmp:
            original, _, _ = layout_mod.register_layout(older, tmp)
            index = Path(tmp) / "index.json"
            original_bytes = original.read_bytes()
            busy = PermissionError(errno.EACCES, "sharing violation")
            busy.winerror = 32
            real_read = Path.read_bytes
            real_replace = os.replace
            events = []

            def deny_once(src, dst):
                if not events:
                    events.append("replace denied")
                    raise busy
                self.assertEqual(events[-1], "checked")
                real_replace(src, dst)

            def read(path):
                if path == index and events:
                    if events[-1] == "replace denied":
                        events.append("read denied")
                        raise busy
                    events.append("checked")
                return real_read(path)

            with mock.patch.object(Path, "read_bytes", read), mock.patch.object(layout_mod.os, "replace", deny_once):
                _, created, result = layout_mod.register_layout(second, tmp)
            self.assertTrue(created)
            self.assertIn("read denied", events)
            self.assertEqual(original.read_bytes(), original_bytes)
            self.assertEqual(len(result["layouts"]), 2)
            self.assertEqual(json.loads(index.read_bytes()), result)
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_registry_reports_whether_record_was_saved_when_index_check_fails(self) -> None:
        second = layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-02"))
        for after_save in (False, True):
            with self.subTest(after_save=after_save), tempfile.TemporaryDirectory() as tmp:
                layout_mod.register_layout(layout_mod.build_layout(self.tpl, self.meas), tmp)
                index = Path(tmp) / "index.json"
                before = index.read_bytes()
                record = Path(tmp) / f"{second['layout_id']}.json"
                error = OSError(errno.EIO, "read failed")
                real_read = Path.read_bytes

                def read(path):
                    if path == index and record.exists() == after_save:
                        raise error
                    return real_read(path)

                with mock.patch.object(Path, "read_bytes", read):
                    with self.assertRaisesRegex(ContractError, "read failed") as caught:
                        layout_mod.register_layout(second, tmp)
                self.assertEqual("布局记录已保存" in str(caught.exception), after_save)
                self.assertEqual(record.exists(), after_save)
                self.assertEqual(index.read_bytes(), before)
                _, created, result = layout_mod.register_layout(second, tmp)
                self.assertNotEqual(created, after_save)
                self.assertEqual(len(result["layouts"]), 2)

    def test_registry_protects_foreign_index_that_appears_during_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "index.json"
            denied = PermissionError(errno.EACCES, "access denied")
            denied.winerror = 32
            other = b'{"other": "preserve this file"}'
            with mock.patch.object(layout_mod.os, "replace", side_effect=denied) as replace:
                with mock.patch.object(layout_mod.time, "sleep", side_effect=lambda _: index.write_bytes(other)):
                    with self.assertRaisesRegex(ContractError, "不能确认为布局索引"):
                        layout_mod.register_layout(layout_mod.build_layout(self.tpl, self.meas), tmp)
                replace.assert_called_once()
            self.assertEqual(index.read_bytes(), other)
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_registry_recovers_after_index_replace_failure(self) -> None:
        second = layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-02"))
        denied = PermissionError(errno.EACCES, "access denied")
        denied.winerror = 5
        for error in (denied, OSError(errno.ENOSPC, "disk full")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as tmp:
                layout_mod.register_layout(layout_mod.build_layout(self.tpl, self.meas), tmp)
                index = Path(tmp) / "index.json"
                before = index.read_bytes()
                record = Path(tmp) / f"{second['layout_id']}.json"

                # 用虚拟时钟推进等待，避免依赖机器负载或具体退避次数。
                with mock.patch.object(layout_mod, "time") as clock:
                    clock.monotonic.return_value = 0.0

                    def advance(seconds):
                        clock.monotonic.return_value += seconds
                        self.assertLessEqual(clock.monotonic.return_value, 1.01)

                    clock.sleep.side_effect = advance
                    with mock.patch.object(layout_mod.os, "replace", side_effect=error) as replace:
                        with self.assertRaisesRegex(ContractError, "布局记录.*已.*保存.*索引.*未.*更新.*重试") as caught:
                            layout_mod.register_layout(second, tmp)
                    self.assertIs(caught.exception.__cause__, error)
                    if error is denied:
                        self.assertGreater(replace.call_count, 1)
                        self.assertGreater(clock.monotonic.return_value, 0)
                    else:
                        replace.assert_called_once()
                        clock.sleep.assert_not_called()

                self.assertEqual(index.read_bytes(), before)
                self.assertEqual(layout_mod.load_layout(record), second)
                self.assertEqual(list(Path(tmp).glob("*.tmp")), [])
                path, created, result = layout_mod.register_layout(second, tmp)
                self.assertEqual((path, created), (record, False))
                self.assertEqual([row["installation_id"] for row in result["layouts"]], ["inst-01", "inst-02"])
                self.assertEqual(json.loads(index.read_bytes()), result)
                self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def _start_lock_holder(self, tmp: str, env: dict, seconds: str):
        proc = subprocess.Popen([sys.executable, "-c", _LOCK_HOLDER_SNIPPET, tmp, seconds], env=env, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        line = proc.stdout.readline()
        self.assertIn("locked", line)
        return proc

    @staticmethod
    def _stop(proc: subprocess.Popen) -> None:
        proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def test_registry_index_is_derived_and_registration_is_concurrency_safe(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "python"), PYTHONUTF8="1")
        meas_path = Path(tempfile.mkdtemp()) / "meas.json"
        meas_path.write_text(json.dumps(self.meas), encoding="utf-8")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                layout_mod.register_layout(layout_mod.build_layout(self.tpl, self.meas), tmp)
                # 记录已发布但索引未刷新（其他进程被中断）→ load_registry 按记录文件自愈，不写回
                layout_mod._publish_no_replace(Path(tmp) / "bench-A-01--inst-02.json", layout_mod._json_bytes(layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-02"))))
                stale = (Path(tmp) / "index.json").read_bytes()
                self.assertEqual(len(layout_mod.load_registry(tmp)["layouts"]), 2)
                self.assertEqual((Path(tmp) / "index.json").read_bytes(), stale)
                layout_mod.register_layout(layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-02")), tmp)
                self.assertEqual(len(layout_mod.load_registry(tmp)["layouts"]), 2)
                # 索引只是派生缓存：损坏后报错，可按目录内记录重建
                (Path(tmp) / "index.json").write_text("{broken", encoding="utf-8")
                with self.assertRaises(ContractError):
                    layout_mod.load_registry(tmp)
                self.assertEqual(len(layout_mod.load_registry(tmp, refresh=True)["layouts"]), 2)
                layout_mod.register_layout(layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-02")), tmp)
                self.assertEqual(len(layout_mod.load_registry(tmp)["layouts"]), 2)
                # 锁文件常驻；操作系统锁随持锁进程结束自动释放，不按计时删除
                lock = Path(tmp) / layout_mod.LOCK_NAME
                self.assertTrue(lock.exists())
                # 持锁进程被杀 → 锁立即释放，登记继续（没有任何“陈旧锁”需要清理）
                holder = self._start_lock_holder(tmp, env, "30")
                holder.kill()
                self._stop(holder)
                t0 = time.monotonic()
                _, created, _ = layout_mod.register_layout(layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-03")), tmp)
                self.assertTrue(created)
                self.assertLess(time.monotonic() - t0, 5)
                # 持锁进程仍在 → 等待超时给出契约错误，但记录已安全发布、索引未被改动
                holder = self._start_lock_holder(tmp, env, "30")
                index_before = (Path(tmp) / "index.json").read_bytes()
                try:
                    with mock.patch.object(layout_mod, "LOCK_WAIT_S", 0.3):
                        with self.assertRaisesRegex(ContractError, "锁"):
                            layout_mod.register_layout(layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-04")), tmp)
                finally:
                    holder.kill()
                    self._stop(holder)
                self.assertTrue((Path(tmp) / "bench-A-01--inst-04.json").exists())
                self.assertEqual((Path(tmp) / "index.json").read_bytes(), index_before)
                # 重试：同一记录幂等（不重写），索引补齐
                _, created, idx = layout_mod.register_layout(layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-04")), tmp)
                self.assertFalse(created)
                self.assertEqual(len(idx["layouts"]), 4)
                # 慢持锁者（1 s 后释放）→ 等待方在超时内拿到锁并成功
                holder = self._start_lock_holder(tmp, env, "1")
                _, created, idx = layout_mod.register_layout(layout_mod.build_layout(self.tpl, _measurement(self.tpl, "inst-05")), tmp)
                self.assertTrue(created)
                self._stop(holder)
                self.assertEqual(len(idx["layouts"]), 5)
                # 跨进程并发登记不同安装记录：全部成功
                procs = [subprocess.Popen([sys.executable, "-c", _REGISTER_SNIPPET, str(meas_path), f"inst-{i:02d}", tmp], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(10, 14)]
                for p in procs:
                    p.wait(timeout=60)
                for p in procs:
                    self.assertEqual(p.returncode, 0, p.stderr.read().decode("utf-8", "replace"))
                for p in procs:
                    self._stop(p)
                # 线程并发登记：全部成功，索引一致，无临时文件残留（锁文件常驻属正常）
                results: list[str] = []

                def worker(i: int) -> None:
                    lay = layout_mod.build_layout(self.tpl, _measurement(self.tpl, f"inst-{i:02d}"))
                    results.append(layout_mod.register_layout(lay, tmp)[0].name)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(6, 10)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(len(results), 4)
                self.assertEqual(len(layout_mod.load_registry(tmp)["layouts"]), 13)
                leftovers = [p.name for p in Path(tmp).iterdir() if p.name.endswith(".tmp")]
                self.assertEqual(leftovers, [])
        finally:
            meas_path.unlink(missing_ok=True)
            meas_path.parent.rmdir()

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

    def test_template_reference_binds_pages_seams_and_printed_codewords(self) -> None:
        for alternate in (
            targets.build_template("bench_A", page_size="A3"),
            targets.build_template("bench_A", family=builtin_family("sofast16h4")),
        ):
            with self.assertRaisesRegex(ContractError, "template"):
                layout_mod.build_layout(alternate, self.meas)
        for key in ("pages", "seams"):
            template = copy.deepcopy(self.tpl)
            template["strips"][0][key][0]["page_index" if key == "pages" else "tag_below"] += 1
            with self.assertRaisesRegex(ContractError, "template.strips"):
                layout_mod.build_layout(template, self.meas)
        template = copy.deepcopy(self.tpl)
        template["marker_family"]["codes"][0] ^= 1
        with self.assertRaisesRegex(ContractError, "marker_family"):
            layout_mod.build_layout(template, self.meas)
        with tempfile.TemporaryDirectory() as tmp:
            targets.write_template(self.tpl, tmp, svg=False)
            self.assertEqual(json.loads((Path(tmp) / "template-reference.json").read_text(encoding="utf-8")), self.meas["template"])

    def test_measured_gaps_relations_and_glass_round_trip(self) -> None:
        m = self.meas
        m["strips"][1]["seams"] = [{"seam_index": 1, "edge_gap_m": "unknown"}]
        m["strip_relations"]["longitudinal_origin_offset_m"] = _meas(0.004, "height gauge")
        m["strip_relations"]["relative_tilt"].update(tool="inclinometer", error_estimate_rad=0.001, resolution_rad=0.0005)
        glass = _meas(0.0042, "caliper")
        m["mirror_reference"]["glass_thickness"] = glass
        lay = layout_mod.build_layout(self.tpl, m)
        self.assertEqual(lay["strips"][0]["seams"][0]["edge_gap_m"], m["strips"][0]["seams"][0]["edge_gap_m"])
        self.assertEqual(lay["strips"][1]["seams"][0]["edge_gap_m"], "unknown")
        self.assertEqual(lay["measurement"]["strip_relations"], m["strip_relations"])
        self.assertEqual(lay["measurement"]["glass_thickness"], glass)
        self.assertEqual(lay["mirror_reference"]["glass_thickness"], 0.0042)
        with tempfile.TemporaryDirectory() as tmp:
            file, _, _ = layout_mod.register_layout(lay, tmp)
            m["strips"][0]["seams"][0]["edge_gap_m"]["measured"]["tool"] = "another ruler"
            with self.assertRaisesRegex(ContractError, "不覆盖历史"):
                layout_mod.register_layout(layout_mod.build_layout(self.tpl, m), tmp)
            self.assertEqual(layout_mod.load_layout(file)["strips"][0]["seams"][0]["edge_gap_m"]["measured"]["tool"], "steel ruler")
        m["strips"][0]["seams"] *= 2
        with self.assertRaisesRegex(ContractError, "seam_index=1 重复"):
            layout_mod.build_layout(self.tpl, m)

    def test_pose_constraints_preserve_left_right_geometry_and_check_conflicts(self) -> None:
        identity = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
        m = self.meas
        rel = m["strip_relations"]
        rel.update(longitudinal_origin_offset_m=_meas(0.004), relative_tilt="unknown", coplanarity="checked_coplanar")
        for index, sid, x, y in ((0, "left", -0.1, 0.001), (1, "right", 0.1015, 0.005)):
            m["strips"][index]["pose"] = {"T_L_S": Transform.from_pose("S_" + sid.upper(), "L", identity, (x, y, 0)).to_mapping()}
            lay = layout_mod.build_layout(self.tpl, m)
            left, right = lay["strips"]
            self.assertAlmostEqual(left["T_L_S"]["translation_m"][1], 0.001)
            self.assertAlmostEqual(right["T_L_S"]["translation_m"][1], 0.005)
            self.assertAlmostEqual(lay["strip_relations"]["longitudinal_origin_offset_m"], 0.004)
            def center(strip):
                corners = strip["markers"][0]["corners_layout_m"]
                return sum(c[1] for c in corners) / 4
            self.assertAlmostEqual(center(right) - center(left), 0.004)
            self.assertEqual(lay, layout_mod.build_layout(self.tpl, {**m, "strips": m["strips"][::-1]}))
        for key, value in (("center_separation_m", _meas(0.21)), ("longitudinal_origin_offset_m", _meas(-0.004)),
                           ("relative_tilt", {"angle_rad": 0.1, "axis": [0, 1, 0]}), ("coplanarity", "not_coplanar")):
            with self.subTest(key=key), self.assertRaises(ContractError):
                layout_mod.build_layout(self.tpl, {**m, "strip_relations": {**rel, key: value}})
        del m["strips"][0]["pose"]
        lay = layout_mod.build_layout(self.tpl, m)
        self.assertAlmostEqual(lay["strips"][0]["T_L_S"]["translation_m"][1], 0.001)
        del m["strips"][1]["pose"]
        rel.update(relative_tilt={"axis": [1, 0, 0], "angle_rad": 0.1})
        with self.assertRaisesRegex(ContractError, "checked_coplanar"):
            layout_mod.build_layout(self.tpl, m)

    def test_layout_id_separator_is_reserved_and_old_records_load(self) -> None:
        old = layout_mod.build_layout(self.tpl, self.meas)
        for name, installation in (("a--b", "c"), ("a", "b--c")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                m = copy.deepcopy(self.meas)
                m["layout_name"] = name
                m["installation"]["installation_id"] = installation
                with self.assertRaisesRegex(ContractError, "分隔符"):
                    layout_mod.build_layout(self.tpl, m)
                old["layout_name"] = name
                old["installation"]["installation_id"] = installation
                old["layout_id"] = "a--b--c"
                path = layout_mod.write_json(Path(tmp) / "a--b--c.json", old)
                self.assertEqual(layout_mod.load_layout(path), old)
                with self.assertRaisesRegex(ContractError, "分隔符"):
                    layout_mod.register_layout(old, tmp)
                self.assertEqual(layout_mod.load_registry(tmp)["layouts"][0]["path"], path.name)
        self.assertEqual(layout_mod.layout_id_for("a-b", "c-d"), "a-b--c-d")

    def test_parallel_depth_difference_requires_measured_poses(self) -> None:
        m = self.meas
        rotation = rotation_from_axis_angle([0, 1, 0], 0.1)
        m["strips"][0]["pose"] = {"T_L_S": Transform.from_pose("S_LEFT", "L", rotation, (-0.1, 0, 0)).to_mapping()}
        m["strip_relations"].update(coplanarity="not_coplanar", relative_tilt="unknown")
        with self.assertRaisesRegex(ContractError, "not_coplanar"):
            layout_mod.build_layout(self.tpl, m)
        m["strips"][1]["pose"] = {"T_L_S": Transform.from_pose("S_RIGHT", "L", rotation, (0.1015, 0, 0)).to_mapping()}
        self.assertFalse(layout_mod.build_layout(self.tpl, m)["strip_relations"]["coplanar_assumption"])

    def test_atomic_publish_unsupported_leaves_registry_retryable(self) -> None:
        lay = layout_mod.build_layout(self.tpl, self.meas)
        primitive = "rename" if os.name == "nt" else "link"
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(layout_mod.os, primitive, side_effect=OSError(errno.ENOTSUP, "unsupported")):
                with self.assertRaisesRegex(ContractError, "原子发布"):
                    layout_mod.register_layout(lay, tmp)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            self.assertTrue(layout_mod.register_layout(lay, tmp)[1])
            self.assertFalse(layout_mod.register_layout(lay, tmp)[1])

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

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _layout(self) -> dict:
        return layout_mod.build_layout(targets.build_template("bench_A"), _measurement(targets.build_template("bench_A")))

    def _nominal_layout(self, preset: str) -> dict:
        tpl_file = targets.write_template(targets.build_template(preset), self.tmp / preset, svg=False)[0]
        return vis.load_layout_for_visibility(tpl_file)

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

    def test_required_distance_considers_both_axes_and_all_corners(self) -> None:
        # 长条：纵向才是限制因素（19 枚、约 1.1 m），只看横向会把所需距离严重低估
        long_layout = self._nominal_layout("channel_B")
        st = vis.evaluate_station(long_layout, self.CAM, vis.facing_transform("C", "L", 0.0, 0.0, 0.6))
        self.assertGreater(st["required_distance_for_all_tags_m"], 3.0)
        # 与相机当前距离无关：退远后所需距离不变
        st_far = vis.evaluate_station(long_layout, self.CAM, vis.facing_transform("C", "L", 0.0, 0.0, 3.0))
        self.assertAlmostEqual(st_far["required_distance_for_all_tags_m"], st["required_distance_for_all_tags_m"], places=9)
        # 短条：纵向（420 mm）而非横向决定所需距离
        need_y = 0.405 * self.CAM.fy_px / (self.CAM.height_px / 2 - 8)
        st = vis.evaluate_station(self._layout(), self.CAM, vis.facing_transform("C", "L", 0.0, 0.0, 0.6))
        self.assertAlmostEqual(st["required_distance_for_all_tags_m"], need_y, delta=0.02)

    def test_offset_principal_point_uses_each_edge(self) -> None:
        # 角点跨度 0.22 x 0.22 m。每次将一条边置于距主点 92 px 处。
        corners = [[-0.11, 0.11, 0], [0.11, 0.11, 0], [0.11, -0.11, 0], [-0.11, -0.11, 0]]
        layout = {"strips": [{"strip_id": "left", "markers": [{"tag_id": 0, "corners_layout_m": corners}]}]}
        station = vis.facing_transform("C", "L", 0, 0, 0.2)
        for cx, cy in ((900, 500), (100, 500), (500, 900), (500, 100)):
            cam = vis.CameraModel(1000, 1000, 1000, 1000, cx, cy, "calibrated")
            required = vis.evaluate_station(layout, cam, station)["required_distance_for_all_tags_m"]
            self.assertAlmostEqual(required, 110 / 92)
            pts = [cam.project((x, -y, required)) for x, y, _ in corners]
            self.assertTrue(all(8 - 1e-9 <= v <= 992 + 1e-9 for pt in pts for v in pt))
        for hfov in (60, 115):
            cam = vis.CameraModel.from_mapping({"width_px": 1000, "height_px": 1000, "cx_px": 900, "hfov_deg": hfov})
            self.assertAlmostEqual(cam.hfov_deg, hfov)
        cam = vis.CameraModel(1000, 1000, 1000, 1000, 0, 500, "calibrated")
        self.assertIsNone(vis.evaluate_station(layout, cam, station)["required_distance_for_all_tags_m"])

    def test_all_projected_markers_face_away_from_camera(self) -> None:
        layout = self._layout()
        # 相机位于印刷面背后，光轴仍朝向标签。
        pose = Transform.from_pose("C", "L", ((-1, 0, 0), (0, -1, 0), (0, 0, 1)), (0, -0.2, -0.6))
        camera = vis.CameraModel(1000, 1000, 1000, 1000, 500, 500, "calibrated")
        st = vis.evaluate_station(layout, camera, pose)
        self.assertTrue(all(m["inside_image"] for m in st["markers"]))
        self.assertTrue(all(not m["front_facing"] and m["incidence_deg"] > 90 for m in st["markers"]))
        self.assertEqual(st["status"], vis.STATUS_INSUFFICIENT)
        self.assertEqual(st["strips_visible"], [])
        self.assertIn("back_face", {issue["code"] for issue in st["issues"]})
        self.assertIsNotNone(st["framing_distance_range_m"])

    def test_framing_upper_bound_in_path_report_and_cli(self) -> None:
        layout = self._layout()
        corners = [[0.01, 0.02, 0], [0.04, 0.02, 0], [0.04, -0.02, 0], [0.01, -0.02, 0]]
        layout["strips"] = [{"strip_id": "left", "markers": [{"tag_id": 0, "corners_layout_m": corners}]}]
        cam = vis.CameraModel(1000, 1000, 1000, 1000, 5, 500, "calibrated")
        stations = vis.raster_stations(0, 0, 0.1, 0, 4.0)
        report = vis.evaluate_path(layout, cam, stations)
        st = report["stations"][0]
        bounds = st["framing_distance_range_m"]
        self.assertAlmostEqual(bounds["min"], 20 / 492)
        self.assertAlmostEqual(bounds["max"], 10 / 3)
        self.assertEqual(st["required_distance_for_all_tags_m"], bounds["min"])
        self.assertEqual(report["summary"]["common_framing_distance_range_m"], bounds)
        self.assertFalse(st["markers"][0]["inside_image"])
        self.assertTrue(st["markers"][0]["front_facing"])
        self.assertIn(f"[{bounds['min']:.6g}, {bounds['max']:.6g}]", "\n".join(vis.summarize_lines(report)))
        # 右移相机后所有角点落在主点左侧，无任何可行工作距离。
        report = vis.evaluate_path(layout, cam, stations + vis.raster_stations(0.1, 0.1, 0.1, 0, 4.0))
        self.assertIsNone(report["stations"][1]["framing_distance_range_m"])
        self.assertIsNone(report["summary"]["common_framing_distance_range_m"])
        self.assertIn("无法让全部角点入画", "\n".join(vis.summarize_lines(report)))

    def test_grazing_view_catches_diagonal_collapse(self) -> None:
        # 标记绕对角轴 [1,1,0] 倾斜 75°：投影成“塌缩菱形”，边长比接近 1 但入射角很大
        lay = self._layout()
        R = rotation_from_axis_angle([1, 1, 0], math.radians(75.0))
        for strip in lay["strips"]:
            for m in strip["markers"]:
                c = m["corners_layout_m"]
                center = [sum(p[k] for p in c) / 4 for k in range(3)]
                m["corners_layout_m"] = [[center[k] + sum(R[k][j] * (p[j] - center[j]) for j in range(3)) for k in range(3)] for p in c]
        st = vis.evaluate_station(lay, self.CAM, vis.facing_transform("C", "L", 0.0, -0.2, 0.5))
        visible = [m for m in st["markers"] if m["visible"]]
        self.assertTrue(visible)
        # 正对标记中心看：边长比接近 1（菱形），只有入射角判据能发现问题
        center = [sum(p[k] for p in lay["strips"][0]["markers"][3]["corners_layout_m"]) / 4 for k in range(3)]
        st = vis.evaluate_station(lay, self.CAM, vis.facing_transform("C", "L", center[0], center[1], 0.5))
        central = [m for m in st["markers"] if m["visible"] and abs(m["center_px"][0] - self.CAM.width_px / 2) < 10 and abs(m["center_px"][1] - self.CAM.height_px / 2) < 10]
        self.assertEqual([m["tag_id"] for m in central], [3])
        self.assertGreater(central[0]["foreshortening"], 0.95)  # 边长比判据看不出问题
        self.assertGreater(central[0]["incidence_deg"], 70)
        self.assertLess(central[0]["area_ratio"], 0.3)
        self.assertIn("grazing_view", {i["code"] for i in st["issues"]})


class CliPr05Tests(unittest.TestCase):
    def test_template_register_check_visibility_chain(self) -> None:
        env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "python"), PYTHONUTF8="1")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)

            def run(*args):
                r = subprocess.run([sys.executable, "-m", "mirror_cli", *args], cwd=REPO_ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
                return r

            r = run("template", "--preset", "channel_B", "--family", "sofast16h4", "--output", str(tmp / "tpl"), "--no-svg")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("template_id", r.stdout)
            self.assertNotIn("template_hash", r.stdout)
            self.assertTrue((tmp / "tpl" / "template.pdf").exists())
            tpl = targets.load_template(tmp / "tpl" / "template.json")
            self.assertEqual(tpl["marker_family"]["family"], "sofast16h4")
            # --family 与 --codes-file 互斥；未知族名 → 契约错误而非 traceback
            r = run("template", "--preset", "bench_A", "--family", "nope", "--output", str(tmp / "tpl2"), "--no-svg")
            self.assertEqual(r.returncode, 1)
            self.assertIn("标记族", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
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
