package org.mirrorchecker.contracts

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull
import kotlin.math.abs
import kotlin.math.hypot
import kotlin.math.sqrt

private const val ORTHONORMAL_TOL = 1e-6
private val geometryEvidenceFields = setOf(
    "views", "max_pose_rms_px", "camera_matrix_px", "observability_ratio",
    "T_C_D", "independent_center_distance", "center_distance_error_m",
)

/**
 * 只核对这一条外部几何记录能自证的关系。每项独立取样，来源无须与其他条目相同。
 * 旧档仅有 K、distortion、尺寸或标量时返回 false。按键出现识别，缺项或 null 不能降级成旧档。
 */
internal fun checkGeometryEvidence(kind: String, doc: JsonObject, where: String): Boolean {
    if (kind != "camera_intrinsics" && kind != "screen_extrinsics") return false
    if (geometryEvidenceFields.none { it in doc }) return false

    // 共用入口已将显式绑定与索引比对。独立工具输出不要求 calibration_id。
    if (doc.requireString("kind", where) != kind) throw ContractException("$where: kind 必须为 $kind")
    for (key in listOf("schema_version", "status", "provenance", "device_config_hash")) doc.label(key, where)
    val size = doc.geometryImageSize(where)
    val limit = doc.positive("max_pose_rms_px", where)
    val screen = kind == "screen_extrinsics"
    if (screen) checkExtrinsics(doc, where) else checkIntrinsics(doc, size, where)
    if ("parameter_uncertainty" in doc) checkUncertainty(doc, screen, where)
    checkViews(doc.requireArray("views", where), limit, screen, where)
    return true
}

internal fun JsonObject.geometryImageSize(where: String): Pair<Int, Int> {
    val size = requireArray("image_size_px", where)
    if (size.size != 2) throw ContractException("$where: image_size_px 必须包含宽和高")
    fun dimension(i: Int): Int = (size[i] as? JsonPrimitive)?.takeUnless { it.isString }?.content
        ?.toIntOrNull()?.takeIf { it > 0 } ?: throw ContractException("$where: image_size_px[$i] 必须为正整数")
    return dimension(0) to dimension(1)
}

private fun JsonObject.label(key: String, where: String): String =
    requireString(key, where).also { if (it.isBlank()) throw ContractException("$where: $key 必须是非空字符串") }

private fun JsonObject.positive(key: String, where: String): Double =
    requireNumber(key, where).also { if (it <= 0.0) throw ContractException("$where: $key 必须为正") }

private fun JsonElement.number(where: String): Double =
    (this as? JsonPrimitive)?.takeUnless { it.isString }?.doubleOrNull?.takeIf { it.isFinite() }
        ?: throw ContractException("$where 必须是有限数值")

private fun JsonElement?.vector3(where: String): DoubleArray {
    if (this !is JsonArray || size != 3) throw ContractException("$where 必须是三个数值的数组")
    return DoubleArray(3) { i -> this[i].number("$where[$i]") }
}

private fun checkUncertainty(doc: JsonObject, screen: Boolean, where: String) {
    val path = "$where.parameter_uncertainty"
    val entries = doc.requireObject("parameter_uncertainty", where)
    val units = if (screen) {
        if (doc.label("rotation_uncertainty_convention", where) != "R_true = Exp([delta_r_C]x) @ R_C_D") {
            throw ContractException("$where: rotation_uncertainty_convention 与解算器不符")
        }
        mapOf("rx" to "rad", "ry" to "rad", "rz" to "rad", "tx" to "m", "ty" to "m", "tz" to "m")
    } else {
        mapOf("fx" to "px", "fy" to "px", "cx" to "px", "cy" to "px", "skew" to "px",
            "k1" to "1", "k2" to "1", "p1" to "1", "p2" to "1", "k3" to "1")
    }
    if (entries.keys != units.keys) throw ContractException("$path 必须完整列出 ${units.keys}")
    for ((name, unit) in units) {
        val item = entries.requireObject(name, path)
        val at = "$path.$name"
        if (item.label("unit", at) != unit) throw ContractException("$at.unit 必须为 $unit")
        item.label("source", at)
        val fields = setOf("unit", "source", "status")
        val expected = when (item.label("status", at)) {
            "unknown" -> {
                item.label("reason", at)
                fields + "reason"
            }
            "reported" -> {
                item.positive("value", at)
                if (item.label("basis", at) !in setOf("standard_uncertainty", "absolute_bound")) {
                    throw ContractException("$at.basis 必须是标准不确定度或绝对误差界")
                }
                fields + setOf("value", "basis")
            }
            else -> throw ContractException("$at.status 必须为 reported 或 unknown")
        }
        if (item.keys != expected) throw ContractException("$at 字段与不确定度状态不符")
    }
}

private fun checkViews(views: JsonArray, limit: Double, screen: Boolean, where: String) {
    val poses = mutableSetOf<String>()
    val sources = mutableSetOf<String>()
    val planes = mutableListOf<ReferencePlane>()
    var fit = 0
    for ((i, element) in views.withIndex()) {
        val path = "$where: views[$i]"
        val view = element as? JsonObject ?: throw ContractException("$path 必须是对象")
        if (!poses.add(view.label("pose_id", path))) throw ContractException("$path: pose_id 重复")
        if (!sources.add(view.label("source", path))) throw ContractException("$path: source 重复")
        when (view.requireString("split", path)) {
            "fit" -> fit++
            "holdout" -> Unit
            else -> throw ContractException("$path: split 必须是 fit 或 holdout")
        }
        val rms = view.requireNumber("rms_px", path)
        if (rms < 0 || rms > limit) {
            throw ContractException("$path: rms_px=$rms 必须在 0 至 max_pose_rms_px=$limit 之间")
        }
        if (screen) {
            val plane = view.requireObject("reference_plane", path)
            planes.add(checkPlane(plane, "$path.reference_plane", planes))
        }
    }
    if (fit < 3 || fit == views.size) {
        throw ContractException("$where: views 至少需要三个独立 fit 姿态和一个 holdout 姿态")
    }
}

private class ReferencePlane(val normal: DoubleArray, val offset: Double)

private fun checkPlane(plane: JsonObject, path: String, previous: List<ReferencePlane>): ReferencePlane {
    plane.label("source", path)
    val n = plane["unit_normal_C"].vector3("$path.unit_normal_C")
    if (abs(sqrt(n.sumOf { it * it }) - 1.0) > ORTHONORMAL_TOL) {
        throw ContractException("$path.unit_normal_C 必须是单位向量")
    }
    val offset = plane.positive("offset_m", path)
    for (other in previous) {
        if (abs(offset - other.offset) >= 1e-4) continue
        val distance = sqrt(n.indices.sumOf { i ->
            val d = n[i] - other.normal[i]
            d * d
        })
        if (distance < 1e-3) throw ContractException("$path 与已有参考平面姿态重合")
    }
    return ReferencePlane(n, offset)
}

private fun JsonObject.names(key: String, where: String): List<String> =
    requireArray(key, where).mapIndexed { i, value ->
        (value as? JsonPrimitive)?.takeIf { it.isString && it.content.isNotBlank() }?.content
            ?: throw ContractException("$where: $key[$i] 必须是非空系数名")
    }

private fun checkIntrinsics(doc: JsonObject, size: Pair<Int, Int>, where: String) {
    val rows = doc.requireArray("camera_matrix_px", where)
    if (rows.size != 3) throw ContractException("$where: camera_matrix_px 必须是 3×3 矩阵")
    val k = rows.mapIndexed { i, row -> row.vector3("$where: camera_matrix_px[$i]") }
    if (k[0][0] <= 0 || k[1][1] <= 0) throw ContractException("$where: camera_matrix_px 的 fx、fy 必须为正")
    if (k[0][1] != 0.0 || k[1][0] != 0.0 || k[2][0] != 0.0 || k[2][1] != 0.0 || k[2][2] != 1.0) {
        throw ContractException("$where: camera_matrix_px 必须形如 [[fx,0,cx],[0,fy,cy],[0,0,1]]")
    }
    if (k[0][2] !in 0.0..size.first.toDouble() || k[1][2] !in 0.0..size.second.toDouble()) {
        throw ContractException("$where: camera_matrix_px 的主点超出 image_size_px 边界")
    }
    if (doc["pixel_origin"] != JsonPrimitive("top_left_pixel_corner")) {
        throw ContractException("$where: pixel_origin 必须为 top_left_pixel_corner")
    }
    if (doc["distortion_model"] != JsonPrimitive("brown_conrady")) {
        throw ContractException("$where: distortion_model 必须为 brown_conrady")
    }
    val order = doc.names("distortion_order", where)
    if (order != listOf("k1", "k2", "p1", "p2", "k3")) {
        throw ContractException("$where: distortion_order 应为 k1, k2, p1, p2, k3")
    }
    val coefficients = doc.requireArray("distortion_coefficients", where)
    if (coefficients.size != order.size) {
        throw ContractException("$where: distortion_coefficients 与 distortion_order 必须一一对应")
    }
    val fixed = doc.names("fixed_zero", where)
    if (fixed.size != 2 || fixed.toSet() != setOf("k3", "skew")) {
        throw ContractException("$where: fixed_zero 必须声明 k3 和 skew")
    }
    for ((i, name) in order.withIndex()) {
        val value = coefficients[i].number("$where: distortion_coefficients[$i]")
        if (name in fixed && value != 0.0) {
            throw ContractException("$where: fixed_zero 声明 $name 为零，但 distortion_coefficients[$i]=$value")
        }
    }
    doc.label("board_source", where)
    if (doc.requireNumber("observability_ratio", where) !in 1e-6..1.0) {
        throw ContractException("$where: observability_ratio 必须在 1e-6 至 1 之间")
    }
}

private fun checkRotation(r: Array<DoubleArray>, path: String) {
    for (i in 0..2) for (j in i..2) {
        val dot = r.sumOf { row -> row[i] * row[j] }
        val expected = if (i == j) 1.0 else 0.0
        if (abs(dot - expected) > ORTHONORMAL_TOL) throw ContractException("$path 必须是正交矩阵")
    }
    val det = r[0][0] * (r[1][1] * r[2][2] - r[1][2] * r[2][1]) -
        r[0][1] * (r[1][0] * r[2][2] - r[1][2] * r[2][0]) +
        r[0][2] * (r[1][0] * r[2][1] - r[1][1] * r[2][0])
    if (abs(det - 1.0) > ORTHONORMAL_TOL) throw ContractException("$path 必须是行列式为 +1 的右手旋转")
}

private fun checkExtrinsics(doc: JsonObject, where: String) {
    val transform = Transform.fromMapping(doc["T_C_D"], "$where: T_C_D")
    if (transform.fromFrame != "D" || transform.toFrame != "C") {
        throw ContractException("$where: T_C_D 必须 from_frame=D、to_frame=C")
    }
    checkRotation(transform.rotation, "$where: T_C_D.rotation")
    if (doc.label("screen_axes", where) != "center; x right, y up, z toward viewer") {
        throw ContractException("$where: screen_axes 必须以屏幕中心为原点，x 向右、y 向上、z 朝观察者")
    }
    doc.positive("width_m", where)
    doc.positive("height_m", where)
    doc.label("display_measurement_source", where)

    val baseline = doc.requireObject("independent_center_distance", where)
    val path = "$where: independent_center_distance"
    baseline.label("source", path)
    val distance = baseline.positive("distance_m", path)
    val tolerance = baseline.positive("tolerance_m", path)
    val error = doc.requireNumber("center_distance_error_m", where)
    if (error < 0 || error > tolerance) {
        throw ContractException("$where: center_distance_error_m=$error 必须在 0 至 tolerance_m=$tolerance 之间")
    }
    // D 原点为屏幕中心，变换到 C 后即平移向量。容差约束实际绝对偏差，舍入容限只用于比对申报值。
    val (x, y, z) = transform.translationM
    val actual = abs(hypot(hypot(x, y), z) - distance)
    if (actual > tolerance || abs(actual - error) > maxOf(1e-12, 1e-8 * maxOf(actual, error))) {
        throw ContractException(
            "$where: T_C_D.translation_m 平移模与独立 distance_m 的偏差为 $actual m，" +
                "申报 center_distance_error_m=$error，容差 tolerance_m=$tolerance"
        )
    }
}
