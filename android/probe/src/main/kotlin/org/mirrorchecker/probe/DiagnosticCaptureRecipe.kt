package org.mirrorchecker.probe

import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.mirrorchecker.contracts.Contracts
import org.mirrorchecker.contracts.JsonUtil

/**
 * 会话采集配方的共同口径：不可变的图案序列、recipe.json 生成与 attempt 级附加记录。
 *
 * 现有两种：PR-04 诊断五帧（[DiagnosticCaptureRecipe]）与 H05 标定配方（[CalibrationCaptureRecipe]）。
 * 两者都只用既有 recipe 1.0 schema 表达，经同一 Kotlin/Python 校验器；区别只在图案与质量门说明。
 */
abstract class SessionRecipe(val recipeId: String, val recipeVersion: Int) {
    /** 按显示顺序排列的图案；会话的 expected_frames 与帧序列都由此确定。 */
    abstract val patterns: List<DiagnosticPattern>

    /** 生成 recipe.json（含 recipe_hash）；[applicableCalibrationId] 为 null 表示显式无标定。 */
    fun toJson(deviceConfigHash: String, request: TrialRequest, applicableCalibrationId: String? = null): JsonObject {
        val body = buildJsonObject {
            put("schema_version", Contracts.SCHEMA_VERSION)
            put("provenance", "device")
            put("recipe_id", recipeId)
            put("recipe_version", recipeVersion)
            put("patterns", patternsJson())
            put("display", displayJson())
            put("camera", cameraJson(request))
            put("wait_strategy", waitStrategyJson())
            put("repeats", 1)
            put("quality_gates", qualityGatesJson())
            put("applicable_calibration_id", applicableCalibrationId?.let { JsonPrimitive(it) } ?: JsonNull)
            put("applicable_device_config_hash", deviceConfigHash)
            extrasJson().forEach { (key, value) -> put(key, value) }
        }
        return JsonObject(body + ("recipe_hash" to JsonPrimitive(JsonUtil.canonicalSha256(body))))
    }

    /** 写入 attempt.json 的 displayed_screen_points 对象（如标定配方的实际屏幕像素点）；诊断配方没有，返回 null。 */
    open fun attemptExtras(display: DisplaySnapshot): JsonObject? = null

    /** patterns[] 的契约字段；额外说明字段（如 mask.encoding）允许与既有字段并存。 */
    private fun patternsJson() = buildJsonArray {
        patterns.forEachIndexed { index, pattern ->
            add(buildJsonObject {
                put("pattern_id", pattern.patternId)
                put("kind", pattern.kind.wireName)
                put("display_order", index)
                when (pattern.kind) {
                    PatternKind.FRINGE -> {
                        put("direction_deg", pattern.directionDeg)
                        put("frequency_cycles_per_pattern", pattern.cycles)
                        put("phase_shift_rad", pattern.phaseShiftRad)
                    }
                    PatternKind.GRAY -> put("level", pattern.level)
                    PatternKind.MASK -> put("mask", buildJsonObject {
                        put("encoding", ScreenDot.ENCODING)
                        put("code_bit", pattern.codeBit)
                    })
                    else -> Unit
                }
            })
        }
    }

    /** recipe 级额外字段（标定配方用它登记屏幕点表与规则）；默认无。 */
    protected open fun extrasJson(): Map<String, kotlinx.serialization.json.JsonElement> = emptyMap()

    protected open fun qualityGatesJson(): JsonObject = buildJsonObject {
        put("timestamp_match", "exact")
        put("stationarity", "operator_fixed_mount")
        put("saturation", "record_y_endpoints")
    }

    protected fun displayJson(): JsonObject = buildJsonObject {
        put("region_normalized", buildJsonObject {
            put("u0", 0)
            put("v0", 0)
            put("u1", 1)
            put("v1", 1)
        })
        put("background_level", 128)
        put("amplitude_level", 127)
        put("brightness_setting", DiagnosticCaptureRecipe.BRIGHTNESS)
    }

    protected open fun cameraJson(request: TrialRequest): JsonObject = buildJsonObject {
        put("mode", request.mode)
        val exposure = request.requestedExposureTimeNs
        if (exposure == null) put("exposure_time_ns", JsonNull) else put("exposure_time_ns", exposure.toString())
        request.requestedSensitivityIso?.let { put("sensor_sensitivity_iso", it) }
        put("ae_locked", false)
    }

    protected fun waitStrategyJson(): JsonObject = buildJsonObject {
        put("clock", "elapsedRealtimeNanos")
        put("origin", "surface_buffer_post")
        put("min_gap_ns", (DiagnosticCaptureRecipe.SETTLE_MS * 1_000_000).toString())
        put("timeout_ns", (DiagnosticCaptureRecipe.TIMEOUT_MS * 1_000_000).toString())
        put("station_settle_ns", (DiagnosticCaptureRecipe.STATION_SETTLE_MS * 1_000_000).toString())
    }
}

object DiagnosticCaptureRecipe : SessionRecipe("diagnostic-illumination", 1) {
    const val BRIGHTNESS = 1f
    const val SETTLE_MS = 300L
    const val TIMEOUT_MS = 4_000L
    const val STATION_SETTLE_MS = 750L

    /** PR-04 诊断五帧（黑、白、灰 128、竖/横低频条纹）；内容保持兼容，不随 H05 改变。 */
    override val patterns: List<DiagnosticPattern> = java.util.Collections.unmodifiableList(
        DiagnosticPattern.builtIn().map {
            if (it.kind == PatternKind.GRAY_STEPS) DiagnosticPattern("diag_gray128", PatternKind.GRAY) else it
        },
    )
}
