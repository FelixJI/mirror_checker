package org.mirrorchecker.probe

import kotlin.math.abs
import kotlin.math.hypot

/** 仿真用中央通道。参考安装、条带布局和 M 系原点的定义在整段扫描中固定。 */
data class ScanReference(val installation: String, val layout: String, val world: String) {
    init {
        require(listOf(installation, layout, world).all { it.isNotBlank() })
    }
}

/** 左右条各一个已配对的标签。每个标签按固定方向给出四个有序角点。 */
data class ScanCorner(val xPx: Double, val yPx: Double)

data class ScanObservation(
    val timeMs: Long,
    val reference: ScanReference,
    val left: List<ScanCorner>,
    val right: List<ScanCorner>,
    val centerYM: Double,
    val gyroRadSec: Double,
    val linearAccelerationMS2: Double,
    val uniquePose: Boolean,
    val stripsFixed: Boolean,
)

data class ScanLimits(
    val minStillMs: Long,
    val maxIntervalMs: Long,
    val maxDriftPx: Double,
    val maxGyroRadSec: Double,
    val maxAccelerationMS2: Double,
    val maxOffsetM: Double,
) {
    init {
        require(minStillMs > 0 && maxIntervalMs > 0)
        require(listOf(maxDriftPx, maxGyroRadSec, maxAccelerationMS2, maxOffsetM)
            .all { it.isFinite() && it > 0 })
    }
}

enum class ScanStatus { RELOCALIZE, WRONG_REFERENCE, MOVING, ALIGN, SETTLING, DIAGNOSTIC_READY, COMPLETE }

data class ScanVisit(
    val station: Int,
    val attemptId: String,
    val observation: ScanObservation,
    val reference: ScanReference,
    val previousAttemptId: String?,
)

/** 逐帧输入合成定位结果。这里的通过只允许开始一组诊断，组内复核由采集端另做。 */
class ScanGuide(
    private val reference: ScanReference,
    targetsYM: List<Double>,
    private val footprintM: Double,
    private val limits: ScanLimits,
    private val journal: ScanJournal? = null,
) {
    private val targets = targetsYM.toList()
    private val visits = mutableListOf<ScanVisit>()
    private var first: ScanObservation? = null
    private var lastTime: Long? = null
    private var ready: ScanObservation? = null

    init {
        require(targets.isNotEmpty() && targets.all { it.isFinite() })
        require(footprintM.isFinite() && footprintM > 0)
        journal?.read(reference, targets, footprintM, limits)?.forEach { visit ->
            // 恢复时只复核归档观测，不沿用先前的时间戳或等稳窗口。
            require(observe(visit.observation) == ScanStatus.SETTLING) { "已归档的站位观测无效" }
            visits.add(visit)
            first = null
            lastTime = null
        }
    }

    val completedAttempts: List<String> get() = visits.map { it.attemptId }
    val targetYM: Double? get() = targets.getOrNull(visits.size)

    /** 预计一维覆盖，重复经过同一位置只计算一次。 */
    fun estimatedCoverageM(): Double {
        var end = Double.NEGATIVE_INFINITY
        var total = 0.0
        for (center in visits.map { it.observation.centerYM }.sorted()) {
            val start = center - footprintM / 2
            val next = center + footprintM / 2
            total += (next - maxOf(start, end)).coerceAtLeast(0.0)
            end = next
        }
        return total
    }

    private fun reset(status: ScanStatus): ScanStatus {
        first = null
        ready = null
        return status
    }

    fun observe(frame: ScanObservation?): ScanStatus {
        val target = targetYM ?: return ScanStatus.COMPLETE
        ready = null
        if (frame == null) return reset(ScanStatus.RELOCALIZE)
        val last = lastTime
        if (frame.timeMs < 0 || (last != null && frame.timeMs <= last)) {
            return reset(ScanStatus.RELOCALIZE)
        }
        lastTime = frame.timeMs
        if (last != null && frame.timeMs - last > limits.maxIntervalMs) first = null
        if (frame.reference != reference || !frame.stripsFixed) return reset(ScanStatus.WRONG_REFERENCE)
        val corners = frame.left + frame.right
        if (!frame.uniquePose || frame.left.size != 4 || frame.right.size != 4 ||
            corners.distinct().size != 8 || corners.any { !it.xPx.isFinite() || !it.yPx.isFinite() } ||
            !frame.centerYM.isFinite()
        ) return reset(ScanStatus.RELOCALIZE)
        if (frame.gyroRadSec !in 0.0..limits.maxGyroRadSec ||
            frame.linearAccelerationMS2 !in 0.0..limits.maxAccelerationMS2
        ) return reset(ScanStatus.MOVING)
        if (abs(target - frame.centerYM) > limits.maxOffsetM) return reset(ScanStatus.ALIGN)
        val snapshot = frame.copy(left = frame.left.toList(), right = frame.right.toList())
        val anchor = first
        if (anchor == null) {
            first = snapshot
            return ScanStatus.SETTLING
        }
        // 固定窗口起点，避免把匀速、每帧微小的位移误判为静止。
        if ((anchor.left + anchor.right).zip(corners).any { (a, b) ->
                hypot(a.xPx - b.xPx, a.yPx - b.yPx) > limits.maxDriftPx
            }
        ) return reset(ScanStatus.MOVING)
        if (frame.timeMs - anchor.timeMs < limits.minStillMs) return ScanStatus.SETTLING
        ready = snapshot
        return ScanStatus.DIAGNOSTIC_READY
    }

    /** 仅在完整 attempt 落盘后登记；任意中断须调用 observe(null) 重新定位。 */
    fun recordCompleted(attemptId: String, nowMs: Long): ScanVisit {
        val observation = checkNotNull(ready) { "未完成重新定位和等稳" }
        require(attemptId.isNotBlank() && visits.none { it.attemptId == attemptId })
        reset(ScanStatus.RELOCALIZE)
        require(nowMs >= observation.timeMs && nowMs - observation.timeMs <= limits.maxIntervalMs)
        val visit = ScanVisit(visits.size, attemptId, observation, reference, visits.lastOrNull()?.attemptId)
        journal?.append(reference, targets, footprintM, limits, visits, visit)
        visits.add(visit)
        return visit
    }
}
