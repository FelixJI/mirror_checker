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
from dataclasses import dataclass

from .contracts import ContractError, check_number, check_positive_int
from .layout import load_json_document, load_layout
from .targets import load_template
from .transforms import Transform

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

    @classmethod
    def from_mapping(cls, doc: object, where: str = "camera.json") -> "CameraModel":
        if not isinstance(doc, dict):
            raise ContractError(f"{where}: 根节点必须是对象")
        w = check_positive_int(doc.get("width_px"), "width_px", where)
        h = check_positive_int(doc.get("height_px"), "height_px", where)
        fx, fy, cx, cy = doc.get("fx_px"), doc.get("fy_px"), doc.get("cx_px"), doc.get("cy_px")
        cx = w / 2 if cx is None else check_number(cx, "cx_px", where)
        cy = h / 2 if cy is None else check_number(cy, "cy_px", where)
        if fx is None:
            hfov = check_number(doc.get("hfov_deg"), "hfov_deg（缺少 fx_px 时必须给出）", where, minimum=0)
            if hfov >= 180 or not 0 < cx < w:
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
        return cls(w, h, fx, fy, cx, cy, source, note_hfov + str(doc.get("note", "")), str(doc.get("camera_id", "")))

    @property
    def hfov_deg(self) -> float:
        return math.degrees(math.atan2(self.cx_px, self.fx_px) + math.atan2(self.width_px - self.cx_px, self.fx_px))

    def project(self, point_C):
        x, y, z = point_C
        if z <= 1e-9:
            return None
        return (self.fx_px * x / z + self.cx_px, self.fy_px * y / z + self.cy_px)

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
            "source": self.source,
            "note": self.note,
        }


def facing_transform(from_frame: str, to_frame: str, x: float, y: float, z: float) -> Transform:
    """相机位于 to_frame 点 (x, y, z)，光轴朝 -z_to、图像 x 轴与 to_frame 的 x 同向、y 向下。"""
    R = ((1.0, 0.0, 0.0), (0.0, -1.0, 0.0), (0.0, 0.0, -1.0))
    return Transform.from_pose(from_frame, to_frame, R, (x, y, z))


def raster_stations(x_min: float, x_max: float, x_step: float, y: float, distance: float, *, frame: str = "L") -> list[dict]:
    """在 L（或 M）系生成面向条带（-z 方向）的横向扫描站位。"""
    if x_step <= 0 or x_max < x_min:
        raise ContractError("raster: 需要 x_step > 0 且 x_max >= x_min")
    out = []
    n = int(math.floor((x_max - x_min) / x_step + 1e-9)) + 1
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


def evaluate_station(layout: dict, camera: CameraModel, T_L_C: Transform, options: dict | None = None) -> dict:
    opts = _options(options)
    T_C_L = T_L_C.inverse()
    cam_in_L = T_L_C.translation_m
    markers = []
    all_pts_C: list[tuple[float, float, float]] = []
    strips_seen: dict[str, int] = {}
    strips_total = len(layout["strips"])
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
                # 投影面积比 = |cos 入射角|：对角线轴倾斜的“塌缩菱形”边长比仍接近 1，但面积比会明显下降
                "area_ratio": abs(cos_inc),
                "visible": False,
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
                # 可见 = 在画面内、像素够大，且边长比与投影面积比（入射角 < ~78°）都不过低
                rec["visible"] = (
                    rec["front_facing"] and inside and mn >= opts["min_tag_px"] * 0.5 and rec["foreshortening"] >= 0.2 and rec["area_ratio"] >= 0.2
                )
            markers.append(rec)
            if rec["visible"]:
                strips_seen[strip["strip_id"]] = strips_seen.get(strip["strip_id"], 0) + 1

    issues = []
    if strips_total >= 2 and len(strips_seen) < 2:
        missing = [s["strip_id"] for s in layout["strips"] if s["strip_id"] not in strips_seen]
        issues.append(
            {
                "code": "single_side_only" if strips_seen else "no_tag_visible",
                "message": f"只看到 {len(strips_seen)}/{strips_total} 条条带（缺：{', '.join(missing)}）"
                if strips_seen
                else "看不到任何标记",
                "hint": "拉远相机、缩窄测量通道或在已知位置增加内部参考条；不能靠软件假定不可见条带仍提供定位",
            }
        )
    if not strips_seen and any(m["inside_image"] and not m["front_facing"] for m in markers):
        issues.append({"code": "back_face", "message": "画面内有背向相机的标记", "hint": "将相机移到印刷面一侧"})
    small = [m for m in markers if m["visible"] and m["min_edge_px"] < opts["min_tag_px"]]
    if small:
        issues.append(
            {
                "code": "tag_too_small",
                "message": f"{len(small)} 枚标记边长 < {opts['min_tag_px']:g} px（最小 {min(m['min_edge_px'] for m in small):.1f} px）",
                "hint": "相机过远或标签过小；设计参考 50–80 px，可加大 tag_side_mm 或缩短工作距离",
            }
        )
    big = [m for m in markers if m["visible"] and m["min_edge_px"] > 400]
    if big:
        issues.append({"code": "tag_very_large", "message": f"标记边长 > 400 px，条带整体视野可能不足", "hint": "略拉远或减少每站可见标记数"})
    # 视角过斜：边长比（单轴压缩）与入射角（投影面积比）两条判据并用，
    # 对角线轴倾斜的“塌缩菱形”边长比接近 1 但入射角很大，只看边长比会漏检
    skew = [m for m in markers if m["visible"] and (m["foreshortening"] < opts["min_foreshortening"] or m["incidence_deg"] > opts["max_incidence_deg"])]
    if skew:
        issues.append(
            {
                "code": "grazing_view",
                "message": f"视角过斜（前缩比最小 {min(m['foreshortening'] for m in skew):.2f}，入射角最大 {max(m['incidence_deg'] for m in skew):.0f}° > {opts['max_incidence_deg']:g}°）",
                "hint": "站位正对条带，避免边缘视角；平面位姿的某些分量会变得敏感",
            }
        )
    weak = [sid for sid, cnt in strips_seen.items() if cnt < opts["min_tags_per_strip"]]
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
            vis = [m for m in markers if m["visible"] and m["strip_id"] == s["strip_id"]]
            if vis:
                xs[s["strip_id"]] = sum(m["center_px"][0] for m in vis) / len(vis)
        if len(xs) >= 2 and abs(list(xs.values())[0] - list(xs.values())[1]) < 0.15 * camera.width_px:
            issues.append({"code": "small_lateral_baseline", "message": "两条条带在图中相距过近（<15% 画宽）", "hint": "横向基线不足，位姿对噪声敏感；增大条带间距或缩短距离"})
    vis = [m for m in markers if m["visible"]]
    framing = _framing_distance_range(camera, all_pts_C, T_C_L.translation_m[2], opts["border_px"])

    status = STATUS_OK
    if any(i["code"] in ("single_side_only", "no_tag_visible") for i in issues) or not vis:
        status = STATUS_INSUFFICIENT
    elif issues:
        status = STATUS_DEGRADED

    return {
        "station_id": None,
        "camera_position_L_m": list(cam_in_L),
        "status": status,
        "strips_visible": sorted(strips_seen),
        "tags_visible_per_strip": strips_seen,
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
    return opts


def load_camera(path) -> tuple[CameraModel, dict]:
    doc = load_json_document(path, "camera.json")
    return CameraModel.from_mapping(doc, "camera.json"), doc


def evaluate_path(
    layout: dict,
    camera: CameraModel,
    stations: list[dict],
    *,
    options: dict | None = None,
    extra: dict | None = None,
) -> dict:
    """评估整个扫描路径；``stations`` 每项含 ``T``（from C）与 ``frame``（L 或 M）。"""
    if not stations:
        raise ContractError("扫描路径为空：至少需要一个站位")
    T_M_L = Transform.from_mapping(layout["mirror_reference"]["T_M_L"], "layout.json: mirror_reference.T_M_L")
    T_L_M = T_M_L.inverse()
    opts = _options(options)
    results = []
    for i, st in enumerate(stations):
        if not isinstance(st, dict) or "T" not in st:
            raise ContractError(f"stations[{i}]: 必须是含 T 的对象")
        T = Transform.from_mapping(st["T"], f"stations[{i}].T")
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
        res = evaluate_station(layout, camera, T_L_C, opts)
        res["station_id"] = st.get("station_id", f"station_{i}")
        res["frame"] = frame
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
    report = {
        "schema_version": layout["schema_version"],
        "layout_id": layout["layout_id"],
        "template": {k: layout.get("template", {}).get(k) for k in ("template_id", "template_version")},
        "camera_model": camera.to_dict(),
        "camera_model_is_estimate": camera.source != "calibrated",
        "disclaimer": (
            "相机模型为估计/标称值：本结果只是布局诊断，不是正式可见性检查；PR-06 标定完成后须用实测模型重新执行"
            if camera.source != "calibrated"
            else "相机模型来自标定档案；像素与视野为针孔估计，不含畸变与镜头清晰度"
        ),
        "thresholds": {
            "min_tag_px": opts["min_tag_px"],
            "design_tag_px_range": list(DESIGN_TAG_PX_RANGE),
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
    lines = [
        f"布局 {report['layout_id']} | 相机 {report['camera_model']['width_px']}x{report['camera_model']['height_px']} "
        f"hFOV {report['camera_model']['hfov_deg']:.1f}° ({report['camera_model']['source']})",
        f"站位 {report['summary']['stations']}：ok {report['summary']['ok']} / degraded {report['summary']['degraded']} "
        f"/ insufficient {report['summary']['insufficient']} → 总体 {report['summary']['status']}",
    ]
    for st in report["stations"]:
        flag = "OK" if st["status"] == STATUS_OK else st["status"].upper()
        bounds = st["framing_distance_range_m"]
        if bounds is None:
            framing = "沿当前光轴无法让全部角点入画"
        elif bounds["max"] is None:
            framing = f"全部角点入画距离 ≥ {bounds['min']:.6g} m"
        else:
            framing = f"全部角点入画距离 [{bounds['min']:.6g}, {bounds['max']:.6g}] m"
        px = f"{st['min_tag_px']:.0f}px" if st["min_tag_px"] is not None else "无标记"
        lines.append(
            f"  [{flag}] {st['station_id']}: 条带 {','.join(st['strips_visible']) or '无'}，最小边长 {px}，"
            f"{framing}"
        )
        for issue in st["issues"]:
            lines.append(f"      - {issue['message']}；{issue['hint']}")
    if report["camera_model_is_estimate"]:
        lines.append("注意：相机模型为估计值，结果仅作布局诊断。")
    return lines


def load_layout_for_visibility(path):
    """布局可以是登记的 layout.json，也可以是 template.json（标称几何，用于打印前预估）。"""
    doc = load_json_document(path, "layout")
    if isinstance(doc, dict) and "template_id" in doc and "strips" in doc and "nominal_center_separation_mm" in doc and "layout_id" not in doc:
        tpl = load_template(path)
        markers = [m for s in tpl["strips"] for m in s["markers"]]
        layout = {
            "schema_version": tpl["schema_version"],
            "layout_id": f"{tpl['template_id']}-nominal",
            "template": {"template_id": tpl["template_id"], "template_version": tpl["template_version"], "strip_width_mm": tpl["strip"]["width_mm"]},
            "strips": [
                {"strip_id": s["strip_id"], "markers": [{"tag_id": m["tag_id"], "corners_layout_m": [[c / 1000.0 for c in corner] for corner in m["corners_layout_mm"]]} for m in s["markers"]]}
                for s in tpl["strips"]
            ],
            "mirror_reference": {"T_M_L": Transform.from_pose("L", "M", ((1, 0, 0), (0, 1, 0), (0, 0, 1)), (0, 0, 0)).to_mapping()},
        }
        return layout
    return load_layout(path)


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
