"""PC 标定档生成与核对（PR-06 / H05）。

从**已通过契约校验**的诊断或合成会话出发，配合人工实测输入，离线生成可导入安卓的标定 ZIP。
包结构平铺，索引复用 ``schemas/session/calibration-index.schema.json``：

    index.json                     标定索引（calibration-index 1.0.0）
    screen_mapping.json            屏幕物理映射：Surface 像素 → 米（实测有效发光尺寸）
    gray_response.json             有界像素 ROI 下的灰阶响应（黑/白/灰 solid 帧）
    display_exposure_timing.json   显示—曝光时序证据及其限制
    camera_intrinsics.json         可选：几何工具输出，原样转发（kind=camera_intrinsics）
    screen_extrinsics.json         可选：几何工具输出，原样转发（kind=screen_extrinsics）

导入会话包时，把这些文件整体放入 ``calibration/`` 目录即可被现有 1.0 校验器读取。

规则（实施方案 §5.2、§10.3 PR-06）：

- 绑定只用会话既有的 ``device_config_hash``，不另造哈希；
- 本工具产出的条目状态只有 ``synthetic``（合成会话）或 ``preliminary``（真机会话），
  绝不产出 ``validated``，也不授予设备资格；几何条目声明 ``validated`` 同样拒绝下发；
- 合成会话与真实来源隔离：实测输入与几何条目的 ``provenance`` 必须与会话一致；
- 缺证据明示或拒绝：仅 3 个灰阶不拟合 γ；应用回调时刻（elapsedRealtime 域）与传感器
  时间戳（REALTIME/UNKNOWN 域）未验证映射前不比较，也不证明曝光落在稳定窗口；
  未实测有效发光尺寸或缺少不确定度则拒绝生成。

几何工具接口（``python -m mirror_core.calibration_geometry``）：输入观测，输出同目录
``camera_intrinsics.json`` 与 ``screen_extrinsics.json``。文件为 JSON 对象，顶层含 ``kind``
（与文件同名）、``status``、``provenance``、``device_config_hash``、``image_size_px``、
``max_pose_rms_px`` 与逐姿态 ``views[{pose_id, source, split: fit|holdout, rms_px}]``；内参另含
``camera_matrix_px``、畸变模型与系数、``observability_ratio``；屏幕外参另含 ``T_C_D``（D→C）、
``width_m/height_m``、``independent_center_distance`` 与 ``center_distance_error_m``。
本模块按该真实结构核对绑定与来源（图像分辨率 = 会话相机流尺寸，屏幕尺寸 = 实测输入，
fit 与 holdout 两类视图都在）后原样转发，不补写、不改写其中任何字段；合成来源永远只标 ``synthetic``。

归档读取与安卓导入器同限：条目数 ≤ 32、单文件 ≤ 1 MiB、总量 ≤ 4 MiB、根目录安全文件名、
无目录/重名/未登记条目；先核对清单再有界读取，任何违规都抛 ``ContractError``。

相机实际状态（§5.2 同焦/裁切/几何处理约束）：索引 ``applicable_conditions.observed_camera`` 逐帧核对
``capture_result`` 的 ``focus_distance_diopters``、``distortion_correction_mode``、``crop_region_px``
（Camera2 的 LENS_FOCUS_DISTANCE / DISTORTION_CORRECTION_MODE / SCALER_CROP_REGION 实际值，
``device_config_hash`` 不覆盖）。全部帧一致可读才记为 ``fixed`` 固定值；任一帧缺失或帧间不一致
则 ``value=null``、标 ``diagnostic_review``（待复核），不得当作已匹配的条件。

写出安全：先写同目录临时文件并回读自检，通过后原子替换；失败时不留下半写文件，既有输出不变。
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import zipfile
from array import array
from datetime import datetime, timezone
from pathlib import Path
from statistics import fmean, median, pstdev
from typing import Any

from .calibration_evidence import (
    ALL_KINDS, ANALYZED_FILES, GENERATOR, GEOMETRY_FILES, KIND_CAMERA_INTRINSICS, KIND_SCREEN_EXTRINSICS,
    ROTATIONS,
)
from .calibration_items import INDEX_NAME, ITEM_STATUSES, inspect_items
from .calibration_readings import MIN_GAMMA_LEVELS, MIN_ROI_SIDE_PX
from .contracts import (
    PROVENANCES,
    SCHEMA_VERSION,
    ContractError,
    check_enum,
    check_identifier,
    check_positive_int,
    check_schema_version,
    check_sha256,
    json_object,
)
from .layout import load_json_document, parse_measurement_value
from .session import SessionPackage
from .transforms import Transform

MEASUREMENT_WHERE = "measurement.json"

# 与安卓 CalibrationProfileArchive 相同的归档限制
MAX_ENTRIES = 32
MAX_ENTRY_BYTES = 1 << 20
MAX_TOTAL_BYTES = 4 << 20
SAFE_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
CLIP_FRACTION = 0.01

_PIXEL_ORIGIN = "top_left_pixel_corner"
_SPLITS = ("fit", "holdout")
_ORTHONORMAL_TOL = 1e-6


def _json_bytes(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# 实测输入 measurement.json
# ---------------------------------------------------------------------------


def _parse_roi(roi: Any) -> dict | None:
    where = f"{MEASUREMENT_WHERE}: roi_px"
    if roi is None:
        return None
    if not isinstance(roi, dict):
        raise ContractError(f"{where}: 必须是对象 {{x0,y0,x1,y1}}（像素，半开区间）")
    values = {}
    for key in ("x0", "y0", "x1", "y1"):
        v = roi.get(key)
        if isinstance(v, bool) or not isinstance(v, int):
            raise ContractError(f"{where}: {key} 必须是整数像素坐标，实际为 {v!r}")
        values[key] = v
    if values["x0"] >= values["x1"] or values["y0"] >= values["y1"]:
        raise ContractError(f"{where}: 需要 x0<x1 且 y0<y1，实际 {values}")
    return values


def parse_roi_cli(text: str) -> dict:
    """解析 ``--roi X0,Y0,X1,Y1``。"""
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 4:
        raise ContractError(f"--roi: 格式应为 X0,Y0,X1,Y1（像素），实际为 {text!r}")
    try:
        return _parse_roi(dict(zip(("x0", "y0", "x1", "y1"), (int(p) for p in parts))))
    except ValueError as exc:
        raise ContractError(f"--roi: 格式应为 X0,Y0,X1,Y1（像素），实际为 {text!r}") from exc


def resolve_roi(roi: dict | None, width: int, height: int) -> dict:
    """把 ROI 落到具体帧尺寸并检查边界；未指定时用帧中央 1/2×1/2 并明示来源。"""
    where = f"{MEASUREMENT_WHERE}: roi_px"
    if roi is None:
        x0, x1, y0, y1 = width // 4, width - width // 4, height // 4, height - height // 4
        source = "default_center_half：帧中央 1/2×1/2（操作者未指定，可能包含不均匀区域）"
    else:
        x0, y0, x1, y1 = roi["x0"], roi["y0"], roi["x1"], roi["y1"]
        source = "operator：实测输入指定的像素 ROI"
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ContractError(f"{where}: ROI [{x0},{x1})×[{y0},{y1}) 超出帧 {width}x{height}")
    if x1 - x0 < MIN_ROI_SIDE_PX or y1 - y0 < MIN_ROI_SIDE_PX:
        raise ContractError(f"{where}: ROI 每边至少 {MIN_ROI_SIDE_PX} 像素，实际 {x1 - x0}x{y1 - y0}")
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1, "width_px": x1 - x0, "height_px": y1 - y0, "source": source}


def parse_measurement(doc: Any) -> dict:
    """校验 H05 实测输入，返回规范化字典。"""
    where = MEASUREMENT_WHERE
    if not isinstance(doc, dict):
        raise ContractError(f"{where}: 根节点必须是对象")
    check_schema_version(doc.get("schema_version"), where)
    provenance = check_enum(doc.get("provenance"), PROVENANCES, "provenance", where)
    calibration_id = check_identifier(doc.get("calibration_id"), "calibration_id", where)
    operator = doc.get("operator")
    if not isinstance(operator, str) or not operator.strip():
        raise ContractError(f"{where}: operator 必须是非空字符串（实测记录必须可追溯到操作者）")
    created = doc.get("created_utc")
    if created is not None and not isinstance(created, str):
        raise ContractError(f"{where}: created_utc 必须是字符串")
    notes = doc.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise ContractError(f"{where}: notes 必须是字符串")

    screen = doc.get("screen")
    if not isinstance(screen, dict):
        raise ContractError(f"{where}: 必须提供 screen 实测记录（有效发光尺寸，米）")
    luminous = screen.get("effective_luminous")
    if not isinstance(luminous, dict):
        raise ContractError(f"{where}: screen.effective_luminous 必须是对象（未测有效发光尺寸则不能生成标定档）")
    measured_axes: dict[str, dict] = {}
    for axis in ("width_m", "height_m"):
        axis_where = f"{where}: screen.effective_luminous.{axis}"
        if axis not in luminous or luminous[axis] == "unknown":
            raise ContractError(f"{axis_where}: 缺少实测值（不能是 \"unknown\"）")
        rec = parse_measurement_value(luminous[axis], axis_where, allow_unknown=False)["measured"]
        if float(rec["value"]) <= 0:
            raise ContractError(f"{axis_where}: 必须为正")
        for key in ("tool", "error_estimate_m"):
            if key not in rec:
                raise ContractError(f"{axis_where}: 实测记录缺少 {key}（来源与不确定度必须随测量给出）")
        if not rec["tool"].strip():
            raise ContractError(f"{axis_where}: tool 必须写明测量工具")
        measured_axes[axis] = rec
    rotation_measured = screen.get("rotation_at_measurement_deg")
    if rotation_measured is not None and (isinstance(rotation_measured, bool) or rotation_measured not in ROTATIONS):
        raise ContractError(f"{where}: screen.rotation_at_measurement_deg 必须是 0/90/180/270")

    timing = doc.get("timing", {})
    if not isinstance(timing, dict):
        raise ContractError(f"{where}: timing 必须是对象")
    verified = timing.get("clock_domain_relation_verified", False)
    if not isinstance(verified, bool):
        raise ContractError(f"{where}: timing.clock_domain_relation_verified 必须是布尔值")
    method = timing.get("method")
    if verified and (not isinstance(method, str) or not method.strip()):
        raise ContractError(
            f"{where}: 声明 clock_domain_relation_verified=true 时必须给出 timing.method"
            "（时钟域映射的实测方法与记录）；回调时刻不能直接证明曝光时刻"
        )
    return {
        "provenance": provenance,
        "calibration_id": calibration_id,
        "operator": operator,
        "created_utc": created,
        "notes": notes,
        "roi_px": _parse_roi(doc.get("roi_px")),
        "screen": {"effective_luminous": measured_axes, "rotation_at_measurement_deg": rotation_measured},
        "timing": {"clock_domain_relation_verified": verified, "method": method if verified else None},
    }


# ---------------------------------------------------------------------------
# 帧分析
# ---------------------------------------------------------------------------


def roi_stats(data: bytes, frame_width: int, roi: dict) -> dict:
    """有界像素 ROI 内的 Y 统计：均值/标准差/极值/截止比例/2×2 块均值。"""
    x0, y0, x1, y1 = roi["x0"], roi["y0"], roi["x1"], roi["y1"]
    if len(data) % frame_width:
        raise ContractError("帧数据长度与宽度不成整数行（raw8 帧损坏）")
    view = memoryview(data)
    pixels = array("B")
    for y in range(y0, y1):
        pixels.extend(view[y * frame_width + x0 : y * frame_width + x1])
    n = len(pixels)
    mean = sum(pixels) / n
    variance = sum(v * v for v in pixels) / n - mean * mean
    mid_x, mid_y = x0 + (x1 - x0) // 2, y0 + (y1 - y0) // 2
    sums, counts = [[0, 0], [0, 0]], [[0, 0], [0, 0]]
    row_means = []
    for y in range(y0, y1):
        row = view[y * frame_width + x0 : y * frame_width + x1]
        by = 0 if y < mid_y else 1
        left, right = row[: mid_x - x0], row[mid_x - x0 :]
        sums[by][0] += sum(left)
        sums[by][1] += sum(right)
        row_means.append(sum(row) / len(row))
        counts[by][0] += len(left)
        counts[by][1] += len(right)
    blocks = [[sums[b][a] / counts[b][a] for a in (0, 1)] for b in (0, 1)]
    jumps = [abs(b - a) for a, b in zip(row_means, row_means[1:])]
    return {
        "n_pixels": n,
        "mean_y": mean,
        "std_y": max(variance, 0.0) ** 0.5,
        "min_y": min(pixels),
        "max_y": max(pixels),
        "zero_fraction": pixels.count(0) / n,
        "full_scale_fraction": pixels.count(255) / n,
        "block_means_y_2x2": blocks,
        "max_block_spread_y": max(map(max, blocks)) - min(map(min, blocks)),
        "row_mean_range_y": max(row_means) - min(row_means),
        "max_adjacent_row_jump_y": max(jumps),
        "max_jump_row_px": y0 + jumps.index(max(jumps)) + 1,
    }


def _solid_level(pattern: dict) -> int | None:
    kind = pattern.get("kind")
    if kind == "black":
        return 0
    if kind == "white":
        return 255
    if kind == "gray":
        return int(pattern["level"])
    return None


def fit_gamma(points: list[dict]) -> dict:
    """网格搜索 γ，使 Y = a + b·(level/255)^γ 的均方根残差最小（a、b 闭式最小二乘）。"""
    xs_level = [p["level"] / 255.0 for p in points]
    ys = [p["mean_y"] for p in points]
    best = None
    gamma = 0.3
    while gamma <= 3.0 + 1e-9:
        xs = [x**gamma for x in xs_level]
        mx, my = fmean(xs), fmean(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        b = sxy / sxx if sxx else 0.0
        a = my - b * mx
        rms = fmean((y - (a + b * x)) ** 2 for x, y in zip(xs, ys)) ** 0.5
        if best is None or rms < best[3]:
            best = (gamma, a, b, rms)
        gamma += 0.005
    g, a, b, rms = best
    return {
        "model": "Y = a + b * (level/255)^gamma（Y 为 ROI 均值，level 为显示灰阶）",
        "gamma": round(g, 3),
        "a": a,
        "b": b,
        "rms_residual_y": rms,
        "levels_used": [p["level"] for p in points],
        "method": "γ 网格搜索 0.30–3.00（步长 0.005）+ 线性最小二乘",
    }


def _gamma_conditions(package: SessionPackage, frames: list[tuple[str, dict]]) -> tuple[dict | None, str]:
    """只使用固定显示配置与 solid 帧的实际相机结果。"""
    config = package.device["device_config"]
    display = config.get("display", {})
    brightness = display.get("brightness_value") if isinstance(display, dict) else None
    fixed = isinstance(display, dict) and display.get("brightness_mode") in ("manual", "window_override")
    if package.provenance == "synthetic" and "display" not in config:
        brightness = config.get("display_brightness")
        fixed = True
    setting = package.recipe["display"].get("brightness_setting")
    if (not fixed or type(brightness) not in (float, int) or not math.isfinite(brightness)
            or brightness <= 0 or type(setting) not in (float, int) or brightness != setting):
        return None, "设备配置没有与配方一致的固定显示亮度"
    camera = package.recipe["camera"]
    mode = camera.get("mode")
    if mode is None and package.provenance == "synthetic" and camera.get("ae_locked") is True:
        mode = "ae_lock"
    if mode not in ("manual", "ae_lock") or camera.get("ae_locked") is not True:
        return None, "配方使用自动曝光或未记录固定曝光模式"
    if package.provenance == "device":
        request = config.get("camera_request")
        if not isinstance(request, dict) or request.get("mode") != mode:
            return None, "设备相机请求模式与固定曝光配方不一致或缺失"
    actual = set()
    for path, frame in frames:
        result = frame.get("capture_result")
        if not isinstance(result, dict):
            return None, "部分灰阶帧缺少 CaptureResult"
        exposure = _ns(frame.get("exposure_time_ns"), f"{path}: frames[{frame['frame_index']}].exposure_time_ns")
        iso = result.get("sensitivity_iso", result.get("sensor_sensitivity_iso"))
        if exposure is None or exposure <= 0 or type(iso) is not int or iso <= 0:
            return None, "部分灰阶帧缺少实际曝光或 ISO"
        ae_mode, state = result.get("ae_mode"), result.get("ae_state")
        if mode == "manual":
            controlled = type(ae_mode) is int and ae_mode == 0 and state in (0, "INACTIVE", None)
        else:
            controlled = state in (3, "LOCKED") and result.get("ae_locked") is not False and ae_mode != 0
        if not controlled:
            return None, "部分灰阶帧缺少 AE 已关闭或已锁定的实际证据"
        actual.add((exposure, iso))
    if len(actual) != 1:
        return None, "实际曝光或 ISO 在灰阶帧间漂移"
    exposure, iso = actual.pop()
    return {"brightness": brightness, "camera_mode": mode, "exposure_time_ns": str(exposure), "sensitivity_iso": iso}, ""


def analyze_gray_response(package: SessionPackage, roi_spec: dict | None) -> dict:
    """对所有 attempt 的黑/白/灰 solid 帧在 ROI 内统计，按显示灰阶汇总。"""
    patterns = {p["pattern_id"]: p for p in package.recipe["patterns"]}
    by_level: dict[int, list[dict]] = {}
    rois: list[dict] = []
    solid_frames = []
    with zipfile.ZipFile(package.path) as zf:
        for attempt in package.attempts:
            base_dir = attempt["_path"].rsplit("/", 1)[0]
            for frame in attempt["frames"]:
                level = _solid_level(patterns[frame["pattern_id"]])
                if level is None:
                    continue
                solid_frames.append((attempt["_path"], frame))
                roi = resolve_roi(roi_spec, frame["width_px"], frame["height_px"])
                rois.append(roi)
                stats = roi_stats(zf.read(f"{base_dir}/{frame['file']}"), frame["width_px"], roi)
                by_level.setdefault(level, []).append(
                    {
                        "attempt": f"{attempt['_patch_id']}/{attempt['attempt_id']}",
                        "frame_index": frame["frame_index"],
                        "pattern_id": frame["pattern_id"],
                        **stats,
                    }
                )
    if not by_level:
        raise ContractError(
            "gray_response: 会话中没有黑/白/灰 solid 帧，没有灰阶响应证据；请用诊断配方（黑白 + 多级灰）重新采集"
        )
    roi = rois[0]
    if any(r != roi for r in rois):
        raise ContractError("gray_response: 各帧尺寸或 ROI 不一致，不能合并统计")

    points = []
    for level in sorted(by_level):
        records = by_level[level]
        means = [r["mean_y"] for r in records]
        points.append(
            {
                "level": level,
                "n_frames": len(records),
                "mean_y": fmean(means),
                "repeat_std_y": pstdev(means) if len(means) > 1 else None,
                "pooled_std_y": fmean(r["std_y"] ** 2 for r in records) ** 0.5,
                "min_y": min(r["min_y"] for r in records),
                "max_y": max(r["max_y"] for r in records),
                "max_zero_fraction": max(r["zero_fraction"] for r in records),
                "max_full_scale_fraction": max(r["full_scale_fraction"] for r in records),
                "max_block_spread_y": max(r["max_block_spread_y"] for r in records),
                "frames": records,
            }
        )
    levels = [p["level"] for p in points]
    black_y = fmean(r["mean_y"] for r in by_level[0]) if 0 in by_level else None
    white_y = fmean(r["mean_y"] for r in by_level[255]) if 255 in by_level else None

    reasons: list[str] = []
    gamma_fit = None
    if len(points) < MIN_GAMMA_LEVELS:
        reasons.append(
            f"仅 {len(points)} 个显示灰阶 {levels}，不足 {MIN_GAMMA_LEVELS} 级，不拟合响应曲线 γ"
            "（3 级黑/白/128 只能给出端点与对比度）"
        )
    elif black_y is None or white_y is None or white_y <= black_y:
        reasons.append("缺少黑/白端点或白不高于黑，不拟合响应曲线 γ")
    else:
        conditions, reason = _gamma_conditions(package, solid_frames)
        if conditions is None:
            reasons.append(f"{reason}，仅保留诊断统计，不拟合 γ")
        else:
            gamma_fit = {**fit_gamma(points), "conditions": conditions}
            reasons.append("γ 由本会话全部灰阶拟合，无留出检查；需独立留出帧与相位残差验证后才能升级")
    if all(p["n_frames"] == 1 for p in points):
        reasons.append("每个灰阶只有 1 帧，没有重复性证据（重复标准差未知）")
    elif any(p["repeat_std_y"] is not None and p["repeat_std_y"] > 1.0 for p in points):
        reasons.append("存在重复帧 ROI 均值标准差 > 1 Y 的灰阶，重复性不足")
    if roi["source"].startswith("default_center_half"):
        reasons.append("ROI 为默认中央 1/2（操作者未指定），可能包含屏幕不均匀或遮挡区域")

    saturation = {}
    if 0 in by_level:
        zero = max(r["zero_fraction"] for r in by_level[0])
        saturation["black_zero_fraction"] = zero
        if zero > CLIP_FRACTION:
            reasons.append(f"黑帧 ROI 有 {zero:.1%} 像素为 0，黑端可能截止")
    if 255 in by_level:
        full = max(r["full_scale_fraction"] for r in by_level[255])
        saturation["white_full_scale_fraction"] = full
        if full > CLIP_FRACTION:
            reasons.append(f"白帧 ROI 有 {full:.1%} 像素为 255，白端可能截止")
    contrast = (white_y - black_y) if black_y is not None and white_y is not None else None
    if contrast is not None and contrast < 32:
        reasons.append(f"黑白对比度仅 {contrast:.1f} Y，曝光/亮度配置不适用")

    return {
        "roi": roi,
        "levels": levels,
        "distinct_levels": len(points),
        "points": points,
        "black_level_y": black_y,
        "white_level_y": white_y,
        "contrast_y": contrast,
        "gamma_fit": gamma_fit,
        "saturation": saturation,
        "usable_for_quantitative_phase": False,
        "qualification_reasons": reasons,
    }


def _ns(value: Any, where: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        raise ContractError(f"{where}: 时间戳或时长必须为十进制纳秒字符串")
    try:
        return int(value)
    except ValueError as exc:
        raise ContractError(f"{where}: 纳秒值超出本机标定计算范围。请核对采集时钟和单位，保留原包并重新导出。") from exc


def _check_duration(value: int, where: str) -> None:
    """标定摘要用浮点毫秒。只检查参与该换算的时长，绝对时间戳仍用整数比较。"""
    try:
        float(value)
    except OverflowError as exc:
        raise ContractError(f"{where}: 时长超出标定计算范围。请核对采集时钟和单位，保留原包并重新导出。") from exc


def analyze_timing(package: SessionPackage, timing_input: dict) -> dict:
    """汇总逐帧曝光与时间戳证据，明示时钟域限制；不以回调时刻证明稳定窗口。"""
    recipe = package.recipe
    wait = recipe.get("wait_strategy") if isinstance(recipe.get("wait_strategy"), dict) else {}
    min_gap_ns = _ns(wait.get("min_gap_ns"), "recipe.json: wait_strategy.min_gap_ns")
    confirmed = timing_input["clock_domain_relation_verified"]
    verified = confirmed and all(
        frame.get("timestamp_source") == "REALTIME" for attempt in package.attempts for frame in attempt["frames"]
    )

    attempts_out, all_waits, exposures, after_submit = [], [], [], []
    all_sources: set[str] = set()
    exposures_known = True
    frames_total = 0
    for attempt in package.attempts:
        frames = attempt["frames"]
        records, timestamps, waits = [], [], []
        for frame in frames:
            where = f"{attempt['_path']}: frames[{frame['frame_index']}]"
            ts = _ns(frame.get("sensor_timestamp_ns"), f"{where}.sensor_timestamp_ns")
            exposure = _ns(frame.get("exposure_time_ns"), f"{where}.exposure_time_ns")
            source = frame.get("timestamp_source")
            all_sources.add(str(source))
            timestamps.append(ts)
            if exposure is None:
                exposures_known = False
            else:
                _check_duration(exposure, f"{where}.exposure_time_ns")
                exposures.append(exposure)
            post = _ns(frame.get("surface_buffer_post_elapsed_realtime_ns"), f"{where}.surface_buffer_post_elapsed_realtime_ns")
            submit = _ns(frame.get("request_submit_elapsed_realtime_ns"), f"{where}.request_submit_elapsed_realtime_ns")
            wait_ns = submit - post if post is not None and submit is not None else None
            if wait_ns is not None:
                _check_duration(wait_ns, f"{where}.request_submit_elapsed_realtime_ns 与 surface_buffer_post_elapsed_realtime_ns")
                waits.append(wait_ns)
                all_waits.append(wait_ns)
            after = None
            if confirmed and source == "REALTIME" and submit is not None and ts is not None:
                after = ts >= submit
                after_submit.append(after)
            result = frame.get("capture_result")
            duration = _ns(result.get("frame_duration_ns"), f"{where}.capture_result.frame_duration_ns") if isinstance(result, dict) else None
            records.append(
                {
                    "frame_index": frame["frame_index"],
                    "pattern_id": frame["pattern_id"],
                    "sensor_timestamp_ns": str(ts),
                    "exposure_time_ns": None if exposure is None else str(exposure),
                    "timestamp_source": source,
                    "callback_wait_ns": None if wait_ns is None else str(wait_ns),
                    "frame_duration_ns": None if duration is None else str(duration),
                    "exposure_after_request_submit": after,
                }
            )
            frames_total += 1
        sources = sorted({str(f["timestamp_source"]) for f in frames})
        intervals = [b - a for a, b in zip(timestamps, timestamps[1:])] if len(sources) == 1 else []
        try:
            interval_stats = {"min": min(intervals), "max": max(intervals), "median": median(intervals)} if intervals else None
        except OverflowError as exc:
            raise ContractError(
                f"{attempt['_path']}: sensor_timestamp_ns 帧间隔超出标定计算范围。请核对采集时钟和单位，保留原包并重新导出。"
            ) from exc
        attempts_out.append(
            {
                "attempt": f"{attempt['_patch_id']}/{attempt['attempt_id']}",
                "capture_status": attempt.get("capture_status"),
                "n_frames": len(frames),
                "timestamp_sources": sources,
                "frame_interval_ns": interval_stats,
                "callback_wait_ns": {"min": min(waits), "max": max(waits)} if waits else None,
                "frames": records,
            }
        )

    callback_meets_gap = None
    if min_gap_ns is not None and all_waits:
        if min(all_waits) < min_gap_ns:
            callback_meets_gap = False
        elif len(all_waits) == frames_total:
            callback_meets_gap = True
    limits = [
        "surface_buffer_post / request_submit 属于应用回调时钟域（elapsedRealtimeNanos），sensor_timestamp_ns 属于传感器"
        "时间戳源（REALTIME/UNKNOWN）；"
        + ("所有传感器时间戳报告 REALTIME，与 elapsedRealtimeNanos 同基准，可比较先后" if verified else "未验证两域映射的帧不比较先后")
        + "。Choreographer/Surface 提交不等于屏幕已稳定发光。",
        "屏幕稳定发光时刻未实测（需黑白切换、编码图案混帧检查与逐行检查）；本档不证明曝光窗口落在稳定显示区间，"
        "display_stable_during_exposure 记为 unknown。",
        f"配方 repeats={recipe.get('repeats')}；同一图案的重复帧只用于重复性统计，不构成时序稳定性证明。",
        "黑白切换可按 gray_response.points[].frames 的帧号复核 ROI 行均值的极差、最大相邻行跳变和行号；静态不均匀亦能产生跳变，ROI 外与帧间变化未观测。",
    ]
    if not exposures_known:
        limits.append("部分帧未提供实际曝光时间（exposure_time_ns=null），曝光条件未知")
    if "UNKNOWN" in all_sources:
        limits.append("时间戳源为 UNKNOWN：传感器时间戳只能在相机内部配对，不能与其他时钟比较")
    if len(all_waits) < frames_total:
        limits.append(f"{frames_total - len(all_waits)} 帧缺少完整回调等待记录；配方等待策略只是计划值")
    after_all = all(after_submit) if len(after_submit) == frames_total else None
    if False in after_submit:
        after_all = False
    reasons = list(limits)
    if callback_meets_gap is False:
        reasons.append(f"回调域等待小于配方 min_gap_ns={min_gap_ns}，配方等待策略未被遵守")
    if after_submit and not all(after_submit):
        reasons.append("按已验证时钟映射，存在曝光早于请求提交的帧")

    return {
        "recipe_wait_strategy": wait,
        "repeats": recipe.get("repeats"),
        "clock_domain_relation_verified": verified,
        "clock_domain_method": timing_input["method"] if confirmed else None,
        "exposure_known": exposures_known,
        "exposure_time_ns": {"min": min(exposures), "max": max(exposures)} if exposures else None,
        "timestamp_sources": sorted(all_sources),
        "callback_wait_ns": {"min": min(all_waits), "max": max(all_waits)} if all_waits else None,
        "callback_wait_meets_recipe_min_gap": callback_meets_gap,
        "exposure_after_request_submit": after_all,
        "display_stable_during_exposure": "unknown",
        "frames_total": frames_total,
        "attempts": attempts_out,
        "qualification_reasons": reasons,
    }


def build_screen_mapping(package: SessionPackage, screen_input: dict) -> dict:
    """由实测有效发光尺寸与 Surface 像素尺寸建立像素→米映射。"""
    where = "screen_mapping"
    display = package.device.get("display")
    if not isinstance(display, dict):
        raise ContractError("device.json: display 必须是对象")
    width_px = check_positive_int(display.get("surface_width_px"), "display.surface_width_px", "device.json")
    height_px = check_positive_int(display.get("surface_height_px"), "display.surface_height_px", "device.json")
    measured = screen_input["effective_luminous"]
    device_luminous = display.get("effective_luminous")
    consistency = {}
    for axis in ("width_m", "height_m"):
        value = float(measured[axis]["value"])
        recorded = device_luminous.get(axis) if isinstance(device_luminous, dict) else None
        if recorded is not None:
            tolerance = float(measured[axis]["error_estimate_m"])
            if abs(float(recorded) - value) > tolerance:
                raise ContractError(
                    f"{where}: 实测 {axis}={value} m 与会话 device.json 记录 {recorded} m 之差超过误差估计"
                    f" {tolerance} m（配置冲突：测量对象或配置不一致）"
                )
            consistency[axis] = "与会话 device.json 记录在误差估计内一致"
        else:
            consistency[axis] = "会话 device.json 未记录有效发光尺寸（诊断采集），以本次实测为准"
    rotation = display.get("rotation_at_capture", display.get("rotation_deg"))
    rotation_measured = screen_input.get("rotation_at_measurement_deg")
    if rotation is not None and rotation_measured is not None and rotation != rotation_measured:
        raise ContractError(f"{where}: 测量时显示方向 {rotation_measured}° 与采集时 {rotation}° 不一致，像素→米映射不适用")
    width_m, height_m = float(measured["width_m"]["value"]), float(measured["height_m"]["value"])
    occlusions = []
    for occ in display.get("occlusions") or []:
        if not isinstance(occ, dict):
            continue
        try:
            left, top, w, h = int(occ["left_px"]), int(occ["top_px"]), int(occ["width_px"]), int(occ["height_px"])
        except (KeyError, TypeError, ValueError):
            continue
        occlusions.append({"left_m": left * width_m / width_px, "top_m": top * height_m / height_px, "width_m": w * width_m / width_px, "height_m": h * height_m / height_px})
    return {
        "surface_width_px": width_px,
        "surface_height_px": height_px,
        "effective_luminous_width_m": measured["width_m"],
        "effective_luminous_height_m": measured["height_m"],
        "device_json_consistency": consistency,
        "m_per_px_x": width_m / width_px,
        "m_per_px_y": height_m / height_px,
        "uncertainty_m_per_px_x": float(measured["width_m"]["error_estimate_m"]) / width_px,
        "uncertainty_m_per_px_y": float(measured["height_m"]["error_estimate_m"]) / height_px,
        "pixel_to_m": "X = (x + 0.5) * m_per_px_x, Y = (y + 0.5) * m_per_px_y；原点为采集方向下有效发光矩形左上角，"
        "x 向右、y 向下（Surface 坐标）",
        "rotation_at_capture_deg": rotation,
        "rotation_at_measurement_deg": rotation_measured,
        "natural_orientation": display.get("natural_orientation"),
        "occlusions_m": occlusions,
        "assumptions": [
            "有效发光矩形等于全部 Surface 像素（全屏渲染、系统栏/开孔未被 Surface 覆盖）；若不成立须重新测量并重新生成",
            "像素中心对应物理点，像素间距按均匀网格处理",
        ],
        "qualification_reasons": [
            "仅一次尺具实测，未经显示检查线独立核对；不确定度按误差估计均匀分到每像素",
            "旋转、分屏或窗口变化后 Surface 尺寸变化，本映射随 device_config_hash 失效",
        ],
    }


# ---------------------------------------------------------------------------
# 相机实际状态（§5.2 同焦/裁切/几何处理约束）
# ---------------------------------------------------------------------------

OBSERVED_CAMERA_FIELDS = ("focus_distance_diopters", "distortion_correction_mode", "crop_region_px")
OBSERVED_CAMERA_FIXED = "fixed"
OBSERVED_CAMERA_REVIEW = "diagnostic_review"
_OBSERVED_LABELS = {"focus_distance_diopters": "焦点距离", "distortion_correction_mode": "畸变校正模式", "crop_region_px": "裁切区域"}


def _canonical_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _observed_value_valid(name: str, value: Any) -> bool:
    if name == "focus_distance_diopters":
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    if name == "distortion_correction_mode":
        return type(value) is int
    if name == "crop_region_px":
        return (isinstance(value, dict) and all(type(value.get(k)) is int for k in ("left", "top", "width", "height"))
                and value["width"] > 0 and value["height"] > 0)
    return value is not None


def observed_camera_conditions(package: SessionPackage) -> dict:
    """逐帧核对 CaptureResult 实际值：只有全部帧一致可读的字段才记为固定值。

    这些值来自 ``attempt.frames[*].capture_result``（Camera2 的 LENS_FOCUS_DISTANCE、
    DISTORTION_CORRECTION_MODE、SCALER_CROP_REGION），是采集时的实际状态，``device_config_hash``
    不覆盖它们。任一帧缺失或帧间不一致的字段记为 ``diagnostic_review``（``value`` 为 null），
    只说明"待复核"，不得当作已匹配的有效条件。
    """
    frames = [frame for attempt in package.attempts for frame in attempt["frames"]]
    fields: dict[str, dict] = {}
    for name in OBSERVED_CAMERA_FIELDS:
        values = []
        for frame in frames:
            result = frame.get("capture_result") if isinstance(frame, dict) else None
            value = result.get(name) if isinstance(result, dict) else None
            values.append(value if _observed_value_valid(name, value) else None)
        present = [v for v in values if v is not None]
        distinct: list[Any] = []
        for value in present:
            if _canonical_key(value) not in {_canonical_key(d) for d in distinct}:
                distinct.append(value)
        if present and len(present) == len(values) and len(distinct) == 1:
            fields[name] = {"status": OBSERVED_CAMERA_FIXED, "value": present[0]}
            continue
        missing = len(values) - len(present)
        if not present:
            reason = f"全部 {len(values)} 帧的 capture_result 都没有可用的 {name}（缺失或类型错误）"
        elif missing:
            reason = f"{missing}/{len(values)} 帧缺失 {name}"
        else:
            reason = f"{name} 帧间不一致（{len(distinct)} 种不同值）"
        fields[name] = {
            "status": OBSERVED_CAMERA_REVIEW,
            "value": None,
            "reason": reason,
            "missing_frames": missing,
            "distinct_values": len(distinct),
            "observed_distinct_values": distinct[:4],
        }
    fixed = [name for name, field in fields.items() if field["status"] == OBSERVED_CAMERA_FIXED]
    review = [name for name, field in fields.items() if field["status"] == OBSERVED_CAMERA_REVIEW]
    return {
        "source": "attempt.frames[*].capture_result（逐帧 CaptureResult 实际值，device_config_hash 不覆盖）",
        "frames_checked": len(frames),
        "fields": fields,
        "fixed": fixed,
        "diagnostic_review": review,
        "status": OBSERVED_CAMERA_REVIEW if review else OBSERVED_CAMERA_FIXED,
        "note": (
            "焦点/裁切/畸变校正未全部建立固定条件：diagnostic_review 字段待复核，不得视为已匹配；"
            "几何条目与灰度响应只在三者固定的采集条件下有效"
            if review
            else "焦点距离、畸变校正模式与裁切区域在全部帧一致可读，已记为固定条件；条件改变后须重新验证"
        ),
    }


def _validate_observed_camera(observed: Any, where: str) -> None:
    ow = f"{where}: applicable_conditions.observed_camera"
    if not isinstance(observed, dict) or not isinstance(observed.get("fields"), dict):
        raise ContractError(f"{ow}: 必须是含 fields 的对象")
    fixed, review = [], []
    for name, field in observed["fields"].items():
        fw = f"{ow}.fields.{name}"
        if not isinstance(field, dict):
            raise ContractError(f"{fw}: 必须是对象")
        status = field.get("status")
        if status == OBSERVED_CAMERA_FIXED:
            if field.get("value") is None:
                raise ContractError(f"{fw}: status=fixed 的字段必须带固定值")
            if not _observed_value_valid(name, field["value"]):
                raise ContractError(f"{fw}: 固定值与相机字段类型不符")
            fixed.append(name)
        elif status == OBSERVED_CAMERA_REVIEW:
            if field.get("value") is not None:
                raise ContractError(f"{fw}: diagnostic_review 的字段 value 必须为 null（待复核，不得当作已匹配）")
            review.append(name)
        else:
            raise ContractError(f"{fw}: status 必须是 fixed 或 diagnostic_review，实际 {status!r}")
    if observed.get("fixed") != fixed or observed.get("diagnostic_review") != review:
        raise ContractError(f"{ow}: fixed/diagnostic_review 列表与 fields 不一致（档案损坏）")


def _format_observed_value(name: str, value: Any) -> str:
    if name == "crop_region_px" and isinstance(value, dict):
        return "{" + ", ".join(f"{k}={value[k]}" for k in ("left", "top", "width", "height") if k in value) + "}"
    return json.dumps(value, ensure_ascii=False)


def observed_camera_lines(observed: dict) -> list[str]:
    fields = observed["fields"]
    parts = []
    for name in OBSERVED_CAMERA_FIELDS:
        field = fields.get(name, {"status": OBSERVED_CAMERA_REVIEW, "value": None, "reason": "索引未记录"})
        if field["status"] == OBSERVED_CAMERA_FIXED:
            parts.append(f"{_OBSERVED_LABELS[name]} 固定={_format_observed_value(name, field['value'])}")
        else:
            parts.append(f"{_OBSERVED_LABELS[name]} 待复核（{field.get('reason', '未记录')}）")
    lines = [f"相机实际状态（{observed.get('frames_checked', '?')} 帧 CaptureResult）: " + "；".join(parts)]
    if observed.get("diagnostic_review"):
        lines.append("          待复核字段未建立固定条件，不得视为已匹配；几何条目与灰度响应仅在焦点/裁切/校正固定时有效")
    return lines


# ---------------------------------------------------------------------------
# 标定档生成
# ---------------------------------------------------------------------------


def build_profile(
    package: SessionPackage, measurement: dict, geometry: dict[str, bytes] | None = None, *, roi_override: dict | None = None
) -> tuple[dict, dict[str, bytes]]:
    """从已验证会话包与实测输入生成标定档：返回 ``(index, files)``，几何条目原样转发。"""
    package.check_provenance()
    measurement = parse_measurement(measurement)
    if measurement["provenance"] != package.provenance:
        raise ContractError(
            f"{MEASUREMENT_WHERE}: provenance={measurement['provenance']!r} 与会话 {package.provenance!r} 不一致（来源隔离：合成包与真实来源不得混合）"
        )
    if roi_override is not None:
        measurement["roi_px"] = roi_override
    indexed_attempts = (a for patch in package.session["patches"] for a in patch["attempts"])
    if (package.capture_status != "complete" or not package.attempts
            or any(a.get("capture_status") != "complete" for a in indexed_attempts)
            or any(a.get("capture_status") != "complete" for a in package.attempts)):
        raise ContractError("标定需要完整会话及全部 attempt 的 capture_status=complete")
    for attempt in package.attempts:
        paths = set()
        previous_timestamp = -1
        for frame in attempt["frames"]:
            path = frame["file"]
            where = f"{attempt['_path']}: frames[{frame['frame_index']}]"
            timestamp = _ns(frame.get("sensor_timestamp_ns"), f"{where}.sensor_timestamp_ns")
            if timestamp is None:
                raise ContractError(f"{where}: 标定帧缺少 sensor_timestamp_ns")
            if path in paths:
                raise ContractError(f"{where}: 标定帧重复引用原始文件 {path!r}")
            if timestamp <= previous_timestamp:
                raise ContractError(f"{where}: 标定帧 sensor_timestamp_ns 必须严格递增，前帧 {previous_timestamp}，本帧 {timestamp}")
            paths.add(path)
            previous_timestamp = timestamp
    geometry = dict(geometry or {})
    for kind, data in geometry.items():
        if kind not in GEOMETRY_FILES:
            raise ContractError(f"不支持的几何条目类型 {kind!r}（可选 {'/'.join(GEOMETRY_FILES)}）")
        if len(data) > MAX_ENTRY_BYTES:
            raise ContractError(f"几何条目 {kind}: 超过单文件上限 {MAX_ENTRY_BYTES} 字节")
        try:
            doc = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ContractError(f"几何条目 {kind}: JSON 解析失败（{exc}）") from exc
        validate_geometry_doc(doc, kind, f"几何条目 {kind}", package, measurement)

    gray = analyze_gray_response(package, measurement["roi_px"])
    timing = analyze_timing(package, measurement["timing"])
    mapping = build_screen_mapping(package, measurement["screen"])
    observed = observed_camera_conditions(package)
    device_hash = package.device["device_config_hash"]
    provenance = package.provenance
    status = "synthetic" if provenance == "synthetic" else "preliminary"
    created = measurement["created_utc"] or utc_now()
    common_reasons = [
        "PR-06 生成工具不授予设备资格；validated 须经 PR-12 独立验证后才能用于定量采集",
        "相机焦点/裁切/畸变校正条件待复核，本档各条目只在复核确认的采集条件下有效" if observed["diagnostic_review"] else "相机焦点/裁切/畸变校正已记为固定条件，条件改变后须重新验证",
    ]
    if provenance == "device":
        common_reasons.append("需人工确认同一台实物设备；系统、显示或相机采集条件改变后须重新验证")

    def item(kind: str, analysis: dict, extra_reasons: list[str]) -> dict:
        return {
            **analysis,
            "schema_version": SCHEMA_VERSION,
            "kind": kind,
            "status": status,
            "provenance": provenance,
            "device_config_hash": device_hash,
            "calibration_id": measurement["calibration_id"],
            "created_utc": created,
            "operator": measurement["operator"],
            "source": {"session_id": package.session_id, "generator": GENERATOR},
            "qualification": {"validated": False, "reasons": common_reasons + extra_reasons},
        }

    files = {
        "gray_response.json": _json_bytes(item("gray_response", gray, gray.pop("qualification_reasons"))),
        "display_exposure_timing.json": _json_bytes(item("display_exposure_timing", timing, timing.pop("qualification_reasons"))),
        "screen_mapping.json": _json_bytes(item("screen_mapping", mapping, mapping.pop("qualification_reasons"))),
    }
    for kind, data in geometry.items():
        files[GEOMETRY_FILES[kind]] = data
    missing = [kind for kind, name in {**GEOMETRY_FILES, **ANALYZED_FILES}.items() if name not in files]
    index = {
        "schema_version": SCHEMA_VERSION,
        "provenance": provenance,
        "calibration_id": measurement["calibration_id"],
        "created_utc": created,
        "items": [{"kind": kind, "status": status, "file": name} for kind, name in {**ANALYZED_FILES, **GEOMETRY_FILES}.items() if name in files],
        "applicable_conditions": {
            "device_config_hash": device_hash,
            "missing_kinds": missing,
            "source_device": {k: package.device[k] for k in ("device_id", "model", "android", "build_fingerprint") if k in package.device},
            "quantitative_ready": False,
            "observed_camera": observed,
            "notes": (
                f"{'合成' if provenance == 'synthetic' else '真机诊断'}预标定档：条目状态 {status}，不授予定量检测资格；"
                f"{'几何条目齐全' if not missing else '缺少几何条目 ' + ', '.join(missing)}。"
            )
            + (measurement["notes"] or ""),
        },
    }
    return index, files


# ---------------------------------------------------------------------------
# 几何工具条目（python -m mirror_core.calibration_geometry 的输出）
# ---------------------------------------------------------------------------


def _text(value: Any, where: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{where}: {name} 必须是非空字符串，实际为 {value!r}")
    return value


def _number(value: Any, where: str, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ContractError(f"{where}: {name} 必须是有限数值，实际为 {value!r}")
    if positive and value <= 0:
        raise ContractError(f"{where}: {name} 必须为正，实际为 {value!r}")
    return float(value)


def _vector3(value: Any, where: str, name: str) -> list[float]:
    if not isinstance(value, list) or len(value) != 3:
        raise ContractError(f"{where}: {name} 必须是 3 个数值的数组，实际为 {value!r}")
    return [_number(v, where, f"{name}[{i}]") for i, v in enumerate(value)]


def _split_views(views: Any, limit: float, where: str, *, plane_required: bool) -> dict[str, list[dict]]:
    """核对逐姿态视图：pose_id/source/split/rms_px 齐全，rms 不超上限，fit 与 holdout 都存在。"""
    if not isinstance(views, list) or not views:
        raise ContractError(f"{where}: views 必须是非空数组（逐姿态 pose_id/source/split/rms_px），实际为 {views!r}")
    splits: dict[str, list[dict]] = {s: [] for s in _SPLITS}
    poses, sources = set(), set()
    planes = []
    for i, view in enumerate(views):
        vw = f"{where}: views[{i}]"
        if not isinstance(view, dict):
            raise ContractError(f"{vw}: 必须是对象")
        pose_id, source = _text(view.get("pose_id"), vw, "pose_id"), _text(view.get("source"), vw, "source")
        split = view.get("split")
        if split not in _SPLITS:
            raise ContractError(f"{vw}: split={split!r} 必须是 fit 或 holdout")
        rms = _number(view.get("rms_px"), vw, "rms_px")
        if rms < 0 or rms > limit:
            raise ContractError(f"{vw}: rms_px={rms} 超出条目上限 max_pose_rms_px={limit}")
        if pose_id in poses or source in sources:
            raise ContractError(f"{vw}: pose_id/source {pose_id!r}/{source!r} 重复（一个姿态或来源不能跨集合复用）")
        poses.add(pose_id)
        sources.add(source)
        if plane_required:
            plane = view.get("reference_plane")
            if not isinstance(plane, dict):
                raise ContractError(f"{vw}: 镜面视图必须含 reference_plane{{source, unit_normal_C, offset_m}}")
            pw = f"{vw}: reference_plane"
            _text(plane.get("source"), pw, "source")
            normal = _vector3(plane.get("unit_normal_C"), pw, "unit_normal_C")
            if abs(math.sqrt(sum(n * n for n in normal)) - 1.0) > _ORTHONORMAL_TOL:
                raise ContractError(f"{pw}: unit_normal_C 不是单位向量，实际 {normal}")
            offset = _number(plane.get("offset_m"), pw, "offset_m", positive=True)
            if any(math.dist(normal, n) < 1e-3 and abs(offset - d) < 1e-4 for n, d in planes):
                raise ContractError(f"{pw}: 参考平面姿态重合，不能作为独立姿态")
            planes.append((normal, offset))
        splits[split].append(view)
    missing = [s for s in _SPLITS if not splits[s]]
    if missing:
        raise ContractError(f"{where}: views 缺少 split={missing} 的姿态（fit 与 holdout 两类都必须存在，留出检查不可缺）")
    if len(splits["fit"]) < 3:
        raise ContractError(f"{where}: views 至少需要 3 个独立拟合姿态")
    return splits


def _validate_camera_intrinsics(doc: dict, where: str, size: list[int], limit: float) -> None:
    raw = doc.get("camera_matrix_px")
    if not isinstance(raw, list) or len(raw) != 3 or any(not isinstance(row, list) or len(row) != 3 for row in raw):
        raise ContractError(f"{where}: camera_matrix_px 必须是 3x3 数值矩阵，实际为 {raw!r}")
    k = [[_number(v, where, f"camera_matrix_px[{i}][{j}]") for j, v in enumerate(row)] for i, row in enumerate(raw)]
    fx, cx, fy, cy = k[0][0], k[0][2], k[1][1], k[1][2]
    if fx <= 0 or fy <= 0:
        raise ContractError(f"{where}: camera_matrix_px 的 fx={fx}、fy={fy} 必须为正")
    if k[0][1] != 0 or k[1][0] != 0 or k[2] != [0.0, 0.0, 1.0]:
        raise ContractError(f"{where}: camera_matrix_px 必须形如 [[fx,0,cx],[0,fy,cy],[0,0,1]]，实际 {k}")
    if not (0 <= cx <= size[0] and 0 <= cy <= size[1]):
        raise ContractError(f"{where}: 主点 ({cx}, {cy}) 不在图像 {size[0]}x{size[1]} 内")
    if doc.get("pixel_origin") != _PIXEL_ORIGIN:
        raise ContractError(f"{where}: pixel_origin={doc.get('pixel_origin')!r} 不被支持（契约只接受 {_PIXEL_ORIGIN}）")
    if doc.get("distortion_model") != "brown_conrady":
        raise ContractError(f"{where}: distortion_model={doc.get('distortion_model')!r} 不被支持（只接受 brown_conrady）")
    order = doc.get("distortion_order")
    if not isinstance(order, list) or not order or any(not isinstance(n, str) or not n for n in order) or len(set(order)) != len(order):
        raise ContractError(f"{where}: distortion_order 必须是非空、不重复的系数名数组，实际为 {order!r}")
    raw = doc.get("distortion_coefficients")
    if not isinstance(raw, list) or len(raw) != len(order):
        raise ContractError(f"{where}: distortion_coefficients 必须与 distortion_order 一一对应（{len(order)} 项），实际为 {raw!r}")
    coefficients = [_number(c, where, f"distortion_coefficients[{i}]") for i, c in enumerate(raw)]
    fixed = doc.get("fixed_zero")
    if not isinstance(fixed, list):
        raise ContractError(f"{where}: fixed_zero 必须是数组，实际为 {fixed!r}")
    for name in fixed:
        if name in order and coefficients[order.index(name)] != 0:
            raise ContractError(f"{where}: fixed_zero 声明 {name}=0，但系数为 {coefficients[order.index(name)]}")
        if name == "skew" and k[0][1] != 0:
            raise ContractError(f"{where}: fixed_zero 声明 skew=0，但 camera_matrix_px[0][1]={k[0][1]}")
    _text(doc.get("board_source"), where, "board_source")
    _number(doc.get("observability_ratio"), where, "observability_ratio", positive=True)
    _split_views(doc.get("views"), limit, where, plane_required=False)


def _validate_screen_extrinsics(doc: dict, where: str, limit: float, measurement: dict) -> None:
    transform = Transform.from_mapping(doc.get("T_C_D"), f"{where}: T_C_D")
    if (transform.from_frame, transform.to_frame) != ("D", "C"):
        raise ContractError(
            f"{where}: T_C_D 必须 from_frame=D、to_frame=C（P_C = R·P_D + t），实际 {transform.from_frame}->{transform.to_frame}"
        )
    r = transform.rotation
    for i in range(3):
        for j in range(3):
            if abs(sum(r[k][i] * r[k][j] for k in range(3)) - (1.0 if i == j else 0.0)) > _ORTHONORMAL_TOL:
                raise ContractError(f"{where}: T_C_D.rotation 不是正交矩阵（R^T·R ≠ I）")
    det = (
        r[0][0] * (r[1][1] * r[2][2] - r[1][2] * r[2][1])
        - r[0][1] * (r[1][0] * r[2][2] - r[1][2] * r[2][0])
        + r[0][2] * (r[1][0] * r[2][1] - r[1][1] * r[2][0])
    )
    if abs(det - 1.0) > _ORTHONORMAL_TOL:
        raise ContractError(f"{where}: T_C_D.rotation 行列式 {det:.6f} ≠ +1（不是右手旋转）")
    _text(doc.get("screen_axes"), where, "screen_axes")
    for axis in ("width_m", "height_m"):
        value = _number(doc.get(axis), where, axis, positive=True)
        measured = measurement["screen"]["effective_luminous"][axis]
        expected, tolerance = float(measured["value"]), float(measured["error_estimate_m"])
        if abs(value - expected) > tolerance:
            raise ContractError(
                f"{where}: {axis}={value} m 与实测输入 {expected}±{tolerance} m 不一致（几何解算所用屏幕尺寸与本档实测记录不同）"
            )
    _text(doc.get("display_measurement_source"), where, "display_measurement_source")
    _split_views(doc.get("views"), limit, where, plane_required=True)
    baseline = doc.get("independent_center_distance")
    if not isinstance(baseline, dict):
        raise ContractError(f"{where}: independent_center_distance 必须是对象 {{source, distance_m, tolerance_m}}")
    bw = f"{where}: independent_center_distance"
    _text(baseline.get("source"), bw, "source")
    distance = _number(baseline.get("distance_m"), bw, "distance_m", positive=True)
    tolerance = _number(baseline.get("tolerance_m"), bw, "tolerance_m", positive=True)
    error = _number(doc.get("center_distance_error_m"), where, "center_distance_error_m")
    if abs(error) > tolerance:
        raise ContractError(f"{where}: center_distance_error_m={error} 超过容差 {tolerance} m（独立距离核对未通过）")
    actual = abs(math.hypot(*transform.translation_m) - distance)
    if actual > tolerance or not math.isclose(actual, error, abs_tol=1e-12, rel_tol=1e-8):
        raise ContractError(f"{where}: T_C_D 平移模与独立 distance_m 的偏差 {actual} m，申报 {error} m，容差 {tolerance} m")


def _geometry_uncertainty(doc: dict, where: str) -> dict | None:
    """旧几何条目可缺少整项；新版逐参数记录复用解算器的单位与证据契约。"""
    from .calibration_geometry import read_parameter_uncertainty

    try:
        return read_parameter_uncertainty(doc)
    except ValueError as exc:
        raise ContractError(f"{where}: parameter_uncertainty 无效（{exc}）") from exc


def validate_geometry_doc(doc: Any, kind: str, where: str, package: SessionPackage, measurement: dict) -> dict:
    """按几何工具的真实输出结构核对一条几何条目：kind/来源/状态/配置绑定、图像分辨率、屏幕尺寸、fit+holdout。"""
    if kind not in GEOMETRY_FILES:
        raise ContractError(f"不支持的几何条目类型 {kind!r}（可选 {'/'.join(GEOMETRY_FILES)}）")
    if not isinstance(doc, dict):
        raise ContractError(f"{where}: 根节点必须是对象")
    check_schema_version(doc.get("schema_version"), where)
    declared = _text(doc.get("kind"), where, "kind")
    if declared != kind:
        raise ContractError(f"{where}: kind={declared!r} 与导入参数指定的 {kind!r} 不一致")
    item_provenance = check_enum(doc.get("provenance"), PROVENANCES, "provenance", where)
    if item_provenance != package.provenance:
        raise ContractError(
            f"{where}: provenance={item_provenance!r} 与会话 {package.provenance!r} 不一致（合成包与真实来源隔离，不得混合）"
        )
    bound = check_sha256(doc.get("device_config_hash"), "device_config_hash", where)
    device_hash = package.device["device_config_hash"]
    if bound != device_hash:
        raise ContractError(
            f"{where}: device_config_hash={bound} 与会话 {device_hash} 不一致（标定/配置不匹配）"
        )
    status = check_enum(doc.get("status"), ITEM_STATUSES, "status", where)
    expected = "synthetic" if item_provenance == "synthetic" else "preliminary"
    if status != expected:
        raise ContractError(
            f"{where}: status={status!r}；本工具只下发 {expected!r}"
            + (
                "（合成来源只能标 synthetic，不能标成真机）"
                if item_provenance == "synthetic"
                else "（validated 须经 PR-12 独立资格流程，不能由生成工具自动授予）"
            )
        )
    stream = package.device["camera"]["stream"]
    size = doc.get("image_size_px")
    if size != [stream["width_px"], stream["height_px"]]:
        raise ContractError(
            f"{where}: image_size_px={size!r} 与会话相机流 {stream['width_px']}x{stream['height_px']} 不一致"
            "（几何解算的图像分辨率与采集配置不同）"
        )
    limit = _number(doc.get("max_pose_rms_px"), where, "max_pose_rms_px", positive=True)
    if kind == KIND_CAMERA_INTRINSICS:
        _validate_camera_intrinsics(doc, where, size, limit)
    else:
        _validate_screen_extrinsics(doc, where, limit, measurement)
    _geometry_uncertainty(doc, where)
    return doc


def read_geometry_file(path: str | Path) -> bytes:
    """有界读取几何工具输出。build_profile 先验证 measurement，再核对几何正文。"""
    path = Path(path)
    try:
        with path.open("rb") as stream:
            return _read_bounded(stream, MAX_ENTRY_BYTES, str(path))
    except OSError as exc:
        raise ContractError(f"{path}: 无法读取几何条目（{exc}）") from exc


def geometry_summary(data: bytes) -> dict:
    """从几何条目提取报告用字段（逐视图 split 统计、K、T_C_D、独立距离核对）；缺失字段为 None，不补写。"""
    doc = json.loads(data.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ContractError("几何条目: 根节点必须是对象")
    views = doc.get("views") if isinstance(doc.get("views"), list) else []
    by_split: dict[str, list[dict]] = {s: [] for s in _SPLITS}
    for view in views:
        if not isinstance(view, dict) or view.get("split") not in _SPLITS:
            raise ContractError("几何条目: views[].split 必须是 fit 或 holdout")
        by_split[view["split"]].append(view)

    def worst(rows: list[dict]) -> float | None:
        values = [float(v["rms_px"]) for v in rows if isinstance(v.get("rms_px"), (int, float)) and not isinstance(v.get("rms_px"), bool)]
        return max(values) if values else None

    def numeric(value: Any) -> float | None:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None

    fit, holdout = by_split["fit"], by_split["holdout"]
    summary: dict[str, Any] = {
        "kind": doc.get("kind"),
        "status": doc.get("status"),
        "provenance": doc.get("provenance"),
        "device_config_hash": doc.get("device_config_hash"),
        "image_size_px": doc.get("image_size_px"),
        "max_pose_rms_px": doc.get("max_pose_rms_px"),
        "parameter_uncertainty": _geometry_uncertainty(doc, doc.get("kind") or "几何条目"),
        "views": {
            "fit_count": len(fit),
            "holdout_count": len(holdout),
            "max_rms_px_fit": worst(fit),
            "max_rms_px_holdout": worst(holdout),
            "holdout_pose_ids": [v.get("pose_id") for v in holdout],
            "holdout_sources": [v.get("source") for v in holdout],
        },
    }
    k = doc.get("camera_matrix_px")
    k = k if isinstance(k, list) and len(k) == 3 and all(isinstance(row, list) and len(row) == 3 for row in k) else None
    if doc.get("kind") == KIND_CAMERA_INTRINSICS:
        order, coefficients = doc.get("distortion_order"), doc.get("distortion_coefficients")
        summary["camera"] = {
            "fx": numeric(k[0][0]) if k else None,
            "fy": numeric(k[1][1]) if k else None,
            "cx": numeric(k[0][2]) if k else None,
            "cy": numeric(k[1][2]) if k else None,
            "distortion_model": doc.get("distortion_model"),
            "distortion_coefficients": dict(zip(order, coefficients)) if isinstance(order, list) and isinstance(coefficients, list) else None,
            "fixed_zero": doc.get("fixed_zero"),
            "board_source": doc.get("board_source"),
            "observability_ratio": numeric(doc.get("observability_ratio")),
        }
    elif doc.get("kind") == KIND_SCREEN_EXTRINSICS:
        t_cd = doc.get("T_C_D") if isinstance(doc.get("T_C_D"), dict) else {}
        translation = t_cd.get("translation_m")
        summary["screen"] = {
            "T_C_D": doc.get("T_C_D"),
            "rotation_uncertainty_convention": doc.get("rotation_uncertainty_convention"),
            "translation_norm_m": math.sqrt(sum(float(x) ** 2 for x in translation)) if isinstance(translation, list) and len(translation) == 3 and all(isinstance(x, (int, float)) for x in translation) else None,
            "screen_axes": doc.get("screen_axes"),
            "width_m": numeric(doc.get("width_m")),
            "height_m": numeric(doc.get("height_m")),
            "display_measurement_source": doc.get("display_measurement_source"),
            "independent_center_distance": doc.get("independent_center_distance"),
            "center_distance_error_m": numeric(doc.get("center_distance_error_m")),
        }
    return summary


# ---------------------------------------------------------------------------
# 标定档写出与核对
# ---------------------------------------------------------------------------


def write_profile_zip(path: str | Path, index: dict, files: dict[str, bytes]) -> Path:
    """写出经回读及摘要检查的标定 ZIP，保留原有只返回路径的调用方式。"""
    return write_profile_with_summary(path, index, files)[0]


def write_profile_with_summary(
    path: str | Path, index: dict, files: dict[str, bytes], *, device_config_hash: str | None = None
) -> tuple[Path, list[str]]:
    """写出自包含标定 ZIP（平铺 index.json + 条目；无目录条目，同输入字节级可复现）。

    先写同目录临时文件并回读自检，通过后才原子替换目标：任何异常都不会留下半写的目标文件，
    既有输出要么原样保留、要么被完整的新档案替换。
    """
    path = Path(path)
    listed = [item["file"] for item in index.get("items", [])]
    if not listed or sorted(listed) != sorted(files) or INDEX_NAME in files:
        raise ContractError("write_profile_zip: files 必须恰为 index.items 登记的条目文件（不含 index.json）")
    if path.is_dir():
        raise ContractError(f"{path}: 输出路径是目录，不能写入标定 ZIP")
    try:
        stamp = datetime.fromisoformat(str(index.get("created_utc")).replace("Z", "+00:00"))
        date_time = (stamp.year, stamp.month, stamp.day, stamp.hour, stamp.minute, stamp.second)
    except ValueError:
        date_time = (1980, 1, 1, 0, 0, 0)

    def _info(name: str) -> zipfile.ZipInfo:
        info = zipfile.ZipInfo(name, date_time=date_time)
        info.compress_type = zipfile.ZIP_STORED
        info.create_system = 0
        info.external_attr = 0o644 << 16
        return info

    payload = [(INDEX_NAME, _json_bytes(index))] + [(name, files[name]) for name in listed]
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    except OSError as exc:
        raise ContractError(f"{path}: 无法在目标目录创建临时文件（{exc}）") from exc
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            with zipfile.ZipFile(fh, "w") as zf:
                for name, data in payload:
                    zf.writestr(_info(name), data)
            fh.flush()
            os.fsync(fh.fileno())
        # 先从实际写出的临时 ZIP 核对绑定并生成摘要。无法解读分析结果时不得替换旧档。
        lines = summarize(open_profile(tmp, device_config_hash=device_config_hash))
        os.replace(tmp, path)
    except OSError as exc:
        raise ContractError(f"{path}: 写出标定档失败（{exc}）；既有输出未改动") from exc
    finally:
        if tmp.exists():
            tmp.unlink()
    return path, lines


def _read_bounded(stream, limit: int, where: str) -> bytes:
    """读取至多 limit 字节；超出即拒绝，不信任 ZIP 头部声明的大小。"""
    chunks, total = [], 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ContractError(f"{where}: 条目超过 {limit} 字节上限，已拒绝读取")
        chunks.append(chunk)
    return b"".join(chunks)


def read_archive(path: str | Path) -> dict[str, bytes]:
    """按安卓导入器的限制受限读取平铺 ZIP：先核对清单（条目数/目录/安全文件名/重名/声明大小），再有界读取。"""
    path = Path(path)
    where = str(path)
    entries: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ContractError(f"{where}: ZIP 条目数 {len(infos)} 超过上限 {MAX_ENTRIES}")
            declared_total = sum(i.file_size for i in infos)
            if declared_total > MAX_TOTAL_BYTES:
                raise ContractError(f"{where}: ZIP 声明总字节数 {declared_total} 超过上限 {MAX_TOTAL_BYTES}")
            total = 0
            for info in infos:
                name = info.filename
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ContractError(f"{where}: {name} 使用安卓不支持的压缩方法 {info.compress_type}")
                if info.is_dir():
                    raise ContractError(f"{where}: 不支持目录条目 {name!r}（标定 ZIP 必须平铺）")
                if not SAFE_FILE.fullmatch(info.orig_filename):
                    raise ContractError(
                        f"{where}: 条目 {name!r} 必须是根目录下的安全文件名（字母数字开头，仅含 [A-Za-z0-9._-]，无路径分隔、无 ..）"
                    )
                if name in entries:
                    raise ContractError(f"{where}: ZIP 内存在重名条目 {name}")
                if info.file_size > MAX_ENTRY_BYTES:
                    raise ContractError(f"{where}: {name} 声明 {info.file_size} 字节，超过单文件上限 {MAX_ENTRY_BYTES}")
                try:
                    with zf.open(info) as stream:
                        data = _read_bounded(stream, MAX_ENTRY_BYTES, f"{where}: {name}")
                except NotImplementedError as exc:
                    raise ContractError(f"{where}: {name} 使用了不支持的压缩方法") from exc
                except RuntimeError as exc:
                    raise ContractError(f"{where}: {name} 无法读取（{exc}）") from exc
                total += len(data)
                if total > MAX_TOTAL_BYTES:
                    raise ContractError(f"{where}: 解包总字节数超过上限 {MAX_TOTAL_BYTES}")
                entries[name] = data
    except zipfile.BadZipFile as exc:
        raise ContractError(f"{where}: 不是 ZIP 文件或已损坏（{exc}）") from exc
    except OSError as exc:
        raise ContractError(f"{where}: 无法读取（{exc}）") from exc
    return entries


def open_profile(path: str | Path, *, device_config_hash: str | None = None) -> dict:
    """打开并核对平铺标定 ZIP（PR-06 新档案与 1.0 旧版 calibration/ 内容同样适用）。

    与安卓 ``CalibrationProfileArchive``/``CalibrationProfile`` 同一规则：受限解包、索引符合
    calibration-index 1.0.0、条目在包内且为 JSON 对象、条目正文的 kind/status/provenance 若存在
    必须与索引登记一致、无未登记文件。核对本版分析的来源与尺度，返回索引、条目、状态与可确认的分析来源。
    """
    path = Path(path)
    where = str(path)
    entries = read_archive(path)
    if INDEX_NAME not in entries:
        raise ContractError(f"{where}: 缺少 {INDEX_NAME}")
    index = json_object(entries[INDEX_NAME], f"{where}/{INDEX_NAME}")
    iw = f"{where}/{INDEX_NAME}"
    check_schema_version(index.get("schema_version"), iw)
    check_enum(index.get("provenance"), PROVENANCES, "provenance", iw)
    check_identifier(index.get("calibration_id"), "calibration_id", iw)
    _text(index.get("created_utc"), iw, "created_utc")
    conditions = index.get("applicable_conditions")
    if not isinstance(conditions, dict):
        raise ContractError(f"{iw}: applicable_conditions 必须是对象")
    bound = check_sha256(conditions.get("device_config_hash"), "applicable_conditions.device_config_hash", iw)
    if device_config_hash is not None and bound != device_config_hash:
        raise ContractError(f"{iw}: device_config_hash={bound} 与给定 {device_config_hash} 不匹配，标定档不适用于该配置")
    if conditions.get("observed_camera") is not None:
        _validate_observed_camera(conditions["observed_camera"], iw)
    source = conditions.get("source_device")
    if source is not None and (not isinstance(source, dict)
                               or (source.get("device_id") is not None and not isinstance(source["device_id"], str))):
        raise ContractError(f"{iw}: source_device 必须是对象，device_id 应为字符串")
    if "missing_kinds" in conditions and (not isinstance(conditions["missing_kinds"], list)
            or any(not isinstance(k, str) for k in conditions["missing_kinds"])):
        raise ContractError(f"{iw}: missing_kinds 必须是字符串数组")
    if conditions.get("notes") is not None and not isinstance(conditions["notes"], str):
        raise ContractError(f"{iw}: notes 必须是字符串")
    statuses, origin = inspect_items(index, entries, where)
    return {"index": index, "entries": entries, "statuses": statuses, "analysis_origin": origin,
            "checked_config": device_config_hash is not None}


def android_importability(profile: dict) -> tuple[bool, str]:
    """安卓导入器（CalibrationProfile）的适用性：只接受 provenance=device 且条目全部 preliminary。"""
    if profile["index"]["provenance"] != "device":
        return False, "安卓不可导入：provenance=synthetic，合成档案仅用于契约回归，不能套用到真机"
    not_preliminary = sorted(kind for kind, status in profile["statuses"].items() if status != "preliminary")
    if not_preliminary:
        return False, (
            f"安卓不可导入：条目 {not_preliminary} 的 status 不是 preliminary（synthetic 不能套用真机；validated 由 PR-12 授予，不由导入授予）"
        )
    source = profile["index"]["applicable_conditions"].get("source_device") or {}
    android = source.get("android")
    sdk = android.get("sdk_int") if isinstance(android, dict) else None
    if (source.get("device_id") or "").strip() and type(sdk) in (int, float):
        if not -(2**31) <= sdk < 2**31 or int(sdk) != sdk:
            return False, "安卓不可导入：source_device.android.sdk_int 不是有效的整数版本，请核对源设备后重新导出"
    return True, "安卓可导入：provenance=device 且全部条目 preliminary（仅诊断与布局检查，不授予定量资格）"


def _fmt(value: Any, spec: str = ".4g") -> str:
    return "未知" if value is None else format(value, spec)


def _item_lines(item: dict, data: bytes) -> list[str]:
    kind = item["kind"]
    doc = json_object(data, item["file"])
    if kind == "gray_response" and "roi" in doc and "distinct_levels" in doc:
        g = doc.get("gamma_fit")
        fit = f"γ={g['gamma']:.3f}（rms {g['rms_residual_y']:.2f} Y）" if g is not None else "γ 未拟合"
        black, white = doc.get("black_level_y"), doc.get("white_level_y")
        ends = f"黑 {black:.1f} / 白 {white:.1f} Y" if black is not None and white is not None else "黑/白端点缺失"
        roi = doc["roi"]
        if g is not None:
            guidance = "已按档中 γ 和灰阶均值核对系数及同批残差，未搜索最优 γ。请用独立留出帧验证，勿据此判定定量精度。"
        elif doc["distinct_levels"] < MIN_GAMMA_LEVELS or black is None or white is None:
            guidance = (f"若要拟合 γ，先找回含黑、白且至少 {MIN_GAMMA_LEVELS} 级的记录。"
                        "缺少此类帧时用 H05 标定配方采集，仅检查数据包无需重采。")
        elif white <= black:
            guidance = "白端不高于黑端。先在原包检查图案、遮挡和取样区域，再决定是否调曝光重采。"
        else:
            guidance = ("请对照原包复核固定亮度、曝光模式、逐帧曝光和 ISO。"
                        "若缺少固定条件的证据，保留诊断统计，勿用作响应曲线。")
        return [
            f"灰阶响应: {doc['distinct_levels']} 级 {doc.get('levels')}，{ends}，{fit}，"
            f"ROI [{roi.get('x0')},{roi.get('x1')})×[{roi.get('y0')},{roi.get('y1')})（{roi.get('source', '').split('：')[0]}）",
            guidance,
        ]
    if kind == "display_exposure_timing" and "display_stable_during_exposure" in doc:
        exp = doc.get("exposure_time_ns")
        exp_text = f"曝光 {exp['min']/1e6:.2f}–{exp['max']/1e6:.2f} ms" if exp else "曝光时间未知"
        wait = doc.get("callback_wait_ns")
        wait_text = f"回调域等待最小 {wait['min']/1e6:.1f} ms" if wait else "无回调等待记录"
        clock = ("档内声明时钟域映射已验证，方法 " + doc["clock_domain_method"] + "（未独立复核）"
                 if doc.get("clock_domain_relation_verified") else "时钟域映射未验证")
        frames = [frame for attempt in doc["attempts"] for frame in attempt["frames"]]
        missing = sum(f["exposure_time_ns"] is None for f in frames)
        lines = [
            f"时序: {exp_text}，{wait_text}，{clock}，"
            f"曝光窗口内屏幕稳定: {doc.get('display_stable_during_exposure')}"
        ]
        if missing:
            lines.append(f"共 {len(frames)} 帧，有 {missing} 帧曝光未知。已知范围无法代表全部帧，请复核原始采集记录。")
        if doc["callback_wait_meets_recipe_min_gap"] is False:
            lines.append("回调等待未满足配方要求。请核对等待策略和逐帧时序，不能由此推断屏幕稳定。")
        if doc["exposure_after_request_submit"] is False:
            lines.append("档内有曝光早于请求提交的记录。请先核对时钟映射和对应帧，不要据此判断同步。")
        if wait and wait["min"] < 0:
            lines.append(f"回调等待最小值为 {wait['min']} ns，存在负间隔。请核对逐帧回调顺序和时钟来源。")
        return lines
    if kind == "screen_mapping" and "m_per_px_x" in doc:
        lines = [
            f"屏幕映射: {doc['effective_luminous_width_m']['value']:.4f} m × {doc['effective_luminous_height_m']['value']:.4f} m / "
            f"{doc['surface_width_px']}×{doc['surface_height_px']} px → {doc['m_per_px_x']*1e6:.1f} × {doc['m_per_px_y']*1e6:.1f} µm/px"
            f"（±{doc['uncertainty_m_per_px_x']*1e6:.2f} / ±{doc['uncertainty_m_per_px_y']*1e6:.2f}）"
        ]
        if doc.get("rotation_at_capture_deg") is not None:
            lines.append(f"          采集方向 {doc['rotation_at_capture_deg']}°，自然方向 {doc.get('natural_orientation')}")
        return lines
    if kind in GEOMETRY_FILES:
        g = geometry_summary(data)
        views = g["views"]
        if g["image_size_px"] is None or views["fit_count"] + views["holdout_count"] == 0:
            return [f"几何条目 {kind}: status={g['status']}，无 image_size_px/views 字段（非几何工具输出，旧版条目），参数不确定度未知"]
        w, h = g["image_size_px"]
        line = (
            f"几何条目 {kind}: status={g['status']}，图像 {w}×{h} px，视图 fit {views['fit_count']} / holdout {views['holdout_count']}，"
            f"留出最大 RMS {_fmt(views['max_rms_px_holdout'], '.4f')} px（上限 {_fmt(g['max_pose_rms_px'])}）"
        )
        if "camera" in g:
            c = g["camera"]
            line += (
                f"，K fx={_fmt(c['fx'], '.1f')} fy={_fmt(c['fy'], '.1f')} cx={_fmt(c['cx'], '.1f')} cy={_fmt(c['cy'], '.1f')} px，"
                f"{c['distortion_model']} {c['distortion_coefficients']}，observability_ratio={_fmt(c['observability_ratio'], '.3g')}"
            )
        if "screen" in g:
            s = g["screen"]
            line += (
                f"，T_C_D D→C 平移模 {_fmt(s['translation_norm_m'], '.4f')} m，屏幕 {_fmt(s['width_m'])}×{_fmt(s['height_m'])} m"
                f"（{s['display_measurement_source']}），独立距离偏差 {_fmt(s['center_distance_error_m'], '.2g')} m"
            )
        uncertainty = g["parameter_uncertainty"]
        if uncertainty is None:
            return [line, "          参数不确定度未知（旧几何条目未记录）"]
        reported = [f"{name}={e['value']:g} {e['unit']} ({e['basis']})" for name, e in uncertainty.items() if e["status"] == "reported"]
        unknown = [name for name, e in uncertainty.items() if e["status"] == "unknown"]
        return [line, f"          参数不确定度：已报告 {', '.join(reported) or '无'}；未知 {', '.join(unknown) or '无'}"]
    return [f"{kind}: 非 PC 分析条目（status={doc.get('status')}），无 PR-06 分析字段"]


def summarize(profile: dict) -> list[str]:
    """生成供 CLI 打印的中文摘要行。"""
    index = profile["index"]
    entries = profile["entries"]
    conditions = index["applicable_conditions"]
    lines = [
        f"calibration_id={index['calibration_id']}  provenance={index['provenance']}  created_utc={index['created_utc']}",
        "device_config_hash=" + conditions["device_config_hash"],
        ("与本次提供的设备配置一致。仍需核实设备身份和实际拍摄条件。"
         if profile.get("checked_config") else
         "未提供目标配置。要核对使用条件，请从目标会话的 validate 结果取值，重开时加 --device-config-hash。"),
        "条目: " + ", ".join(f"{it['kind']}={it['status']}" for it in index["items"]),
    ]
    missing = [kind for kind in ALL_KINDS if kind not in profile["statuses"]]
    origin = profile.get("analysis_origin")
    if "missing_kinds" not in conditions:
        lines.append("缺项: 索引未声明 missing_kinds（1.0 旧版索引）")
    if origin:
        lines.append(f"三项分析来自会话 {origin['session_id']}，记录人 {origin['operator']}。只核对档内记录，未重读源帧。")
        lines.append("已按档内逐帧记录核对灰阶均值与时序。未重做拟合，未验证时钟或屏幕稳定性。")
    else:
        lines.append("未识别本版三项分析，来源未核对。使用前请找回原会话与测量记录。")
    lines.append("按已登记的五类条目核对，缺项: " + (", ".join(missing) + "（不能用于定量采集）" if missing else "无"))
    if missing:
        lines.append("下一步请按缺项找回对应原件或补齐测量与独立验证，再重新生成档案。")
    else:
        lines.append("条目齐全只表示文件已登记。请对照独立的几何和时序验证记录。")
    lines.append("本工具仅诊断。档案中的声明不能代替设备资格验证，无法证明真实镜面的定量精度。")
    if isinstance(conditions.get("observed_camera"), dict):
        lines.extend(observed_camera_lines(conditions["observed_camera"]))
    else:
        lines.append("旧档未记录 observed_camera，需复核焦点、裁切与畸变校正")
    source = conditions.get("source_device") or {}
    lines.append(f"源设备 device_id={source.get('device_id') or '旧档未记录'}，型号 {source.get('model') or '未知'}")
    if index["provenance"] == "device":
        lines.append("导入前须人工确认同一台实物设备，并复核系统版本、亮度、曝光与几何条件")
    for item in index["items"]:
        if not origin and item["kind"] in ANALYZED_FILES:
            lines.append(f"{item['kind']}: 旧版或外部记录，无 PR-06 分析字段组合可供核对，仅列登记状态。")
            continue
        try:
            lines.extend(_item_lines(item, entries[item["file"]]))
        except ContractError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            raise ContractError(f"{item['file']}: 分析摘要字段缺失或类型错误（{exc}）") from exc
    if conditions.get("notes"):
        lines.append("备注: " + conditions["notes"])
    lines.append(android_importability(profile)[1])
    return lines
