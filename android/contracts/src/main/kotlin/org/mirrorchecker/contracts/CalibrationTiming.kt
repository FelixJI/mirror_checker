package org.mirrorchecker.contracts

import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import java.math.BigDecimal
import java.math.BigInteger

// 回调等待为两个时刻之差，可以为负。仅对会换算成毫秒的时长检查浮点范围。
private val decimalNs = Regex("0|-?[1-9][0-9]*")
private fun JsonObject.duration(key: String, where: String): BigInteger? {
    if (this[key] == JsonNull) return null
    val raw = requireString(key, where)
    if (!decimalNs.matches(raw) || (key == "exposure_time_ns" && raw.startsWith('-')) ||
        raw.toDoubleOrNull()?.isFinite() != true
    ) {
        throw ContractException("$where.$key 必须是可换算为有限毫秒的十进制纳秒字符串或 null")
    }
    return raw.toBigInteger()
}

private fun JsonObject.checkRange(key: String, values: List<BigInteger>, where: String): JsonObject? {
    if (values.isEmpty()) {
        if (this[key] != JsonNull) throw ContractException("$where: $key 无可用数值，汇总必须为 null")
        return null
    }
    val summary = requireObject(key, where)
    if (summary["min"] != JsonPrimitive(values.min()) || summary["max"] != JsonPrimitive(values.max())) {
        throw ContractException("$where: $key 的 min/max 与逐帧时长不符")
    }
    return summary
}

private fun JsonObject.checkIntervals(timestamps: List<BigInteger>, singleSource: Boolean, where: String) {
    val intervals = if (singleSource) timestamps.zipWithNext { a, b -> b - a }.sorted() else emptyList()
    val summary = checkRange("frame_interval_ns", intervals, where) ?: return
    val path = "$where.frame_interval_ns"
    val mid = intervals.size / 2
    // Python median 对奇数项直接返回整数，对偶数项只在求出中间两项的精确平均后舍入为浮点数。
    val expected = if (intervals.size % 2 == 1) intervals[mid].toBigDecimal() else {
        val sum = intervals[mid - 1] + intervals[mid]
        val rounded = sum.toBigDecimal().divide(BigDecimal.valueOf(2)).toDouble()
        if (!rounded.isFinite()) throw ContractException("$path.median 超出浮点范围")
        BigDecimal(rounded)
    }
    val raw = summary["median"] as? JsonPrimitive
    val integer = raw?.takeUnless { it.isString }?.content?.toBigIntegerOrNull()
    val actual = integer?.toBigDecimal() ?: BigDecimal(summary.requireNumber("median", path))
    if (actual.compareTo(expected) != 0) throw ContractException("$path.median 与逐帧间隔不符")
}

private fun JsonObject.checkSources(sources: Set<JsonPrimitive>, where: String) {
    val listed = requireArray("timestamp_sources", where)
    if (listed.size != sources.size || listed.toSet() != sources) {
        throw ContractException("$where: timestamp_sources 必须与逐帧来源一致且无重复")
    }
}

private fun JsonObject.checkFlag(key: String, expected: Boolean?, where: String) {
    if (this[key] != JsonPrimitive(expected)) throw ContractException("$where: $key 与逐帧证据不符，应为 $expected")
}

private fun JsonObject.afterSubmit(comparable: Boolean, wait: BigInteger?, timestamp: BigInteger, where: String): Boolean? {
    val key = "exposure_after_request_submit"
    val after = when (this[key]) {
        JsonPrimitive(true) -> true
        JsonPrimitive(false) -> false
        JsonNull -> null
        else -> throw ContractException("$where.$key 必须是布尔值或 null")
    }
    // 有等待值必然有提交时刻。反过来，缺少等待值可能只是没有记录上屏回调。
    if ((after != null && !comparable) || (after == null && comparable && wait != null)) {
        throw ContractException("$where.$key 与时钟验证、时间戳来源或回调记录不符")
    }
    // 上屏回调时刻非负，因此提交时刻不早于等待时长。仅在已确认同域、声称曝光不早于提交时比较。
    if (after == true && wait != null && wait > timestamp) {
        throw ContractException("$where.$key 与 callback_wait_ns 大于 sensor_timestamp_ns 矛盾")
    }
    return after
}

private fun JsonObject.minimumGap(where: String): BigInteger? {
    val wait = requireObject("recipe_wait_strategy", where)
    if ("timeout_ns" in wait) Contracts.checkNsTimestamp(wait["timeout_ns"], "recipe_wait_strategy.timeout_ns", where)
    if ("min_gap_ns" !in wait || wait["min_gap_ns"] == JsonNull) return null
    val raw = wait.requireString("min_gap_ns", "$where.recipe_wait_strategy")
    if (raw.any { it !in '0'..'9' }) {
        throw ContractException("$where.recipe_wait_strategy.min_gap_ns 必须是非负十进制纳秒字符串")
    }
    return raw.toBigInteger()
}

/** 有任一反例即为 false，只有全部帧有依据时才为 true。 */
private fun verdict(failed: Boolean, known: Int, total: Int): Boolean? = when {
    failed -> false
    known == total -> true
    else -> null
}

internal fun timingFrames(timing: JsonObject, where: String): MutableMap<Pair<String, Int>, JsonObject> {
    val confirmed = "clock_domain_method" in timing && timing["clock_domain_method"] != JsonNull
    if (confirmed || timing["clock_domain_relation_verified"] == JsonPrimitive(true)) {
        timing.nonBlank("clock_domain_method", where)
    }
    val attempts = timing.requireArray("attempts", where)
    if (attempts.isEmpty()) throw ContractException("$where: attempts 不能为空")
    val repeats = timing.requirePositiveInt("repeats", where)
    val cycle = mutableListOf<String>()
    val cycleIds = mutableSetOf<String>()
    val ids = mutableSetOf<String>()
    val records = mutableMapOf<Pair<String, Int>, JsonObject>()
    val sources = mutableSetOf<JsonPrimitive>()
    val exposures = mutableListOf<BigInteger>()
    val waits = mutableListOf<BigInteger>()
    val after = mutableListOf<Boolean>()
    for ((i, item) in attempts.withIndex()) {
        val path = "$where: attempts[$i]"
        val attempt = item.record(path)
        val id = attempt.nonBlank("attempt", path)
        if (!ids.add(id)) throw ContractException("$path.attempt 重复")
        if (attempt["capture_status"] != JsonPrimitive("complete")) {
            throw ContractException("$path.capture_status 必须为 complete")
        }
        val frames = attempt.frames(path)
        // 仅由实际帧数推导周期，不能按外部声明的 repeats 分配列表。
        val period = frames.size / repeats
        if (frames.size % repeats != 0 || (i > 0 && period != cycle.size)) {
            throw ContractException("$path.n_frames 与 repeats 或其他轮次的图案周期不符")
        }
        val attemptSources = mutableSetOf<JsonPrimitive>()
        val attemptWaits = mutableListOf<BigInteger>()
        val timestamps = mutableListOf<BigInteger>()
        for ((j, value) in frames.withIndex()) {
            val at = "$path.frames[$j]"
            val frame = value.record(at)
            if (frame.requireInt("frame_index", at) != j) {
                throw ContractException("$at.frame_index 必须与数组下标一致")
            }
            val pattern = frame.nonBlank("pattern_id", at)
            if (!Contracts.isPatternId(pattern)) throw ContractException("$at.pattern_id 格式不合法")
            if (i == 0 && j < period) {
                if (!cycleIds.add(pattern)) throw ContractException("$at.pattern_id 在同一周期内重复，请核对 repeats")
                cycle += pattern
            } else if (pattern != cycle[j % period]) {
                throw ContractException("$at.pattern_id 与首轮图案顺序或 repeats 不符")
            }
            if ("frame_duration_ns" in frame && frame["frame_duration_ns"] != JsonNull) {
                Contracts.checkNsTimestamp(frame["frame_duration_ns"], "frame_duration_ns", at)
            }
            records[id to j] = frame
            val source = frame.requireString("timestamp_source", at)
            Contracts.checkEnum(source, Contracts.TIMESTAMP_SOURCES, "timestamp_source", at)
            attemptSources += JsonPrimitive(source)
            val timestamp = Contracts.checkNsTimestamp(frame["sensor_timestamp_ns"], "sensor_timestamp_ns", at).toBigInteger()
            if (j > 0 && timestamp <= timestamps.last()) {
                throw ContractException("$at.sensor_timestamp_ns 在本轮内必须严格递增")
            }
            timestamps += timestamp
            frame.duration("exposure_time_ns", at)?.let { exposures += it }
            val wait = frame.duration("callback_wait_ns", at)
            if (wait != null) attemptWaits += wait
            frame.afterSubmit(confirmed && source == "REALTIME", wait, timestamp, at)?.let { after += it }
        }
        attempt.checkSources(attemptSources, path)
        attempt.checkRange("callback_wait_ns", attemptWaits, path)
        attempt.checkIntervals(timestamps, attemptSources.size == 1, path)
        sources += attemptSources
        waits += attemptWaits
    }
    val total = records.size
    if (timing.requireInt("frames_total", where) != total) {
        throw ContractException("$where: frames_total 与逐帧记录不符")
    }
    timing.checkSources(sources, where)
    timing.checkRange("exposure_time_ns", exposures, where)
    timing.checkRange("callback_wait_ns", waits, where)
    if ("exposure_known" in timing) timing.checkFlag("exposure_known", exposures.size == total, where)
    val verified = confirmed && sources == setOf(JsonPrimitive("REALTIME"))
    timing.checkFlag("clock_domain_relation_verified", verified, where)
    val meetsGap = timing.minimumGap(where)?.let { gap -> verdict(waits.any { it < gap }, waits.size, total) }
    timing.checkFlag("callback_wait_meets_recipe_min_gap", meetsGap, where)
    timing.checkFlag("exposure_after_request_submit", verdict(false in after, after.size, total), where)
    return records
}
