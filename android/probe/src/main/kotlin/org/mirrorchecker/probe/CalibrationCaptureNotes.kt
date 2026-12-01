package org.mirrorchecker.probe

import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import java.time.Instant

enum class CalibrationCapturePurpose(val wireName: String, val label: String) {
    FIT("fit", "拟合集"),
    HOLDOUT("holdout", "留出集"),
}

data class MeasuredScreenSize(val widthMm: Double, val heightMm: Double) {
    init {
        require(widthMm.isFinite() && heightMm.isFinite() && widthMm > 0 && heightMm > 0)
    }
}

/** 在启动一组采集时生成快照，当前姿态与设备固定设置各占一个条目。 */
fun calibrationCaptureNotes(
    operator: String,
    purpose: CalibrationCapturePurpose,
    runLabel: String,
    poseLabel: String,
    screenSize: MeasuredScreenSize?,
    now: Instant = Instant.now(),
): CaptureNotes {
    val run = runLabel.trim().ifBlank { "unnamed" }
    val pose = poseLabel.trim().ifBlank { "unknown" }
    val timestamp = now.toString()
    return CaptureNotes(
        operator.trim().ifBlank { "unknown" },
        listOf(
            buildJsonObject {
                put("time_utc", timestamp)
                put("kind", "pose")
                put("run_label", run)
                put("purpose", purpose.wireName)
                put("pose_label", pose)
                put("note", "姿态 $pose（${purpose.label}，$run）")
            },
            buildJsonObject {
                put("time_utc", timestamp)
                put("kind", "setup")
                put("screen_measured_mm", buildJsonObject {
                    put("present", screenSize != null)
                    if (screenSize != null) {
                        put("width_mm", screenSize.widthMm)
                        put("height_mm", screenSize.heightMm)
                    }
                })
                put(
                    "note",
                    if (screenSize == null) "未实测屏幕显示区尺寸（unknown）"
                    else "屏幕显示区实测 ${screenSize.widthMm}×${screenSize.heightMm} mm（人工记录）",
                )
            },
        ),
    )
}
