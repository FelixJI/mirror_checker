"""用标定档内的逐帧记录核对摘要。未重读图像，未重新拟合 γ 或测量时钟。"""

import math
import re
from statistics import fmean, median, pstdev

from .contracts import (
    ContractError, check_ns_timestamp, check_number, check_positive_int, check_timestamp_source, is_pattern_id,
)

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
    if "timeout_ns" in wait:
        check_ns_timestamp(wait["timeout_ns"], "recipe_wait_strategy.timeout_ns", where)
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
    repeats = check_positive_int(timing.get("repeats"), "repeats", where)
    cycle = None
    seen, sources, patterns = set(), set(), {}
    durations = {"exposure_time_ns": [], "callback_wait_ns": []}
    after = []
    for i, entry in enumerate(attempts):
        at = f"{where}: attempts[{i}]"
        name = _text(_object(entry, at), "attempt", at)
        if name in seen:
            raise ContractError(f"{at}.attempt 重复")
        seen.add(name)
        if entry.get("capture_status") != "complete":
            raise ContractError(f"{at}: 标定档只接受 capture_status=complete 的完整尝试")
        sequence = []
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
                # submit = post + wait，post 非负。没有原始回调只能核对此下界。
                if flag and wait is not None and stamp < wait:
                    raise ContractError(f"{path}: exposure_after_request_submit 与等待和传感器时间戳矛盾")
                after.append(flag)
            elif confirmed and source == "REALTIME" and wait is not None:
                raise ContractError(f"{path}: 已有提交与时钟依据却缺少 exposure_after_request_submit")
            if frame.get("frame_duration_ns") is not None:
                check_ns_timestamp(frame["frame_duration_ns"], "frame_duration_ns", path)
            pattern = _text(frame, "pattern_id", path)
            if not is_pattern_id(pattern):
                raise ContractError(f"{path}: pattern_id 不符合配方图案编号")
            sequence.append(pattern)
            patterns[name, index] = pattern, exposure
        if cycle is None:
            cycle = sequence[:len(sequence) // repeats]
        if (not cycle or len(set(cycle)) != len(cycle) or len(cycle) * repeats != len(sequence)
                or any(p != cycle[j % len(cycle)] for j, p in enumerate(sequence))):
            raise ContractError(f"{at}: 图案序列与 repeats 或其他轮次不符，请核对完整配方和原始帧")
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


def center_half_bounds(width, height):
    return width // 4, width - width // 4, height // 4, height - height // 4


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


def _point_mean(point, where, pixels, patterns, exposures, used_levels):
    values = []
    for frame, path in _frames(point, where):
        ref = _text(frame, "attempt", path), _index(frame, "frame_index", path)
        pattern, exposure = patterns.pop(ref, (None, None))
        exposures.add(exposure)
        if pattern != _text(frame, "pattern_id", path):
            raise ContractError(f"{path}: attempt、frame_index 和 pattern_id 在时序中无匹配或重复引用")
        if used_levels.setdefault(pattern, point["level"]) != point["level"]:
            raise ContractError(f"{path}: 同一 pattern_id 不可对应不同灰阶")
        if type(frame.get("n_pixels")) is not int or frame["n_pixels"] != pixels:
            raise ContractError(f"{path}: n_pixels 与 roi 面积不符")
        mean = check_number(frame.get("mean_y"), "mean_y", path)
        if not 0 <= mean <= 255:
            raise ContractError(f"{path}: mean_y 必须在 0–255 之间")
        values.append(mean)
    value = fmean(values)
    _check_mean(point, "mean_y", value, where)
    return value


_STATS_EPS = 1e-8


def _within(value, lo, hi, where):
    number = check_number(value, "灰度统计", where)
    if not lo <= number <= hi + _STATS_EPS:
        raise ContractError(f"{where} 超出可用范围 [{lo:g}, {hi:g}]")
    return number


def _match(record, key, expected, where):
    if key not in record:
        return
    if expected is None:
        if record[key] is not None:
            raise ContractError(f"{where}: {key} 缺乏重复测量依据，须为 null")
    elif abs(check_number(record[key], key, where) - expected) > _STATS_EPS:
        raise ContractError(f"{where}: {key} 与所列灰度统计不符")


def _bounds(record, where):
    lo, hi = record.get("min_y", 0), record.get("max_y", 255)
    if type(lo) is not int or type(hi) is not int or not 0 <= lo <= record["mean_y"] <= hi <= 255:
        raise ContractError(f"{where}: 应满足 0 ≤ min_y ≤ mean_y ≤ max_y ≤ 255")
    if "min_y" in record and "max_y" in record and lo != hi and record["mean_y"] in (lo, hi):
        raise ContractError(f"{where}: min_y 和 max_y 不同，mean_y 应在两者之间")
    return lo, hi


def _frame_stats(frame, roi, where):
    lo, hi = _bounds(frame, where)
    span = hi - lo
    mean = frame["mean_y"]
    if "std_y" in frame:
        std = _within(frame["std_y"], 0, span / 2, f"{where}.std_y")
        if std**2 > (mean - lo) * (hi - mean) + _STATS_EPS:
            raise ContractError(f"{where}: std_y 与极值和均值不符")
    clipped = 0.0
    for key, extreme, endpoint in (("zero_fraction", "min_y", 0), ("full_scale_fraction", "max_y", 255)):
        if key in frame:
            fraction = _within(frame[key], 0, 1, f"{where}.{key}")
            if extreme in frame and (fraction > 0) != (frame[extreme] == endpoint):
                raise ContractError(f"{where}: {key} 与 {extreme} 不符")
            n = frame["n_pixels"]
            limit = mean / 255 if endpoint else 1 - mean / 255
            if (abs(fraction - round(fraction * n) / n) > _STATS_EPS or fraction > limit + _STATS_EPS
                    or (mean == endpoint and abs(fraction - 1) > _STATS_EPS)):
                raise ContractError(f"{where}: {key} 与像素数或均值不符")
            clipped += fraction
    if clipped > 1 + _STATS_EPS:
        raise ContractError(f"{where}: 黑白截止比例之和超过 1")

    for key in ("max_block_spread_y", "row_mean_range_y", "max_adjacent_row_jump_y"):
        if key in frame:
            high = frame.get("row_mean_range_y", span) if key == "max_adjacent_row_jump_y" else span
            _within(frame[key], 0, high, f"{where}.{key}")
    row_range = frame.get("row_mean_range_y")
    jump = frame.get("max_adjacent_row_jump_y")
    if row_range is not None and jump is not None and row_range > (roi["height_px"] - 1) * jump + _STATS_EPS:
        raise ContractError(f"{where}: row_mean_range_y 超过相邻行最大跳变能达到的范围")
    if "max_jump_row_px" in frame:
        row = _index(frame, "max_jump_row_px", where)
        if not roi["y0"] < row < roi["y1"]:
            raise ContractError(f"{where}: max_jump_row_px 超出 roi 内的相邻行范围")
    if "block_means_y_2x2" in frame:
        blocks = frame["block_means_y_2x2"]
        if (not isinstance(blocks, list) or len(blocks) != 2
                or any(not isinstance(row, list) or len(row) != 2 for row in blocks)):
            raise ContractError(f"{where}: block_means_y_2x2 必须为 2×2 块均值")
        values = [_within(x, lo, hi, f"{where}.block_means_y_2x2") for row in blocks for x in row]
        _match(frame, "max_block_spread_y", max(values) - min(values), where)
        w, h = roi["width_px"], roi["height_px"]
        areas = [y * x for y in (h // 2, h - h // 2) for x in (w // 2, w - w // 2)]
        weighted = sum(v * n for v, n in zip(values, areas)) / (w * h)
        _match(frame, "mean_y", weighted, f"{where}.block_means_y_2x2")
        # 全帧方差至少包含块均值的方差；行均值极差应覆盖上下半幅的均值差。
        between = sum((v - mean)**2 * n for v, n in zip(values, areas)) / (w * h)
        if "std_y" in frame and frame["std_y"]**2 + _STATS_EPS < between:
            raise ContractError(f"{where}: std_y 低于分块均值所需的波动")
        half_delta = ((values[0] - values[2]) * (w // 2) + (values[1] - values[3]) * (w - w // 2)) / w
        if row_range is not None and abs(half_delta) > row_range + _STATS_EPS:
            raise ContractError(f"{where}: row_mean_range_y 小于上下半幅的均值差")


def _point_stats(point, roi, where):
    lo, hi = _bounds(point, where)
    for key, high in (("pooled_std_y", (hi - lo) / 2), ("max_block_spread_y", hi - lo),
                      ("max_zero_fraction", 1), ("max_full_scale_fraction", 1)):
        if key in point:
            _within(point[key], 0, high, f"{where}.{key}")
    frames = point["frames"]
    for i, frame in enumerate(frames):
        _frame_stats(frame, roi, f"{where}.frames[{i}]")
    values = [frame["mean_y"] for frame in frames]
    _match(point, "repeat_std_y", pstdev(values) if len(values) > 1 else None, where)
    for source, target, aggregate in (
        ("min_y", "min_y", min), ("max_y", "max_y", max),
        ("std_y", "pooled_std_y", lambda xs: math.sqrt(fmean(x * x for x in xs))),
        ("zero_fraction", "max_zero_fraction", max), ("full_scale_fraction", "max_full_scale_fraction", max),
        ("max_block_spread_y", "max_block_spread_y", max),
    ):
        if target in point and all(source in f for f in frames):
            _match(point, target, aggregate(f[source] for f in frames), where)


def _saturation(gray, where):
    if "saturation" not in gray:
        return
    values = _object(gray["saturation"], f"{where}.saturation")
    points = {p["level"]: p for p in gray["points"]}
    for level, source, key in ((0, "max_zero_fraction", "black_zero_fraction"),
                               (255, "max_full_scale_fraction", "white_full_scale_fraction")):
        if key in values:
            _within(values[key], 0, 1, f"{where}.saturation.{key}")
            if level not in points:
                raise ContractError(f"{where}.saturation.{key} 缺少端点")
            frames = points[level]["frames"]
            field = source.removeprefix("max_")
            if source in points[level]:
                _match(values, key, points[level][source], f"{where}.saturation")
            elif all(field in frame for frame in frames):
                _match(values, key, max(frame[field] for frame in frames), f"{where}.saturation")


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
    means, exposures, used_levels = {}, set(), {}
    for i, (level, point) in enumerate(zip(levels, points)):
        path = f"{where}: points[{i}]"
        _object(point, path)
        if (type(level) is not int or not 0 <= level <= 255 or (i and level <= levels[i - 1])
                or _index(point, "level", path) != level):
            raise ContractError(f"{path}: level 与 levels 应一致且在 0–255 内严格递增")
        means[level] = _point_mean(point, path, pixels, patterns, exposures, used_levels)
        _point_stats(point, gray["roi"], path)
    for (attempt, index), (pattern, _) in patterns.items():
        if pattern in used_levels:
            raise ContractError(f"{where}: pattern_id={pattern} 缺少 {attempt} 第 {index} 号帧的灰阶统计")
    _saturation(gray, where)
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
