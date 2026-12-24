"""比对打印清单、登记位姿和投影将用到的实际角点。只验证输入中已有的依据。"""

import math

from .contracts import ContractError, check_number
from .layout import resolve_strip_poses
from .transforms import Transform


def rigid_pose(mapping, where):
    transform = Transform.from_mapping(mapping, where)
    # 旋转矩阵各分量保留 6 位小数时，舍入矩阵 E 的 Frobenius 范数至多为
    # 3 × 0.5e-6。故 ||RRᵀ - I|| ≤ 2||E|| + ||E||²。另查行列式的符号以排除反射。
    a, b, c = transform.rotation
    cross = (a[1]*b[2] - a[2]*b[1], a[2]*b[0] - a[0]*b[2], a[0]*b[1] - a[1]*b[0])
    determinant = sum(x*y for x, y in zip(cross, c))
    error = math.hypot(*(sum(x*y for x, y in zip(row, other)) - (i == j)
                         for i, row in enumerate(transform.rotation)
                         for j, other in enumerate(transform.rotation)))
    rounding = 1.5e-6
    if not (determinant > 0 and error <= 2 * rounding + rounding**2):
        raise ContractError(f"{where}.rotation 必须是右手正交旋转，请核对轴向、行列顺序与缩放")
    return transform


def _by_strip(strips, where):
    if not isinstance(strips, list):
        raise ContractError(f"{where}: strips 必须是数组")
    found = {}
    for i, item in enumerate(strips):
        sid = item.get("strip_id") if isinstance(item, dict) else None
        if not isinstance(sid, str) or not sid or sid in found:
            raise ContractError(f"{where}: strips[{i}].strip_id 缺失或重复")
        found[sid] = item
    return found


def _marker_ids(strip, where):
    markers = strip.get("markers")
    if not isinstance(markers, list) or not markers:
        raise ContractError(f"{where}.markers 缺少标记清单")
    ids = [m.get("tag_id") if isinstance(m, dict) else None for m in markers]
    if not all(type(tag) is int for tag in ids) or len(ids) != len(set(ids)):
        raise ContractError(f"{where}.markers 的编号缺失或重复")
    return set(ids)


def _check_pages(strip, ids, where):
    pages = strip.get("pages")
    if not isinstance(pages, list):
        raise ContractError(f"{where}.pages 需要打印页数组")
    printed = {}
    for i, page in enumerate(pages):
        tags = page.get("tag_ids") if isinstance(page, dict) else None
        if not isinstance(tags, list) or not all(type(tag) is int for tag in tags):
            raise ContractError(f"{where}.pages[{i}].tag_ids 应列出本页编号")
        for tag in tags:
            if tag in printed:
                raise ContractError(f"{where}.markers 在打印页中重复标记 #{tag}")
            printed[tag] = page.get("page_index", i)
    if ids != printed.keys() or any(
        "page_index" in m and printed[m["tag_id"]] != m["page_index"] for m in strip["markers"]
    ):
        raise ContractError(f"{where}.markers 与打印页 tag_ids 或页号不符，请找回完整模板")


def check_inventory(template, strips, *, nominal=False):
    """不能只按剩余的标记缩小覆盖率分母。旧布局缺少独立清单时明确降低结论范围。"""
    if not isinstance(template, dict):
        raise ContractError("layout.json: template 必须是模板引用对象")
    actual = _by_strip(strips, "layout")
    reference = _by_strip(template["strips"], "template") if "strips" in template else None
    source = "listed_markers"
    if reference is not None:
        if actual.keys() != reference.keys():
            raise ContractError("layout.json: strips 与模板条带清单不符，请检查遗漏的条带")
        pages = True
        for sid, item in reference.items():
            where = f"template.strips[{sid}]"
            ids = _marker_ids(item, where)
            if _marker_ids(actual[sid], f"layout.strips[{sid}]") != ids:
                raise ContractError(f"layout.strips[{sid}].markers 与模板编号不符，请查找缺失或放错的标记")
            if "pages" in item:
                _check_pages(item, ids, where)
            else:
                pages = False
        if pages:
            source = "printed_pages"
        elif not nominal:
            source = "template_markers"
    family = template.get("marker_family", {})
    if isinstance(family, dict) and "printed_codes" in family:
        codes = family["printed_codes"]
        tags = {str(m["tag_id"]) for strip in strips for m in strip["markers"]}
        if not isinstance(codes, dict) or tags != codes.keys():
            raise ContractError("template.marker_family.printed_codes 与当前标记清单不符")
        if source == "listed_markers":
            source = "printed_codes"
    return source


def _measured(value, where, default=None):
    if value == "unknown":
        return default
    meta = value.get("measured") if isinstance(value, dict) else None
    if not isinstance(meta, dict):
        raise ContractError(f"{where} 需要测量记录或 unknown")
    return check_number(meta.get("value"), "value", where)


# 角点分量保留到 1 μm。变回局部坐标后，两点相减的舍入误差至多约 1.74 μm。
_TOL = 2e-6


def _local_corners(strip, pose):
    local = {}
    inverse = pose.inverse()

    # 输入旋转也可能经过舍入。用原变换的残差再校正一次转置近似，
    # 防止误差随条带长度累积；不放宽角点容差。
    def to_local(point):
        estimate = inverse.apply_point(point)
        residual = tuple(x - y for x, y in zip(point, pose.apply_point(estimate)))
        return tuple(x + d for x, d in zip(estimate, inverse.apply_vector(residual)))

    for marker in strip["markers"]:
        tag = marker["tag_id"]
        points = [to_local(p) for p in marker["corners_layout_m"]]
        a, b, c, d = points
        if (any(abs(p[2]) > _TOL for p in points)
                or any(abs(l[0] + r[0]) > _TOL or abs(l[1] - r[1]) > _TOL for l, r in ((a, b), (d, c)))
                or abs(a[0] - d[0]) > _TOL or abs(b[0] - c[0]) > _TOL
                or b[0] <= a[0] or a[1] <= d[1]):
            raise ContractError(f"{strip['strip_id']} #{tag}: corners_layout_m 与 T_L_S 的中心线、平面或方向不符")
        local[tag] = points
    return local


def _check_along_strip(strip, ref, local, scale_y):
    # 从顶端沿条带向下。没有实测拼缝时，中心距按打印缩放；有实测拼缝时，直接核对两条黑边。
    if not ref or scale_y is None or not all("center_s_mm" in m for m in ref["markers"]):
        return
    gaps = {}
    seams = strip.get("seams", [])
    if not isinstance(seams, list):
        raise ContractError("layout.strips.seams 必须是数组")
    for seam in seams:
        if not isinstance(seam, dict):
            raise ContractError("layout.strips.seams 需要接缝对象")
        gap = _measured(seam.get("edge_gap_m", "unknown"), "edge_gap_m")
        if gap is not None:
            pair = (seam.get("tag_above"), seam.get("tag_below"))
            if any(type(tag) is not int or tag not in local for tag in pair) or pair in gaps:
                raise ContractError("layout.strips.seams 的相邻编号不符")
            gaps[pair] = gap
    centers = sorted((check_number(m["center_s_mm"], "center_s_mm", "template"), m["tag_id"])
                     for m in ref["markers"])
    previous, last_s, last_y = None, 0.0, 0.0
    for s, tag in centers:
        points = local[tag]
        y = sum(p[1] for p in points) / 4
        gap = gaps.pop((previous, tag), None)
        if previous is not None and local[previous][3][1] - points[0][1] < -_TOL:
            raise ContractError(f"{strip['strip_id']} #{previous} 与 #{tag} 黑边重叠，请核对纵向边长、"
                                "print_scale.y、接缝和毫米/米单位")
        error = ((last_y - y) - (s - last_s) * scale_y / 1000 if gap is None else
                 (local[previous][3][1] - points[0][1]) - gap)
        if abs(error) > _TOL:
            raise ContractError(f"{strip['strip_id']} #{tag}: corners_layout_m 与条带位置、print_scale.y 或接缝不符")
        previous, last_s, last_y = tag, s, y
    if gaps:
        raise ContractError("layout.strips.seams 的边距未对应相邻标记")


def _check_resolved_tilt(tilt, pair):
    if tilt == "unknown":
        return
    if not isinstance(tilt, dict):
        raise ContractError("layout.strip_relations.relative_tilt 需要相对转角记录或 unknown")
    # 两个已登记位姿给出实际相对旋转。单独量得的误差只用于下方核对原始测量。
    observed = [{"strip_id": s["strip_id"], "pose": {"T_L_S": s["T_L_S"]}} for s in pair]
    if "rotation" not in tilt:
        exact = {key: tilt[key] for key in ("axis", "angle_rad") if key in tilt}
        resolve_strip_poses(observed, {}, {"relative_tilt": exact}, [])
        return
    _, _, actual = resolve_strip_poses(observed, {}, {}, [])
    target = actual["relative_tilt"]
    angle = check_number(tilt.get("angle_rad"), "angle_rad", "relative_tilt")
    # R_right · R_left^T 已包含两次舍入。核对维度、有限性和重算值，
    # 不把派生矩阵的舍入误差当作原始位姿的误差。
    rotation = Transform.from_mapping({**pair[0]["T_L_S"], "rotation": tilt["rotation"]}, "relative_tilt").rotation
    if (abs(angle - target["angle_rad"]) > 1e-8
            or any(math.dist(a, b) > 1e-8 for a, b in zip(rotation, target["rotation"]))):
        raise ContractError("layout.json: relative_tilt 与两条 T_L_S 不符")


def _check_relations(doc, reference, poses, readings):
    """按登记时的同一规则复算，无需由已舍入的角点反推相对旋转。"""
    if not reference or len(reference) != len(poses) or len(poses) > 2:
        return
    template = doc["template"]
    order = sorted(reference, key=lambda k: check_number(reference[k].get("x_center_layout_mm"),
                                                        "x_center_layout_mm", "template"))
    strips = {s["strip_id"]: s for s in doc["strips"]}
    resolved = doc.get("strip_relations", {})
    raw = readings.get("strip_relations")
    if not isinstance(resolved, dict) or (raw is not None and not isinstance(raw, dict)):
        raise ContractError("layout.json: strip_relations 应为条带关系对象")

    if len(order) == 2:
        left, right = (poses[sid].translation_m for sid in order)
        for i, key in enumerate(("center_separation_m", "longitudinal_origin_offset_m")):
            value = resolved.get(key, "unknown")
            if value == "unknown":
                continue
            distance = _measured(value, key) if isinstance(value, dict) else check_number(value, key, "strip_relations")
            if abs(right[i] - left[i] - distance) > _TOL:
                raise ContractError(f"layout.json: {key} 与两条 T_L_S 不符")

        _check_resolved_tilt(resolved.get("relative_tilt", "unknown"), [strips[sid] for sid in order])

    # 新版布局保留了锚点与独立测量。两个实测位姿同时存在时，允许原测量所声明的误差；
    # 未测的位姿则必须与登记器根据间距、高差、倾角与共面关系生成的位姿一致。
    if raw is None or "nominal_center_separation_mm" not in template:
        return
    anchors = []
    for sid in order:
        record = strips[sid]
        anchor = {"strip_id": sid}
        if "pose_measurement" in record:
            anchor["pose"] = record["pose_measurement"]
        anchors.append(anchor)
    check_number(template["nominal_center_separation_mm"], "nominal_center_separation_mm", "template")
    expected, sources, relations = resolve_strip_poses(anchors, template, raw, [])
    for sid in order:
        pose, want = poses[sid], expected[sid]
        where = f"layout.strips[{sid}].T_L_S"
        if strips[sid].get("pose_source", sources[sid]) != sources[sid]:
            raise ContractError(f"{where} 的 pose_source 与位姿测量记录不符")
        if math.dist(pose.translation_m, want.translation_m) > _TOL:
            raise ContractError(f"{where} 与锚点或 center_separation_m、longitudinal_origin_offset_m 不符")
        if any(math.dist(a, b) > 1e-8 for a, b in zip(pose.rotation, want.rotation)):
            raise ContractError(f"{where} 与锚点或 relative_tilt 不符")
    for key, value in relations.items():
        if key not in resolved:
            continue
        if (resolved[key] == "unknown") != (value == "unknown") or (
                key == "coplanar_assumption" and resolved[key] != value):
            raise ContractError(f"layout.json: strip_relations.{key} 与位姿或原测量不符")


def _print_scales(measurement):
    record = measurement.get("print_scale", {})
    if not isinstance(record, dict):
        raise ContractError("layout.measurement.print_scale 必须是对象")
    scales = {}
    for axis in ("x", "y"):
        if axis in record:
            scale = _measured(record[axis], f"print_scale.{axis}", 1.)
            if not .9 <= scale <= 1.1:
                raise ContractError(f"print_scale.{axis} 超出登记范围，请核对检查线与单位")
            scales[axis] = scale
    return scales


def _nominal_sides(template, scales):
    sides = []
    for key in ("strip", "nominal"):
        group = template.get(key, {})
        if isinstance(group, dict) and "tag_side_mm" in group:
            sides.append(check_number(group["tag_side_mm"], "tag_side_mm", f"template.{key}", minimum=0))
    if len(set(sides)) > 1:
        raise ContractError("template.nominal 与 template.strip 的 tag_side_mm 不符")
    return {axis: sides[0] / 1000 * scale for axis, scale in scales.items()} if sides else {}


def check_recorded_size(marker, where, nominal=None):
    """只在明确回退的轴上使用标称 × 打印缩放。旧版单一标量不能说明每个方向。"""
    record = marker.get("side_length_m")
    meta = record.get("measured") if isinstance(record, dict) else {}
    if not isinstance(meta, dict):
        raise ContractError(f"{where} 需要 measured 或 unknown")
    corners = marker["corners_layout_m"]
    for dim, axis, edges in (("x", "horizontal", ((0, 1), (3, 2))), ("y", "vertical", ((0, 3), (1, 2)))):
        detail = meta.get(axis, {})
        values = {}
        if isinstance(detail, dict) and "value" in detail:
            values[axis] = check_number(detail["value"], f"{axis}.value", where, minimum=0)
        if axis + "_m" in meta:
            values[axis + "_m"] = check_number(meta[axis + "_m"], axis + "_m", where, minimum=0)
        fallback = record == "unknown" or (
            isinstance(detail, dict) and str(detail.get("source", "")).startswith("nominal tag_side_mm")
        )
        if fallback and nominal and dim in nominal:
            values[f"tag_side_mm × print_scale.{dim}"] = nominal[dim]
        for label, size in values.items():
            if any(abs(math.dist(corners[i], corners[j]) - size) > _TOL for i, j in edges):
                raise ContractError(f"{where}: {label} 与 corners_layout_m 不符，请核对原登记表和布局版本")


def check_nominal_centers(template):
    strips = template.get("strips")
    if strips is None:  # 旧登记布局只记录模板标识。
        return
    if not isinstance(strips, list) or not all(isinstance(s, dict) for s in strips):
        raise ContractError("template.strips 必须是条带数组")
    if len(strips) == 2 and "nominal_center_separation_mm" in template:
        gap = check_number(template["nominal_center_separation_mm"], "nominal_center_separation_mm",
                           "template", minimum=0)
        centers = sorted(check_number(s.get("x_center_layout_mm"), "x_center_layout_mm", "template") for s in strips)
        if abs(centers[0] + gap / 2) > 1e-6 or abs(centers[1] - gap / 2) > 1e-6:
            raise ContractError("template: x_center_layout_mm 与 nominal_center_separation_mm "
                                "或双条顶端中点原点不符，请核对打印原件")


def check_layout_geometry(doc):
    """仅在读文件时比对冗余声明，不要求手工提供的独立角点或旧档补全历史信息。"""
    template = doc.get("template", {})
    source = check_inventory(template, doc["strips"])
    if doc.get("provenance", "unknown") not in ("synthetic", "device", "unknown"):
        raise ContractError("layout.json: provenance 来源须为 synthetic、device 或 unknown")
    mirror = rigid_pose(doc["mirror_reference"]["T_M_L"], "layout.json: mirror_reference.T_M_L")
    if (mirror.from_frame, mirror.to_frame) != ("L", "M"):
        raise ContractError("layout.json: mirror_reference.T_M_L 必须从 L 到 M")
    check_nominal_centers(template)
    reference = {s["strip_id"]: s for s in template.get("strips", [])}
    measurement = doc.get("measurement", {})
    if not isinstance(measurement, dict):
        raise ContractError("layout.json: measurement 必须是测量记录对象")
    scales = _print_scales(measurement)
    nominal = _nominal_sides(template, scales)
    poses = {}
    for strip in doc["strips"]:
        sid = strip["strip_id"]
        for m in strip["markers"]:
            check_recorded_size(m, f"layout.json: {sid} #{m['tag_id']} 的 side_length_m", nominal)
        if "T_L_S" not in strip:
            if "pose_source" in strip or "pose_measurement" in strip:
                raise ContractError(f"layout.strips[{sid}] 有位姿来源但缺少 T_L_S，请找回原布局")
            continue
        pose = rigid_pose(strip["T_L_S"], f"layout.strips[{sid}].T_L_S")
        if (pose.from_frame, pose.to_frame) != (f"S_{sid}".upper(), "L"):
            raise ContractError(f"layout.strips[{sid}].T_L_S 的坐标系不符")
        poses[sid] = pose
        local = _local_corners(strip, pose)
        _check_along_strip(strip, reference.get(sid), local, scales.get("y"))
    _check_relations(doc, reference, poses, measurement)
    return source
