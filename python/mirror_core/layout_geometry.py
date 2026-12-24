"""比对打印清单、登记位姿和投影将用到的实际角点。只验证输入中已有的依据。"""

from bisect import bisect_right
import math

from .contracts import ContractError, check_number
from .layout import (
    check_instrument, check_mirror_reference, parse_measurement_value, resolve_strip_poses, strip_planes,
)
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
        page_id = page.get("page_index", i)
        if type(page_id) is not int or page_id != i:
            raise ContractError(f"{where}.pages[{i}].page_index 与页序不符")
        for key, expected in (("top_seam_index", i or None),
                              ("bottom_seam_index", i + 1 if i + 1 < len(pages) else None)):
            if key in page and (type(page[key]) is not type(expected) or page[key] != expected):
                raise ContractError(f"{where}.pages[{i}].{key} 与相邻页不符")
        for tag in tags:
            if tag in printed:
                raise ContractError(f"{where}.markers 在打印页中重复标记 #{tag}")
            printed[tag] = page_id
    if ids != printed.keys() or any(
        "page_index" in m and (type(m["page_index"]) is not int or printed[m["tag_id"]] != m["page_index"]) for m in strip["markers"]
    ):
        raise ContractError(f"{where}.markers 与打印页 tag_ids 或页号不符，请找回完整模板")
    if all("center_s_mm" in m for m in strip["markers"]):
        centers = sorted((check_number(m["center_s_mm"], "center_s_mm", where), m["tag_id"])
                         for m in strip["markers"])
        if list(printed) != [tag for _, tag in centers]:
            raise ContractError(f"{where}.pages 的标记次序与 center_s_mm 不符")
    return printed


def _seams(strip, where, printed=None):
    """接缝号从 1 开始，页号从 0 开始。按页上的实际编号检查接缝两侧。"""
    seams = strip.get("seams", [])
    if not isinstance(seams, list):
        raise ContractError(f"{where}.seams 必须是数组")
    found = {}
    for seam in seams:
        index = seam.get("seam_index") if isinstance(seam, dict) else None
        if type(index) is not int or index < 1 or index in found:
            raise ContractError(f"{where}.seams 的 seam_index 无效或重复")
        pair = (seam.get("tag_above"), seam.get("tag_below"))
        pages = seam.get("between_pages", [index - 1, index])
        if (not all(type(t) is int for t in pair) or pair[0] == pair[1]
                or pages != [index - 1, index] or not all(type(p) is int for p in pages)):
            raise ContractError(f"{where}.seams[{index}] 的相邻编号或 between_pages 不符")
        if printed:
            above = next((t for t in reversed(printed) if printed[t] < index), None)
            below = next((t for t in printed if printed[t] >= index), None)
            if pair != (above, below):
                raise ContractError(f"{where}.seams[{index}] 的 tag_above、tag_below 与打印页不符")
        for key in ("s_mm", "nominal_edge_gap_mm"):
            if key in seam and check_number(seam[key], key, where) < 0:
                raise ContractError(f"{where}.seams[{index}].{key} 不能为负")
        found[index] = seam
    if printed and "seams" in strip and found.keys() != set(range(1, len(strip["pages"]))):
        raise ContractError(f"{where}.seams 的 seam_index 与页数不符")
    return found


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
            printed = _check_pages(item, ids, where) if "pages" in item else None
            if not printed:
                pages = False
            expected = _seams(item, where, printed)
            if not nominal and "seams" in actual[sid] and "seams" in item:
                saved = _seams(actual[sid], f"layout.strips[{sid}]")
                if saved.keys() != expected.keys():
                    raise ContractError(f"layout.strips[{sid}].seams 的 seam_index 与模板不符")
                for i, seam in saved.items():
                    for key in ("tag_above", "tag_below", "s_mm", "nominal_edge_gap_mm"):
                        if key in seam and key in expected[i] and seam[key] != expected[i][key]:
                            raise ContractError(f"layout.strips[{sid}].seams[{i}].{key} 与模板不符")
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
    record = parse_measurement_value(value, where)
    return default if record == "unknown" else record["measured"]["value"]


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
    # 条内重叠由实际角点决定，缺少旧模板或纵向缩放时也能检查。
    ordered = sorted(local, key=lambda tag: local[tag][0][1], reverse=True)
    for a, b in zip(ordered, ordered[1:]):
        if local[a][3][1] - local[b][0][1] < -_TOL:
            raise ContractError(f"{strip['strip_id']} #{a} 与 #{b} 黑边重叠，请核对纵向边长、"
                                "print_scale.y、接缝和毫米/米单位")
    # 拼缝是两条相邻黑边的直接测距，不依赖标称中心距或纵向打印比例。
    adjacent = set(zip(ordered, ordered[1:]))
    gaps = set()
    for index, seam in _seams(strip, f"layout.strips[{strip['strip_id']}]").items():
        pair = seam["tag_above"], seam["tag_below"]
        if pair not in adjacent:
            raise ContractError(f"{strip['strip_id']} 接缝 {index} 的相邻编号与角点顺序不符")
        where = f"{strip['strip_id']} 接缝 {index} 的 edge_gap_m"
        gap = _measured(seam.get("edge_gap_m", "unknown"), where)
        if gap is not None:
            a, b = pair
            if gap < 0 or pair in gaps or abs(local[a][3][1] - local[b][0][1] - gap) > _TOL:
                raise ContractError(f"{strip['strip_id']} 接缝 {index} 的 edge_gap_m 与 corners_layout_m 不符")
            gaps.add(pair)
    if not ref or not all("center_s_mm" in m for m in ref["markers"]):
        return
    centers = sorted((check_number(m["center_s_mm"], "center_s_mm", "template"), m["tag_id"])
                     for m in ref["markers"])
    if ordered != [tag for _, tag in centers]:
        raise ContractError(f"{strip['strip_id']} 的 corners_layout_m 与模板标记顺序不符")
    if scale_y is None:
        return
    previous, last_s, last_y = None, 0.0, 0.0
    for s, tag in centers:
        y = sum(p[1] for p in local[tag]) / 4
        if (previous, tag) not in gaps and abs((last_y - y) - (s - last_s) * scale_y / 1000) > _TOL:
            raise ContractError(f"{strip['strip_id']} #{tag}: corners_layout_m 与条带位置、print_scale.y 或接缝不符")
        previous, last_s, last_y = tag, s, y


def _check_between_strips(strips, poses):
    """只比较同一平面的黑边矩形。沿两条各自的横、纵轴投影，四轴都有交集才重叠。"""
    if len(strips) != 2 or len(poses) != 2:
        return
    first, second = (poses[s["strip_id"]] for s in strips)
    if not strip_planes(first, second)[1]:
        return
    axes = [pose.apply_vector(axis) for pose in (first, second) for axis in ((0, 1, 0), (1, 0, 0))]

    def spans(strip):
        for marker in strip["markers"]:
            bounds = []
            for axis in axes:
                points = [sum(x * v for x, v in zip(point, axis)) for point in marker["corners_layout_m"]]
                bounds.append((min(points), max(points)))
            yield bounds, marker["tag_id"]

    # 第一条的相邻标记已经核对过，沿它的纵轴查找可能相交的区间。
    ordered = sorted(spans(strips[0]))
    ends = [bounds[0][1] for bounds, _ in ordered]
    for b, second_id in spans(strips[1]):
        start = bisect_right(ends, b[0][0] + _TOL)
        for i in range(start, len(ordered)):
            a, first_id = ordered[i]
            if a[0][0] >= b[0][1] - _TOL:
                break
            if all(min(u, v) - max(l, r) > _TOL for (l, u), (r, v) in zip(a, b)):
                raise ContractError(f"按登记位姿，跨条标记 #{first_id} 与 #{second_id} 黑边重叠，"
                                    "请核对中线间距、顶端高差、倾角与单位")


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
    resolved = doc.get("strip_relations", {})
    raw = readings.get("strip_relations")
    if not isinstance(resolved, dict) or (raw is not None and not isinstance(raw, dict)):
        raise ContractError("layout.json: strip_relations 应为条带关系对象")
    for rel in (resolved, raw or {}):
        tilt = rel.get("relative_tilt")
        if isinstance(tilt, dict):
            check_instrument(tilt, "strip_relations.relative_tilt", "rad")
    plane = resolved.get("coplanar_assumption", "unknown")
    if plane != "unknown":
        if type(plane) is not bool:
            raise ContractError("layout.json: coplanar_assumption 应为布尔值或 unknown")
        if len(poses) == 2 and plane != strip_planes(*poses.values())[1]:
            raise ContractError("layout.json: coplanar_assumption 与两条 T_L_S 的实际平面不符")

    if not reference or len(reference) != len(poses) or len(poses) > 2:
        return
    template = doc["template"]
    order = sorted(reference, key=lambda k: check_number(reference[k].get("x_center_layout_mm"),
                                                        "x_center_layout_mm", "template"))
    strips = {s["strip_id"]: s for s in doc["strips"]}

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
        # 直接测量同时保存在原始记录与派生关系中。由双位姿推导的量已按误差单独核对。
        if isinstance(value, dict) and isinstance(resolved[key], dict):
            original, saved = value, resolved[key]
            if key == "center_separation_m":
                original, saved = original["measured"], saved["measured"]
            for field in ("tool", "resolution_m", "error_estimate_m", "resolution_rad", "error_estimate_rad"):
                if field in original and field in saved and original[field] != saved[field]:
                    raise ContractError(f"layout.json: strip_relations.{key}.{field} 与原测量不符")
        if (resolved[key] == "unknown") != (value == "unknown") or (
                key == "coplanar_assumption" and resolved[key] != value):
            raise ContractError(f"layout.json: strip_relations.{key} 与位姿或原测量不符")


def _check_thickness(mirror, measurement):
    known = "glass_thickness" in mirror
    value = mirror.get("glass_thickness", "unknown")
    if value != "unknown":
        check_number(value, "glass_thickness", "mirror_reference", minimum=0)
    if "glass_thickness" in measurement:
        original = _measured(measurement["glass_thickness"], "measurement.glass_thickness", "unknown")
        if original != "unknown":
            check_number(original, "glass_thickness", "measurement", minimum=0)
        if known and value != original:
            raise ContractError("mirror_reference.glass_thickness 与 measurement.glass_thickness 不符")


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
    """区分旧单一边长、旧双轴数值与现有分轴记录。仅明确回退的轴使用标称值。"""
    if "side_length_m" not in marker:
        return  # 独立角点可能没有测量记录
    record = marker["side_length_m"]
    meta = {} if record == "unknown" else record.get("measured") if isinstance(record, dict) else None
    if not isinstance(meta, dict):
        raise ContractError(f"{where} 需要 measured 或 unknown")
    parse_measurement_value(record, where)
    corners = marker["corners_layout_m"]
    detailed = "horizontal" in meta or "vertical" in meta
    lengths, measured, all_edges = [], [], []
    for dim, axis, edges in (("x", "horizontal", ((0, 1), (3, 2))), ("y", "vertical", ((0, 3), (1, 2)))):
        detail = meta.get(axis)
        values = {}
        fallback = record == "unknown"
        if detailed:
            if not isinstance(detail, dict):
                raise ContractError(f"{where}: {axis} 必须是分轴测量或标称回退记录")
            parse_measurement_value({"measured": detail}, f"{where}.{axis}")
            values[axis] = check_number(detail.get("value"), f"{axis}.value", where, minimum=0)
            if "source" in detail:
                if detail["source"] != f"nominal tag_side_mm × print_scale.{dim}（非实测）":
                    raise ContractError(f"{where}: {axis}.source 不是对应轴的标称回退依据")
                fallback = True
            else:
                measured.append(values[axis])
            lengths.append(values[axis])
        if axis + "_m" in meta:
            values[axis + "_m"] = check_number(meta[axis + "_m"], axis + "_m", where, minimum=0)
        if fallback and nominal and dim in nominal:
            values[f"tag_side_mm × print_scale.{dim}"] = nominal[dim]
        actual = [math.dist(corners[i], corners[j]) for i, j in edges]
        all_edges.extend(actual)
        for label, size in values.items():
            if any(abs(length - size) > _TOL for length in actual):
                raise ContractError(f"{where}: {label} 与 corners_layout_m 不符，请核对原登记表和布局版本")
    if record == "unknown":
        return
    value = check_number(meta.get("value"), "measured.value", where, minimum=0)
    if detailed:
        if not measured:
            raise ContractError(f"{where}: 两轴均未测，不能声明 measured")
        # 早期登记器对两个轴取均值，之后只平均实测轴。原件不能用任一规则解释时才拒绝。
        expected = (sum(lengths) / 2, sum(measured) / len(measured))
        if not any(math.isclose(value, candidate, rel_tol=1e-12) for candidate in expected):
            raise ContractError(f"{where}: measured.value 与分轴记录不符")
    elif {"horizontal_m", "vertical_m"} <= meta.keys():
        if not math.isclose(value, (meta["horizontal_m"] + meta["vertical_m"]) / 2, rel_tol=1e-12):
            raise ContractError(f"{where}: measured.value 与旧版双轴均值不符")
    elif not min(all_edges) - _TOL <= value <= max(all_edges) + _TOL:
        raise ContractError(f"{where}: measured.value 与旧版角点边长不符")


def _check_summary_fields(doc, template):
    installation = doc.get("installation", {})
    if not isinstance(installation, dict):
        raise ContractError("layout.json: installation 必须是对象")
    for obj, key in ((installation, "operator"), (installation, "installed_utc"), (template, "template_id")):
        if key in obj and not isinstance(obj[key], str):
            raise ContractError(f"layout.json: {key} 必须是字符串")
    if "template_version" in template and type(template["template_version"]) is not int:
        raise ContractError("layout.json: template_version 必须是整数")
    nominal = template.get("nominal", {})
    if not isinstance(nominal, dict):
        raise ContractError("layout.json: template.nominal 必须是对象")
    for group, key, name in (
        ("page", "size", "page_size"), ("page", "segment_mm", "segment_mm"),
        ("strip", "width_mm", "strip_width_mm"), ("strip", "pitch_mm", "pitch_mm"),
        (None, "nominal_center_separation_mm", "nominal_center_separation_mm"),
    ):
        source = template.get(group, {}) if group else template
        if name not in nominal or not isinstance(source, dict) or key not in source:
            continue
        if name != "page_size":
            check_number(nominal[name], name, "template.nominal", minimum=0)
            check_number(source[key], key, "template", minimum=0)
        if nominal[name] != source[key]:
            raise ContractError(f"layout.json: template.nominal.{name} 与打印模板引用不一致")


def _check_families(doc, template):
    expected = template.get("marker_family", {})
    recorded = doc.get("marker_family", {})
    if not isinstance(expected, dict) or not isinstance(recorded, dict):
        raise ContractError("layout.json: marker_family 必须是标记族对象")
    for key in expected.keys() & recorded.keys():
        if expected[key] != recorded[key] or type(expected[key]) is not type(recorded[key]):
            raise ContractError(f"layout.json: marker_family.{key} 与 template.marker_family.{key} 不符，请核对打印引用")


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
    _check_families(doc, template)
    _check_summary_fields(doc, template)
    check_mirror_reference(doc["mirror_reference"], "layout.json")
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
    _check_thickness(doc["mirror_reference"], measurement)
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
    _check_between_strips(doc["strips"], poses)
    return source
