"""用标定档内的逐帧记录核对摘要。未重读图像，未重新拟合 γ 或测量时钟。"""

import math
import re
from statistics import fmean

from .contracts import ContractError, check_number, check_timestamp_source

MIN_GAMMA_LEVELS = 6
MIN_ROI_SIDE_PX = 8


def _object(value, where):
    if not isinstance(value, dict):
        raise ContractError(f"{where} 必须是对象")
    return value


def _text(obj, key, where):
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{where}: {key} 必须是非空字符串")
    return value


def _index(obj, key, where):
    value = obj.get(key)
    if type(value) is not int or not 0 <= value <= 2147483647:
        raise ContractError(f"{where}: {key} 必须是非负的 32 位整数")
    return value


def _frames(record, where):
    frames = record.get("frames")
    if not isinstance(frames, list) or not frames or len(frames) != _index(record, "n_frames", where):
        raise ContractError(f"{where}: n_frames 与非空 frames 数量不符")
    for i, frame in enumerate(frames):
        path = f"{where}.frames[{i}]"
        yield _object(frame, path), path


def _duration(frame, key, where):
    value = frame.get(key, ...)
    if value is None:
        return None
    if (not isinstance(value, str) or not re.fullmatch(r"0|-?[1-9][0-9]*", value)
            or (key == "exposure_time_ns" and value.startswith("-")) or not math.isfinite(float(value))):
        raise ContractError(f"{where}: {key} 须为可换算为毫秒的十进制纳秒字符串或 null")
    return int(value)


def _check_range(record, key, durations, where):
    given = record.get(key, ...)
    if not durations:
        if given is not None:
            raise ContractError(f"{where}: {key} 逐帧均未知，汇总须为 null")
        return
    bounds = _object(given, f"{where}: {key}")
    for field, value in (("min", min(durations)), ("max", max(durations))):
        if type(bounds.get(field)) is not int or bounds[field] != value:
            raise ContractError(f"{where}: {key}.{field} 与逐帧时长不符，需核对原始时序")


def _timing_frames(where, timing):
    verified = timing.get("clock_domain_relation_verified")
    if type(verified) is not bool:
        raise ContractError(f"{where}: clock_domain_relation_verified 必须是布尔值")
    if verified:
        _text(timing, "clock_domain_method", where)
    attempts = timing.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise ContractError(f"{where}: attempts 必须是非空数组")
    seen, sources, patterns = set(), set(), {}
    durations = {"exposure_time_ns": [], "callback_wait_ns": []}
    for i, entry in enumerate(attempts):
        at = f"{where}: attempts[{i}]"
        name = _text(_object(entry, at), "attempt", at)
        if name in seen:
            raise ContractError(f"{at}.attempt 重复")
        seen.add(name)
        for frame, path in _frames(entry, at):
            ref = name, _index(frame, "frame_index", path)
            if ref in patterns:
                raise ContractError(f"{path}: frame_index 在本次 attempt 内重复")
            patterns[ref] = _text(frame, "pattern_id", path)
            source = check_timestamp_source(frame.get("timestamp_source"), "timestamp_source", path)
            if verified and source != "REALTIME":
                raise ContractError(f"{path}: timestamp_source 非 REALTIME，不能声明时钟域映射已验证")
            sources.add(source)
            for key, values in durations.items():
                ns = _duration(frame, key, path)
                if ns is not None:
                    values.append(ns)
    if _index(timing, "frames_total", where) != len(patterns):
        raise ContractError(f"{where}: frames_total 与逐帧记录不符")
    claimed = timing.get("timestamp_sources")
    if (not isinstance(claimed, list) or not all(isinstance(s, str) for s in claimed)
            or sorted(claimed) != sorted(sources)):
        raise ContractError(f"{where}: timestamp_sources 与逐帧来源不符或重复")
    for key, values in durations.items():
        _check_range(timing, key, values, where)
    return patterns


def _pixels(roi, where):
    _text(_object(roi, where), "source", where)
    for axis, field in (("x", "width_px"), ("y", "height_px")):
        size = _index(roi, axis + "1", where) - _index(roi, axis + "0", where)
        if size < MIN_ROI_SIDE_PX or size != _index(roi, field, where):
            raise ContractError(f"{where}: {axis} 坐标与 {field} 不符或不足 {MIN_ROI_SIDE_PX} 像素")
    return roi["width_px"] * roi["height_px"]


def _check_mean(record, key, expected, where):
    if expected is None:
        if record.get(key, ...) is not None:
            raise ContractError(f"{where}: 缺少对应灰阶，{key} 须为 null")
    elif abs(check_number(record.get(key), key, where) - expected) > 1e-9:
        raise ContractError(f"{where}: {key} 与逐帧均值不符")


def _point_mean(point, where, pixels, patterns):
    values = []
    for frame, path in _frames(point, where):
        ref = _text(frame, "attempt", path), _index(frame, "frame_index", path)
        if patterns.pop(ref, None) != _text(frame, "pattern_id", path):
            raise ContractError(f"{path}: attempt、frame_index 和 pattern_id 在时序中无匹配或重复引用")
        if type(frame.get("n_pixels")) is not int or frame["n_pixels"] != pixels:
            raise ContractError(f"{path}: n_pixels 与 roi 面积不符")
        mean = check_number(frame.get("mean_y"), "mean_y", path)
        if not 0 <= mean <= 255:
            raise ContractError(f"{path}: mean_y 必须在 0–255 之间")
        values.append(mean)
    value = fmean(values)
    _check_mean(point, "mean_y", value, where)
    return value


def check_readings(gray_entry, timing_entry):
    """时序覆盖所有帧，灰阶只引用其中的纯色帧。按采集轮次与帧号唯一匹配。"""
    patterns = _timing_frames(*timing_entry)
    where, gray = gray_entry
    pixels = _pixels(gray.get("roi"), f"{where}: roi")
    levels, points = gray.get("levels"), gray.get("points")
    if (not isinstance(levels, list) or not levels or not isinstance(points, list)
            or len(points) != len(levels) or _index(gray, "distinct_levels", where) != len(levels)):
        raise ContractError(f"{where}: distinct_levels、levels 与 points 需非空且数量一致")
    means = {}
    for i, (level, point) in enumerate(zip(levels, points)):
        path = f"{where}: points[{i}]"
        _object(point, path)
        if (type(level) is not int or not 0 <= level <= 255 or (i and level <= levels[i - 1])
                or _index(point, "level", path) != level):
            raise ContractError(f"{path}: level 与 levels 应一致且在 0–255 内严格递增")
        means[level] = _point_mean(point, path, pixels, patterns)
    contrast = means[255] - means[0] if 0 in means and 255 in means else None
    _check_mean(gray, "black_level_y", means.get(0), where)
    _check_mean(gray, "white_level_y", means.get(255), where)
    _check_mean(gray, "contrast_y", contrast, where)
    if gray.get("gamma_fit") is not None:
        path = f"{where}: gamma_fit"
        fit = _object(gray["gamma_fit"], path)
        if len(levels) < MIN_GAMMA_LEVELS or contrast is None or contrast <= 0:
            raise ContractError(f"{path} 需要至少 {MIN_GAMMA_LEVELS} 级且白端高于黑端")
        if not .3 <= check_number(fit.get("gamma"), "gamma", path) <= 3:
            raise ContractError(f"{path}: gamma 应在 0.3–3 之间")
        if check_number(fit.get("rms_residual_y"), "rms_residual_y", path) < 0:
            raise ContractError(f"{path}: rms_residual_y 不能为负")
        if fit.get("levels_used") != levels or any(type(v) is not int for v in fit["levels_used"]):
            raise ContractError(f"{path}: levels_used 与 levels 不符")
