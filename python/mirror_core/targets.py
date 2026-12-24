"""条带打印模板：分页几何、可打印 PDF/SVG 与 template.json。

实施方案 §4.2/§4.4 与 PR-05：生成 A4/A3 分页模板，带唯一页号、条带号、
方向、标记 ID、接缝基准及横纵尺寸检查线；标记边长按检测器边界定义。

几何约定（同时写入 template.json）：

- 条带沿页面长边竖向排版；条带局部坐标 ``s`` 自条带**顶端**（箭头端）
  起向下计量（毫米），``u`` 为相对条带中线的横向偏移（右正）。
- 标称布局系 L：右手系，原点在两条条带顶端中点连线的中点（两条等高时
  即条带顶端高度）；x 向右、y 向上、z 指向相机侧（纸面法线）。条带点
  (u, s) 的标称 L 坐标为 (x_strip + u, -s, 0)。
- 角点顺序：左上、右上、右下、左下（从相机侧看）。
- 页 k（从 0 起）覆盖条带坐标 [k*segment, min((k+1)*segment, length)]；
  接缝线必须落在两枚标记之间的空隙，否则拒绝生成。

PDF 仅使用标准 Helvetica，标签为 ASCII；SVG 使用中文标签并保留物理
尺寸（width/height 以 mm 给出，浏览器 100% 打印即得实际尺寸）。
软件不把 PDF 标称尺寸当作实测尺寸（§11.2）。
"""

from __future__ import annotations

import json
import math
import re
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from .contracts import SCHEMA_VERSION, ContractError, check_identifier, check_number, check_positive_int, is_frame_id
from .markers import builtin_family, load_codes_file, tag_matrix
from .measurement_form import render_measurement_form

PAGE_SIZES_MM = {"A4": (210.0, 297.0), "A3": (297.0, 420.0)}
DEFAULT_SEGMENT_MM = {"A4": 240.0, "A3": 360.0}
TOP_MARGIN_MM = 22.0
BOTTOM_MARGIN_MM = 12.0
CHECK_LENGTH_MM = 100.0
TEMPLATE_VERSION = 1

#: 预设：A 台架双短条（首轮调试）、B 固定双长条（中央竖向通道）。
PRESETS: dict[str, dict] = {
    "bench_A": {
        "layout_kind": "A",
        "title": "台架双短条",
        "page_size": "A4",
        "strip_width_mm": 40.0,
        "tag_side_mm": 30.0,
        "pitch_mm": 60.0,
        "end_margin_mm": 15.0,
        "tags_per_strip": 7,
        "center_separation_mm": 200.0,
        "strips": (("left", 0), ("right", 20)),
        "family": "sofast16h5",
    },
    "channel_B": {
        "layout_kind": "B",
        "title": "固定双长条（中央通道）",
        "page_size": "A4",
        "strip_width_mm": 40.0,
        "tag_side_mm": 30.0,
        "pitch_mm": 60.0,
        "end_margin_mm": 15.0,
        "tags_per_strip": 19,
        "center_separation_mm": 200.0,
        "strips": (("left", 0), ("right", 20)),
        "family": "sofast16h5",
    },
}


# ---------------------------------------------------------------------------
# 模板几何
# ---------------------------------------------------------------------------


def strip_length_mm(spec: dict) -> float:
    n = spec["tags_per_strip"]
    return 2 * spec["end_margin_mm"] + spec["tag_side_mm"] + (n - 1) * spec["pitch_mm"]


def _tag_centers_mm(spec: dict) -> list[float]:
    first = spec["end_margin_mm"] + spec["tag_side_mm"] / 2
    return [first + k * spec["pitch_mm"] for k in range(spec["tags_per_strip"])]


def paginate(length_mm: float, segment_mm: float, centers: list[float], side_mm: float) -> list[tuple[int, float, float]]:
    """返回 [(页号, s_start, s_end)]，并检查接缝不穿过任何标记。"""
    if segment_mm <= 0 or segment_mm < side_mm + 2 * (side_mm / 2):
        raise ContractError(f"segment_mm={segment_mm} 太小，至少需要容纳一枚标记及空隙")
    pages = math.ceil(length_mm / segment_mm - 1e-9)
    bounds = [(k, k * segment_mm, min((k + 1) * segment_mm, length_mm)) for k in range(pages)]
    for k in range(1, pages):
        seam = k * segment_mm
        for c in centers:
            if c - side_mm / 2 < seam < c + side_mm / 2:
                raise ContractError(
                    f"接缝 s={seam:g} mm 穿过中心在 {c:g} mm 的标记；请调整 segment_mm、pitch_mm 或标记数"
                )
    return bounds


def _strip_centers(ids, separation):
    if len(ids) not in (1, 2):
        raise ContractError("测量登记支持单条或双条，请核对 strips")
    for sid in ids:
        check_identifier(sid, "strip_id", "template")
        if not is_frame_id(f"S_{sid}".upper()):
            raise ContractError(f"条带 {sid!r} 不能生成合法坐标系，请用字母、数字或下划线命名 strip_id")
    if len(ids) == 1:
        return {ids[0]: 0.0}
    first, second = ids
    if first.casefold() == second.casefold():
        raise ContractError("strip_id 重复，条带打印页文件名冲突")
    # 优先遵守 left、right 的含义。没有指定方向时才按输入顺序。
    if first.casefold() == "right" or second.casefold() == "left":
        first, second = second, first
    return {first: -separation / 2, second: separation / 2}


def build_template(preset: str = "bench_A", *, family: dict | None = None, codes_file: str | Path | None = None, **overrides) -> dict:
    """按预设（可覆盖参数）构造模板描述字典；身份为 template_id + template_version。"""
    if preset not in PRESETS:
        raise ContractError(f"未知模板预设 {preset!r}（可用：{', '.join(sorted(PRESETS))}）")
    spec = dict(PRESETS[preset])
    spec.update(overrides)
    if spec["page_size"] not in PAGE_SIZES_MM:
        raise ContractError(f"page_size={spec['page_size']!r} 不支持（可用：{', '.join(PAGE_SIZES_MM)}）")
    for key in ("strip_width_mm", "tag_side_mm", "pitch_mm", "end_margin_mm", "center_separation_mm"):
        if isinstance(spec[key], bool) or not isinstance(spec[key], (int, float)) or spec[key] <= 0:
            raise ContractError(f"{key} 必须为正数")
    if spec["pitch_mm"] < spec["tag_side_mm"]:
        raise ContractError("pitch_mm 必须 >= tag_side_mm")
    if spec["tag_side_mm"] > spec["strip_width_mm"]:
        raise ContractError("tag_side_mm 必须 <= strip_width_mm")
    n = spec["tags_per_strip"]
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ContractError("tags_per_strip 必须是正整数")

    if family is None:
        family = load_codes_file(codes_file) if codes_file else builtin_family(spec["family"])
    code_count = len(family["codes"])
    strips_spec = list(spec["strips"])
    used: set[int] = set()
    for strip_id, offset in strips_spec:
        for k in range(n):
            tag_id = offset + k
            if not (0 <= tag_id < code_count):
                raise ContractError(
                    f"条带 {strip_id} 的 tag_id={tag_id} 超出族 {family['family']} 码表范围 0..{code_count - 1}；"
                    "请换用更大的族（如 sofast16h4）或提供外部码表"
                )
            if tag_id in used:
                raise ContractError(f"tag_id={tag_id} 在两条条带间重复，ID 必须唯一")
            used.add(tag_id)

    page_w, page_h = PAGE_SIZES_MM[spec["page_size"]]
    content_height = page_h - TOP_MARGIN_MM - BOTTOM_MARGIN_MM
    segment = float(spec.get("segment_mm") or DEFAULT_SEGMENT_MM[spec["page_size"]])
    if segment > content_height + 1e-9:
        raise ContractError(f"segment_mm={segment:g} 超过 {spec['page_size']} 可用高度 {content_height:g} mm")
    length = strip_length_mm(spec)
    centers = _tag_centers_mm(spec)
    bounds = paginate(length, segment, centers, spec["tag_side_mm"])
    side = spec["tag_side_mm"]
    sep = spec["center_separation_mm"]

    strip_centers = _strip_centers([sid for sid, _ in strips_spec], sep)
    strips = []
    for strip_id, offset in strips_spec:
        x_center = strip_centers[strip_id]
        markers = []
        pages = []
        for k, s0, s1 in bounds:
            on_page = [c for c in centers if s0 <= c < s1 or (k == len(bounds) - 1 and c == s1)]
            pages.append(
                {
                    "page_index": k,
                    "s_start_mm": s0,
                    "s_end_mm": s1,
                    "tag_ids": [offset + centers.index(c) for c in on_page],
                    "top_seam_index": k if k > 0 else None,
                    "bottom_seam_index": k + 1 if k + 1 < len(bounds) else None,
                }
            )
        for idx, c in enumerate(centers):
            page_index = next(k for k, s0, s1 in bounds if s0 <= c < s1 or (k == len(bounds) - 1 and c == s1))
            tag_id = offset + idx
            half = side / 2
            markers.append(
                {
                    "tag_id": tag_id,
                    "page_index": page_index,
                    "center_s_mm": c,
                    # 角点顺序：左上、右上、右下、左下（L 系 y 向上，s 向下 → 左上 y = -c + h）
                    "corners_layout_mm": [
                        [x_center - half, -c + half, 0.0],
                        [x_center + half, -c + half, 0.0],
                        [x_center + half, -c - half, 0.0],
                        [x_center - half, -c - half, 0.0],
                    ],
                }
            )
        seams = []
        for k in range(1, len(bounds)):
            above = max(c for c in centers if c < k * segment)
            below = min(c for c in centers if c > k * segment)
            seams.append(
                {
                    "seam_index": k,
                    "between_pages": [k - 1, k],
                    "s_mm": k * segment,
                    "tag_above": offset + centers.index(above),
                    "tag_below": offset + centers.index(below),
                    "nominal_edge_gap_mm": (below - side / 2) - (above + side / 2),
                }
            )
        strips.append(
            {
                "strip_id": strip_id,
                "id_offset": offset,
                "x_center_layout_mm": x_center,
                "length_mm": length,
                "page_count": len(bounds),
                "pages": pages,
                "markers": markers,
                "seams": seams,
            }
        )

    body = {
        "schema_version": SCHEMA_VERSION,
        "template_id": preset,
        "template_version": TEMPLATE_VERSION,
        "generated_by": "mirror_core.targets",
        "layout_kind": spec["layout_kind"],
        "title": spec["title"],
        "page": {
            "size": spec["page_size"],
            "width_mm": page_w,
            "height_mm": page_h,
            "orientation": "portrait",
            "top_margin_mm": TOP_MARGIN_MM,
            "segment_mm": segment,
        },
        "strip": {
            "width_mm": spec["strip_width_mm"],
            "tag_side_mm": side,
            "pitch_mm": spec["pitch_mm"],
            "end_margin_mm": spec["end_margin_mm"],
            "length_mm": length,
        },
        "nominal_center_separation_mm": sep,
        "check_lines": {
            "horizontal_mm": CHECK_LENGTH_MM,
            "vertical_mm": CHECK_LENGTH_MM,
            "note": "每页各有 100 mm 横向与纵向检查线；按 100% 打印后分别实测，填入 print_scale",
        },
        "marker_family": family,
        "layout_frame": {
            "description": (
                "布局系 L（标称）：右手系，原点在两条条带顶端中点连线的中点（两条等高时即条带顶端高度）；"
                "x 向右、y 向上、z 沿纸面法线指向相机侧。角点顺序：左上、右上、右下、左下"
            ),
            "strip_coordinates": "条带局部坐标 s 自顶端箭头起向下计量（毫米），u 为相对中线的横向偏移",
        },
        "strips": strips,
    }
    if len(strips) == 1:
        body["layout_frame"]["description"] = (
            "布局系 L（标称）：右手系，原点在单条顶端中线；x 向右、y 向上、z 沿纸面法线指向相机侧。"
            "角点顺序：左上、右上、右下、左下"
        )
    return body


TEMPLATE_REQUIRED = (
    "schema_version",
    "template_id",
    "template_version",
    "page",
    "strip",
    "nominal_center_separation_mm",
    "marker_family",
    "strips",
)


def validate_template(doc: object, where: str = "template.json") -> dict:
    """语义校验模板文档：必需字段、受限标识、标称尺寸、标签 ID 唯一且属于标记族（不做哈希防篡改）。"""
    if not isinstance(doc, dict):
        raise ContractError(f"{where}: 根节点必须是对象")
    for key in TEMPLATE_REQUIRED:
        if key not in doc:
            raise ContractError(f"{where}: 不是 template.json（缺少 {key!r}）")
    if doc["schema_version"] != SCHEMA_VERSION:
        raise ContractError(f"{where}: schema_version 必须是 {SCHEMA_VERSION}")
    check_identifier(doc["template_id"], "template_id", where)
    check_positive_int(doc["template_version"], "template_version", where)
    page, strip, family = doc["page"], doc["strip"], doc["marker_family"]
    if not isinstance(page, dict) or not isinstance(strip, dict) or not isinstance(family, dict):
        raise ContractError(f"{where}: page、strip、marker_family 必须是对象")
    for holder, keys in (
        (page, ("segment_mm", "width_mm", "height_mm")),
        (strip, ("width_mm", "tag_side_mm", "pitch_mm", "end_margin_mm", "length_mm")),
    ):
        for key in keys:
            check_number(holder.get(key), key, where, minimum=0)
    check_number(doc["nominal_center_separation_mm"], "nominal_center_separation_mm", where, minimum=0)
    codes = family.get("codes")
    if not isinstance(codes, list) or not codes:
        raise ContractError(f"{where}: marker_family.codes 必须是非空数组")
    strips = doc["strips"]
    if not isinstance(strips, list) or not strips:
        raise ContractError(f"{where}: strips 必须是非空数组")
    seen: set[int] = set()
    for i, s in enumerate(strips):
        sw = f"{where}: strips[{i}]"
        if not isinstance(s, dict):
            raise ContractError(f"{sw}: 必须是对象")
        check_identifier(s.get("strip_id"), "strip_id", sw)
        markers = s.get("markers")
        if not isinstance(markers, list) or not markers:
            raise ContractError(f"{sw}: markers 必须是非空数组")
        for m in markers:
            tag = m.get("tag_id") if isinstance(m, dict) else None
            if isinstance(tag, bool) or not isinstance(tag, int) or tag < 0:
                raise ContractError(f"{sw}: markers.tag_id 必须是非负整数，实际 {tag!r}")
            if tag in seen:
                raise ContractError(f"{sw}: tag_id={tag} 在模板中重复")
            if tag >= len(codes):
                raise ContractError(f"{sw}: tag_id={tag} 超出标记族 {family.get('family')!r} 的码表范围（0–{len(codes) - 1}）")
            seen.add(tag)
    return doc  # type: ignore[return-value]


def load_template(path: str | Path) -> dict:
    """读取 template.json 并做语义校验。"""
    path = Path(path)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError(f"{path}: 无法读取模板（{exc}）") from exc
    return validate_template(doc, str(path))


# ---------------------------------------------------------------------------
# 绘图原语与后端
# ---------------------------------------------------------------------------

_PT = 72.0 / 25.4


@dataclass
class Page:
    width_mm: float
    height_mm: float
    ops: list[tuple] = field(default_factory=list)

    def rect(self, x, y, w, h, fill="none", stroke=None, stroke_mm=0.25):
        self.ops.append(("rect", x, y, w, h, fill, stroke, stroke_mm))

    def line(self, x1, y1, x2, y2, stroke_mm=0.25):
        self.ops.append(("line", x1, y1, x2, y2, stroke_mm))

    def polygon(self, points, fill="black"):
        self.ops.append(("poly", points, fill))

    def text(self, x, y, size_pt, en, zh, anchor="start", bold=False):
        self.ops.append(("text", x, y, size_pt, en, zh, anchor, bold))


def _pdf_escape(text: str) -> str:
    return text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def _helvetica_width(text: str, size_pt: float, bold: bool) -> float:
    # 近似字宽（Helvetica 大写/数字混合平均 ~0.56 em）；仅用于居中锚点
    factor = 0.6 if bold else 0.55
    return len(text) * size_pt * factor


def page_to_pdf_content(page: Page) -> bytes:
    out = []
    for op in page.ops:
        kind = op[0]
        if kind == "rect":
            _, x, y, w, h, fill, stroke, sw = op
            X, Y, W, H = x * _PT, (page.height_mm - y - h) * _PT, w * _PT, h * _PT
            if fill == "black":
                out.append(f"0 0 0 rg {X:.3f} {Y:.3f} {W:.3f} {H:.3f} re f")
            elif fill == "white":
                out.append(f"1 1 1 rg {X:.3f} {Y:.3f} {W:.3f} {H:.3f} re f")
            if stroke == "black":
                out.append(f"0 0 0 RG {sw * _PT:.3f} w {X:.3f} {Y:.3f} {W:.3f} {H:.3f} re S")
        elif kind == "line":
            _, x1, y1, x2, y2, sw = op
            out.append(
                f"0 0 0 RG {sw * _PT:.3f} w {x1 * _PT:.3f} {(page.height_mm - y1) * _PT:.3f} m "
                f"{x2 * _PT:.3f} {(page.height_mm - y2) * _PT:.3f} l S"
            )
        elif kind == "poly":
            pts = op[1]
            cmds = [f"{pts[0][0] * _PT:.3f} {(page.height_mm - pts[0][1]) * _PT:.3f} m"]
            cmds += [f"{px * _PT:.3f} {(page.height_mm - py) * _PT:.3f} l" for px, py in pts[1:]]
            out.append("0 0 0 rg " + " ".join(cmds) + " f")
        elif kind == "text":
            _, x, y, size, en, zh, anchor, bold = op
            text = _pdf_escape(en)
            shift = {"start": 0.0, "middle": _helvetica_width(en, size, bold) / 2, "end": _helvetica_width(en, size, bold)}[anchor]
            xp = (x * _PT) - shift
            yp = (page.height_mm - y) * _PT
            font = "/F2" if bold else "/F1"
            out.append(f"0 0 0 rg BT {font} {size:g} Tf {xp:.3f} {yp:.3f} Td ({text}) Tj ET")
    return ("\n".join(out) + "\n").encode("latin-1")


def page_to_svg(page: Page) -> str:
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{page.width_mm:g}mm" height="{page.height_mm:g}mm" '
        f'viewBox="0 0 {page.width_mm:g} {page.height_mm:g}">',
        '<rect x="0" y="0" width="100%" height="100%" fill="white"/>',
    ]
    for op in page.ops:
        kind = op[0]
        if kind == "rect":
            _, x, y, w, h, fill, stroke, sw = op
            fill_attr = {"black": "#000", "white": "#fff", "none": "none"}[fill]
            stroke_attr = f' stroke="#000" stroke-width="{sw:g}"' if stroke == "black" else ""
            parts.append(f'<rect x="{x:g}" y="{y:g}" width="{w:g}" height="{h:g}" fill="{fill_attr}"{stroke_attr}/>')
        elif kind == "line":
            _, x1, y1, x2, y2, sw = op
            parts.append(f'<line x1="{x1:g}" y1="{y1:g}" x2="{x2:g}" y2="{y2:g}" stroke="#000" stroke-width="{sw:g}"/>')
        elif kind == "poly":
            pts = " ".join(f"{px:g},{py:g}" for px, py in op[1])
            parts.append(f'<polygon points="{pts}" fill="#000"/>')
        elif kind == "text":
            _, x, y, size, en, zh, anchor, bold = op
            label = f"{zh} ({en})" if zh and zh != en else (zh or en)
            weight = ' font-weight="bold"' if bold else ""
            parts.append(
                f'<text x="{x:g}" y="{y:g}" font-size="{size / _PT:g}" text-anchor="{anchor}" '
                f'font-family="Noto Sans CJK SC, Microsoft YaHei, Arial, sans-serif"{weight}>{esc(label)}</text>'
            )
    parts.append("</svg>")
    return "\n".join(parts)


def write_pdf(pages: list[Page]) -> bytes:
    """把页面写成最小 PDF 1.4（未压缩、向量、Helvetica）。"""
    objects: list[bytes] = []
    page_ids = [5 + 2 * i for i in range(len(pages))]
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"<< /Type /Catalog /Pages 2 0 R >>".encode())
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    for i, page in enumerate(pages):
        content = page_to_pdf_content(page)
        pid = page_ids[i]
        objects.insert(pid - 1, f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page.width_mm * _PT:.3f} {page.height_mm * _PT:.3f}] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {pid + 1} 0 R >>".encode())
        objects.insert(pid, b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream")
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode()
    return bytes(out)


# ---------------------------------------------------------------------------
# 模板页面绘制
# ---------------------------------------------------------------------------


def draw_template_pages(template: dict) -> list[Page]:
    """为每条条带的每一页生成绘图页面（顺序：条带顺序 × 页号）。"""
    family = template["marker_family"]
    page_w = template["page"]["width_mm"]
    page_h = template["page"]["height_mm"]
    top = template["page"]["top_margin_mm"]
    width = template["strip"]["width_mm"]
    side = template["strip"]["tag_side_mm"]
    grid = family["grid_size"]
    x0 = page_w / 2 - width / 2
    x1 = x0 + width
    cx = page_w / 2
    pages: list[Page] = []
    for strip in template["strips"]:
        n_pages = strip["page_count"]
        strip_upper = strip["strip_id"].upper()
        all_ids = [m["tag_id"] for m in strip["markers"]]
        for pg in strip["pages"]:
            k = pg["page_index"]
            page = Page(page_w, page_h)
            s0, s1 = pg["s_start_mm"], pg["s_end_mm"]
            page_len = s1 - s0
            y_top = top
            # 页眉
            page.text(
                10, 9, 11,
                f"STRIP {strip_upper}  PAGE {k + 1}/{n_pages}  TEMPLATE {template['template_id']} v{template['template_version']}",
                f"条带 {strip_upper}  第 {k + 1}/{n_pages} 页  模板 {template['template_id']} v{template['template_version']}",
                bold=True,
            )
            page.text(
                10, 15, 7.5,
                f"TAGS {all_ids[0]}-{all_ids[-1]}  FAMILY {family['family']}  PRINT AT 100% / NO FIT  CUT ALONG OUTLINE",
                f"标记 ID {all_ids[0]}–{all_ids[-1]}  族 {family['family']}  按 100% 打印、不要适应页面  沿外框裁切",
            )
            # 横向检查线
            cy = 20.0
            page.line(cx - CHECK_LENGTH_MM / 2, cy, cx + CHECK_LENGTH_MM / 2, cy, 0.3)
            for xx in (cx - CHECK_LENGTH_MM / 2, cx + CHECK_LENGTH_MM / 2):
                page.line(xx, cy - 1.5, xx, cy + 1.5, 0.3)
            page.text(cx + CHECK_LENGTH_MM / 2 + 3, cy + 1, 6.5, "CHECK X 100 mm", "横向检查线 100 mm")
            # 纵向检查线（条带左侧）
            vx = x0 - 12
            page.line(vx, y_top, vx, y_top + CHECK_LENGTH_MM, 0.3)
            for yy in (y_top, y_top + CHECK_LENGTH_MM):
                page.line(vx - 1.5, yy, vx + 1.5, yy, 0.3)
            page.text(vx - 2, y_top + CHECK_LENGTH_MM / 2 - 1, 6.5, "CHECK", "纵向检查线", anchor="end")
            page.text(vx - 2, y_top + CHECK_LENGTH_MM / 2 + 3, 6.5, "Y 100 mm", "100 mm", anchor="end")
            # 方向
            page.polygon([(cx - 3, y_top + 7), (cx + 3, y_top + 7), (cx, y_top + 1.5)])
            page.text(x1 + 4, y_top + 4, 7, "^ UP: TOP END OF STRIP", "↑ 此端朝上（条带顶端）", bold=True)
            # 条带外框（裁切线）
            page.rect(x0, y_top, width, page_len, fill="none", stroke="black", stroke_mm=0.25)
            mid = y_top + page_len / 2
            page.text(x0 - 2, mid, 7, "CUT", "裁切线", anchor="end")
            page.text(x1 + 2, mid, 7, "CUT", "裁切线")
            # 接缝线
            if pg["top_seam_index"] is not None:
                _seam_line(page, x0, x1, y_top, top_seam=True, k=pg["top_seam_index"])
            if pg["bottom_seam_index"] is not None:
                _seam_line(page, x0, x1, y_top + page_len, top_seam=False, k=pg["bottom_seam_index"], seam=strip["seams"][pg["bottom_seam_index"] - 1])
            # 标记
            for m in strip["markers"]:
                if m["page_index"] != k:
                    continue
                yc = y_top + (m["center_s_mm"] - s0)
                xt = cx - side / 2
                page.rect(xt, yc - side / 2, side, side, fill="black")
                matrix = tag_matrix(family, m["tag_id"])
                cell = side / grid
                for r, row in enumerate(matrix):
                    for c, bit in enumerate(row):
                        if bit == 0:
                            page.rect(xt + c * cell, yc - side / 2 + r * cell, cell, cell, fill="white")
                page.text(x1 + 4, yc + 1.5, 7, f"ID {m['tag_id']}", f"ID {m['tag_id']}", bold=True)
                if k == 0 and m is strip["markers"][0]:
                    yd = yc + side / 2 + 4
                    page.line(xt, yd, xt + side, yd, 0.25)
                    for xx in (xt, xt + side):
                        page.line(xx, yd - 1.5, xx, yd + 1.5, 0.25)
                    page.text(x1 + 4, yd + 1, 6, f"{side:g} mm TAG EDGE = black border (no white)", f"标记边长 {side:g} mm = 黑边黑白交界（不含留白）")
            # 页脚
            page.text(
                10, page_h - 5, 6.5,
                f"mirror_checker template {template['template_id']} v{template['template_version']} | {template['page']['size']} portrait | strip {strip['strip_id']} page {k + 1}/{n_pages} | nominal sizes only: measure before use",
                f"mirror_checker 模板 {template['template_id']} v{template['template_version']} | 条带 {strip['strip_id']} 第 {k + 1}/{n_pages} 页 | 标称尺寸仅供参考，使用前必须实测",
            )
            pages.append(page)
    return pages


def _seam_line(page: Page, x0: float, x1: float, y: float, *, top_seam: bool, k: int, seam: dict | None = None) -> None:
    page.line(x0, y, x1, y, 0.3)
    page.line(x0 - 6, y, x0, y, 0.3)
    page.line(x1, y, x1 + 6, y, 0.3)
    if top_seam:
        page.text(x1 + 8, y + 2.5, 6.5, f"SEAM {k} LINE: ALIGN WITH PAGE {k} BOTTOM LINE", f"接缝 {k} 对齐线：与第 {k} 页底线对齐", bold=True)
    else:
        assert seam is not None
        page.text(x1 + 8, y - 3.5, 6.5, f"SEAM {k}: BUTT PAGE {k + 1} TOP LINE HERE", f"接缝 {k}：第 {k + 1} 页顶线对接此线", bold=True)
        page.text(
            x1 + 8, y - 0.5, 6,
            f"MEASURE GAP TAG {seam['tag_above']} -> {seam['tag_below']} (NOMINAL {seam['nominal_edge_gap_mm']:g} mm)",
            f"实测标记 {seam['tag_above']}→{seam['tag_below']} 边距（标称 {seam['nominal_edge_gap_mm']:g} mm）",
        )


def template_reference(template: dict) -> dict:
    """打印时保存的测量表引用，可逐页核对纸张、标记、位图与接缝。"""
    family = template["marker_family"]
    ids = sorted(m["tag_id"] for strip in template["strips"] for m in strip["markers"])
    return {
        "template_id": template["template_id"],
        "template_version": template["template_version"],
        "page": dict(template["page"]),
        "strip": dict(template["strip"]),
        "nominal_center_separation_mm": template["nominal_center_separation_mm"],
        "marker_family": {
            **{key: family[key] for key in ("family", "detector", "boundary", "grid_size", "border_cells", "bit_layout")},
            "printed_codes": {str(tag): family["codes"][tag] for tag in ids},
        },
        "strips": [
            {
                "strip_id": strip["strip_id"],
                "x_center_layout_mm": strip["x_center_layout_mm"],
                "pages": deepcopy(strip["pages"]),
                "seams": deepcopy(strip["seams"]),
                "markers": [{key: m[key] for key in ("tag_id", "center_s_mm", "page_index")} for m in strip["markers"]],
            }
            for strip in template["strips"]
        ],
    }


_NEW_BATCH = "原资料已保留，请改用新目录生成完整的一套，勿混印。"


def _same_output(path: Path, data: bytes) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(len(data) + 1) == data


def _publish_template(out_dir: Path, files: dict[str, bytes]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    # 先看最后发布的 PDF，再列目录，避免把尚未写 SVG 的批次认作 --no-svg。
    has_pdf = (out_dir / "template.pdf").is_file()
    existing = set()
    has_records = False
    for path in out_dir.iterdir():
        name = path.name.casefold()
        if name in files or re.fullmatch(r"template_.+_p[0-9]+\.svg", name):
            existing.add(path.name)
        elif re.fullmatch(r"measurement(?:-draft)?(?: \([0-9]+\))?\.json", name):
            has_records = True

    if existing or has_records:
        if has_pdf and existing == files.keys() and all(
            _same_output(out_dir / name, data) for name, data in files.items()
        ):
            return
        raise ContractError(f"{out_dir}: 已有打印件或测量资料，无法确认是相同的完整批次。{_NEW_BATCH}")

    # 所有生成者先排他创建 template.json，只有成功者能继续。后续也不覆盖同名文件。
    for name in sorted(files, key=lambda name: name == "template.pdf"):
        with (out_dir / name).open("xb") as stream:
            stream.write(files[name])


def write_template(template: dict, out_dir: str | Path, *, svg: bool = True) -> list[Path]:
    """先渲染整套打印件，再写到新位置；完整且相同的批次直接返回原文件。"""
    validate_template(template)
    ids = [s["strip_id"] for s in template["strips"]]
    centers = _strip_centers(ids, template["nominal_center_separation_mm"])
    for strip in template["strips"]:
        if strip.get("x_center_layout_mm") != centers[strip["strip_id"]]:
            raise ContractError("x_center_layout_mm 与条带左右顺序或标称原点不符，请重新生成模板")

    pages = draw_template_pages(template)
    files = {
        "template.json": (json.dumps(template, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        "template.pdf": write_pdf(pages),
        "template-reference.json": (json.dumps(template_reference(template), ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    }
    if svg:
        i = 0
        for strip in template["strips"]:
            for k in range(strip["page_count"]):
                name = f"template_{strip['strip_id']}_p{k + 1:02d}.svg"
                files[name] = page_to_svg(pages[i]).encode("utf-8")
                i += 1

    files["measurement-form.html"] = render_measurement_form(template_reference(template)).encode("utf-8")
    out_dir = Path(out_dir)
    try:
        _publish_template(out_dir, files)
    except OSError as exc:
        raise ContractError(f"{out_dir}: 无法完成打印套件的检查或写入（{exc}）。{_NEW_BATCH}") from exc
    return [out_dir / name for name in files]


__all__ = [
    "PAGE_SIZES_MM",
    "PRESETS",
    "TEMPLATE_VERSION",
    "Page",
    "build_template",
    "draw_template_pages",
    "load_template",
    "page_to_pdf_content",
    "page_to_svg",
    "paginate",
    "strip_length_mm",
    "write_pdf",
    "write_template",
]
