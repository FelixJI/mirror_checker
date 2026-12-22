package org.mirrorchecker.probe

import java.io.File
import java.io.UTFDataFormatException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class ScanJournalTest {
    @get:Rule val directory = TemporaryFolder()
    private val ref = ScanReference("fixture", "strips", "M")
    private val completed = mutableListOf("a", "b")
    private val journal by lazy {
        ScanJournal(File(directory.root, "visits.bin")) {
            it.reference == ref && completed.getOrNull(it.station) == it.attemptId
        }
    }

    private fun open(reference: ScanReference = ref) = ScanGuide(
        reference, listOf(0.0, .07), .10, ScanLimits(100, 110, 1.0, .02, .05, .005), journal,
    )

    private fun settle(guide: ScanGuide) {
        val corners = List(8) { ScanCorner(it.toDouble(), (it % 2).toDouble()) }
        val frame = ScanObservation(0, ref, corners.take(4), corners.drop(4), guide.targetYM!!, 0.0, 0.0, true, true)
        assertEquals(ScanStatus.SETTLING, guide.observe(frame))
        assertEquals(ScanStatus.DIAGNOSTIC_READY, guide.observe(frame.copy(timeMs = 100)))
    }

    @Test
    fun reopenAndValidateBindings() {
        val first = open()
        val stale = open()
        settle(first)
        first.recordCompleted("a", 100)
        settle(stale)
        assertThrows(IllegalStateException::class.java) { stale.recordCompleted("a", 100) }
        assertThrows(IllegalArgumentException::class.java) { open(ref.copy(world = "other")) }
        val next = open()
        assertEquals(listOf("a"), next.completedAttempts)
        assertThrows(IllegalStateException::class.java) { next.recordCompleted("b", 100) }
        settle(next)
        next.recordCompleted("b", 100)
        assertEquals(listOf("a", "b"), open().completedAttempts)
        completed.removeAt(0)
        assertThrows(IllegalArgumentException::class.java) { open() }
    }

    @Test
    fun failWhileWritingTemporarySnapshot() {
        val first = open()
        settle(first)
        first.recordCompleted("a", 100)
        val next = open()
        settle(next)
        completed[1] = "b".repeat(65536)
        assertThrows(UTFDataFormatException::class.java) { next.recordCompleted(completed[1], 100) }
        assertEquals(listOf("a"), next.completedAttempts)
        assertEquals(listOf("a"), open().completedAttempts)
        assertEquals(listOf("visits.bin"), directory.root.list()!!.toList())
    }
}
