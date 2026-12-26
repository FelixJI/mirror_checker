package org.mirrorchecker.contracts

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull

/** 两个入口共用相机字段契约。只有 PC 分析档有可核对的标定帧总数。 */
fun checkedCameraFields(observed: JsonObject, where: String, total: Int? = null): JsonObject {
    if (total != null && observed.requireInt("frames_checked", where) != total) {
        throw ContractException("$where.frames_checked 与标定时序 frames_total=$total 不符")
    }
    val fields = observed["fields"] as? JsonObject ?: throw ContractException("$where 必须是含 fields 的对象")
    val fixed = mutableListOf<JsonPrimitive>()
    val review = mutableListOf<JsonPrimitive>()
    for ((name, entry) in fields) {
        val path = "$where.fields.$name"
        val field = entry.record(path)
        val value = field["value"] ?: JsonNull
        val status = field.requireString("status", path)
        when (status) {
            "fixed" -> {
                checkCameraValue(name, value, path)
                fixed += JsonPrimitive(name)
            }
            "diagnostic_review" -> {
                if (value != JsonNull) throw ContractException("$path diagnostic_review 的字段 value 必须为 null")
                review += JsonPrimitive(name)
            }
            else -> throw ContractException("$path.status 必须是 fixed 或 diagnostic_review")
        }
        if (total != null) field.checkCounts(name, status == "fixed", total, path)
    }
    fun checkList(key: String, expected: List<JsonPrimitive>) {
        val listed = observed[key] ?: throw ContractException("$where 缺少 $key 列表")
        if (listed != JsonArray(expected)) throw ContractException("$where.$key 列表与 fields 不一致")
    }
    checkList("fixed", fixed)
    checkList("diagnostic_review", review)
    val status = if (review.isEmpty()) "fixed" else "diagnostic_review"
    if (total != null && "status" in observed && observed["status"] != JsonPrimitive(status)) {
        throw ContractException("$where.status 与 fixed 和 diagnostic_review 列表不符")
    }
    return fields
}

private fun checkCameraValue(name: String, value: JsonElement, path: String) {
    // JsonPrimitive.intOrNull 会把 1e1 也解析为整数，契约要求 JSON 整数字面量。
    fun integer(raw: JsonElement?) = (raw as? JsonPrimitive)?.takeUnless { it.isString }?.content?.toIntOrNull()
    if (value == JsonNull) throw ContractException("$path status=fixed 必须带固定值 value")
    when (name) {
        "focus_distance_diopters" -> {
            val focus = (value as? JsonPrimitive)?.takeUnless { it.isString }?.doubleOrNull
            if (focus == null || !focus.isFinite() || focus < 0) throw ContractException("$path 固定值必须是数值且有限、非负")
        }
        "distortion_correction_mode" -> if (integer(value) == null) throw ContractException("$path 固定值必须是整数")
        "crop_region_px" -> if (value !is JsonObject || integer(value["left"]) == null || integer(value["top"]) == null ||
            (integer(value["width"]) ?: 0) <= 0 || (integer(value["height"]) ?: 0) <= 0
        ) throw ContractException("$path 固定值必须是整数矩形，宽高须为正")
    }
}

private fun JsonObject.checkCounts(name: String, fixed: Boolean, total: Int, path: String) {
    val missing = if ("missing_frames" in this) requireInt("missing_frames", path) else null
    val distinct = if ("distinct_values" in this) requireInt("distinct_values", path) else null
    if (missing != null && (missing !in 0..total || (fixed && missing != 0))) {
        throw ContractException("$path.missing_frames 与帧数或固定状态不符")
    }
    val available = total - (missing ?: 0)
    if (distinct != null && (distinct !in 0..available || (fixed && distinct != 1))) {
        throw ContractException("$path.distinct_values 与可用帧数或固定状态不符")
    }
    if (!fixed && missing != null && distinct != null &&
        ((available > 0 && distinct == 0) || (missing == 0 && distinct == 1))
    ) {
        throw ContractException("$path.missing_frames、distinct_values 与 diagnostic_review 状态不符")
    }
    if ("observed_distinct_values" !in this) return
    val samples = requireArray("observed_distinct_values", path)
    if (samples.size > minOf(4, available) || (distinct != null && samples.size != minOf(4, distinct)) ||
        samples.toSet().size != samples.size || (fixed && samples.singleOrNull() != this["value"])
    ) {
        throw ContractException("$path.observed_distinct_values 与不同值计数或固定值不符")
    }
    samples.forEachIndexed { i, value -> checkCameraValue(name, value, "$path.observed_distinct_values[$i]") }
}
