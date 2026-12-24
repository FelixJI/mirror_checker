package org.mirrorchecker.contracts

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlin.math.abs
import kotlin.math.pow
import kotlin.math.roundToInt
import kotlin.math.sqrt

internal fun JsonElement.record(where: String): JsonObject =
    this as? JsonObject ?: throw ContractException("$where 必须是对象")

internal fun JsonObject.frames(where: String): JsonArray {
    val frames = requireArray("frames", where)
    if (frames.isEmpty() || requireInt("n_frames", where) != frames.size) {
        throw ContractException("$where.n_frames 与非空 frames 数量不符")
    }
    return frames
}

private fun JsonObject.index(where: String): Int = requireInt("frame_index", where).also {
    if (it < 0) throw ContractException("$where.frame_index 必须为非负整数")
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

private fun JsonObject.fixedExposure(where: String): JsonPrimitive {
    val conditions = requireObject("conditions", where)
    val path = "$where.conditions"
    if (conditions.requireNumber("brightness", path) <= 0) {
        throw ContractException("$path.brightness 必须为正")
    }
    Contracts.checkEnum(conditions.requireString("camera_mode", path), setOf("manual", "ae_lock"), "camera_mode", path)
    val iso = conditions["sensitivity_iso"] as? JsonPrimitive
    if (iso == null || iso.isString || !iso.content.matches(Regex("[1-9][0-9]*"))) {
        throw ContractException("$path.sensitivity_iso 必须为正整数")
    }
    val exposure = Contracts.checkNsTimestamp(conditions["exposure_time_ns"], "exposure_time_ns", path)
    if (exposure == "0") throw ContractException("$path.exposure_time_ns 必须为正")
    return JsonPrimitive(exposure)
}

/** 固定在档内给定的 γ，只核对线性系数和残差，不搜索最优 γ。 */
private fun JsonObject.checkFit(means: Map<Int, Double>, where: String) {
    val gamma = requireNumber("gamma", where)
    if (gamma !in 0.3..3.0 || abs(gamma * 200 - (gamma * 200).roundToInt()) > 1e-9) {
        throw ContractException("$where.gamma 必须在 0.3–3 内，步长为 0.005")
    }
    val xs = means.keys.map { (it / 255.0).pow(gamma) }
    val ys = means.values.toList()
    val mx = xs.average()
    val my = ys.average()
    // 黑白端点均存在，分母严格为正。
    val b = xs.indices.sumOf { (xs[it] - mx) * (ys[it] - my) } / xs.sumOf { (it - mx).pow(2) }
    val a = my - b * mx
    val rms = sqrt(xs.indices.sumOf { (ys[it] - (a + b * xs[it])).pow(2) } / xs.size)
    fun check(key: String, expected: Double) {
        val value = requireNumber(key, where)
        if (abs(value - expected) > 1e-8 || (key == "rms_residual_y" && value < 0)) {
            throw ContractException("$where.$key 与 gamma 及灰阶均值不符")
        }
    }
    check("a", a)
    check("b", b)
    check("rms_residual_y", rms)
}

/** 复算已记录的灰阶汇总。不重读图像，也不把时钟域一致当作屏幕稳定。 */
internal fun checkCalibrationStatistics(gray: JsonObject, where: String, timing: JsonObject, timingPath: String) {
    val records = timingFrames(timing, timingPath)
    val roi = gray.requireObject("roi", where)
    val pixels = roiPixels(roi, "$where: roi")
    val usedLevels = mutableMapOf<String, Int>()
    val levels = gray.requireArray("levels", where)
    val points = gray.requireArray("points", where)
    if (levels.isEmpty() || gray.requireInt("distinct_levels", where) != levels.size || points.size != levels.size) {
        throw ContractException("$where: distinct_levels、levels 与 points 须非空且数量一致")
    }
    val fitPath = "$where: gamma_fit"
    val fit = gray["gamma_fit"]?.takeUnless { it == JsonNull }?.record(fitPath)
    val exposure = fit?.fixedExposure(fitPath)
    val means = linkedMapOf<Int, Double>()
    var previous = -1
    for ((i, entry) in points.withIndex()) {
        val path = "$where: points[$i]"
        val point = entry.record(path)
        val level = point.requireInt("level", path)
        if (level <= previous || level > 255 || levels[i] != JsonPrimitive(level)) {
            throw ContractException("$path.level 必须与 levels[$i] 一致且在 0–255 内严格递增")
        }
        previous = level
        val frames = point.frames(path).mapIndexed { j, raw -> raw.record("$path.frames[$j]") }
        var sum = 0.0
        for ((j, frame) in frames.withIndex()) {
            val at = "$path.frames[$j]"
            val key = frame.nonBlank("attempt", at) to frame.index(at)
            // 逐个消费时序记录，剩余帧可以是条纹等不参与灰阶统计的图案。
            val reference = records.remove(key)
            val pattern = frame.nonBlank("pattern_id", at)
            if (reference?.get("pattern_id") != JsonPrimitive(pattern)) {
                throw ContractException("$at: attempt、frame_index 和 pattern_id 在 $timingPath 中无匹配或重复引用")
            }
            if (usedLevels.getOrPut(pattern) { level } != level) {
                throw ContractException("$at.pattern_id=$pattern 对应了不同的灰阶")
            }
            if (exposure != null && reference["exposure_time_ns"] != exposure) {
                throw ContractException("$at: $fitPath.conditions.exposure_time_ns 与 $timingPath 对应帧不一致")
            }
            if (frame["n_pixels"] != JsonPrimitive(pixels)) throw ContractException("$at.n_pixels 与 roi 面积不符")
            val mean = frame.requireNumber("mean_y", at)
            if (mean !in 0.0..255.0) throw ContractException("$at.mean_y 必须在 0–255 内")
            sum += mean
        }
        val mean = sum / frames.size
        point.checkMean("mean_y", path, mean)
        point.checkPointStats(frames, roi, mean, path)
        means[level] = mean
    }
    for ((key, frame) in records) {
        val pattern = frame.requireString("pattern_id", timingPath)
        if (pattern in usedLevels) {
            throw ContractException("$where: pattern_id=$pattern 缺少 ${key.first} 第 ${key.second} 号帧的灰阶统计")
        }
    }
    gray.checkSaturation(points, where)
    val black = means[0]
    val white = means[255]
    val contrast = if (black != null && white != null) white - black else null
    gray.checkMean("black_level_y", where, black)
    gray.checkMean("white_level_y", where, white)
    gray.checkMean("contrast_y", where, contrast)
    if (fit != null) {
        if (levels.size < 6 || contrast == null || contrast <= 0.0) {
            throw ContractException("$fitPath 至少需要 6 个灰阶，且白端须高于黑端")
        }
        if (fit["levels_used"] != levels) throw ContractException("$fitPath.levels_used 与 levels 不一致")
        fit.checkFit(means, fitPath)
    }
}
