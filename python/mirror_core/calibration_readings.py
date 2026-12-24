"""用标定档内的逐帧记录核对摘要。未重读图像，未重新拟合 γ 或测量时钟。"""

import math
import re
from statistics import fmean, median

from .contracts import ContractError, check_ns_timestamp, check_number, check_positive_int, check_timestamp_source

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


def _check_sources(doc, actual, where):
    claimed = doc.get("timestamp_sources")
    if (not isinstance(claimed, list) or not all(isinstance(s, str) for s in claimed)
            or sorted(claimed) != sorted(actual)):
        raise ContractError(f"{where}: timestamp_sources 与逐帧来源不符或重复")


def _check_intervals(entry, stamps, sources, where):
    # 各时钟源间不计算间隔。与生成器保持同一套中位数定义和整数精度。
    intervals = [b - a for a, b in zip(stamps, stamps[1:])] if len(sources) == 1 else []
    _check_range(entry, "frame_interval_ns", intervals, where)
    if intervals:
        given = entry["frame_interval_ns"].get("median")
        try:
            expected = median(intervals)
        except OverflowError as exc:
            raise ContractError(f"{where}: frame_interval_ns 中位数超出范围") from exc
        if type(given) not in (int, float) or given != expected:
            raise ContractError(f"{where}: frame_interval_ns.median 与逐帧间隔不符")


def _check_conclusions(timing, where, count, durations, after):
    wait = _object(timing.get("recipe_wait_strategy"), f"{where}: recipe_wait_strategy")
    gap = wait.get("min_gap_ns")
    minimum = None
    if gap is not None:
        if not isinstance(gap, str) or not re.fullmatch(r"[0-9]+", gap):
            raise ContractError(f"{where}: recipe_wait_strategy.min_gap_ns 须是有效纳秒字符串")
        try:
            minimum = int(gap)
        except ValueError as exc:
            raise ContractError(f"{where}: recipe_wait_strategy.min_gap_ns 须是有效纳秒字符串") from exc
    if "exposure_known" in timing and timing["exposure_known"] is not (len(durations["exposure_time_ns"]) == count):
        raise ContractError(f"{where}: exposure_known 与逐帧曝光记录不符")
    waits = durations["callback_wait_ns"]
    meets = None
    if minimum is not None and waits:
        if min(waits) < minimum:
            meets = False
        elif len(waits) == count:
            meets = True
    # 已有反例优先。无反例但证据不足时保留未知。
    expected_after = False if False in after else True if len(after) == count else None
    for key, expected in (("callback_wait_meets_recipe_min_gap", meets),
                          ("exposure_after_request_submit", expected_after)):
        if timing.get(key, ...) is not expected:
            raise ContractError(f"{where}: {key} 与逐帧记录不符，不能以缺失推断满足要求")


def _timing_frames(where, timing):
    verified = timing.get("clock_domain_relation_verified")
    if type(verified) is not bool:
        raise ContractError(f"{where}: clock_domain_relation_verified 必须是布尔值")
    confirmed = timing.get("clock_domain_method") is not None
    if verified or confirmed:
        _text(timing, "clock_domain_method", where)
    attempts = timing.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise ContractError(f"{where}: attempts 必须是非空数组")
    seen, sources, patterns = set(), set(), {}
    durations = {"exposure_time_ns": [], "callback_wait_ns": []}
    after = []
    for i, entry in enumerate(attempts):
        at = f"{where}: attempts[{i}]"
        name = _text(_object(entry, at), "attempt", at)
        if name in seen:
            raise ContractError(f"{at}.attempt 重复")
        seen.add(name)
        local_sources, stamps, waits = set(), [], []
        for frame, path in _frames(entry, at):
            index = _index(frame, "frame_index", path)
            if index != len(stamps):
                raise ContractError(f"{path}: frame_index 必须从 0 连续递增")
            value = check_ns_timestamp(frame.get("sensor_timestamp_ns"), "sensor_timestamp_ns", path)
            try:
                stamp = int(value)
            except ValueError as exc:
                raise ContractError(f"{path}: sensor_timestamp_ns 超出本机整数范围") from exc
            if stamps and stamp <= stamps[-1]:
                raise ContractError(f"{path}: sensor_timestamp_ns 须在本次尝试内非负且严格递增")
            stamps.append(stamp)
            source = check_timestamp_source(frame.get("timestamp_source"), "timestamp_source", path)
            local_sources.add(source)
            exposure = _duration(frame, "exposure_time_ns", path)
            if exposure is not None:
                durations["exposure_time_ns"].append(exposure)
            wait = _duration(frame, "callback_wait_ns", path)
            if wait is not None:
                waits.append(wait)
            flag = frame.get("exposure_after_request_submit", ...)
            if flag is not None:
                if type(flag) is not bool or not confirmed or source != "REALTIME":
                    raise ContractError(f"{path}: exposure_after_request_submit 与时钟记录不符")
                after.append(flag)
            elif confirmed and source == "REALTIME" and wait is not None:
                raise ContractError(f"{path}: 已有提交与时钟依据却缺少 exposure_after_request_submit")
            patterns[name, index] = _text(frame, "pattern_id", path), exposure
        _check_sources(entry, local_sources, at)
        _check_range(entry, "callback_wait_ns", waits, at)
        _check_intervals(entry, stamps, local_sources, at)
        sources.update(local_sources)
        durations["callback_wait_ns"].extend(waits)
    if _index(timing, "frames_total", where) != len(patterns):
        raise ContractError(f"{where}: frames_total 与逐帧记录不符")
    _check_sources(timing, sources, where)
    if verified != (confirmed and sources == {"REALTIME"}):
        raise ContractError(f"{where}: clock_domain_relation_verified 与时钟来源及验证方法不符")
    for key, values in durations.items():
        _check_range(timing, key, values, where)
    _check_conclusions(timing, where, len(patterns), durations, after)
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


def _point_mean(point, where, pixels, patterns, exposures):
    values = []
    for frame, path in _frames(point, where):
        ref = _text(frame, "attempt", path), _index(frame, "frame_index", path)
        pattern, exposure = patterns.pop(ref, (None, None))
        exposures.add(exposure)
        if pattern != _text(frame, "pattern_id", path):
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


def _check_fit(fit, where, means, exposures):
    conditions = _object(fit.get("conditions"), f"{where}.conditions")
    if conditions.get("camera_mode") not in ("manual", "ae_lock"):
        raise ContractError(f"{where}.conditions.camera_mode 不能确认固定曝光")
    check_positive_int(conditions.get("sensitivity_iso"), "conditions.sensitivity_iso", where)
    check_number(conditions.get("brightness"), "conditions.brightness", where, minimum=0)
    exposure = _duration(conditions, "exposure_time_ns", f"{where}.conditions")
    if not exposure or exposures != {exposure}:
        raise ContractError(f"{where}.conditions.exposure_time_ns 与灰阶引用帧不符或未全部记录")
    levels = list(means)
    if fit.get("levels_used") != levels or any(type(v) is not int for v in fit["levels_used"]):
        raise ContractError(f"{where}: levels_used 与 levels 不符")
    gamma = check_number(fit.get("gamma"), "gamma", where)
    if not .3 <= gamma <= 3 or abs(gamma * 200 - round(gamma * 200)) > 1e-9:
        raise ContractError(f"{where}: gamma 应在 0.3–3 的 0.005 步进网格内")
    # 只在报告的 γ 处复核截距、斜率与残差，不搜索最优 γ，不认定图像或设备状态真实。
    xs, ys = [(level / 255) ** gamma for level in levels], list(means.values())
    mx, my = fmean(xs), fmean(ys)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
    a = my - b * mx
    rms = fmean((y - (a + b * x)) ** 2 for x, y in zip(xs, ys)) ** .5
    for key, expected in (("a", a), ("b", b), ("rms_residual_y", rms)):
        value = check_number(fit.get(key), key, where)
        if abs(value - expected) > 1e-8 or (key == "rms_residual_y" and value < 0):
            raise ContractError(f"{where}: {key} 与所列灰阶均值和 gamma 不符，请对照原会话复算")


def check_readings(gray_entry, timing_entry):
    """时序覆盖所有帧，灰阶只引用其中的纯色帧。按采集轮次与帧号唯一匹配。"""
    patterns = _timing_frames(*timing_entry)
    where, gray = gray_entry
    pixels = _pixels(gray.get("roi"), f"{where}: roi")
    levels, points = gray.get("levels"), gray.get("points")
    if (not isinstance(levels, list) or not levels or not isinstance(points, list)
            or len(points) != len(levels) or _index(gray, "distinct_levels", where) != len(levels)):
        raise ContractError(f"{where}: distinct_levels、levels 与 points 需非空且数量一致")
    means, exposures = {}, set()
    for i, (level, point) in enumerate(zip(levels, points)):
        path = f"{where}: points[{i}]"
        _object(point, path)
        if (type(level) is not int or not 0 <= level <= 255 or (i and level <= levels[i - 1])
                or _index(point, "level", path) != level):
            raise ContractError(f"{path}: level 与 levels 应一致且在 0–255 内严格递增")
        means[level] = _point_mean(point, path, pixels, patterns, exposures)
    contrast = means[255] - means[0] if 0 in means and 255 in means else None
    _check_mean(gray, "black_level_y", means.get(0), where)
    _check_mean(gray, "white_level_y", means.get(255), where)
    _check_mean(gray, "contrast_y", contrast, where)
    if gray.get("gamma_fit") is not None:
        path = f"{where}: gamma_fit"
        fit = _object(gray["gamma_fit"], path)
        if len(levels) < MIN_GAMMA_LEVELS or contrast is None or contrast <= 0:
            raise ContractError(f"{path} 需要至少 {MIN_GAMMA_LEVELS} 级且白端高于黑端")
        _check_fit(fit, path, means, exposures)
