"""实测布局登记：由模板 + 人工测量生成版本化的 layout.json。

实施方案 §4.4 第 5–8 步、§11.2 与 PR-05：实测标记尺寸、打印缩放、拼缝、
双条相对三维位置及镜面参考关系写入 ``layout.json``；未知值写
``"unknown"``，不得用模板默认值填成实测值。

身份与版本（不依赖内容哈希）：``layout_id = <layout_name>--<installation_id>``，
两段都是受限标识（可直接作文件名）；条带被移动、重贴或重印即新的安装记录
（新的 ``installation_id``），登记为新 ``layout_id``，历史记录不会被覆盖。
与模板的绑定靠 ``template_id`` + ``template_version`` 及可核对的标称字段。

测量文件（``measurement.json``）结构见 docs/human/h02-h04-strip-template-and-layout.md。
本模块只依赖标准库。
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import threading
import time
from pathlib import Path
from typing import Any

from .contracts import SCHEMA_VERSION, PROVENANCES, ContractError, check_enum, check_identifier, check_number
from .session import validate_layout_document
from .transforms import Transform, rotation_from_axis_angle

MEASUREMENT_WHERE = "measurement.json"
UNKNOWN = "unknown"
#: layout_id = <layout_name>--<installation_id>，两段都是受限标识，同时用作登记文件名
LAYOUT_ID_SEPARATOR = "--"
INDEX_NAME = "index.json"
#: 索引重建用的操作系统锁文件：持久存在（0 字节），字节段锁由操作系统随持有进程结束自动释放，
#: 不按计时器删除，因此既不会误删活跃锁，也不会把正在等待的进程放进临界区
LOCK_NAME = "index.lock"
LOCK_WAIT_S = 10.0


# ---------------------------------------------------------------------------
# 测量值对象
# ---------------------------------------------------------------------------


def parse_measurement_value(value: object, where: str, *, allow_unknown: bool = True) -> dict | str:
    """校验 ``{"measured": {"value", "tool", "resolution_m", "error_estimate_m"}}`` 或 ``"unknown"``。"""
    if value == UNKNOWN:
        if not allow_unknown:
            raise ContractError(f"{where}: 必须是实测值，不能是 \"unknown\"")
        return UNKNOWN
    if not isinstance(value, dict) or not isinstance(value.get("measured"), dict):
        raise ContractError(f'{where}: 必须是 {{"measured": {{"value": ...}}}} 或 "unknown"')
    m = value["measured"]
    check_number(m.get("value"), "measured.value", where)
    for key in ("tool",):
        if key in m and not isinstance(m[key], str):
            raise ContractError(f"{where}: measured.{key} 必须是字符串")
    for key in ("resolution_m", "error_estimate_m"):
        if key in m:
            check_number(m[key], f"measured.{key}", where, minimum=0)
    return {"measured": m}


def _measured_number(value: object, where: str) -> float:
    parsed = parse_measurement_value(value, where, allow_unknown=False)
    return float(parsed["measured"]["value"])  # type: ignore[index]


def _unknown_or_number(value: object, where: str) -> float | None:
    if value is None or value == UNKNOWN:
        return None
    return _measured_number(value, where)


def _side_record(side_in: dict, nominal_mm: float, scale_x: float, scale_y: float, where: str) -> tuple[float, float, Any]:
    """返回 (横向边长 m, 纵向边长 m, side_length_m 文档值)。

    实测分量保留原始测量记录（tool / resolution_m / error_estimate_m）；未实测的分量
    按标称边长 × 打印缩放处理并明确标注来源，不冒充实测。两者都未实测时文档值为 "unknown"。
    """
    h_in = _unknown_or_number(side_in.get("horizontal_m"), f"{where}: tag_side.horizontal_m")
    v_in = _unknown_or_number(side_in.get("vertical_m"), f"{where}: tag_side.vertical_m")
    nominal_h = nominal_mm / 1000.0 * scale_x
    nominal_v = nominal_mm / 1000.0 * scale_y
    if h_in is None and v_in is None:
        return nominal_h, nominal_v, UNKNOWN

    def axis(measured: float | None, nominal: float, key: str, scale_label: str) -> tuple[float, dict]:
        if measured is None:
            return nominal, {"value": nominal, "source": f"nominal tag_side_mm × print_scale.{scale_label}（非实测）"}
        raw = side_in[key]["measured"]
        return measured, {k: raw[k] for k in ("value", "tool", "resolution_m", "error_estimate_m") if k in raw}

    h, rec_h = axis(h_in, nominal_h, "horizontal_m", "x")
    v, rec_v = axis(v_in, nominal_v, "vertical_m", "y")
    measured: dict[str, Any] = {"value": (h + v) / 2, "horizontal_m": h, "vertical_m": v, "horizontal": rec_h, "vertical": rec_v}
    if h_in is not None and v_in is not None:
        if "tool" in rec_h and "tool" in rec_v:
            measured["tool"] = rec_h["tool"] if rec_h["tool"] == rec_v["tool"] else f"{rec_h['tool']} / {rec_v['tool']}"
        if "error_estimate_m" in rec_h and "error_estimate_m" in rec_v:
            measured["error_estimate_m"] = max(rec_h["error_estimate_m"], rec_v["error_estimate_m"])
    return h, v, {"measured": measured}


def load_json_document(path: str | Path, where: str = "") -> Any:
    path = Path(path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError(f"{where or path}: 无法读取 JSON（{exc}）") from exc


# ---------------------------------------------------------------------------
# 由模板 + 测量构建布局
# ---------------------------------------------------------------------------


def build_layout(template: dict, measurement: dict) -> dict:
    """根据 template.json 与实测记录生成 layout.json（含派生的 layout_id）。"""
    where = MEASUREMENT_WHERE
    if not isinstance(measurement, dict):
        raise ContractError(f"{where}: 根节点必须是对象")
    for key in ("schema_version", "provenance", "layout_name", "template", "mirror_reference", "installation"):
        if key not in measurement:
            raise ContractError(f"{where}: 缺少必需字段 {key!r}")
    if measurement["schema_version"] != SCHEMA_VERSION:
        raise ContractError(f"{where}: schema_version 必须是 {SCHEMA_VERSION}")
    check_enum(measurement["provenance"], PROVENANCES, "provenance", where)
    name = check_identifier(measurement["layout_name"], "layout_name", where)
    tpl_ref = measurement["template"]
    if not isinstance(tpl_ref, dict):
        raise ContractError(f"{where}: template 必须是对象（template_id、template_version）")
    for key in ("template_id", "template_version"):
        if tpl_ref.get(key) != template.get(key):
            raise ContractError(
                f"{where}: template.{key} 与模板不匹配（测量 {tpl_ref.get(key)!r}，模板 {template.get(key)!r}）；"
                "重印或改动模板后必须按新模板重新测量"
            )

    template_strips = {s["strip_id"]: s for s in template["strips"]}
    measured_strips = measurement.get("strips")
    if not isinstance(measured_strips, list) or not measured_strips:
        raise ContractError(f"{where}: strips 必须是非空数组")
    seen: set[str] = set()
    for i, s in enumerate(measured_strips):
        sw = f"{where}: strips[{i}]"
        if not isinstance(s, dict) or not isinstance(s.get("strip_id"), str):
            raise ContractError(f"{sw}: 必须是含 strip_id 的对象")
        if s["strip_id"] not in template_strips:
            raise ContractError(f"{sw}: strip_id={s['strip_id']!r} 不在模板中（可用：{sorted(template_strips)}）")
        if s["strip_id"] in seen:
            raise ContractError(f"{sw}: strip_id={s['strip_id']!r} 重复")
        seen.add(s["strip_id"])
    missing = sorted(set(template_strips) - seen)
    if missing:
        raise ContractError(f"{where}: 模板中的条带 {missing} 没有测量记录")

    # 打印缩放：相对 100 mm 检查线的实测长度 / 0.1
    scale = measurement.get("print_scale", {})
    if not isinstance(scale, dict):
        raise ContractError(f"{where}: print_scale 必须是对象")
    scale_x = _unknown_or_number(scale.get("x"), f"{where}: print_scale.x")
    scale_y = _unknown_or_number(scale.get("y"), f"{where}: print_scale.y")
    assumptions: list[str] = []
    if scale_x is None:
        assumptions.append("print_scale.x 未知：横向按标称 1.0 处理（非实测）")
        scale_x = 1.0
    if scale_y is None:
        assumptions.append("print_scale.y 未知：纵向按标称 1.0 处理（非实测）")
        scale_y = 1.0
    for label, v in (("x", scale_x), ("y", scale_y)):
        if not (0.9 <= v <= 1.1):
            raise ContractError(f"{where}: print_scale.{label}={v} 偏离 1.0 超过 10%，请检查打印设置或测量单位")

    relations_in = measurement.get("strip_relations", {})
    if not isinstance(relations_in, dict):
        raise ContractError(f"{where}: strip_relations 必须是对象")
    sep_meas = _unknown_or_number(relations_in.get("center_separation_m"), f"{where}: strip_relations.center_separation_m")
    offset_meas = _unknown_or_number(relations_in.get("longitudinal_origin_offset_m"), f"{where}: strip_relations.longitudinal_origin_offset_m")
    tilt_in = relations_in.get("relative_tilt", UNKNOWN)
    tilt_angle = None
    tilt_axis = (1.0, 0.0, 0.0)
    if tilt_in != UNKNOWN and tilt_in is not None:
        if not isinstance(tilt_in, dict) or "angle_rad" not in tilt_in:
            raise ContractError(f'{where}: relative_tilt 必须是 {{"axis": [..], "angle_rad": ..}} 或 "unknown"')
        tilt_angle = check_number(tilt_in["angle_rad"], "relative_tilt.angle_rad", where)
        tilt_axis = tilt_in.get("axis", [1.0, 0.0, 0.0])
        if not isinstance(tilt_axis, list) or len(tilt_axis) != 3:
            raise ContractError(f"{where}: relative_tilt.axis 必须是 3 个数值分量")
    coplanarity = relations_in.get("coplanarity", UNKNOWN)
    if coplanarity not in (UNKNOWN, "checked_coplanar", "not_coplanar"):
        raise ContractError(f'{where}: coplanarity 必须是 "checked_coplanar"、"not_coplanar" 或 "unknown"')

    nominal_sep_mm = float(template["nominal_center_separation_mm"])
    sep_m = sep_meas if sep_meas is not None else nominal_sep_mm / 1000.0
    if sep_meas is None:
        assumptions.append("center_separation 未知：按模板标称间距处理（非实测）")

    strips_out = []
    for s in measured_strips:
        sid = s["strip_id"]
        sw = f"{where}: strips[{sid}]"
        tstrip = template_strips[sid]
        x_nominal_mm = tstrip["x_center_layout_mm"]
        # 标称位姿：中线位置；两条时左负右正；间距用实测值
        if len(template_strips) >= 2 and x_nominal_mm != 0:
            x_pose = (-sep_m / 2) if x_nominal_mm < 0 else (sep_m / 2)
        else:
            x_pose = 0.0
        # 纵向高差 δ = 右条顶端 − 左条顶端：差分进入几何——L 原点取两条顶端的中点，
        # 左条顶端 y = −δ/2、右条 y = +δ/2（与 layout_frame 描述一致）；单条或未实测时为 0
        if offset_meas is not None and len(template_strips) >= 2 and x_nominal_mm != 0:
            dy_pose = offset_meas / 2 if x_nominal_mm > 0 else -offset_meas / 2
        else:
            dy_pose = 0.0
        if offset_meas is None and len(template_strips) >= 2 and x_nominal_mm > 0:
            assumptions.append("longitudinal_origin_offset 未知：右条顶端按与左条等高处理（非实测）")
        pose_in = s.get("pose")
        if pose_in:
            T_L_S = Transform.from_mapping(pose_in.get("T_L_S"), f"{sw}: pose.T_L_S")
            if T_L_S.from_frame != f"S_{sid}".upper() or T_L_S.to_frame != "L":
                raise ContractError(f"{sw}: pose.T_L_S 的 from/to 必须是 S_{sid.upper()} -> L")
            pose_source = "measured_pose"
        else:
            R = rotation_from_axis_angle(tilt_axis, tilt_angle, f"{where}: relative_tilt.axis") if (tilt_angle and x_nominal_mm > 0) else ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
            T_L_S = Transform.from_pose(f"S_{sid}".upper(), "L", R, (x_pose, dy_pose, 0.0))
            pose_source = "nominal_with_measured_relations"
            if tilt_angle and x_nominal_mm > 0:
                assumptions.append("relative_tilt 仅作用于右条（相对左条）")
        if sep_meas is None and len(template_strips) >= 2 and x_nominal_mm != 0:
            assumptions.append(f"{sid}: 中线位置按标称间距处理（非实测）")

        # 标记边长：条带级实测 + 逐枚覆盖；未实测的分量按标称边长 × 打印缩放处理（非实测）
        side_nominal_mm = float(template["strip"]["tag_side_mm"])
        side_in = s.get("tag_side", {})
        if not isinstance(side_in, dict):
            raise ContractError(f"{sw}: tag_side 必须是对象（horizontal_m / vertical_m）")
        side_measured = _unknown_or_number(side_in.get("horizontal_m"), f"{sw}: tag_side.horizontal_m") is not None or _unknown_or_number(
            side_in.get("vertical_m"), f"{sw}: tag_side.vertical_m"
        ) is not None
        if not side_measured:
            assumptions.append(f"{sid}.tag_side 未实测：按标称边长 × 打印缩放处理（非实测）")
        tag_ids = [m["tag_id"] for m in tstrip["markers"]]
        center_s_mm = {m["tag_id"]: m["center_s_mm"] for m in tstrip["markers"]}
        # sides[tag_id] = (横向边长, 纵向边长, side_length_m 文档值)
        sides: dict[int, tuple[float, float, Any]] = {tid: _side_record(side_in, side_nominal_mm, scale_x, scale_y, sw) for tid in tag_ids}
        per_tag_in = s.get("tags", {})
        if not isinstance(per_tag_in, dict):
            raise ContractError(f"{sw}: tags 必须是对象（tag_id -> 测量）")
        for key, tag_in in per_tag_in.items():
            if not isinstance(key, str) or not key.isdigit() or int(key) not in sides or not isinstance(tag_in, dict):
                raise ContractError(f"{sw}: tags[{key!r}] 必须是模板内 tag_id 指向的对象")
            # 逐枚覆盖继承条带级实测值；只写 "unknown" 的分量回到标称 × 打印缩放
            sides[int(key)] = _side_record({**side_in, **tag_in}, side_nominal_mm, scale_x, scale_y, f"{sw}: tags[{key!r}]")

        # 拼缝：实测边距 → 累计纵向偏移
        seam_shift_m = {tid: 0.0 for tid in tag_ids}
        seams_in = s.get("seams", [])
        if not isinstance(seams_in, list):
            raise ContractError(f"{sw}: seams 必须是数组")
        measured_seam_ids = set()
        for j, seam in enumerate(seams_in):
            seamw = f"{sw}: seams[{j}]"
            if not isinstance(seam, dict) or isinstance(seam.get("seam_index"), bool) or not isinstance(seam.get("seam_index"), int):
                raise ContractError(f"{seamw}: 必须是含整数 seam_index 的对象")
            match = [t for t in tstrip["seams"] if t["seam_index"] == seam["seam_index"]]
            if not match:
                raise ContractError(f"{seamw}: seam_index={seam['seam_index']} 不在模板中（可用：{[t['seam_index'] for t in tstrip['seams']]}）")
            tseam = match[0]
            measured_seam_ids.add(seam["seam_index"])
            gap = _measured_number(seam.get("edge_gap_m"), f"{seamw}: edge_gap_m")
            # 应有边距按缩放后的标记中心与实际（实测/覆盖）边长计算，而不是标称值：
            # 完美等比缩放的打印实测边距 = 标称边距 × scale，修正量应为 0
            above, below = tseam["tag_above"], tseam["tag_below"]
            expected = (center_s_mm[below] / 1000.0 * scale_y - sides[below][1] / 2) - (center_s_mm[above] / 1000.0 * scale_y + sides[above][1] / 2)
            delta = gap - expected
            for tag_id in seam_shift_m:
                if tag_id >= tseam["tag_below"]:
                    seam_shift_m[tag_id] += delta
            tseam = dict(tseam)
            tseam["measured_edge_gap_m"] = gap
        for tseam in tstrip["seams"]:
            if tseam["seam_index"] not in measured_seam_ids:
                assumptions.append(f"{sid} 接缝 {tseam['seam_index']} 未实测：按标称边距处理（非实测）")

        markers_out = []
        for m in tstrip["markers"]:
            tag_id = m["tag_id"]
            # 条带局部坐标（米）：顶端中线为原点，向下为 +s；打印缩放关于该原点；
            # 拼缝实测边距与应有边距之差 → 接缝以下标记整体下移（累计）
            h, v, side_value = sides[tag_id]
            s_center_m = m["center_s_mm"] / 1000.0 * scale_y + seam_shift_m[tag_id]
            corners_strip = [(-h / 2, s_center_m - v / 2), (h / 2, s_center_m - v / 2), (h / 2, s_center_m + v / 2), (-h / 2, s_center_m + v / 2)]
            corners = [list(T_L_S.apply_point((u, -sv, 0.0))) for u, sv in corners_strip]
            markers_out.append({"tag_id": tag_id, "corners_layout_m": [[round(c, 6) for c in corner] for corner in corners], "side_length_m": side_value})
        strips_out.append(
            {
                "strip_id": sid,
                "T_L_S": T_L_S.to_mapping(),
                "pose_source": pose_source,
                "markers": markers_out,
            }
        )

    # 派生 strip_relations（按位姿计算，保留实测来源；标称值不冒充实测）
    relations_out: dict[str, Any] = {"coplanar_assumption": UNKNOWN}
    # 只有两条位姿都为实测时，相对量才算实测派生；否则保持 "unknown"
    poses_measured = all(s["pose_source"] == "measured_pose" for s in strips_out)
    if len(strips_out) >= 2:
        left, right = strips_out[0], strips_out[1]
        T_L_SL = Transform.from_mapping(left["T_L_S"], "T_L_SL")
        T_L_SR = Transform.from_mapping(right["T_L_S"], "T_L_SR")
        o_l, o_r = T_L_SL.translation_m, T_L_SR.translation_m
        if sep_meas is not None:
            relations_out["center_separation_m"] = {"measured": {"value": sep_meas, "source": "measured center_separation_m"}}
        elif poses_measured:
            relations_out["center_separation_m"] = {"measured": {"value": abs(o_r[0] - o_l[0]), "derived_from": "measured strip poses"}}
        else:
            relations_out["center_separation_m"] = UNKNOWN  # 标称间距只写在 assumptions
        if offset_meas is not None:
            relations_out["longitudinal_origin_offset_m"] = offset_meas
        elif poses_measured:
            relations_out["longitudinal_origin_offset_m"] = o_r[1] - o_l[1]
        else:
            relations_out["longitudinal_origin_offset_m"] = UNKNOWN
        R_rel = tuple(tuple(sum(T_L_SR.rotation[i][k] * T_L_SL.rotation[j][k] for k in range(3)) for j in range(3)) for i in range(3))
        trace = sum(R_rel[i][i] for i in range(3))
        angle = math.acos(max(-1.0, min(1.0, (trace - 1) / 2)))
        relations_out["relative_tilt"] = {"angle_rad": round(angle, 9), "source": "derived from strip poses"}
        relations_out["coplanar_assumption"] = {"checked_coplanar": True, "not_coplanar": False}.get(coplanarity, UNKNOWN)
    else:
        relations_out["coplanar_assumption"] = UNKNOWN

    mirror_in = measurement["mirror_reference"]
    if not isinstance(mirror_in, dict):
        raise ContractError(f"{where}: mirror_reference 必须是对象")
    T_M_L = Transform.from_mapping(mirror_in.get("T_M_L"), f"{where}: mirror_reference.T_M_L")
    if T_M_L.from_frame != "L" or T_M_L.to_frame != "M":
        raise ContractError(f"{where}: mirror_reference.T_M_L 的 from/to 必须是 L -> M")
    method = mirror_in.get("method")
    if not isinstance(method, str) or not method:
        raise ContractError(f"{where}: mirror_reference.method 必须是非空字符串（说明参考关系如何得到）")
    glass = mirror_in.get("glass_thickness", UNKNOWN)
    if glass != UNKNOWN:
        parse_measurement_value(glass, f"{where}: glass_thickness")
    unc = mirror_in.get("uncertainty", UNKNOWN)
    if unc != UNKNOWN and not isinstance(unc, dict):
        raise ContractError(f"{where}: mirror_reference.uncertainty 必须是对象或 \"unknown\"")

    inst = measurement["installation"]
    if not isinstance(inst, dict) or not isinstance(inst.get("installed_utc"), str) or not isinstance(inst.get("operator"), str):
        raise ContractError(f"{where}: installation 必须含 installed_utc 与 operator 字符串")
    install_id = check_identifier(inst.get("installation_id"), "installation.installation_id", where)
    photos = inst.get("photos", [])
    if not isinstance(photos, list) or not all(isinstance(p, str) for p in photos):
        raise ContractError(f"{where}: installation.photos 必须是字符串数组")

    layout = {
        "schema_version": SCHEMA_VERSION,
        "provenance": measurement["provenance"],
        "layout_id": layout_id_for(name, install_id),
        "layout_name": name,
        "template": {
            "template_id": template["template_id"],
            "template_version": template["template_version"],
            # 可核对的语义字段：与每页页眉 "TEMPLATE <id> v<n>" 和页面上的标称尺寸对照
            "nominal": {
                "page_size": template["page"]["size"],
                "segment_mm": template["page"]["segment_mm"],
                "strip_width_mm": template["strip"]["width_mm"],
                "tag_side_mm": template["strip"]["tag_side_mm"],
                "pitch_mm": template["strip"]["pitch_mm"],
                "nominal_center_separation_mm": template["nominal_center_separation_mm"],
            },
        },
        "marker_family": {
            "detector": template["marker_family"]["detector"],
            "family": template["marker_family"]["family"],
            "boundary": template["marker_family"]["boundary"],
            "bit_layout": template["marker_family"]["bit_layout"],
            "grid_size": template["marker_family"]["grid_size"],
            "border_cells": template["marker_family"]["border_cells"],
        },
        "layout_frame": template["layout_frame"],
        "strips": strips_out,
        "strip_relations": relations_out,
        "mirror_reference": {"T_M_L": T_M_L.to_mapping(), "method": method, "glass_thickness": glass, "uncertainty": unc},
        "measurement": {
            "print_scale": {"x": scale.get("x", UNKNOWN), "y": scale.get("y", UNKNOWN)},
            "assumptions": assumptions,
            "notes": measurement.get("notes", []),
        },
        "installation": {
            "installation_id": install_id,
            "installed_utc": inst["installed_utc"],
            "operator": inst["operator"],
            "photos": photos,
        },
    }
    validate_layout_document(layout, "layout.json")
    return layout


def layout_id_for(layout_name: object, installation_id: object, where: str = "layout") -> str:
    """记录 ID 由两个受限标识组成，同时用作登记文件名。"""
    check_identifier(layout_name, "layout_name", where)
    check_identifier(installation_id, "installation_id", where)
    return f"{layout_name}{LAYOUT_ID_SEPARATOR}{installation_id}"


def check_layout_id(layout: dict, where: str = "layout.json") -> None:
    """layout_id 必须等于 ``<layout_name>--<installation.installation_id>``（不依赖内容哈希）。"""
    inst = layout.get("installation")
    inst_id = inst.get("installation_id") if isinstance(inst, dict) else None
    if layout.get("layout_id") != layout_id_for(layout.get("layout_name"), inst_id, where):
        raise ContractError(
            f"{where}: layout_id={layout.get('layout_id')!r} 必须是 <layout_name>--<installation_id>"
            f"（实际 {layout.get('layout_name')!r} / {inst_id!r}）；条带移动、重贴或重印后必须用新的安装记录标识重新登记"
        )


def write_json(path: str | Path, doc: Any) -> Path:
    path = Path(path)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _json_bytes(doc: Any) -> bytes:
    return (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _tmp_path(path: Path) -> Path:
    """同目录临时文件名：含进程号与线程号，并发进程/线程互不冲突。"""
    return path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")


def _write_tmp(tmp: Path, data: bytes) -> None:
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _atomic_write(path: Path, data: bytes) -> None:
    """先写临时文件再 ``os.replace``：中断只会留下 ``.tmp``，不会损坏既有文件（只用于可覆盖的派生索引）。"""
    tmp = _tmp_path(path)
    try:
        _write_tmp(tmp, data)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _publish_no_replace(path: Path, data: bytes) -> bool:
    """以“目标已存在即失败”的原子操作发布记录文件，返回是否由本次创建。

    Windows 用 ``os.rename``（目标存在抛 FileExistsError）；POSIX 用 ``os.link``
    再删临时文件；文件系统不支持硬链接时回退 ``O_CREAT | O_EXCL`` 直接写入。
    任何路径都不会覆盖已存在的记录。
    """
    if path.exists():
        return False
    tmp = _tmp_path(path)
    try:
        _write_tmp(tmp, data)
        try:
            if os.name == "nt":
                os.rename(tmp, path)
            else:
                os.link(tmp, path)
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EMLINK, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
                raise
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                return False
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        return True
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK, errno.EWOULDBLOCK})


def _lock_call(lock: Path, acquire) -> bool:
    """执行非阻塞加锁：锁被他人持有返回 False；其他错误（如文件系统不支持锁）给出明确错误。"""
    try:
        acquire()
    except OSError as exc:
        if exc.errno in _BUSY_ERRNOS or isinstance(exc, BlockingIOError):
            return False
        raise ContractError(f"{lock}: 无法获取登记表锁（{exc}）") from exc
    return True


def _unlock(fd: int) -> None:
    with contextlib.suppress(OSError):
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _registry_lock(registry_dir: Path):
    """用操作系统字节段锁串行化索引重建。

    锁作用于持久的 0 字节 ``index.lock``：锁随持有进程结束自动释放，文件本身从不删除，
    因此没有“按时间判定陈旧锁”的竞态——等待方要么在 ``LOCK_WAIT_S`` 内拿到锁，要么得到
    明确错误（此时记录已安全发布，只是索引尚未刷新）。同一进程内的多个线程同样互斥。
    """
    lock = registry_dir / LOCK_NAME
    fd = os.open(lock, os.O_RDWR | os.O_CREAT)
    try:
        if os.name == "nt":
            import msvcrt

            def acquire() -> None:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

        else:
            import fcntl

            def acquire() -> None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        deadline = time.monotonic() + LOCK_WAIT_S
        while not _lock_call(lock, acquire):
            if time.monotonic() > deadline:
                raise ContractError(
                    f"{lock}: 登记表索引锁正被其他进程更新（等待 {LOCK_WAIT_S:g} s 超时）；"
                    "布局记录本身已安全发布，可重试 register 或用 load_registry(refresh=True) 重建索引"
                )
            time.sleep(0.05)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _index_entry(doc: dict, file_name: str) -> dict:
    inst = doc.get("installation") if isinstance(doc.get("installation"), dict) else {}
    tpl = doc.get("template") if isinstance(doc.get("template"), dict) else {}
    return {
        "layout_id": doc.get("layout_id"),
        "path": file_name,
        "layout_name": doc.get("layout_name"),
        "installation_id": inst.get("installation_id"),
        "template_id": tpl.get("template_id"),
        "template_version": tpl.get("template_version"),
        "installed_utc": inst.get("installed_utc"),
        "operator": inst.get("operator"),
    }


def rebuild_index(registry_dir: str | Path) -> dict:
    """由目录内的布局文件重建索引（索引只是派生缓存，记录文件才是事实来源）。"""
    registry_dir = Path(registry_dir)
    entries: list[dict] = []
    unreadable: list[str] = []
    for path in sorted(registry_dir.glob("*.json")):
        if path.name == INDEX_NAME or path.name.endswith(".tmp"):
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("layout_id"), str):
            unreadable.append(path.name)
            continue
        entries.append(_index_entry(doc, path.name))
    entries.sort(key=lambda e: (str(e["installed_utc"]), str(e["layout_id"])))
    index: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "layouts": entries}
    if unreadable:
        index["unreadable"] = sorted(unreadable)
    return index


def register_layout(layout: dict, registry_dir: str | Path) -> tuple[Path, bool, dict]:
    """把布局发布为 ``<registry_dir>/<layout_id>.json`` 并重建 ``index.json``。

    - 发布用“目标已存在即失败”的原子操作（Windows ``os.rename`` / POSIX ``os.link``）：
      同一次重试且内容一致 → 幂等（``created=False``，不重写）；同一 ``installation_id``
      内容不同 → 拒绝；已存在但无法解析 → 拒绝并提示人工核查。历史记录在任何路径下都不会被覆盖。
    - 发布在取锁之前完成；索引在操作系统锁内重建（派生缓存，可覆盖）。即使索引锁超时，
      记录也不会丢失。
    """
    check_layout_id(layout)
    registry_dir = Path(registry_dir)
    registry_dir.mkdir(parents=True, exist_ok=True)
    path = registry_dir / f"{layout['layout_id']}.json"
    try:
        created = _publish_no_replace(path, _json_bytes(layout))
    except OSError as exc:
        raise ContractError(f"{path}: 无法发布布局记录（{exc}）") from exc
    if not created:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ContractError(f"{path}: 已存在但无法解析（{exc}）；为保护历史记录不覆盖，请人工核查") from exc
        if existing != layout:
            raise ContractError(
                f"{path}: 该安装记录已存在且内容不同；登记不覆盖历史，"
                "条带移动/重贴/重印后请使用新的 installation_id"
            )
    with _registry_lock(registry_dir):
        index = rebuild_index(registry_dir)
        _atomic_write(registry_dir / INDEX_NAME, _json_bytes(index))
    return path, created, index


def _record_files(registry_dir: Path) -> set[str]:
    return {p.name for p in registry_dir.glob("*.json") if p.name != INDEX_NAME and not p.name.endswith(".tmp")}


def load_registry(registry_dir: str | Path, *, refresh: bool = False) -> dict:
    """读取登记表索引（派生缓存）。

    ``refresh=True`` 时由目录内记录文件重建；索引与目录内记录文件集合不一致（其他进程
    登记时被中断）也按记录文件重建后返回，不写回。记录文件才是事实来源。
    """
    registry_dir = Path(registry_dir)
    index_path = registry_dir / INDEX_NAME
    if refresh or not index_path.exists():
        return rebuild_index(registry_dir)
    index = load_json_document(index_path, INDEX_NAME)
    if not isinstance(index, dict) or not isinstance(index.get("layouts"), list):
        raise ContractError(f"{index_path}: index.json 必须是含 layouts 数组的对象")
    indexed = {e.get("path") for e in index["layouts"] if isinstance(e, dict)}
    unreadable = index.get("unreadable", [])
    if not isinstance(unreadable, list):
        raise ContractError(f"{index_path}: index.json 的 unreadable 必须是数组")
    indexed.update(unreadable)
    if _record_files(registry_dir) != indexed:
        return rebuild_index(registry_dir)
    return index


def load_layout(path: str | Path) -> dict:
    """读取并校验独立登记的 layout.json（含 layout_id 一致性）。"""
    doc = load_json_document(path, "layout.json")
    validate_layout_document(doc, "layout.json")
    if "layout_name" in doc:
        check_layout_id(doc, "layout.json")
    return doc


__all__ = [
    "UNKNOWN",
    "build_layout",
    "check_layout_id",
    "layout_id_for",
    "load_json_document",
    "load_layout",
    "load_registry",
    "parse_measurement_value",
    "register_layout",
    "rebuild_index",
    "write_json",
]
