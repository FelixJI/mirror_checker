package org.mirrorchecker.probe

import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class ScanGuideTest {
    private val ref = ScanReference("installation", "layout", "M")
    private val limits = ScanLimits(200, 110, 1.0, .02, .05, .005)
    private val guide = ScanGuide(ref, listOf(0.0, .07, 0.0), .1, limits)

    private fun frame(t: Long, y: Double = 0.0, shift: Double = 0.0): ScanObservation {
        fun tag(x: Double) = listOf(
            ScanCorner(x, 0.0), ScanCorner(x+50, 0.0),
            ScanCorner(x+50, 50.0), ScanCorner(x, 50.0),
        )
        return ScanObservation(t, ref, tag(shift), tag(200+shift), y, 0.0, 0.0, true, true)
    }

    private fun settle(start: Long, y: Double = 0.0) {
        assertEquals(ScanStatus.SETTLING, guide.observe(frame(start, y)))
        assertEquals(ScanStatus.SETTLING, guide.observe(frame(start+100, y)))
        assertEquals(ScanStatus.DIAGNOSTIC_READY, guide.observe(frame(start+200, y)))
    }

    @Test
    fun reacquireAndReturn() {
        settle(0)
        guide.recordCompleted("a", 200)
        assertEquals(ScanStatus.ALIGN, guide.observe(frame(300)))
        assertEquals(ScanStatus.RELOCALIZE, guide.observe(null))
        settle(400, .07)
        assertEquals("a", guide.recordCompleted("b", 600).previousAttemptId)
        settle(700)
        assertThrows(IllegalArgumentException::class.java) { guide.recordCompleted("a", 900) }
        assertEquals("b", guide.recordCompleted("c", 900).previousAttemptId)
        assertEquals(.17, guide.estimatedCoverageM(), 1e-10)
        assertEquals(ScanStatus.COMPLETE, guide.observe(null))
    }

    @Test
    fun constantVelocityWithQuietImu() {
        guide.observe(frame(0))
        guide.observe(frame(100, shift = .6))
        assertEquals(ScanStatus.MOVING, guide.observe(frame(200, shift = 1.2)))
        assertThrows(IllegalStateException::class.java) { guide.recordCompleted("a", 200) }
    }

    @Test
    fun failureInvalidatesPreviousPermission() {
        val invalid = listOf(
            null,
            frame(0).copy(reference = ref.copy(world = "M2")),
            frame(0).copy(stripsFixed = false),
            frame(0).copy(uniquePose = false),
            frame(0).copy(gyroRadSec = Double.NaN),
            frame(0).copy(linearAccelerationMS2 = .2),
            frame(0).copy(left = emptyList()),
        )
        invalid.forEachIndexed { i, observation ->
            val start = i * 400L
            settle(start)
            guide.observe(observation?.copy(timeMs = start+300))
            assertThrows(IllegalStateException::class.java) { guide.recordCompleted("a", start+300) }
        }
    }

    @Test
    fun gapsAndStaleFrames() {
        guide.observe(frame(0))
        settle(300)
        assertThrows(IllegalArgumentException::class.java) { guide.recordCompleted("a", 700) }
        assertEquals(ScanStatus.RELOCALIZE, guide.observe(frame(500)))
        assertThrows(IllegalStateException::class.java) { guide.recordCompleted("a", 500) }
    }
}
