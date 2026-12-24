"""扫描路径可见性检查：相机模型 + 布局 + 站位 → 视野、标记像素与质量反馈。

实施方案 §4.3/§4.6 与 PR-05：根据相机模型检查**整个扫描路径**每一站的
视野与标签像素；只剩单侧或几何条件差时给出可采取行动的质量反馈。
PR-06 之前允许使用标称/估计相机模型做布局诊断，报告中明确标注
``camera_model.source = "estimated"``，不构成正式可见性结论。

相机系 C 按 OpenCV/Camera2 约定：x 向右、y 向下、z 沿光轴向前；站位以
``T_L_C``（或 ``T_M_C`` + 布局的 ``T_M_L``）给出。投影为针孔模型
``u = fx*x/z + cx``，``v = fy*y/z + cy``，不含畸变。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

from .contracts import ContractError, check_number, check_positive_int
from .layout import load_json_document, load_layout
from .layout_geometry import check_inventory, check_layout_geometry, rigid_pose
from .targets import load_template
from .transforms import Transform

DIAGNOSTIC_VERSION = "visibility-pinhole-2"
_MAX_STATIONS = 10_000
_MAX_MARKER_TRIALS = 65_536
DEFAULT_MIN_TAG_PX = 30.0
DESIGN_TAG_PX_RANGE = (50.0, 80.0)
DEFAULT_MIN_FORESHORTENING = 0.5
DEFAULT_MAX_INCIDENCE_DEG = 60.0
STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"
STATUS_INSUFFICIENT = "insufficient"


@dataclass(frozen=True)
class CameraModel:
    width_px: int
    height_px: int
    fx_px: float
    fy_px: float
    cx_px: float
    cy_px: float
    source: str  # "calibrated" | "estimated" | "nominal"
    note: str = ""
    camera_id: str = ""
    input_hfov_deg: float | None = None
    derived: tuple[tuple[str, str], ...] = ()

    @classmethod
    def from_mapping(cls, doc: object, where: str = "camera.json") -> "CameraModel":
        if not isinstance(doc, dict):
            raise ContractError(f"{where}: 根节点必须是对象")
        if "derived_fields" in doc or "input_hfov_deg" in doc:
            return cls._from_snapshot(doc, where)
        w = check_positive_int(doc.get("width_px"), "width_px", where)
        h = check_positive_int(doc.get("height_px"), "height_px", where)
        fx, fy, cx, cy = doc.get("fx_px"), doc.get("fy_px"), doc.get("cx_px"), doc.get("cy_px")
        derived = tuple((field, expression) for field, expression in (
            ("cx_px", "width_px / 2"), ("cy_px", "height_px / 2"),
            ("fx_px", "hfov_deg"), ("fy_px", "fx_px"),
        ) if doc.get(field) is None)
        hfov = doc.get("hfov_deg")
        if hfov is not None or fx is None:
            hfov = check_number(hfov, "hfov_deg（缺少 fx_px 时必须给出）", where, minimum=0)
            if hfov >= 180 or math.radians(hfov) == 0:
                raise ContractError(f"{where}: 需要 0 < hfov_deg < 180 且可表示为弧度")
        cx = w / 2 if cx is None else check_number(cx, "cx_px", where)
        cy = h / 2 if cy is None else check_number(cy, "cy_px", where)
        if fx is None:
            if not 0 < cx < w:
                raise ContractError(f"{where}: 从水平视场角反推焦距需要 0 < hfov_deg < 180 且主点在画宽内")
            # atan(cx/fx) + atan((w-cx)/fx) = hfov。
            b = w / math.tan(math.radians(hfov))
            product = cx * (w - cx)
            root = math.hypot(b, 2 * math.sqrt(product))
            fx = (b + root) / 2 if b >= 0 else 2 * product / (root - b)
            fy = fy if fy is not None else fx
            note_hfov = f"由 hfov_deg={hfov:g} 推得 fx={fx:.1f}px；"
        else:
            note_hfov = ""
        fx = check_number(fx, "fx_px", where, minimum=0)
        fy = fx if fy is None else check_number(fy, "fy_px", where, minimum=0)
        source = doc.get("source", "estimated")
        if source not in ("calibrated", "estimated", "nominal"):
            raise ContractError(f'{where}: source 必须是 "calibrated"、"estimated" 或 "nominal"（实际 {source!r}）')
        if doc.get("fx_px") is not None and hfov is not None:
            actual = math.degrees(math.atan2(cx, fx) + math.atan2(w - cx, fx))
            # 兼容同时写入圆整角度的相机文件。投影始终采用给定焦距。
            decimals = len(str(doc["hfov_deg"]).partition(".")[2])
            if not math.isclose(actual, hfov, abs_tol=1e-6) and round(actual, decimals) != hfov:
                raise ContractError(
                    f"{where}: fx_px 与 hfov_deg 冲突，按主点推算应为 {actual:.8g}°。"
                    "仅提供实际采用的焦距或水平视场角，再复算"
                )
            note_hfov = f"同时提供了 hfov_deg={hfov:g}°，投影按 fx_px={fx:g} 计算。"
        return cls(w, h, fx, fy, cx, cy, source, note_hfov + str(doc.get("note", "")),
                   str(doc.get("camera_id", "")), doc.get("hfov_deg"), derived)

    @classmethod
    def _from_snapshot(cls, doc: dict, where: str):
        # 不能把快照里已经填好的 fx/fy 和主点再次当作原始输入，否则会丢失推导来源。
        derived = doc.get("derived_fields")
        if not isinstance(derived, dict) or "input_hfov_deg" not in doc:
            raise ContractError(f"{where}: 相机快照缺少 derived_fields 或 input_hfov_deg，请使用原相机文件")
        data = {key: doc.get(key) for key in ("width_px", "height_px", "fx_px", "fy_px", "cx_px", "cy_px",
                                               "camera_id", "source") if key not in derived}
        data["hfov_deg"] = doc["input_hfov_deg"]
        camera = cls.from_mapping(data, where)
        if dict(camera.derived) != derived:
            raise ContractError(f"{where}: derived_fields 与相机快照不符，请使用原相机文件")
        for key in ("fx_px", "fy_px", "cx_px", "cy_px", "hfov_deg"):
            recorded = check_number(doc.get(key), key, where)
            if not math.isclose(recorded, getattr(camera, key), rel_tol=1e-12, abs_tol=1e-12):
                basis = derived.get(key, "fx_px 与主点" if key == "hfov_deg" else "快照输入")
                raise ContractError(f"{where}: {key} 与 {basis} 的推导值不符，请使用原相机文件")
        return replace(camera, note=str(doc.get("note", camera.note)))

    @property
    def hfov_deg(self) -> float:
        return math.degrees(math.atan2(self.cx_px, self.fx_px) + math.atan2(self.width_px - self.cx_px, self.fx_px))

    def project(self, point_C):
        x, y, z = point_C
        if z <= 1e-9:
            return None
        u, v = self.fx_px * x / z + self.cx_px, self.fy_px * y / z + self.cy_px
        if not math.isfinite(u) or not math.isfinite(v):
            raise ContractError("标记投影超出数值范围，请核对 fx_px、fy_px 和站位距离（米）")
        return u, v

    def to_dict(self) -> dict:
        return {
            "camera_id": self.camera_id,
            "width_px": self.width_px,
            "height_px": self.height_px,
            "fx_px": self.fx_px,
            "fy_px": self.fy_px,
            "cx_px": self.cx_px,
            "cy_px": self.cy_px,
            "hfov_deg": self.hfov_deg,
            "input_hfov_deg": self.input_hfov_deg,
            "derived_fields": dict(self.derived),
            "source": self.source,
            "note": self.note,
        }


def facing_transform(from_frame: str, to_frame: str, x: float, y: float, z: float) -> Transform:
    """相机位于 to_frame 点 (x, y, z)，光轴朝 -z_to、图像 x 轴与 to_frame 的 x 同向、y 向下。"""
    R = ((1.0, 0.0, 0.0), (0.0, -1.0, 0.0), (0.0, 0.0, -1.0))
    return Transform.from_pose(from_frame, to_frame, R, (x, y, z))


def raster_stations(x_min: float, x_max: float, x_step: float, y: float, distance: float, *, frame: str = "L") -> list[dict]:
    """在 L（或 M）系生成面向条带（-z 方向）的横向扫描站位。"""
    for name, value in (("x_min", x_min), ("x_max", x_max), ("x_step", x_step), ("y", y), ("distance", distance)):
        check_number(value, name, "raster")
    if x_step <= 0 or x_max < x_min:
        raise ContractError("raster: 需要 x_step > 0 且 x_max >= x_min")
    out = []
    intervals = (x_max - x_min) / x_step + 1e-9
    if intervals >= _MAX_STATIONS:
        raise ContractError(f"raster: 站位超过 {_MAX_STATIONS} 个，请增大 x_step 或分段复算")
    n = math.floor(intervals) + 1
    for i in range(n):
        x = x_min + i * x_step
        out.append({"station_id": f"x{i:02d}", "frame": frame, "T": facing_transform("C", frame, x, y, distance).to_mapping()})
    return out


def _marker_frame(corners):
    c0, c1, c3 = corners[0], corners[1], corners[3]
    ex = [c1[i] - c0[i] for i in range(3)]
    ey = [c3[i] - c0[i] for i in range(3)]
    n = [ex[1] * ey[2] - ex[2] * ey[1], ex[2] * ey[0] - ex[0] * ey[2], ex[0] * ey[1] - ex[1] * ey[0]]
    norm = math.sqrt(sum(v * v for v in n)) or 1.0
    # 从正面看，TL→TR 向右、TL→BL 向下；右 × 下 指向纸背。
    n = [-v / norm for v in n]
    center = [sum(c[i] for c in corners) / 4 for i in range(3)]
    return center, n


_MIN_VISIBLE_RATIO = 0.2


def _marker_rejections(marker: dict, pixel_floor: float) -> list[str]:
    """先判投影、留边与朝向。完整入画的正面标记可以同时未过多项下限。"""
    if marker["center_px"] is None:
        return ["behind_camera"]
    if not marker["inside_image"]:
        return ["outside_image"]
    if not marker["front_facing"]:
        return ["back_face"]
    checks = (
        ("tag_too_small", marker["min_edge_px"] >= pixel_floor),
        ("foreshortening", marker["foreshortening"] >= _MIN_VISIBLE_RATIO),
        ("area_ratio", marker["area_ratio"] >= _MIN_VISIBLE_RATIO),
    )
    return [reason for reason, passed in checks if not passed]


def _marker_ref(marker):
    return f"{marker['strip_id']} #{marker['tag_id']}"


def _coverage_issue(missing, seen, inside_count, total, rejected, framing, depth, pixel_floor):
    message = f"只看到 {len(seen)}/{len(seen) + len(missing)} 条条带" if seen else "无可见标记"
    details = [f"{message}（缺 {', '.join(missing)}）", f"完整入画 {inside_count}/{total} 枚"]
    hints = []
    if "behind_camera" in rejected:
        behind = rejected["behind_camera"]
        details.append(f"{len(behind)} 枚有角点在相机后方或投影深度不足（如 {_marker_ref(behind[0])}）")
        hints.append("核对站位坐标系与光轴方向，让角点位于相机前方")
    if "outside_image" in rejected:
        outside = rejected["outside_image"]
        details.append(f"{len(outside)} 枚未完整入画（含留边，如 {_marker_ref(outside[0])}）")
        if framing is None:
            hints.append("沿当前光轴无法让全部角点入画，核对主点并调整取景方向或横向位置")
        elif framing["max"] is not None and depth > framing["max"]:
            hints.append("已超出全部角点入画的深度上界，核对主点并向区间内调整")
        else:
            hints.append("先让条带居中或缩窄横扫范围")
            if (not seen and len(outside) == total and framing["max"] is None and depth < framing["min"]
                    and all(m["min_edge_px"] >= pixel_floor for m in outside)):
                hints.append("若投影尺寸仍足够，可适当增加工作距离后复算")
    if not hints:
        hints.append("调整后逐条复查可见标记数，未见条带不能提供定位")
    return {
        "code": "single_side_only" if seen else "no_tag_visible",
        "message": "，".join(details),
        "hint": "，".join(hints),
    }


def _low_metric(markers, key, label, threshold, unit=""):
    worst = min(markers, key=lambda m: m[key])
    return (
        f"{len(markers)} 枚{label} {threshold:g}{unit}"
        f"（{_marker_ref(worst)} 最低约 {worst[key]:.6g}{unit}）"
    )


def _projection_issues(vis, rejected, opts, pixel_floor):
    """可见标记按质量阈值诊断，覆盖不足时另列入画后淘汰标记的硬下限。"""
    issues = []
    if "back_face" in rejected:
        back = rejected["back_face"]
        issues.append({
            "code": "back_face",
            "message": f"{len(back)} 枚入画标记背向相机（如 {_marker_ref(back[0])}）",
            "hint": "将相机移到印刷面一侧",
        })
    size = []
    if "tag_too_small" in rejected:
        size.append(_low_metric(rejected["tag_too_small"], "min_edge_px", "入画标记投影过小，最短边低于可见下限", pixel_floor, " px"))
    small = [m for m in vis if m["min_edge_px"] < opts["min_tag_px"]]
    if small:
        size.append(_low_metric(small, "min_edge_px", "可见标记最短边低于质量阈值", opts["min_tag_px"], " px"))
    if size:
        issues.append({
            "code": "tag_too_small",
            "message": "，".join(size),
            "hint": "增大标记尺寸，或在保证取景和视角的前提下缩短工作距离再复算（设计参考 50–80 px）",
        })
    if any(m["min_edge_px"] > 400 for m in vis):
        issues.append({
            "code": "tag_very_large",
            "message": "标记边长 > 400 px，条带整体视野可能不足",
            "hint": "核对焦距与画幅，调整取景并复查两侧覆盖",
        })

    skew = []
    if "foreshortening" in rejected:
        skew.append(_low_metric(rejected["foreshortening"], "foreshortening", "入画标记前缩比低于可见下限", _MIN_VISIBLE_RATIO))
    if "area_ratio" in rejected:
        skew.append(_low_metric(rejected["area_ratio"], "area_ratio", "入画标记面积比代理量 |cos(入射角)| 低于可见下限", _MIN_VISIBLE_RATIO))
    compressed = [m for m in vis if m["foreshortening"] < opts["min_foreshortening"]]
    if compressed:
        skew.append(_low_metric(compressed, "foreshortening", "可见标记前缩比低于质量阈值", opts["min_foreshortening"]))
    oblique = [m for m in vis if m["incidence_deg"] > opts["max_incidence_deg"]]
    if oblique:
        worst = max(oblique, key=lambda m: m["incidence_deg"])
        skew.append(
            f"{len(oblique)} 枚可见标记入射角超过 {opts['max_incidence_deg']:g}°"
            f"（{_marker_ref(worst)} 最大约 {worst['incidence_deg']:.6g}°）"
        )
    if skew:
        issues.append({
            "code": "grazing_view",
            "message": "，".join(skew),
            "hint": "让站位正对条带，核对相机内参，减少斜视后复算",
        })
    return issues


def evaluate_station(layout: dict, camera: CameraModel, T_L_C: Transform, options: dict | None = None) -> dict:
    opts = _options(options)
    T_C_L = T_L_C.inverse()
    cam_in_L = T_L_C.translation_m
    markers = []
    all_pts_C: list[tuple[float, float, float]] = []
    strips_seen: dict[str, int] = {}
    strips_total = len(layout["strips"])
    rejected: dict[str, list[dict]] = {}
    pixel_floor = opts["min_tag_px"] * 0.5
    for strip in layout["strips"]:
        for m in strip["markers"]:
            corners_L = [tuple(c) for c in m["corners_layout_m"]]
            pts_C = [T_C_L.apply_point(c) for c in corners_L]
            all_pts_C.extend(pts_C)
            proj = [camera.project(p) for p in pts_C]
            center_L, normal_L = _marker_frame(corners_L)
            to_cam = [cam_in_L[i] - center_L[i] for i in range(3)]
            dist = math.sqrt(sum(v * v for v in to_cam))
            cos_inc = sum(normal_L[i] * to_cam[i] for i in range(3)) / (dist or 1.0)
            incidence = math.degrees(math.acos(max(-1.0, min(1.0, cos_inc))))
            rec = {
                "tag_id": m["tag_id"],
                "strip_id": strip["strip_id"],
                "distance_m": dist,
                "incidence_deg": incidence,
                "front_facing": cos_inc > 0,
                # abs(cos_inc) 是面积比代理量，可发现边长比接近 1 的对角线压缩。
                "area_ratio": abs(cos_inc),
                "inside_image": False,
                "center_px": None,
                "min_edge_px": None,
                "max_edge_px": None,
                "foreshortening": None,
            }
            if all(p is not None for p in proj):
                edges = [math.dist(proj[i], proj[(i + 1) % 4]) for i in range(4)]
                mn, mx = min(edges), max(edges)
                rec["center_px"] = [sum(p[0] for p in proj) / 4, sum(p[1] for p in proj) / 4]
                rec["min_edge_px"], rec["max_edge_px"] = mn, mx
                rec["foreshortening"] = mn / mx if mx > 0 else 0.0
                inside = all(opts["border_px"] <= u <= camera.width_px - opts["border_px"] for u, _ in proj) and all(
                    opts["border_px"] <= v <= camera.height_px - opts["border_px"] for _, v in proj
                )
                rec["inside_image"] = inside
            rec["rejection_reasons"] = _marker_rejections(rec, pixel_floor)
            rec["visible"] = not rec["rejection_reasons"]
            for reason in rec["rejection_reasons"]:
                rejected.setdefault(reason, []).append(rec)
            markers.append(rec)
            if rec["visible"]:
                strips_seen[strip["strip_id"]] = strips_seen.get(strip["strip_id"], 0) + 1

    vis = [m for m in markers if m["visible"]]
    inside_count = sum(m["inside_image"] for m in markers)
    depth = T_C_L.translation_m[2]
    framing = _framing_distance_range(camera, all_pts_C, depth, opts["border_px"])
    issues = []
    insufficient = not strips_seen or (strips_total >= 2 and len(strips_seen) < 2)
    if insufficient:
        missing = [s["strip_id"] for s in layout["strips"] if s["strip_id"] not in strips_seen]
        issues.append(_coverage_issue(missing, strips_seen, inside_count, len(markers), rejected, framing, depth, pixel_floor))
    weak = [sid for sid, cnt in strips_seen.items() if cnt < opts["min_tags_per_strip"]]
    # 有足够标记时，仅在逐枚记录和计数中保留淘汰原因，不据此改变站位等级。
    issues.extend(_projection_issues(vis, rejected if insufficient or weak else {}, opts, pixel_floor))
    if weak and len(strips_seen) >= min(2, strips_total):
        issues.append(
            {
                "code": "few_tags_per_strip",
                "message": f"条带 {', '.join(weak)} 每站可见标记少于 {opts['min_tags_per_strip']} 枚",
                "hint": "纵向约束弱；调整站位高度或减小 pitch_mm",
            }
        )
    if strips_total >= 2 and len(strips_seen) == strips_total:
        xs = {}
        for s in layout["strips"]:
            strip_vis = [m for m in vis if m["strip_id"] == s["strip_id"]]
            if strip_vis:
                xs[s["strip_id"]] = sum(m["center_px"][0] for m in strip_vis) / len(strip_vis)
        if len(xs) >= 2 and abs(list(xs.values())[0] - list(xs.values())[1]) < 0.15 * camera.width_px:
            issues.append({"code": "small_lateral_baseline", "message": "两条条带在图中相距过近（<15% 画宽）", "hint": "横向基线不足，位姿对噪声敏感；增大条带间距或缩短距离"})

    status = STATUS_OK
    if insufficient:
        status = STATUS_INSUFFICIENT
    elif issues:
        status = STATUS_DEGRADED

    return {
        "station_id": None,
        "camera_position_L_m": list(cam_in_L),
        "status": status,
        "strips_visible": sorted(strips_seen),
        "tags_visible_per_strip": strips_seen,
        "projected_inside_count": inside_count,
        "rejection_counts": {reason: len(group) for reason, group in rejected.items()},
        "markers": markers,
        "min_tag_px": min((m["min_edge_px"] for m in vis), default=None),
        "min_foreshortening": min((m["foreshortening"] for m in vis), default=None),
        "framing_distance_range_m": framing,
        "required_distance_for_all_tags_m": framing["min"] if framing is not None else None,
        "issues": issues,
    }


def _framing_distance_range(camera: CameraModel, corners_C: list, origin_depth: float, border: float) -> dict | None:
    """光轴平移后的 L 原点深度；偏心主点可能使可行区间有上界或为空。"""
    if border < 0 or 2 * border >= min(camera.width_px, camera.height_px):
        raise ContractError("border_px 必须保留非空画面")
    lower, upper = -origin_depth, math.inf
    for x, y, z in corners_C:
        lower = max(lower, 1e-9 - z)
        # 四条边各给出 margin * (z + 后退量) >= projected_offset。
        for margin, projected_offset in (
            (camera.cx_px - border, -camera.fx_px * x),
            (camera.width_px - border - camera.cx_px, camera.fx_px * x),
            (camera.cy_px - border, -camera.fy_px * y),
            (camera.height_px - border - camera.cy_px, camera.fy_px * y),
        ):
            if margin > 0:
                lower = max(lower, projected_offset / margin - z)
            elif margin < 0:
                upper = min(upper, projected_offset / margin - z)
            elif projected_offset > 0:
                return None
    if lower > upper:
        return None
    return {"min": origin_depth + lower, "max": origin_depth + upper if math.isfinite(upper) else None}


def _options(options: dict | None) -> dict:
    opts = {
        "min_tag_px": DEFAULT_MIN_TAG_PX,
        "min_foreshortening": DEFAULT_MIN_FORESHORTENING,
        "max_incidence_deg": DEFAULT_MAX_INCIDENCE_DEG,
        "min_tags_per_strip": 2,
        "border_px": None,
    }
    if options:
        for k in opts:
            if options.get(k) is not None:
                opts[k] = options[k]
    if opts["border_px"] is None:
        opts["border_px"] = 8.0
    for key in ("min_tag_px", "min_foreshortening", "max_incidence_deg"):
        opts[key] = check_number(opts[key], key, "thresholds", minimum=0)
    if opts["min_foreshortening"] > 1 or opts["max_incidence_deg"] > 90:
        raise ContractError("thresholds: min_foreshortening 不能超过 1，max_incidence_deg 不能超过 90°")
    check_positive_int(opts["min_tags_per_strip"], "min_tags_per_strip", "thresholds")
    check_number(opts["border_px"], "border_px", "thresholds")
    return opts


def load_camera(path) -> tuple[CameraModel, dict]:
    doc = load_json_document(path, "camera.json")
    return CameraModel.from_mapping(doc, "camera.json"), doc


def _check_nominal_centers(template):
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


def _check_recorded_size(marker, where):
    """新布局的两组轴向记录均要对应角点。旧版单一标量无法说明每个方向。"""
    record = marker.get("side_length_m")
    meta = record.get("measured") if isinstance(record, dict) else None
    if not isinstance(meta, dict):
        return
    corners = marker["corners_layout_m"]
    for axis, edges in (("horizontal", ((0, 1), (3, 2))), ("vertical", ((0, 3), (1, 2)))):
        detail = meta.get(axis)
        values = []
        if isinstance(detail, dict) and "value" in detail:
            values.append(check_number(detail["value"], f"{axis}.value", where, minimum=0))
        if axis + "_m" in meta:
            values.append(check_number(meta[axis + "_m"], axis + "_m", where, minimum=0))
        # layout 在米制坐标系各轴舍入至 1e-6；两端合计距离误差最多 sqrt(3) × 1e-6。
        for size in values:
            if any(abs(math.dist(corners[i], corners[j]) - size) > 2e-6 for i, j in edges):
                raise ContractError(f"{where}: {axis} 与 corners_layout_m 不符，请核对原登记表和布局版本")


def _layout_evidence(layout, transform):
    """仅保存实际使用的几何和登记依据，不复制照片、操作者和其他无关资料。"""
    if (transform.from_frame, transform.to_frame) != ("L", "M"):
        raise ContractError("layout.json: mirror_reference.T_M_L 必须从 L 到 M")
    if not isinstance(layout.get("template", {}), dict):
        raise ContractError("layout.json: template 必须是模板引用对象")
    _check_nominal_centers(layout.get("template", {}))
    if layout.get("provenance", "unknown") not in ("synthetic", "device", "unknown"):
        raise ContractError("layout.json: provenance 来源须为 synthetic、device 或 unknown")
    strips, seen = [], set()
    for i, strip in enumerate(layout["strips"]):
        sid = strip.get("strip_id")
        if not isinstance(sid, str) or not sid.strip() or sid in seen:
            raise ContractError(f"layout.json: strips[{i}].strip_id 须为非空且不重复的条带编号")
        seen.add(sid)
        markers = []
        for m in strip["markers"]:
            corners = m["corners_layout_m"]
            if not all(math.isfinite(v) for corner in corners for v in corner):
                raise ContractError(f"layout.json: {sid} #{m['tag_id']} 的 corners_layout_m 必须为有限数值")
            _check_recorded_size(m, f"layout.json: {sid} #{m['tag_id']} 的 side_length_m")
            markers.append({k: m[k] for k in ("tag_id", "corners_layout_m", "side_length_m") if k in m})
        strips.append({"strip_id": sid, "pose_source": strip.get("pose_source"), "markers": markers})
    measurement = layout.get("measurement", {})
    reference = layout["mirror_reference"]
    return {
        "kind": "nominal_template" if layout.get("geometry_source") == "nominal_template" else "layout_record",
        "provenance": layout.get("provenance", "unknown"),
        "inventory_source": layout.get("inventory_source", "listed_markers"),
        "layout_id": layout["layout_id"],
        "strips": strips,
        "mirror_reference": {k: reference[k] for k in ("T_M_L", "method", "glass_thickness", "uncertainty") if k in reference},
        "assumptions": measurement.get("assumptions", []) if isinstance(measurement, dict) else [],
    }


def _complete(station):
    return station["status"] == STATUS_OK and all(m["visible"] for m in station["markers"])


def _coverage(results):
    # 每次投影都按同一布局、同一标记顺序。并集不能证明任一站看全或满足质量阈值。
    seen = {m["tag_id"] for st in results for m in st["markers"] if m["visible"]}
    missing = {}
    for marker in results[0]["markers"]:
        if marker["tag_id"] not in seen:
            missing.setdefault(marker["strip_id"], []).append(marker["tag_id"])
    return {
        "total_tags": len(results[0]["markers"]), "seen_tags": len(seen), "never_visible": missing,
        "all_visible_stations": sum(all(m["visible"] for m in st["markers"]) for st in results),
    }


def _distance_trial(layout, camera, results, common, opts, raster):
    """只改变 L 系的 z。对候选值本身复算，没有复算的距离不外推结论。"""
    tested = []
    def result(status, message, **evidence):
        return {"status": status, "tested_m": tested, "message": message, **evidence}

    if all(_complete(st) for st in results):
        return result("not_needed", "原路径每站均达标且标记全部可见。实拍时仍要逐站核对实际检测与同焦清晰度。")
    _, y, z = results[0]["camera_position_L_m"]
    facing = facing_transform("C", "L", 0, 0, 0).to_mapping()["rotation"]
    if not raster or z <= 0 or any(
        st["frame"] != "L" or st["T"]["rotation"] != facing or st["camera_position_L_m"][1:] != [y, z]
        or not all(m["front_facing"] for m in st["markers"]) for st in results
    ):
        return result("not_applicable", "仅对 L 系同高、同距且面向条带正面的自动横扫试算。请先核对姿态、坐标系和各站入画区间。")
    if common is None:
        return result("not_found", "各站没有共同的全部入画深度。请核对主点、居中条带或缩窄横扫范围后复算。")

    count = sum(len(st["markers"]) for st in results)
    budget = min(40, _MAX_MARKER_TRIALS // count)
    if not budget:
        return result("skipped", "路径较大，未额外试算。请分段检查，再用同一候选距离复核完整路径。")

    # 从投影尺寸推一个试算起点，再覆盖共同入画区间下界及附近距离。
    # 对有倾角的条带，这一比例只用于排序，不能代替各站复算。
    edges = [m["min_edge_px"] for st in results for m in st["markers"] if m["min_edge_px"] is not None]
    low, high = common["min"], common["max"]
    target = z * min(edges) / max(60.0, opts["min_tag_px"]) if edges else low
    candidates = [target, low * 1.05, low, z / 2, z * 2]
    if high is not None:
        candidates.extend([(low + high) / 2, high])
    candidates.extend(low * 2 ** (i / 8) for i in range(1, 34))
    for raw in candidates:
        distance = float(f"{raw:.7g}")
        if not math.isfinite(distance) or distance <= 0 or distance == z or distance in tested:
            continue
        if high is not None and distance > high:
            continue
        if len(tested) >= budget:
            break
        tested.append(distance)
        sizes = []
        for st in results:
            x = st["camera_position_L_m"][0]
            t = facing_transform("C", "L", x, y, distance)
            check = evaluate_station(layout, camera, t, opts)
            if not _complete(check):
                break
            sizes.append(check["min_tag_px"])
        else:
            direction = "增大" if distance > z else "缩短"
            return result(
                "candidate",
                f"仅将 L 系工作距离由 {z} m {direction}至 {distance} m（--distance {distance}），"
                f"横向位置、高度、姿态、相机和阈值保持不变。试算 {len(sizes)} 站均 ok，"
                f"标记全部可见，最短边约 {min(sizes):.4g} px。按原命令复算后再核对实际空间和对焦。",
                distance_m=distance, stations_ok=len(sizes), worst_min_tag_px=min(sizes),
            )
    return result("not_found", f"有限试算 {len(tested)} 个距离，未找到整条路径每站均达标且标记全部可见的候选。"
                  "不能据此断定无解。请检查可用画幅、标记尺寸与横扫范围，调整一项后复算。")


def evaluate_path(
    layout: dict,
    camera: CameraModel,
    stations: list[dict],
    *,
    options: dict | None = None,
    extra: dict | None = None,
    raster: bool = False,
) -> dict:
    """评估整个扫描路径；``stations`` 每项含 ``T``（from C）与 ``frame``（L 或 M）。"""
    if not stations:
        raise ContractError("扫描路径为空：至少需要一个站位")
    if len(stations) > _MAX_STATIONS or len(stations) * sum(len(s["markers"]) for s in layout["strips"]) > 200_000:
        raise ContractError("路径超过 10000 站或 200000 次标记投影，请分段检查并逐段核对")
    T_M_L = rigid_pose(layout["mirror_reference"]["T_M_L"], "layout.json: mirror_reference.T_M_L")
    evidence = _layout_evidence(layout, T_M_L)
    T_L_M = T_M_L.inverse()
    opts = _options(options)
    results = []
    for i, st in enumerate(stations):
        if not isinstance(st, dict) or "T" not in st:
            raise ContractError(f"stations[{i}]: 必须是含 T 的对象")
        T = rigid_pose(st["T"], f"stations[{i}].T")
        if T.from_frame != "C":
            raise ContractError(f"stations[{i}].T: from_frame 必须是 C（相机系）")
        frame = st.get("frame", T.to_frame)
        if T.to_frame != frame:
            raise ContractError(f"stations[{i}]: frame={frame!r} 与 T.to_frame={T.to_frame!r} 不一致")
        if frame == "M":
            T_L_C = T_L_M.compose(T)
        elif frame == "L":
            T_L_C = T
        else:
            raise ContractError(f"stations[{i}]: 不支持的站位坐标系 {frame!r}（可用 L 或 M）")
        station_id = st.get("station_id", f"station_{i}")
        if type(station_id) is not int and not (isinstance(station_id, str) and station_id.strip()
                                                and station_id.isprintable()):
            raise ContractError(f"stations[{i}].station_id 必须是非空可打印名称或整数")
        try:
            res = evaluate_station(layout, camera, T_L_C, opts)
        except (ValueError, ArithmeticError) as exc:
            raise ContractError(f"stations[{i}]：{exc}") from exc
        res["station_id"] = station_id
        res["station_index"] = i
        res["frame"] = frame
        res["T"] = T.to_mapping()
        res["T_L_C"] = T_L_C.to_mapping()
        # 两距离提示：条带在 d 处、屏幕虚像约在 2d（§4.6），需在同一成像配置下同时清晰
        cam_M = T_M_L.apply_point(T_L_C.translation_m)
        d_mirror = cam_M[2]
        res["focus_note"] = {
            "camera_to_mirror_plane_m": d_mirror,
            "virtual_screen_approx_m": 2 * d_mirror if d_mirror > 0 else None,
            "note": "条带与屏幕虚像（约 2d）必须在同一对焦配置下都清晰；分别对焦拍好两张不算数",
        }
        results.append(res)
    counts = {s: sum(1 for r in results if r["status"] == s) for s in (STATUS_OK, STATUS_DEGRADED, STATUS_INSUFFICIENT)}
    overall = STATUS_INSUFFICIENT if counts[STATUS_INSUFFICIENT] else (STATUS_DEGRADED if counts[STATUS_DEGRADED] else STATUS_OK)
    worst_px = min((r["min_tag_px"] for r in results if r["min_tag_px"] is not None), default=None)
    ranges = [r["framing_distance_range_m"] for r in results]
    common_range = None
    max_lower = None
    if all(bounds is not None for bounds in ranges):
        max_lower = max(bounds["min"] for bounds in ranges)
        min_upper = min((bounds["max"] for bounds in ranges if bounds["max"] is not None), default=None)
        if min_upper is None or max_lower <= min_upper:
            common_range = {"min": max_lower, "max": min_upper}
    estimate = camera.source != "calibrated" or "fx_px" in dict(camera.derived)
    report = {
        "schema_version": layout["schema_version"],
        "diagnostic_version": DIAGNOSTIC_VERSION,
        "quantitative": False,
        "calibration_verified": False,
        "layout_evidence": evidence,
        "layout_id": layout["layout_id"],
        "template": {k: layout.get("template", {}).get(k) for k in ("template_id", "template_version")},
        "camera_model": camera.to_dict(),
        "camera_model_is_estimate": estimate,
        "disclaimer": (
            ("相机焦距为估计或标称值。" if estimate else "相机参数声明为 calibrated。")
            + "未核验标定档案。仅作准备诊断，针孔投影不含畸变，不能证明实拍清晰、可被检测或具备镜面定量资格。"
        ),
        "coverage": _coverage(results),
        "distance_trial": _distance_trial(layout, camera, results, common_range, opts, raster),
        "thresholds": {
            "min_tag_px": opts["min_tag_px"],
            "design_tag_px_range": list(DESIGN_TAG_PX_RANGE),
            "visibility_floor_px": opts["min_tag_px"] / 2,
            "visibility_floor_ratio": _MIN_VISIBLE_RATIO,
            "area_ratio_definition": "abs(cos(incidence))",
            "max_tag_px": 400,
            "min_strip_separation_width_ratio": 0.15,
            "min_foreshortening": opts["min_foreshortening"],
            "min_tags_per_strip": opts["min_tags_per_strip"],
            "border_px": opts["border_px"],
            "max_incidence_deg": opts["max_incidence_deg"],
        },
        "summary": {
            "stations": len(results),
            **counts,
            "status": overall,
            "worst_min_tag_px": worst_px,
            "max_required_distance_for_all_tags_m": max_lower,
            "common_framing_distance_range_m": common_range,
        },
        "stations": results,
    }
    if extra:
        report["input"] = extra
    return report


def summarize_lines(report: dict) -> list[str]:
    geometry, camera, limits = report["layout_evidence"], report["camera_model"], report["thresholds"]
    if geometry["kind"] == "nominal_template":
        origin = "标称模板，假定镜面参考系与布局系重合，未登记实物"
    else:
        source = {"synthetic": "合成", "device": "声明为设备来源，未核验实物"}.get(geometry["provenance"], "未知来源")
        origin = f"布局记录（{source}），镜面参考与假定项见 layout_evidence"
    derived = "，".join(f"{k} ← {v}" for k, v in camera["derived_fields"].items())
    lines = [
        f"布局 {report['layout_id']} | 相机 {report['camera_model']['width_px']}x{report['camera_model']['height_px']} "
        f"hFOV {report['camera_model']['hfov_deg']:.1f}° ({report['camera_model']['source']})",
        f"{report['diagnostic_version']} · {origin}。{report['disclaimer']}",
        f"针孔参数 px：fx={camera['fx_px']:.6g}，fy={camera['fy_px']:.6g}，cx={camera['cx_px']:.6g}，cy={camera['cy_px']:.6g}"
        + (f"。推导或默认：{derived}" if derived else ""),
        f"可见下限 {limits['visibility_floor_px']:g} px，质量阈值 {limits['min_tag_px']:g} px，"
        f"前缩比 ≥ {limits['min_foreshortening']:g}，入射角 ≤ {limits['max_incidence_deg']:g}°，"
        f"每条至少 {limits['min_tags_per_strip']} 枚，留边 {limits['border_px']:g} px",
        f"站位 {report['summary']['stations']}：ok {report['summary']['ok']} / degraded {report['summary']['degraded']} "
        f"/ insufficient {report['summary']['insufficient']} → 总体 {report['summary']['status']}",
    ]
    coverage = report["coverage"]
    lines.append({
        "printed_pages": "覆盖数量已对照模板打印页编号，未核对实际张贴。",
        "template_markers": "覆盖数量已对照模板标记清单，未核对打印页。",
        "printed_codes": "覆盖数量已对照打印码字清单，未核对页序。",
    }.get(geometry["inventory_source"], "缺少独立清单，仅按输入所列标记计算覆盖，不能确认是否漏条或漏页。"))
    lines.append(
        f"全程至少可见一次 {coverage['seen_tags']}/{coverage['total_tags']} 枚。"
        f"全部标记可见的站位 {coverage['all_visible_stations']}/{report['summary']['stations']}。"
        "ok 只判断本站可见标记与条带约束，仍可能有裁切。"
    )
    for strip, tags in coverage["never_visible"].items():
        detail = "、".join(str(t) for t in tags[:12])
        if len(tags) > 12:
            detail += f" 等 {len(tags)} 枚（完整编号见 coverage.never_visible）"
        lines.append(f"  {strip} 全程不可见：{detail}。请逐站核对原因，必要时另试高度或分段覆盖。")
    lines.append(report["distance_trial"]["message"])
    for st in report["stations"]:
        flag = "OK" if st["status"] == STATUS_OK else st["status"].upper()
        bounds = st["framing_distance_range_m"]
        if bounds is None:
            framing = "沿当前光轴无法让全部角点入画"
        elif bounds["max"] is None:
            framing = f"全部角点入画距离 ≥ {bounds['min']:.6g} m"
        else:
            framing = f"全部角点入画距离 [{bounds['min']:.6g}, {bounds['max']:.6g}] m"
        px = f"可见最短边 {st['min_tag_px']:.5g} px" if st["min_tag_px"] is not None else "无可见标记"
        counts = "、".join(f"{sid} {n} 枚" for sid, n in sorted(st["tags_visible_per_strip"].items()))
        position = ", ".join(f"{v:.9g}" for v in st["T"]["translation_m"])
        visible = f"可见条带 {counts}，{px}" if counts else px
        lines.append(
            f"  [{flag}] {st['station_id']}（{st['frame']}，m）[{position}]："
            f"完整入画 {st['projected_inside_count']}/{len(st['markers'])} 枚，"
            f"{visible}，{framing}（L 原点沿光轴的深度，仅看入画）"
        )
        for issue in st["issues"]:
            lines.append(f"      - {issue['message']}；{issue['hint']}")
    return lines


def _nominal_strips(template):
    # 打印用边长与条带内中心坐标，投影用布局角点。两者必须是同一套几何。
    strips = []
    half = template["strip"]["tag_side_mm"] / 2
    for i, strip in enumerate(template["strips"]):
        where = f"template.json: strips[{i}]"
        x = check_number(strip.get("x_center_layout_mm"), "x_center_layout_mm", where)
        markers = []
        for j, marker in enumerate(strip["markers"]):
            location = f"{where}.markers[{j}]"
            y = -check_number(marker.get("center_s_mm"), "center_s_mm", location)
            corners = marker.get("corners_layout_mm")
            field = f"{location}.corners_layout_mm"
            if (not isinstance(corners, list) or len(corners) != 4
                    or not all(isinstance(p, list) and len(p) == 3 for p in corners)):
                raise ContractError(f"{field} 必须包含四个三维角点，请检查模板是否完整")
            expected = ((x-half, y+half, 0), (x+half, y+half, 0), (x+half, y-half, 0), (x-half, y-half, 0))
            for index, (corner, position) in enumerate(zip(corners, expected)):
                point = [check_number(v, f"[{index}]", field) for v in corner]
                if math.dist(point, position) > 1e-6:
                    raise ContractError(f"{field}[{index}] 与标记中心或 tag_side_mm 不符，请使用打印时的原模板")
            markers.append({"tag_id": marker["tag_id"], "corners_layout_m": [[v / 1000 for v in c] for c in corners]})
        strips.append({"strip_id": strip["strip_id"], "markers": markers})
    _check_nominal_centers(template)
    return strips


def load_layout_for_visibility(path):
    """布局可以是登记的 layout.json，也可以是 template.json（标称几何，用于打印前预估）。"""
    doc = load_json_document(path, "layout")
    if isinstance(doc, dict) and "template_id" in doc and "strips" in doc and "nominal_center_separation_mm" in doc and "layout_id" not in doc:
        tpl = load_template(path)
        layout = {
            "schema_version": tpl["schema_version"],
            "layout_id": f"{tpl['template_id']}-nominal",
            "geometry_source": "nominal_template",
            "inventory_source": check_inventory(tpl, tpl["strips"], nominal=True),
            "template": {"template_id": tpl["template_id"], "template_version": tpl["template_version"], "strip_width_mm": tpl["strip"]["width_mm"]},
            "strips": _nominal_strips(tpl),
            "mirror_reference": {"T_M_L": Transform.from_pose("L", "M", ((1, 0, 0), (0, 1, 0), (0, 0, 1)), (0, 0, 0)).to_mapping()},
        }
        return layout
    # 仅本函数确实从模板生成的单位变换可以标为标称假设。
    layout = load_layout(path)
    return {**layout, "geometry_source": "layout_record", "inventory_source": check_layout_geometry(layout)}


__all__ = [
    "DEFAULT_MIN_TAG_PX",
    "STATUS_DEGRADED",
    "STATUS_INSUFFICIENT",
    "STATUS_OK",
    "CameraModel",
    "evaluate_path",
    "evaluate_station",
    "facing_transform",
    "load_camera",
    "load_layout_for_visibility",
    "raster_stations",
    "summarize_lines",
]
