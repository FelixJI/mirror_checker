"""比对打印清单、登记位姿和投影将用到的实际角点。只验证输入中已有的依据。"""

import math

from .contracts import ContractError, check_number
from .transforms import Transform


def rigid_pose(mapping, where):
    transform = Transform.from_mapping(mapping, where)
    # inverse() 用转置求逆。长度、正交和右手性都成立才是这里需要的刚体旋转。
    a, b, c = transform.rotation
    cross = (a[1]*b[2] - a[2]*b[1], a[2]*b[0] - a[0]*b[2], a[0]*b[1] - a[1]*b[0])
    if (not all(abs(math.hypot(*row) - 1) <= 1e-6 for row in transform.rotation)
            or abs(sum(x*y for x, y in zip(a, b))) > 1e-6 or math.dist(cross, c) > 1e-6):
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
    for marker in strip["markers"]:
        tag = marker["tag_id"]
        points = [inverse.apply_point(p) for p in marker["corners_layout_m"]]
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
        error = ((last_y - y) - (s - last_s) * scale_y / 1000 if gap is None else
                 (local[previous][3][1] - points[0][1]) - gap)
        if abs(error) > _TOL:
            raise ContractError(f"{strip['strip_id']} #{tag}: corners_layout_m 与条带位置、打印缩放或接缝不符")
        previous, last_s, last_y = tag, s, y
    if gaps:
        raise ContractError("layout.strips.seams 的边距未对应相邻标记")


def check_layout_geometry(doc):
    """仅在读文件时比对冗余声明，不要求手工提供的独立角点或旧档补全历史信息。"""
    template = doc.get("template", {})
    source = check_inventory(template, doc["strips"])
    reference = {s["strip_id"]: s for s in template.get("strips", [])}
    measurement = doc.get("measurement", {})
    scale = measurement.get("print_scale") if isinstance(measurement, dict) else None
    scale_y = _measured(scale["y"], "print_scale.y", 1.) if isinstance(scale, dict) and "y" in scale else None
    poses = {}
    for strip in doc["strips"]:
        if "T_L_S" not in strip:
            continue
        sid = strip["strip_id"]
        pose = rigid_pose(strip["T_L_S"], f"layout.strips[{sid}].T_L_S")
        if (pose.from_frame, pose.to_frame) != (f"S_{sid}".upper(), "L"):
            raise ContractError(f"layout.strips[{sid}].T_L_S 的坐标系不符")
        poses[sid] = pose
        local = _local_corners(strip, pose)
        _check_along_strip(strip, reference.get(sid), local, scale_y)
    if len(poses) == 2 and len(reference) == 2:
        order = sorted(reference, key=lambda k: check_number(reference[k].get("x_center_layout_mm"),
                                                            "x_center_layout_mm", "template"))
        left, right = (poses[sid].translation_m for sid in order)
        relations = doc.get("strip_relations", {})
        if isinstance(relations, dict):
            gap = _measured(relations.get("center_separation_m", "unknown"), "center_separation_m")
            if gap is not None and abs(right[0] - left[0] - gap) > _TOL:
                raise ContractError("layout.json: center_separation_m 与两条 T_L_S 不符")
    return source
