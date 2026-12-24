package org.mirrorchecker.contracts

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull
import kotlin.math.abs
import kotlin.math.round
import kotlin.math.sqrt

private const val EPS = 1e-8

private fun JsonObject.match(key: String, expected: Double?, where: String) {
    if (key !in this) return
    val ok = if (expected == null) this[key] == JsonNull else abs(requireNumber(key, where) - expected) <= EPS
    if (!ok) throw ContractException("$where.$key 与所列灰阶统计不符")
}

private fun JsonObject.bounded(key: String, high: Double, where: String): Double? {
    if (key !in this) return null
    val value = requireNumber(key, where)
    if (value < 0 || value > high + EPS) throw ContractException("$where.$key 超出 0–$high 范围")
    return value
}

private fun JsonObject.bounds(where: String): Pair<Int, Int> {
    val low = if ("min_y" in this) requireInt("min_y", where) else 0
    val high = if ("max_y" in this) requireInt("max_y", where) else 255
    val mean = requireNumber("mean_y", where)
    if (low < 0 || high > 255 || mean < low || mean > high) {
        throw ContractException("$where 必须满足 0 ≤ min_y ≤ mean_y ≤ max_y ≤ 255")
    }
    if ("min_y" in this && "max_y" in this && low != high && (mean == low.toDouble() || mean == high.toDouble())) {
        throw ContractException("$where.mean_y 等于一个极值时，min_y 和 max_y 必须相同")
    }
    return low to high
}

private fun JsonObject.checkBlocks(
    roi: JsonObject, low: Int, high: Int, range: Double?, variance: Double?, where: String,
) {
    val path = "$where.block_means_y_2x2"
    val rows = requireArray("block_means_y_2x2", where)
    if (rows.size != 2 || rows.any { it !is JsonArray || it.size != 2 }) {
        throw ContractException("$path 必须为 2×2 块均值")
    }
    // 奇数宽高将多出的一列或一行分给右侧或下侧，不能直接平均四块。
    val w = roi.requireInt("width_px", where)
    val h = roi.requireInt("height_px", where)
    val widths = intArrayOf(w / 2, w - w / 2)
    val heights = intArrayOf(h / 2, h - h / 2)
    val halfMeans = DoubleArray(2)
    val mean = requireNumber("mean_y", where)
    var betweenBlocks = 0.0
    val means = rows.flatMap { it as JsonArray }.mapIndexed { i, raw ->
        val value = (raw as? JsonPrimitive)?.takeUnless { it.isString }?.doubleOrNull
        if (value == null || !value.isFinite() || value < low || value > high + EPS) {
            throw ContractException("$path 块均值超出灰度范围")
        }
        val width = widths[i % 2]
        val height = heights[i / 2]
        halfMeans[i / 2] += value * width / w
        betweenBlocks += (value - mean) * (value - mean) * (width.toLong() * height)
        value
    }
    match("max_block_spread_y", means.max() - means.min(), where)
    match("mean_y", (halfMeans[0] * heights[0] + halfMeans[1] * heights[1]) / h, path)
    if (range != null && abs(halfMeans[0] - halfMeans[1]) > range + EPS) {
        throw ContractException("$path 上下两半均值之差超过 row_mean_range_y")
    }
    // 总方差还包括每块内部的方差，因此不能小于块间方差。
    if (variance != null && betweenBlocks / (w.toLong() * h) > variance + EPS) {
        throw ContractException("$path 的块间方差超过 std_y 对应的总方差")
    }
}

private fun JsonObject.checkFrameStats(roi: JsonObject, where: String) {
    val (low, high) = bounds(where)
    val span = (high - low).toDouble()
    val mean = requireNumber("mean_y", where)
    val variance = bounded("std_y", span / 2, where)?.let { it * it }
    if (variance != null && variance > (mean - low) * (high - mean) + EPS) {
        throw ContractException("$where.std_y 超出 min_y、mean_y 和 max_y 允许的方差范围")
    }
    val pixels = requireNumber("n_pixels", where)
    fun clipped(key: String, extreme: String, endpoint: Int, limit: Double): Double {
        val fraction = bounded(key, limit, where) ?: return 0.0
        if (extreme in this && (fraction > 0) != (requireInt(extreme, where) == endpoint)) {
            throw ContractException("$where.$key 与 $extreme 不符")
        }
        if (mean == endpoint.toDouble() && abs(fraction - 1) > EPS) {
            throw ContractException("$where.$key 与全帧灰度为 $endpoint 不符")
        }
        if (abs(fraction - round(fraction * pixels) / pixels) > EPS) {
            throw ContractException("$where.$key 与 n_pixels 无法对应整数像素数")
        }
        return fraction
    }
    val black = clipped("zero_fraction", "min_y", 0, 1 - mean / 255)
    val white = clipped("full_scale_fraction", "max_y", 255, mean / 255)
    if (black + white > 1 + EPS) {
        throw ContractException("$where.zero_fraction 与 full_scale_fraction 之和超过 1")
    }
    bounded("max_block_spread_y", span, where)
    val range = bounded("row_mean_range_y", span, where)
    val jump = bounded("max_adjacent_row_jump_y", range ?: span, where)
    if (range != null && jump != null && range > (roi.requireInt("height_px", where) - 1) * jump + EPS) {
        throw ContractException("$where.row_mean_range_y 超出相邻行最大跳变 max_adjacent_row_jump_y 的累计上限")
    }
    if ("max_jump_row_px" in this) {
        val row = requireInt("max_jump_row_px", where)
        if (row <= roi.requireInt("y0", where) || row >= roi.requireInt("y1", where)) {
            throw ContractException("$where.max_jump_row_px 超出 roi 内的相邻行范围")
        }
    }
    if ("block_means_y_2x2" in this) checkBlocks(roi, low, high, range, variance, where)
}

/** 逐级复核已有统计。早期档案可缺少统计量，不能用部分帧推断整组极值。 */
internal fun JsonObject.checkPointStats(frames: List<JsonObject>, roi: JsonObject, mean: Double, where: String) {
    val (low, high) = bounds(where)
    val span = (high - low).toDouble()
    bounded("pooled_std_y", span / 2, where)
    bounded("max_block_spread_y", span, where)
    bounded("max_zero_fraction", 1.0, where)
    bounded("max_full_scale_fraction", 1.0, where)
    frames.forEachIndexed { i, frame -> frame.checkFrameStats(roi, "$where.frames[$i]") }
    val repeat = if (frames.size == 1) null else sqrt(frames.sumOf {
        val d = it.requireNumber("mean_y", where) - mean
        d * d
    } / frames.size)
    match("repeat_std_y", repeat, where)
    fun aggregate(source: String, target: String, combine: (List<Double>) -> Double) {
        if (target in this && frames.all { source in it }) {
            match(target, combine(frames.map { it.requireNumber(source, where) }), where)
        }
    }
    aggregate("min_y", "min_y") { it.min() }
    aggregate("max_y", "max_y") { it.max() }
    aggregate("std_y", "pooled_std_y") { values -> sqrt(values.sumOf { it * it } / values.size) }
    aggregate("zero_fraction", "max_zero_fraction") { it.max() }
    aggregate("full_scale_fraction", "max_full_scale_fraction") { it.max() }
    aggregate("max_block_spread_y", "max_block_spread_y") { it.max() }
}

internal fun JsonObject.checkSaturation(points: JsonArray, where: String) {
    if ("saturation" !in this) return
    val saturation = requireObject("saturation", where)
    val path = "$where.saturation"
    fun endpoint(level: Int, key: String, fraction: String) {
        saturation.bounded(key, 1.0, path) ?: return
        val point = points.firstOrNull { (it as JsonObject)["level"] == JsonPrimitive(level) } as? JsonObject
            ?: throw ContractException("$path.$key 缺少对应灰阶端点")
        val maximum = "max_$fraction"
        if (maximum in point) {
            saturation.match(key, point.requireNumber(maximum, path), path)
        } else {
            val frames = point.frames(path).map { it as JsonObject }
            if (frames.all { fraction in it }) saturation.match(key, frames.maxOf { it.requireNumber(fraction, path) }, path)
        }
    }
    endpoint(0, "black_zero_fraction", "zero_fraction")
    endpoint(255, "white_full_scale_fraction", "full_scale_fraction")
}
