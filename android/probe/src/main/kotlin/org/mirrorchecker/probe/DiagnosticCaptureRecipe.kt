package org.mirrorchecker.probe

import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.mirrorchecker.contracts.Contracts
import org.mirrorchecker.contracts.JsonUtil

object DiagnosticCaptureRecipe {
    const val BRIGHTNESS = 1f
    const val SETTLE_MS = 300L
    const val TIMEOUT_MS = 4_000L
    const val STATION_SETTLE_MS = 750L

    val patterns: List<DiagnosticPattern> = java.util.Collections.unmodifiableList(
        DiagnosticPattern.builtIn().map {
            if (it.kind == PatternKind.GRAY_STEPS) DiagnosticPattern("diag_gray128", PatternKind.GRAY) else it
        },
    )

    fun toJson(deviceConfigHash: String, request: TrialRequest): JsonObject {
        val body = buildJsonObject {
            put("schema_version", Contracts.SCHEMA_VERSION)
            put("provenance", "device")
            put("recipe_id", "diagnostic-illumination")
            put("recipe_version", 1)
            put("patterns", buildJsonArray {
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
                            PatternKind.GRAY -> put("level", DiagnosticPattern.SOLID_GRAY_LEVEL)
                            else -> Unit
                        }
                    })
                }
            })
            put("display", buildJsonObject {
                put("region_normalized", buildJsonObject {
                    put("u0", 0)
                    put("v0", 0)
                    put("u1", 1)
                    put("v1", 1)
                })
                put("background_level", 128)
                put("amplitude_level", 127)
                put("brightness_setting", BRIGHTNESS)
            })
            put("camera", buildJsonObject {
                put("mode", request.mode)
                val exposure = request.requestedExposureTimeNs
                if (exposure == null) put("exposure_time_ns", JsonNull) else put("exposure_time_ns", exposure.toString())
                request.requestedSensitivityIso?.let { put("sensor_sensitivity_iso", it) }
                put("ae_locked", false)
            })
            put("wait_strategy", buildJsonObject {
                put("clock", "elapsedRealtimeNanos")
                put("origin", "surface_buffer_post")
                put("min_gap_ns", (SETTLE_MS * 1_000_000).toString())
                put("timeout_ns", (TIMEOUT_MS * 1_000_000).toString())
                put("station_settle_ns", (STATION_SETTLE_MS * 1_000_000).toString())
            })
            put("repeats", 1)
            put("quality_gates", buildJsonObject {
                put("timestamp_match", "exact")
                put("stationarity", "operator_fixed_mount")
                put("saturation", "record_y_endpoints")
            })
            put("applicable_calibration_id", JsonNull)
            put("applicable_device_config_hash", deviceConfigHash)
        }
        return JsonObject(body + ("recipe_hash" to kotlinx.serialization.json.JsonPrimitive(JsonUtil.canonicalSha256(body))))
    }
}