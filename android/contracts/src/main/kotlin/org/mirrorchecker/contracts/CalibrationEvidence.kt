package org.mirrorchecker.contracts

import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlin.math.abs
import kotlin.math.max

/** 仅表示档案内部能交叉核对的证据。旧档没有可核对的三项来源，几何条目可由独立工具生成。 */
data class CalibrationEvidence(
    val missingKinds: Set<String>,
    val source: Source?,
    val legacyConditions: Boolean,
) {
    data class Source(val sessionId: String, val operator: String)
}

private const val EXTRINSICS = "screen_extrinsics"
private const val SCREEN = "screen_mapping"
private const val GRAY = "gray_response"
private const val TIMING = "display_exposure_timing"
private val analyzedKinds = setOf(SCREEN, GRAY, TIMING)
private val geometryKinds = setOf("camera_intrinsics", EXTRINSICS)
private val allKinds = geometryKinds + analyzedKinds
private val generator = JsonPrimitive("mirror_cli calibrate (PR-06)")
private val analysisFields = mapOf(
    "m_per_px_x" to SCREEN, "m_per_px_y" to SCREEN,
    "uncertainty_m_per_px_x" to SCREEN, "uncertainty_m_per_px_y" to SCREEN,
    "usable_for_quantitative_phase" to GRAY, "display_stable_during_exposure" to TIMING,
)
private val bindingKeys = listOf("schema_version", "kind", "status", "provenance", "calibration_id", "device_config_hash")

private data class Analysis(val path: String, val body: JsonObject)

/**
 * 平铺 ZIP、已保存档案和会话内嵌标定共用。调用方按各入口的状态和路径限制读取正文。
 * 暂存三份分析和可选几何条目的引用，以便回查分析与尺寸，读取顺序不影响结果。
 */
fun checkCalibrationItems(
    index: JsonObject,
    where: String,
    read: (item: JsonObject, itemWhere: String, kind: String, status: String) -> Pair<String, JsonObject>,
): CalibrationEvidence {
    val items = index.requireArray("items", where)
    if (items.isEmpty()) throw ContractException("$where: items 必须是非空数组")
    val kinds = mutableSetOf<String>()
    val analyses = mutableMapOf<String, Analysis>()
    val geometry = mutableMapOf<String, Analysis>()
    var validatedAt: String? = null
    var diagnostic = false
    for ((i, element) in items.withIndex()) {
        val itemWhere = "$where: items[$i]"
        val item = element as? JsonObject ?: throw ContractException("$itemWhere: 必须是对象")
        val kind = item.requireString("kind", itemWhere)
        if (!kinds.add(kind)) throw ContractException("$itemWhere: kind=$kind 重复")
        val status = item.requireString("status", itemWhere)
        val (path, body) = read(item, itemWhere, kind, status)
        ContractMetadata.checkCalibrationItem(index, item, itemWhere, body, path)
        if (status == "validated") {
            validatedAt = itemWhere
        } else {
            diagnostic = true
            val validated = body.optObject("qualification")?.get("validated")
            if (validated != null && validated != JsonPrimitive(false)) {
                throw ContractException("$path: qualification.validated 与 status=$status 矛盾，必须为 false")
            }
        }

        if (kind in geometryKinds) geometry[kind] = Analysis(path, body)
        var generated = body.optObject("source")?.get("generator") == generator
        for ((field, expectedKind) in analysisFields) {
            if (field !in body) continue
            if (kind != expectedKind) throw ContractException("$path: $field 只能用于 kind=$expectedKind，实际为 $kind")
            generated = true
        }
        if (generated) {
            if (kind !in analyzedKinds) throw ContractException("$path: source.generator 不能用于 kind=$kind")
            analyses[kind] = Analysis(path, body)
        }
    }

    val conditions = index.requireObject("applicable_conditions", where)
    val conditionPath = "$where: applicable_conditions"
    val missing = allKinds - kinds
    val ready = conditions["quantitative_ready"]
    if (diagnostic && ready != null && ready != JsonPrimitive(false)) {
        throw ContractException("$conditionPath.quantitative_ready 必须为 false，诊断档案不能授予定量资格")
    }
    // 早期索引仅保存配置与可选备注。保留分析核对，但不替它补写诊断声明。
    val legacy = conditions.keys.all { it == "device_config_hash" || it == "notes" }
    val observed = conditions["observed_camera"]?.takeUnless { it == JsonNull }?.record("$conditionPath.observed_camera")
    if (analyses.isEmpty()) {
        if (observed != null) checkedCameraFields(observed, "$conditionPath.observed_camera")
        return CalibrationEvidence(missing, null, legacy)
    }
    if (validatedAt != null) throw ContractException("$validatedAt: 本生成器不允许 status=validated")
    if (analyses.keys != analyzedKinds) {
        throw ContractException("$where: items 缺少 ${analyzedKinds - analyses.keys} 分析条目或其 source.generator 与分析字段")
    }
    if (!legacy) {
        if (ready == null) throw ContractException("$conditionPath.quantitative_ready 缺失，诊断档案必须声明为 false")
        val listed = conditions.requireArray("missing_kinds", conditionPath)
        if (listed.size != missing.size || listed.toSet() != missing.map { JsonPrimitive(it) }.toSet()) {
            throw ContractException("$conditionPath.missing_kinds 须无重复且与实际缺项 $missing 一致")
        }
    }
    val source = checkAnalyses(analyses, geometry, index, where)
    if (observed != null) {
        val timing = analyses.getValue(TIMING)
        checkedCameraFields(observed, "$conditionPath.observed_camera", timing.body.requireInt("frames_total", timing.path))
    }
    return CalibrationEvidence(missing, source, legacy)
}

private fun Analysis.checkImageSize(geometry: Collection<Analysis>) {
    val roi = body.requireObject("roi", path)
    var previous: Pair<Int, Int>? = null
    for ((file, doc) in geometry) {
        if ("image_size_px" !in doc) continue
        val size = doc.requireArray("image_size_px", file)
        fun dimension(i: Int): Int = (size[i] as? JsonPrimitive)?.takeUnless { it.isString }?.content
            ?.toIntOrNull()?.takeIf { it > 0 } ?: throw ContractException("$file: image_size_px[$i] 必须为正整数")
        if (size.size != 2) throw ContractException("$file: image_size_px 必须包含宽和高")
        val current = dimension(0) to dimension(1)
        if (previous != null && previous != current) throw ContractException("$file: image_size_px 与另一几何条目不符")
        if (roi.requireInt("x1", "$path.roi") > current.first || roi.requireInt("y1", "$path.roi") > current.second) {
            throw ContractException("$path.roi 超出 $file 声明的 image_size_px")
        }
        previous = current
    }
    val (width, height) = previous ?: return
    if (!roi.nonBlank("source", "$path.roi").trim().startsWith("default_center_half")) return
    fun centered(axis: String, size: Int): Boolean {
        val inset = size / 4
        return roi.requireInt("${axis}0", "$path.roi") == inset && roi.requireInt("${axis}1", "$path.roi") == size - inset
    }
    if (!centered("x", width) || !centered("y", height)) {
        throw ContractException("$path.roi 与 default_center_half 声明不符，请核对 image_size_px 和取样边界")
    }
}

private fun checkAnalyses(
    analyses: Map<String, Analysis>, geometry: Map<String, Analysis>, index: JsonObject, where: String,
): CalibrationEvidence.Source {
    val created = index.nonBlank("created_utc", where)
    val screen = analyses.getValue(SCREEN)
    val source = screen.source(created)
    for (kind in listOf(GRAY, TIMING)) {
        val analysis = analyses.getValue(kind)
        val other = analysis.source(created)
        if (source != other) {
            val key = if (source.sessionId != other.sessionId) "source.session_id" else "operator"
            throw ContractException("${analysis.path}: $key 与 ${screen.path} 不一致")
        }
    }
    screen.checkMapping(geometry[EXTRINSICS])
    val gray = analyses.getValue(GRAY)
    gray.checkImageSize(geometry.values)
    if (gray.body["usable_for_quantitative_phase"] != JsonPrimitive(false)) {
        throw ContractException("${gray.path}: usable_for_quantitative_phase 必须为 false")
    }
    val timing = analyses.getValue(TIMING)
    if (timing.body["display_stable_during_exposure"] != JsonPrimitive("unknown")) {
        throw ContractException("${timing.path}: display_stable_during_exposure 必须为字符串 unknown")
    }
    checkCalibrationStatistics(gray.body, gray.path, timing.body, timing.path)
    return source
}

internal fun JsonObject.nonBlank(key: String, where: String): String =
    (get(key) as? JsonPrimitive)?.takeIf { it.isString && it.content.isNotBlank() }?.content
        ?: throw ContractException("$where.$key 必须是非空字符串")

private fun Analysis.source(created: String): CalibrationEvidence.Source {
    // checkCalibrationItem 已比对显式值。PC 生成的三项还必须实际带有这些绑定。
    for (key in bindingKeys) {
        if (key !in body) throw ContractException("$path: 缺少必需字段 $key")
    }
    if (body["created_utc"] != JsonPrimitive(created)) throw ContractException("$path: created_utc 与索引不一致")
    val source = body.optObject("source")
    if (source == null || source["generator"] != generator) {
        throw ContractException("$path: source.generator 必须是 $generator")
    }
    if (body.optObject("qualification")?.get("validated") != JsonPrimitive(false)) {
        throw ContractException("$path: qualification.validated 必须是 false")
    }
    return CalibrationEvidence.Source(source.nonBlank("session_id", "$path: source"), body.nonBlank("operator", path))
}

private fun JsonObject.positive(key: String, where: String): Double =
    requireNumber(key, where).also { if (it <= 0.0) throw ContractException("$where: $key 必须为正") }

private fun Analysis.checkMapping(extrinsics: Analysis?) {
    fun checkScale(key: String, expected: Double, expression: String) {
        val actual = body.positive(key, path)
        // 与 PC 相同，仅允许 1e-12 相对误差，不能用绝对容差掩盖微小误差估计的矛盾。
        if (abs(actual - expected) > 1e-12 * max(actual, expected)) {
            throw ContractException("$path: $key=$actual 与 $expression=$expected 不一致")
        }
    }

    for ((axis, dimension) in listOf("x" to "width", "y" to "height")) {
        val pixelKey = "surface_${dimension}_px"
        val pixels = body.positive(pixelKey, path)
        if ((body[pixelKey] as JsonPrimitive).content.any { it !in '0'..'9' }) {
            throw ContractException("$path: $pixelKey 必须为正整数")
        }
        val measurementKey = "effective_luminous_${dimension}_m"
        val measured = body.requireObject(measurementKey, path)
        val where = "$path: $measurementKey"
        val value = measured.positive("value", where)
        val error = measured.positive("error_estimate_m", where)
        measured.nonBlank("tool", where)
        if ("resolution_m" in measured) measured.positive("resolution_m", where)
        checkScale("m_per_px_$axis", value / pixels, "$measurementKey.value / $pixelKey")
        checkScale("uncertainty_m_per_px_$axis", error / pixels, "$measurementKey.error_estimate_m / $pixelKey")
        val key = "${dimension}_m"
        if (extrinsics != null && key in extrinsics.body) {
            val size = extrinsics.body.positive(key, extrinsics.path)
            if (abs(size - value) > error) {
                throw ContractException("${extrinsics.path}: $key=$size m 超出 $where 实测范围 $value ± $error m")
            }
        }
    }

    fun rotation(key: String): Double? {
        if (key !in body || body[key] == JsonNull) return null
        val degrees = body.requireNumber(key, path)
        if (degrees != 0.0 && degrees != 90.0 && degrees != 180.0 && degrees != 270.0) {
            throw ContractException("$path: $key 必须为 0/90/180/270 度")
        }
        return degrees
    }
    val capture = rotation("rotation_at_capture_deg")
    val measured = rotation("rotation_at_measurement_deg")
    if (capture != null && measured != null && capture != measured) {
        throw ContractException("$path: rotation_at_capture_deg 与 rotation_at_measurement_deg 不一致")
    }
}
