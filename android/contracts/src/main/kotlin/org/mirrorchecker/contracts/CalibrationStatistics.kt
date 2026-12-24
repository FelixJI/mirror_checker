package org.mirrorchecker.contracts

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import java.math.BigInteger
import kotlin.math.abs

private fun JsonElement.record(where: String): JsonObject =
    this as? JsonObject ?: throw ContractException("$where 必须是对象")

private fun JsonObject.frames(where: String): JsonArray {
    val frames = requireArray("frames", where)
    if (frames.isEmpty() || requireInt("n_frames", where) != frames.size) {
        throw ContractException("$where.n_frames 与非空 frames 数量不符")
    }
    return frames
}

private fun JsonObject.index(where: String): Int = requireInt("frame_index", where).also {
    if (it < 0) throw ContractException("$where.frame_index 必须为非负整数")
}

// 回调等待由两次回调的时刻相减，负值也是诊断证据。曝光时长只能非负。
// 数值比较保留所有十进制位，浮点数只用于确认可以换算为毫秒。
private val decimalNs = Regex("0|-?[1-9][0-9]*")
private class DurationRange(private val key: String) {
    private var min: BigInteger? = null
    private var max: BigInteger? = null

    fun add(frame: JsonObject, where: String) {
        if (frame[key] == JsonNull) return
        val raw = (frame[key] as? JsonPrimitive)?.takeIf { it.isString }?.content
        if (raw == null || !decimalNs.matches(raw) || (key == "exposure_time_ns" && raw.startsWith('-')) ||
            raw.toDoubleOrNull()?.isFinite() != true
        ) {
            throw ContractException("$where.$key 必须是可换算为有限毫秒的十进制纳秒字符串或 null")
        }
        val ns = raw.toBigInteger()
        min = min?.min(ns) ?: ns
        max = max?.max(ns) ?: ns
    }

    fun check(timing: JsonObject, where: String) {
        if (min == null) {
            if (timing[key] != JsonNull) throw ContractException("$where: $key 全部未知，汇总必须为 null")
            return
        }
        val summary = timing.requireObject(key, where)
        if (summary["min"] != JsonPrimitive(min) || summary["max"] != JsonPrimitive(max)) {
            throw ContractException("$where: $key 的 min/max 与逐帧时长不符")
        }
    }
}

private fun timingFrames(timing: JsonObject, where: String): MutableMap<Pair<String, Int>, String> {
    val verified = when (timing["clock_domain_relation_verified"]) {
        JsonPrimitive(true) -> true
        JsonPrimitive(false) -> false
        else -> throw ContractException("$where: clock_domain_relation_verified 必须是布尔值")
    }
    if (verified) timing.nonBlank("clock_domain_method", where)
    val attempts = timing.requireArray("attempts", where)
    if (attempts.isEmpty()) throw ContractException("$where: attempts 不能为空")
    val ids = mutableSetOf<String>()
    val patterns = mutableMapOf<Pair<String, Int>, String>()
    val sources = mutableSetOf<JsonPrimitive>()
    val exposures = DurationRange("exposure_time_ns")
    val waits = DurationRange("callback_wait_ns")
    for ((i, item) in attempts.withIndex()) {
        val path = "$where: attempts[$i]"
        val attempt = item.record(path)
        val id = attempt.nonBlank("attempt", path)
        if (!ids.add(id)) throw ContractException("$path.attempt 重复")
        for ((j, value) in attempt.frames(path).withIndex()) {
            val at = "$path.frames[$j]"
            val frame = value.record(at)
            val key = id to frame.index(at)
            if (patterns.put(key, frame.nonBlank("pattern_id", at)) != null) {
                throw ContractException("$at.frame_index 在本次 attempt 中重复")
            }
            val source = frame.requireString("timestamp_source", at)
            Contracts.checkEnum(source, Contracts.TIMESTAMP_SOURCES, "timestamp_source", at)
            if (verified && source != "REALTIME") {
                throw ContractException("$at.timestamp_source 非 REALTIME，不能声明 clock_domain_relation_verified")
            }
            sources += JsonPrimitive(source)
            exposures.add(frame, at)
            waits.add(frame, at)
        }
    }
    if (timing.requireInt("frames_total", where) != patterns.size) {
        throw ContractException("$where: frames_total 与逐帧记录不符")
    }
    val listed = timing.requireArray("timestamp_sources", where)
    if (listed.size != sources.size || listed.toSet() != sources) {
        throw ContractException("$where: timestamp_sources 必须与逐帧来源一致且无重复")
    }
    exposures.check(timing, where)
    waits.check(timing, where)
    return patterns
}

private fun roiPixels(roi: JsonObject, where: String): Long {
    roi.nonBlank("source", where)
    fun extent(axis: String, key: String): Int {
        val start = roi.requireInt("${axis}0", where)
        val end = roi.requireInt("${axis}1", where)
        val size = roi.requireInt(key, where)
        if (start < 0 || end <= start || end - start != size || size < 8) {
            throw ContractException("$where: ${axis}0、${axis}1 与 $key 不符，须从非负坐标起至少 8 像素")
        }
        return size
    }
    return extent("x", "width_px").toLong() * extent("y", "height_px")
}

private fun JsonObject.checkMean(key: String, where: String, expected: Double?) {
    if (expected == null) {
        if (this[key] != JsonNull) throw ContractException("$where: 缺少对应灰阶，$key 必须为 null")
    } else if (abs(requireNumber(key, where) - expected) > 1e-9) {
        throw ContractException("$where: $key 与逐帧均值不符")
    }
}

/** 复算已记录的灰阶汇总。不重读图像、不重做拟合，也不把时钟域一致当作屏幕稳定。 */
internal fun checkCalibrationStatistics(gray: JsonObject, where: String, timing: JsonObject, timingPath: String) {
    val patterns = timingFrames(timing, timingPath)
    val pixels = roiPixels(gray.requireObject("roi", where), "$where: roi")
    val levels = gray.requireArray("levels", where)
    val points = gray.requireArray("points", where)
    if (levels.isEmpty() || gray.requireInt("distinct_levels", where) != levels.size || points.size != levels.size) {
        throw ContractException("$where: distinct_levels、levels 与 points 须非空且数量一致")
    }
    var previous = -1
    var black: Double? = null
    var white: Double? = null
    for ((i, entry) in points.withIndex()) {
        val path = "$where: points[$i]"
        val point = entry.record(path)
        val level = point.requireInt("level", path)
        if (level <= previous || level > 255 || levels[i] != JsonPrimitive(level)) {
            throw ContractException("$path.level 必须与 levels[$i] 一致且在 0–255 内严格递增")
        }
        previous = level
        val frames = point.frames(path)
        var sum = 0.0
        for ((j, raw) in frames.withIndex()) {
            val at = "$path.frames[$j]"
            val frame = raw.record(at)
            val key = frame.nonBlank("attempt", at) to frame.index(at)
            // 逐个消费时序记录，剩余帧可以是条纹等不参与灰阶统计的图案。
            if (patterns.remove(key) != frame.nonBlank("pattern_id", at)) {
                throw ContractException("$at: attempt、frame_index 和 pattern_id 在 $timingPath 中无匹配或重复引用")
            }
            if (frame["n_pixels"] != JsonPrimitive(pixels)) throw ContractException("$at.n_pixels 与 roi 面积不符")
            val mean = frame.requireNumber("mean_y", at)
            if (mean !in 0.0..255.0) throw ContractException("$at.mean_y 必须在 0–255 内")
            sum += mean
        }
        val mean = sum / frames.size
        point.checkMean("mean_y", path, mean)
        if (level == 0) black = mean
        if (level == 255) white = mean
    }
    val contrast = if (black != null && white != null) white - black else null
    gray.checkMean("black_level_y", where, black)
    gray.checkMean("white_level_y", where, white)
    gray.checkMean("contrast_y", where, contrast)
    if ("gamma_fit" in gray && gray["gamma_fit"] != JsonNull) {
        val fit = gray.requireObject("gamma_fit", where)
        val path = "$where: gamma_fit"
        if (levels.size < 6 || contrast == null || contrast <= 0.0) {
            throw ContractException("$path 至少需要 6 个灰阶，且白端须高于黑端")
        }
        if (fit.requireNumber("gamma", path) !in 0.3..3.0) throw ContractException("$path.gamma 必须在 0.3–3 内")
        if (fit.requireNumber("rms_residual_y", path) < 0.0) throw ContractException("$path.rms_residual_y 不能为负")
        if (fit["levels_used"] != levels) throw ContractException("$path.levels_used 与 levels 不一致")
    }
}
