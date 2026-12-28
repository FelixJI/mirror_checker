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
from typing import Any, Iterator

from .contracts import SCHEMA_VERSION, PROVENANCES, ContractError, check_enum, check_identifier, check_number
from .session import validate_layout_document
from .targets import template_reference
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


def check_instrument(metadata: dict, where: str, unit: str = "m") -> None:
    """量具信息可以缺省，已提供的分辨率和误差要带正确单位且为正。"""
    if "tool" in metadata and not isinstance(metadata["tool"], str):
        raise ContractError(f"{where}.tool 必须是字符串")
    for key in (f"resolution_{unit}", f"error_estimate_{unit}"):
        if key in metadata:
            check_number(metadata[key], key, where, minimum=0)


def check_mirror_reference(mirror: dict, where: str, *, require_method=False) -> None:
    method = mirror.get("method")
    if (require_method or "method" in mirror) and (not isinstance(method, str) or not method.strip()):
        raise ContractError(f"{where}: mirror_reference.method 必须是非空字符串（说明参考关系如何得到）")
    uncertainty = mirror.get("uncertainty", UNKNOWN)
    if uncertainty == UNKNOWN:
        return
    path = f"{where}: mirror_reference.uncertainty"
    if not isinstance(uncertainty, dict):
        raise ContractError(f'{path} 必须是对象或 "unknown"')
    # 仅核对有量具记录的分量，旧档和外部工具还可能保存独立的不确定度说明。
    for key, unit in (("translation_m", "m"), ("rotation", "rad")):
        reading = uncertainty.get(key)
        if isinstance(reading, dict):
            check_instrument(reading, f"{path}.{key}", unit)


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
    check_instrument(m, f"{where}: measured")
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
    for key, dimension in (("horizontal_m", h_in), ("vertical_m", v_in)):
        if dimension is not None and dimension <= 0:
            raise ContractError(f"{where}: tag_side.{key} 必须为正")
    if h_in is None and v_in is None:
        return nominal_h, nominal_v, UNKNOWN

    def axis(measured: float | None, nominal: float, key: str, scale_label: str) -> tuple[float, dict]:
        if measured is None:
            return nominal, {"value": nominal, "source": f"nominal tag_side_mm × print_scale.{scale_label}（非实测）"}
        raw = side_in[key]["measured"]
        return measured, {k: raw[k] for k in ("value", "tool", "resolution_m", "error_estimate_m") if k in raw}

    h, rec_h = axis(h_in, nominal_h, "horizontal_m", "x")
    v, rec_v = axis(v_in, nominal_v, "vertical_m", "y")
    measured_axes = [length for length in (h_in, v_in) if length is not None]
    measured: dict[str, Any] = {"value": sum(measured_axes) / len(measured_axes), "horizontal_m": h, "vertical_m": v, "horizontal": rec_h, "vertical": rec_v}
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


def _rotation_angle(rotation) -> float:
    sine = math.hypot(rotation[2][1] - rotation[1][2], rotation[0][2] - rotation[2][0], rotation[1][0] - rotation[0][1])
    cosine = sum(rotation[i][i] for i in range(3)) - 1
    return math.atan2(sine, cosine)


def strip_planes(left, right):
    """比较两条位姿的法线和法向距离，区分共面、平行错层与相交。"""
    nl = left.apply_vector((0, 0, 1))
    nr = right.apply_vector((0, 0, 1))
    parallel = min(math.dist(nl, nr), math.dist(nl, tuple(-v for v in nr))) < 1e-8
    delta = (b - a for a, b in zip(left.translation_m, right.translation_m))
    same_plane = parallel and abs(sum(n * d for n, d in zip(nl, delta))) < 1e-9
    return parallel, same_plane


def resolve_strip_poses(strips, template, relations, assumptions):
    """在同一 L 系中求两条顶端的位置和姿态。显式位姿作为锚点。"""
    ids = [s["strip_id"] for s in strips]
    poses = {}
    sources = {}
    for s in strips:
        sid = s["strip_id"]
        if "pose" in s:
            record = s["pose"]
            pose = Transform.from_mapping(record.get("T_L_S") if isinstance(record, dict) else None, f"{sid}: pose.T_L_S")
            if (pose.from_frame, pose.to_frame) != (f"S_{sid}".upper(), "L"):
                raise ContractError(f"{sid}: pose.T_L_S 的 from/to 必须是 S_{sid.upper()} -> L")
            poses[sid] = pose
            sources[sid] = "measured_pose"
    identity = ((1., 0., 0.), (0., 1., 0.), (0., 0., 1.))
    if len(ids) == 1:
        sid = ids[0]
        if sid not in poses:
            poses[sid] = Transform.from_pose(f"S_{sid}".upper(), "L", identity, (0, 0, 0))
            sources[sid] = "nominal"
        return poses, sources, {"coplanar_assumption": UNKNOWN}
    if len(ids) != 2:
        raise ContractError("双条相对关系要求恰好两条有确定左右顺序的条带")
    left, right = ids
    sep_key, dy_key = "center_separation_m", "longitudinal_origin_offset_m"
    sep = _unknown_or_number(relations.get(sep_key), sep_key)
    dy = _unknown_or_number(relations.get(dy_key), dy_key)
    if sep is not None and sep <= 0:
        raise ContractError(f"{sep_key} 必须是正数")
    tilt = relations.get("relative_tilt", UNKNOWN)
    expected_rotation = Transform.from_pose("L", "L", identity, (0, 0, 0))
    if tilt != UNKNOWN:
        if not isinstance(tilt, dict):
            raise ContractError("relative_tilt 必须包含 axis 与 angle_rad")
        angle = check_number(tilt.get("angle_rad"), "angle_rad", "relative_tilt")
        axis = tilt.get("axis", [1, 0, 0])
        if not isinstance(axis, list) or len(axis) != 3:
            raise ContractError("relative_tilt.axis 必须包含三个有限数值")
        axis = [check_number(v, "axis", "relative_tilt") for v in axis]
        check_instrument(tilt, "relative_tilt", "rad")
        expected_rotation = Transform.from_pose("L", "L", rotation_from_axis_angle(axis, angle), (0, 0, 0))
    coplanarity = relations.get("coplanarity", UNKNOWN)
    if coplanarity not in (UNKNOWN, "checked_coplanar", "not_coplanar"):
        raise ContractError("coplanarity 必须为 checked_coplanar、not_coplanar 或 unknown")

    both_measured = len(poses) == 2
    if not both_measured:
        dx = sep if sep is not None else template["nominal_center_separation_mm"] / 1000
        height = dy if dy is not None else 0.0
        if sep is None:
            assumptions.append("center_separation 未知：几何采用模板标称间距")
        if dy is None:
            assumptions.append("longitudinal_origin_offset 未知：两条顶端按等高处理")
        if tilt == UNKNOWN:
            assumptions.append("relative_tilt 未知：几何采用相同朝向（非实测）")
        if not poses:
            poses[left] = Transform.from_pose(f"S_{left}".upper(), "L", identity, (-dx / 2, -height / 2, 0))
            sources[left] = "nominal_with_measured_relations"
        anchor, missing, sign = (left, right, 1) if left in poses else (right, left, -1)
        known = poses[anchor]
        rel = expected_rotation if sign == 1 else expected_rotation.inverse()
        r = rel.compose(known).rotation
        x, y, z = known.translation_m
        dz = 0.0
        if coplanarity == "checked_coplanar":
            nx, ny, nz = known.apply_vector((0, 0, 1))
            if abs(nz) > 1e-10:
                dz = -(nx * dx + ny * height) / nz
        else:
            assumptions.append("顶端沿 L.z 的间距未测：几何按零处理")
        poses[missing] = Transform.from_pose(f"S_{missing}".upper(), "L", r, (x + sign * dx, y + sign * height, z + sign * dz))
        sources[missing] = "nominal_with_measured_relations"

    pl, pr = poses[left], poses[right]
    delta = tuple(b - a for a, b in zip(pl.translation_m, pr.translation_m))
    if delta[0] <= 0:
        raise ContractError("显式位姿与模板的条带左右顺序冲突")
    # 在 L 系表达从左条朝向旋转到右条朝向的旋转，不依赖条带输入顺序。
    rl = Transform.from_pose("L", "L", pl.rotation, (0, 0, 0))
    rr = Transform.from_pose("L", "L", pr.rotation, (0, 0, 0))
    relative = rr.compose(rl.inverse())
    if both_measured:
        for key, measured, actual in ((sep_key, sep, delta[0]), (dy_key, dy, delta[1])):
            if measured is not None:
                tolerance = relations[key]["measured"].get("error_estimate_m", 0)
                if abs(actual - measured) > tolerance + 1e-9:
                    raise ContractError(f"{key} 与两条显式位姿冲突（{measured:g} / {actual:g} m）")
        if tilt != UNKNOWN and _rotation_angle(relative.compose(expected_rotation.inverse()).rotation) > tilt.get("error_estimate_rad", 0) + 1e-9:
            raise ContractError("relative_tilt 与两条显式位姿冲突")

    parallel, same_plane = strip_planes(pl, pr)
    if coplanarity == "checked_coplanar" and not same_plane:
        raise ContractError("checked_coplanar 与条带位姿或相对倾斜冲突")
    if coplanarity == "not_coplanar" and (same_plane or (not both_measured and parallel)):
        raise ContractError("not_coplanar 需要能表达非共面的实测位姿或倾角")

    resolved = {
        sep_key: relations.get(sep_key, UNKNOWN),
        dy_key: delta[1] if both_measured or dy is not None else UNKNOWN,
        "relative_tilt": tilt,
        "coplanar_assumption": {"checked_coplanar": True, "not_coplanar": False}.get(coplanarity, UNKNOWN),
    }
    if both_measured:
        resolved[sep_key] = {"measured": {"value": delta[0], "derived_from": "measured strip poses"}}
        resolved["relative_tilt"] = {"angle_rad": _rotation_angle(relative.rotation), "rotation": [list(row) for row in relative.rotation], "source": "measured strip poses"}
    return poses, sources, resolved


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
    reference = template_reference(template)
    for key, expected in reference.items():
        if tpl_ref.get(key) != expected:
            raise ContractError(
                f"{where}: template.{key} 与打印模板引用不匹配或缺失；"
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
    measured_strips = sorted(measured_strips, key=lambda strip: template_strips[strip["strip_id"]]["x_center_layout_mm"])
    poses, pose_sources, relations_out = resolve_strip_poses(measured_strips, template, relations_in, assumptions)
    strips_out = []
    for s in measured_strips:
        sid = s["strip_id"]
        sw = f"{where}: strips[{sid}]"
        tstrip = template_strips[sid]
        T_L_S = poses[sid]

        # 标记边长：条带级实测 + 逐枚覆盖；未实测的分量按标称边长 × 打印缩放处理（非实测）
        side_nominal_mm = float(template["strip"]["tag_side_mm"])
        side_in = s.get("tag_side", {})
        if not isinstance(side_in, dict):
            raise ContractError(f"{sw}: tag_side 必须是对象（horizontal_m / vertical_m）")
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
        gaps = {}
        for j, seam in enumerate(seams_in):
            seamw = f"{sw}: seams[{j}]"
            if not isinstance(seam, dict) or type(seam.get("seam_index")) is not int:
                raise ContractError(f"{seamw}: 必须是含整数 seam_index 的对象")
            index = seam["seam_index"]
            if index in gaps:
                raise ContractError(f"{seamw}: seam_index={index} 重复")
            if index not in {row["seam_index"] for row in tstrip["seams"]}:
                raise ContractError(f"{seamw}: seam_index={index} 不在模板中")
            gaps[index] = parse_measurement_value(seam.get("edge_gap_m", UNKNOWN), f"{seamw}: edge_gap_m")
        seams_out = []
        for tseam in tstrip["seams"]:
            index = tseam["seam_index"]
            record = gaps.get(index, UNKNOWN)
            seams_out.append({**tseam, "edge_gap_m": record})
            if record == UNKNOWN:
                assumptions.append(f"{sid} 接缝 {index} 未实测：按缩放后的标记位置处理")
                continue
            above, below = tseam["tag_above"], tseam["tag_below"]
            expected = (center_s_mm[below] - center_s_mm[above]) / 1000 * scale_y - (sides[above][1] + sides[below][1]) / 2
            gap = record["measured"]["value"]
            if gap < 0:
                raise ContractError(f"{sw}: 接缝 {index} 边距不能为负")
            for tag_id in seam_shift_m:
                if center_s_mm[tag_id] >= center_s_mm[below]:
                    seam_shift_m[tag_id] += gap - expected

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
                "pose_source": pose_sources[sid],
                **({"pose_measurement": s["pose"]} if "pose" in s else {}),
                "seams": seams_out,
                "markers": markers_out,
            }
        )

    mirror_in = measurement["mirror_reference"]
    if not isinstance(mirror_in, dict):
        raise ContractError(f"{where}: mirror_reference 必须是对象")
    T_M_L = Transform.from_mapping(mirror_in.get("T_M_L"), f"{where}: mirror_reference.T_M_L")
    if T_M_L.from_frame != "L" or T_M_L.to_frame != "M":
        raise ContractError(f"{where}: mirror_reference.T_M_L 的 from/to 必须是 L -> M")
    check_mirror_reference(mirror_in, where, require_method=True)
    method = mirror_in["method"]
    glass = mirror_in.get("glass_thickness", UNKNOWN)
    if glass != UNKNOWN:
        check_number(_measured_number(glass, f"{where}: glass_thickness"), "glass_thickness", where, minimum=0)
    unc = mirror_in.get("uncertainty", UNKNOWN)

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
            **reference,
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
        "layout_frame": {
            **template["layout_frame"],
            **({"description": "由实测 T_L_S 确定的 L 系；x 向右、y 向上，z 朝相机。"} if any("pose" in s for s in measured_strips) else {}),
        },
        "strips": strips_out,
        "strip_relations": relations_out,
        "mirror_reference": {"T_M_L": T_M_L.to_mapping(), "method": method, "glass_thickness": glass["measured"]["value"] if glass != UNKNOWN else UNKNOWN, "uncertainty": unc},
        "measurement": {
            "glass_thickness": glass,
            "strip_relations": {key: relations_in.get(key, UNKNOWN) for key in ("center_separation_m", "longitudinal_origin_offset_m", "relative_tilt", "coplanarity")},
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
    layout["measurement"]["assumptions"] = review_assumptions(layout)
    return layout


def review_assumptions(doc: dict) -> list[str]:
    """按逐枚分轴记录核对回退。兼容旧登记器按条带均值生成的笼统说明。"""
    measurement = doc.get("measurement", {})
    notes = measurement.get("assumptions", []) if isinstance(measurement, dict) else []
    if not isinstance(notes, list) or not all(isinstance(note, str) for note in notes):
        raise ContractError("layout.json: measurement.assumptions 必须是文字数组")
    result = list(notes)
    for strip in doc["strips"]:
        sid = strip["strip_id"]
        total = len(strip["markers"])
        missing = {"horizontal": 0, "vertical": 0}
        for marker in strip["markers"]:
            record = marker.get("side_length_m")
            if record == UNKNOWN:
                for key in missing:
                    missing[key] += 1
                continue
            axes = record.get("measured") if isinstance(record, dict) else None
            if not isinstance(axes, dict) or not all(isinstance(axes.get(k), dict) for k in missing):
                # 旧单一边长或独立角点没有分轴依据，不能同时声称精确的逐轴计数。
                if any(note.startswith(f"{sid}.tag_side 未实测的标记数为") for note in notes):
                    raise ContractError(f"layout.json: {sid} 无完整分轴记录，无法核对 measurement.assumptions")
                break
            for key in missing:
                if "source" in axes[key]:
                    missing[key] += 1
        else:
            old = f"{sid}.tag_side 未实测：按标称边长 × 打印缩放处理（非实测）"
            if old in result:
                result.remove(old)
            h, v = missing.values()
            prefix = f"{sid}.tag_side 未实测的标记数为"
            label = f"{prefix}横向 {h}/{total}、纵向 {v}/{total}，仅这些分量按标称边长 × 打印缩放计算"
            if any(note.startswith(prefix) and (note != label or not (h or v)) for note in result):
                raise ContractError(f"layout.json: measurement.assumptions 与 {sid} 逐枚边长记录不符，请核对原登记表")
            if (h or v) and label not in result:
                result.append(label)
    return result


def _same_registration(existing, submitted):
    if existing == submitted:
        return True
    # 仅容许上述旧提示与逐枚记录得出的提示不同。先逐字段核对提示以外的所有内容。
    if not isinstance(existing, dict) or not isinstance(existing.get("measurement"), dict):
        return False
    previous = existing["measurement"]
    if not isinstance(previous.get("assumptions"), list):
        return False
    notes = submitted.get("measurement", {}).get("assumptions")
    candidate = {**existing, "measurement": {**previous, "assumptions": notes}}
    return candidate == submitted and review_assumptions(existing) == notes


def layout_id_for(layout_name: object, installation_id: object, where: str = "layout") -> str:
    """记录 ID 由两个受限标识组成，同时用作登记文件名。"""
    for value, field in ((layout_name, "layout_name"), (installation_id, "installation_id")):
        identifier = check_identifier(value, field, where)
        if LAYOUT_ID_SEPARATOR in identifier:
            raise ContractError(f"{where}: {field} 不能包含安装记录分隔符 {LAYOUT_ID_SEPARATOR!r}")
    return f"{layout_name}{LAYOUT_ID_SEPARATOR}{installation_id}"


def check_layout_id(layout: dict, where: str = "layout.json", *, allow_legacy: bool = False) -> None:
    """新登记的分段不得含分隔符；旧文件利用其中保存的两个字段核对原 ID。"""
    inst = layout.get("installation")
    inst_id = inst.get("installation_id") if isinstance(inst, dict) else None
    name = layout.get("layout_name")
    if allow_legacy:
        expected = f"{check_identifier(name, 'layout_name', where)}{LAYOUT_ID_SEPARATOR}{check_identifier(inst_id, 'installation_id', where)}"
    else:
        expected = layout_id_for(name, inst_id, where)
    if layout.get("layout_id") != expected:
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


def _wait_for_index(exc: OSError, waits: Iterator[float]) -> bool:
    """索引读取和替换共用一份等待预算。Windows 的文件读取有时只报告 EACCES。"""
    code = getattr(exc, "winerror", None)
    if code not in (5, 32, 33) and not (code is None and os.name == "nt" and exc.errno == errno.EACCES):
        return False
    delay = next(waits, None)
    if delay is None:
        return False
    time.sleep(delay)
    return True


def _write_index(path: Path, data: bytes, damaged: bytes | None, waits: Iterator[float]) -> None:
    """在登记锁内原子刷新派生索引。不可覆盖的布局记录不走此路径。"""
    tmp = _tmp_path(path)
    try:
        _write_tmp(tmp, data)
        while True:
            try:
                os.replace(tmp, path)
                return
            except OSError as exc:
                if not _wait_for_index(exc, waits):
                    raise
                # 等待期间可能有人换入了其他文件。只允许修复刚备份的损坏内容。
                if _check_registry_files(path.parent, retry=damaged is not None, waits=waits) != damaged:
                    raise ContractError(f"{path}: 原索引在等待中变化，请先核对当前文件与备份")
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _publish_no_replace(path: Path, data: bytes) -> bool:
    """以“目标已存在即失败”的原子操作发布记录文件，返回是否由本次创建。

    Windows 用 ``os.rename``（目标存在抛 FileExistsError）；POSIX 用 ``os.link``
    再删临时文件；文件系统无法原子发布时直接报错。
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
            raise ContractError(f"{path}: 无法原子发布不可覆盖的记录，请检查目录权限或使用支持原子发布的文件系统（{exc}）") from exc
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
                    f"{lock}: 登记表索引锁正被其他进程更新（等待 {LOCK_WAIT_S:g} s 超时）"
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


def _record_filename(name) -> bool:
    return (isinstance(name, str) and name.lower().endswith(".json") and "\0" not in name
            and Path(name).name == name and Path(name) != Path(INDEX_NAME))


def _index_row_valid(row) -> bool:
    return (isinstance(row, dict) and row.keys() == _index_entry({}, "").keys()
            and _record_filename(row["path"]) and isinstance(row["layout_id"], str)
            and all(v is None or type(v) is (int if k == "template_version" else str) for k, v in row.items()))


def rebuild_index(registry_dir: str | Path) -> dict:
    """由目录内的布局文件重建索引（索引只是派生缓存，记录文件才是事实来源）。"""
    registry_dir = Path(registry_dir)
    entries: list[dict] = []
    unreadable: list[str] = []
    for path in sorted(registry_dir.glob("*.json")):
        if path == registry_dir / INDEX_NAME:
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        row = _index_entry(doc, path.name) if isinstance(doc, dict) else None
        if not _index_row_valid(row):
            unreadable.append(path.name)
            continue
        entries.append(row)
    entries.sort(key=lambda e: (str(e["installed_utc"]), str(e["layout_id"])))
    index: dict[str, Any] = {"schema_version": SCHEMA_VERSION, "layouts": entries}
    if unreadable:
        index["unreadable"] = sorted(unreadable)
    return index


def _check_registry_files(folder: Path, retry: bool, waits: Iterator[float]) -> bytes | None:
    """仅允许替换登记器产生的索引。记录集合可能因中断而与索引不同。"""
    index, lock = folder / INDEX_NAME, folder / LOCK_NAME
    while True:
        try:
            if index.is_symlink() or lock.is_symlink() or (lock.exists() and (not lock.is_file() or lock.stat().st_size)):
                raise ContractError(f"{folder}: index.json 或 index.lock 不是普通登记文件，请保留原件并换目录")
            if not index.exists():
                return None
            original = index.read_bytes()
            break
        except OSError as exc:
            if not _wait_for_index(exc, waits):
                raise ContractError(f"{index}: 不能读取原索引（{exc}）") from exc

    try:
        prior = json.loads(original.decode("utf-8"))
    except json.JSONDecodeError as exc:
        # 原登记器允许原样重试来修复坏缓存。仅在已有登记目录、同一记录重试时保留此路径。
        if retry and lock.exists():
            return original
        raise ContractError(f"{index}: 索引损坏，请保留原件并核对登记目录") from exc
    except UnicodeError as exc:
        raise ContractError(f"{index}: 不能读取原索引（{exc}）") from exc
    if (not isinstance(prior, dict) or prior.get("schema_version") != SCHEMA_VERSION
            or prior.keys() - {"layouts", "schema_version", "unreadable"}
            or not isinstance(prior.get("layouts"), list) or not all(map(_index_row_valid, prior["layouts"]))
            or not isinstance(prior.get("unreadable", []), list)
            or not all(map(_record_filename, prior.get("unreadable", [])))):
        raise ContractError(f"{index}: 不能确认为布局索引，请保留原件并换用独立登记目录")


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
    waits = iter((0.02, 0.04, 0.08, 0.16, 0.24))
    _check_registry_files(registry_dir, retry=path.is_file(), waits=waits)
    try:
        created = _publish_no_replace(path, _json_bytes(layout))
    except OSError as exc:
        raise ContractError(f"{path}: 无法发布布局记录（{exc}）") from exc
    if not created:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ContractError(f"{path}: 已存在但无法解析（{exc}）；为保护历史记录不覆盖，请人工核查") from exc
        if not _same_registration(existing, layout):
            raise ContractError(
                f"{path}: 该安装记录已存在且内容不同；登记不覆盖历史，"
                "条带移动/重贴/重印后请使用新的 installation_id"
            )
    # 只有记录已发布或核对为同一份数据后，才可以向用户确认记录已保存。
    damaged = None
    written = False
    try:
        with _registry_lock(registry_dir):
            damaged = _check_registry_files(registry_dir, retry=not created, waits=waits)
            if damaged is not None:
                backup = registry_dir / (INDEX_NAME + ".damaged")
                if not _publish_no_replace(backup, damaged):
                    raise ContractError(f"{backup} 已存在，请先保留原索引和旧备份，未替换索引")
            index = rebuild_index(registry_dir)
            _write_index(registry_dir / INDEX_NAME, _json_bytes(index), damaged, waits)
            written = True
    except (OSError, ContractError) as exc:
        if written:
            raise ContractError(f"{path}: 布局记录和索引已保存，关闭登记锁时出错（{exc}）") from exc
        if damaged is not None:
            advice = "请保留原件和备份，先复制整个登记目录并核对内容。"
        else:
            advice = "请检查占用、权限与剩余空间，核对原件后用同一份登记数据重试。"
        raise ContractError(f"{path}: 布局记录已保存，索引未更新（{exc}）。{advice}") from exc
    return path, created, index


def _record_files(registry_dir: Path) -> set[str]:
    return {p.name for p in registry_dir.glob("*.json") if p != registry_dir / INDEX_NAME}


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
        check_layout_id(doc, "layout.json", allow_legacy=True)
    return doc


__all__ = [
    "UNKNOWN",
    "build_layout",
    "check_instrument",
    "check_layout_id",
    "check_mirror_reference",
    "layout_id_for",
    "load_json_document",
    "load_layout",
    "load_registry",
    "parse_measurement_value",
    "register_layout",
    "resolve_strip_poses",
    "review_assumptions",
    "rebuild_index",
    "write_json",
]
