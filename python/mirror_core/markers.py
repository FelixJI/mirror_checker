"""方形编码标记族：内置确定性编码与外部码表加载。

实施方案 §4 要求每个标记有唯一 ID 并保留二维角点分布。本模块定义
一个可用 OpenCV ArUco ``Dictionary(bytesList, markerSize)`` 直接加载的
自定义标记族，并允许载入外部码表（例如从 OpenCV 字典导出）。

几何与位序约定（同时写入 template.json / layout.json 的 marker_family）：

- 标记为 ``grid_size x grid_size`` 单元格，外圈 ``border_cells`` 圈固定为黑；
- 内部数据区 ``n x n``（``n = grid_size - 2*border_cells``）承载 ``n*n`` 个数据位；
- 位序 ``msb_top_left_row_major``：数据区左上单元为最高位，按行主序排列，
  位值为 1 打印黑色、0 打印白色；
- ``tag_id`` 即码表下标；模板按 ID 打印，布局按 ID 登记角点。

内置族 ``sofast16h5``：6x6 网格、1 圈黑边、16 个数据位；任意两个码字的
任意旋转之间汉明距离 >= 5，因此 2 位以内的误读不会落到另一个 ID 或
另一个朝向。码表由本模块的贪心生成器产生并以常量固定（同 AprilTag
把生成结果写入源码的做法），测试会重新生成并比对。
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from .contracts import ContractError

BUILTIN_FAMILY = "sofast16h5"
BIT_LAYOUT = "msb_top_left_row_major"

#: sofast16h5 的固定码表：generate_codes(4, 5, 39, (5, 11)) 的完整输出（搜索穷尽，共 39 码）。
BUILTIN_CODES: tuple[int, ...] = (
    0x001F, 0x00E3, 0x00FC, 0x032D, 0x0354, 0x039A, 0x054E, 0x0585,
    0x067A, 0x06D7, 0x0938, 0x09B7, 0x0B43, 0x0BEE, 0x0C59, 0x1289,
    0x157D, 0x19DB, 0x1A77, 0x1C8F, 0x1F1E, 0x1FE5, 0x21C9, 0x2B9D,
    0x2FB2, 0x31BE, 0x334F, 0x3686, 0x36BD, 0x3A2E, 0x3B79, 0x3C4A,
    0x519D, 0x52EF, 0x584D, 0x597E, 0x5B87, 0x6D3D, 0xB5EB,
)

#: sofast16h4 的固定码表：generate_codes(4, 4, 64, (5, 11)) 的输出（长条需要更多 ID 时使用；
#: 任意旋转间汉明距离 >= 4，可容忍 1 位误读）。
BUILTIN_CODES_H4: tuple[int, ...] = (
    0x001F, 0x0067, 0x0079, 0x00AB, 0x00B5, 0x00CD, 0x00D3, 0x00FE,
    0x012D, 0x0136, 0x014B, 0x0155, 0x0187, 0x0199, 0x01E1, 0x022E,
    0x0256, 0x029A, 0x02E2, 0x031C, 0x0364, 0x037A, 0x03A8, 0x03BF,
    0x03CE, 0x043A, 0x0474, 0x0496, 0x0546, 0x0558, 0x057F, 0x05AE,
    0x05F2, 0x060D, 0x0637, 0x065B, 0x06A1, 0x06D5, 0x06EF, 0x06F8,
    0x0769, 0x078B, 0x07B4, 0x083C, 0x08B2, 0x0913, 0x092A, 0x095E,
    0x09EF, 0x09F4, 0x0A07, 0x0A19, 0x0A61, 0x0A7F, 0x0ACB, 0x0B35,
    0x0B42, 0x0B4D, 0x0B81, 0x0B96, 0x0BF3, 0x0C15, 0x0C29, 0x0C9B,
)

BUILTIN_FAMILY_H4 = "sofast16h4"

_CODE_CACHE: dict[tuple[int, int, int], list[int]] = {}


def rotate_code(code: int, quarter_turns: int, size: int) -> int:
    """把 n x n 数据区按顺时针旋转 90° 的整数倍，返回旋转后的码字。"""
    out = code
    for _ in range(quarter_turns % 4):
        rotated = 0
        for r in range(size):
            for c in range(size):
                if (out >> (r * size + c)) & 1:
                    rotated |= 1 << (c * size + (size - 1 - r))
        out = rotated
    return out


def code_bits(code: int, size: int) -> list[list[int]]:
    """把码字展开为 n x n 的 0/1 矩阵（行主序，[row][col]，1 = 黑）。

    位序与 ``BIT_LAYOUT`` 一致（``msb_top_left_row_major``）：最高位在数据区
    左上单元，按行主序向右下递减，与 OpenCV bytesList 的排列相同。
    """
    return [[(code >> (size * size - 1 - (r * size + c))) & 1 for c in range(size)] for r in range(size)]


def generate_codes(
    size: int = 4, min_distance: int = 5, max_codes: int = 64, weight_range: tuple[int, int] = (5, 11)
) -> list[int]:
    """贪心（字典序）生成码表。

    约束：码字汉明重量在 ``weight_range`` 内；任意两个已接受码字的任意
    旋转（含自身旋转）之间汉明距离 >= ``min_distance``。结果确定。
    """
    key = (size, min_distance, max_codes)
    if key in _CODE_CACHE:
        return list(_CODE_CACHE[key])
    nbits = size * size
    limit = 1 << nbits
    w_min, w_max = weight_range
    accepted: list[int] = []
    oriented: list[int] = []  # 已接受码字的全部 4 个旋转
    for cand in range(limit):
        w = cand.bit_count()
        if w < w_min or w > w_max:
            continue
        rotations = [rotate_code(cand, k, size) for k in range(1, 4)]
        if any((cand ^ rot).bit_count() < min_distance for rot in rotations):
            continue  # 自身旋转距离不足：朝向有歧义
        if any((cand ^ other).bit_count() < min_distance for other in oriented):
            continue
        accepted.append(cand)
        oriented.append(cand)
        oriented.extend(rotations)
        if len(accepted) >= max_codes:
            break
    _CODE_CACHE[key] = accepted
    return list(accepted)


def check_code_table(codes: list[int], size: int, min_distance: int = 1) -> None:
    """校验码表：位宽、唯一性，以及任意旋转之间的最小汉明距离。"""
    nbits = size * size
    seen: set[int] = set()
    for code in codes:
        if isinstance(code, bool) or not isinstance(code, int) or not (0 <= code < (1 << nbits)):
            raise ContractError(f"codes: 码字 {code!r} 超出 {nbits} 位范围")
        for k in range(4):
            rot = rotate_code(code, k, size)
            if rot in seen:
                raise ContractError(
                    f"codes: 码字 0x{code:0{(nbits + 3) // 4}X} 的旋转与另一码字重复（ID 不唯一或朝向歧义）"
                )
            seen.add(rot)
    if min_distance > 1:
        oriented = sorted(seen)
        for i, a in enumerate(oriented):
            for b in oriented[i + 1 :]:
                if (a ^ b).bit_count() < min_distance:
                    raise ContractError(
                        f"codes: 码字 0x{a:X} 与 0x{b:X}（含旋转）汉明距离 {(a ^ b).bit_count()} < {min_distance}"
                    )


BOUNDARY_DESCRIPTION = (
    "检测器定义的标记边界 = 黑色外圈的黑白交界（含黑边，不含白色留白）；"
    "模板标注的边长即此边界的长度"
)


def builtin_family(name: str = BUILTIN_FAMILY) -> dict:
    """返回内置族的 marker_family 描述（含码表）。

    可选 ``sofast16h5``（39 码，汉明距离 >= 5）或 ``sofast16h4``（64 码，>= 4）。
    """
    if name == BUILTIN_FAMILY:
        codes, distance = BUILTIN_CODES, 5
    elif name == BUILTIN_FAMILY_H4:
        codes, distance = BUILTIN_CODES_H4, 4
    else:
        raise ContractError(f"未知的内置标记族 {name!r}（可用：{BUILTIN_FAMILY}、{BUILTIN_FAMILY_H4}）")
    return {
        "detector": "opencv-aruco-custom-dictionary",
        "family": name,
        "grid_size": 6,
        "border_cells": 1,
        "nbits": 16,
        "bit_layout": BIT_LAYOUT,
        "min_hamming_with_rotations": distance,
        "boundary": BOUNDARY_DESCRIPTION,
        "codes": list(codes),
    }


def load_codes_file(path: str | Path) -> dict:
    """加载外部码表 JSON。

    格式：``{"family": str, "grid_size": int, "border_cells": int, "codes": [int]}``。
    ``codes`` 必须已按 ``msb_top_left_row_major`` 排列且不含边框——OpenCV
    ``Dictionary.bytesList``（4X4/5X5/6X6 字典）可直接转换；AprilTag 36h11
    之类“数据位少于数据区单元数”的族需要先转换为数据区位图，否则拒绝。
    """
    path = Path(path)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError(f"{path}: 无法读取码表（{exc}）") from exc
    if not isinstance(doc, dict):
        raise ContractError(f"{path}: 码表根节点必须是对象")
    family = doc.get("family")
    if not isinstance(family, str) or not family:
        raise ContractError(f"{path}: family 必须是非空字符串")
    grid = doc.get("grid_size")
    border = doc.get("border_cells", 1)
    for name, value in (("grid_size", grid), ("border_cells", border)):
        if isinstance(value, bool) or not isinstance(value, int) or value < (3 if name == "grid_size" else 1):
            raise ContractError(f"{path}: {name} 必须是正整数（grid_size >= 3）")
    data_size = grid - 2 * border
    if data_size < 2:
        raise ContractError(f"{path}: grid_size - 2*border_cells 必须 >= 2")
    codes = doc.get("codes")
    if not isinstance(codes, list) or not codes:
        raise ContractError(f"{path}: codes 必须是非空整数数组")
    check_code_table(codes, data_size, min_distance=1)
    return {
        "detector": doc.get("detector", "opencv-aruco-custom-dictionary"),
        "family": family,
        "grid_size": grid,
        "border_cells": border,
        "nbits": data_size * data_size,
        "bit_layout": BIT_LAYOUT,
        "boundary": doc.get("boundary", BOUNDARY_DESCRIPTION),
        "codes": list(codes),
        "source": str(path),
    }


def family_code_count(family: dict) -> int:
    return len(family["codes"])


def tag_matrix(family: dict, tag_id: int) -> list[list[int]]:
    """返回某个 tag_id 的完整 grid_size x grid_size 0/1 矩阵（含黑边）。"""
    codes = family["codes"]
    if isinstance(tag_id, bool) or not isinstance(tag_id, int) or not (0 <= tag_id < len(codes)):
        raise ContractError(f"tag_id={tag_id!r} 超出族 {family['family']} 的码表范围 0..{len(codes) - 1}")
    grid = family["grid_size"]
    border = family["border_cells"]
    data_size = grid - 2 * border
    bits = code_bits(codes[tag_id], data_size)
    return [
        [bits[r - border][c - border] if border <= r < grid - border and border <= c < grid - border else 1 for c in range(grid)]
        for r in range(grid)
    ]


def design_pixel_hint(tag_side_m: float, distance_m: float, focal_px: float) -> float:
    """标记边长在图中的像素估计（近轴，设计参考 50–80 像素，不是精度保证）。"""
    if distance_m <= 0:
        raise ContractError("distance_m 必须为正")
    return focal_px * tag_side_m / distance_m


def max_distance_for_pixels(tag_side_m: float, focal_px: float, min_pixels: float) -> float:
    if min_pixels <= 0 or tag_side_m <= 0:
        raise ContractError("min_pixels 与 tag_side_m 必须为正")
    return focal_px * tag_side_m / min_pixels


__all__ = [
    "BIT_LAYOUT",
    "BUILTIN_CODES",
    "BUILTIN_CODES_H4",
    "BUILTIN_FAMILY",
    "BUILTIN_FAMILY_H4",
    "builtin_family",
    "check_code_table",
    "code_bits",
    "design_pixel_hint",
    "family_code_count",
    "generate_codes",
    "load_codes_file",
    "max_distance_for_pixels",
    "rotate_code",
    "tag_matrix",
]
