package org.mirrorchecker.probe

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.mirrorchecker.probe.QuickMode.FAR
import org.mirrorchecker.probe.QuickMode.SMALL_MIRROR
import org.mirrorchecker.probe.QuickMode.STANDARD
import org.mirrorchecker.probe.QuickPlace.LOWER
import org.mirrorchecker.probe.QuickPlace.MIDDLE
import org.mirrorchecker.probe.QuickPlace.SPOT
import org.mirrorchecker.probe.QuickPlace.UPPER
import org.mirrorchecker.probe.QuickResult.Direction
import org.mirrorchecker.probe.QuickResult.Reading

class QuickRoundTest {
    private val wider = Reading(54.0, 50.0, 0.08, Direction.WIDER)
    private val narrower = Reading(46.0, 50.0, -0.08, Direction.NARROWER)

    @Test
    fun `同值读数按保存顺序独立编号且只比较同点阵同位置`() {
        val first = QuickRound().add(STANDARD, UPPER, wider)!!
        val round = first.add(SMALL_MIRROR, UPPER, narrower)!!
            .add(STANDARD, UPPER, wider)!!
            .add(STANDARD, LOWER, narrower)!!

        assertEquals(listOf(QuickEntry(1L, UPPER, wider)), first.entries(STANDARD))
        assertTrue(first.entries(SMALL_MIRROR).isEmpty())
        assertEquals(listOf(QuickEntry(2L, UPPER, narrower)), round.entries(SMALL_MIRROR))
        assertEquals(
            listOf(QuickEntry(1L, UPPER, wider), QuickEntry(3L, UPPER, wider), QuickEntry(4L, LOWER, narrower)),
            round.entries(STANDARD),
        )
        assertEquals(RepeatStatus.SAME_DIRECTION, round.status(STANDARD, UPPER))
        assertEquals(RepeatStatus.ONE, round.status(SMALL_MIRROR, UPPER))
        assertEquals(RepeatStatus.ONE, round.status(STANDARD, LOWER))
        assertEquals(RepeatStatus.EMPTY, round.status(STANDARD, MIDDLE))
        val removed = round.remove(STANDARD, 1L)
        assertEquals(listOf(3L, 4L), removed.entries(STANDARD).map { it.number })
        assertEquals(RepeatStatus.ONE, removed.status(STANDARD, UPPER))
    }

    @Test
    fun `三种点阵交替保存时共用编号，各自限量、判断方向和清空`() {
        var round = QuickRound()
        repeat(12) {
            round = round.add(STANDARD, SPOT, wider)!!
                .add(SMALL_MIRROR, SPOT, narrower)!!
                .add(FAR, SPOT, if (it == 0) wider else narrower)!!
        }
        for (mode in QuickMode.entries) {
            assertTrue(round.isFull(mode))
            assertNull(round.add(mode, LOWER, wider))
        }
        assertEquals((3L..36L step 3).toList(), round.entries(FAR).map { it.number })
        assertEquals(RepeatStatus.MIXED, round.status(FAR, SPOT))

        val cleared = round.clear(FAR)
        assertEquals(RepeatStatus.EMPTY, cleared.status(FAR, SPOT))
        for (mode in listOf(STANDARD, SMALL_MIRROR)) {
            assertEquals(RepeatStatus.SAME_DIRECTION, round.status(mode, SPOT))
            assertEquals(round.entries(mode), cleared.entries(mode))
        }
        assertEquals(37L, cleared.add(FAR, SPOT, wider)!!.entries(FAR).single().number)
    }

    @Test
    fun `外部修改返回列表不影响记录本`() {
        val round = QuickRound().add(STANDARD, SPOT, wider)!!.add(STANDARD, SPOT, narrower)!!
        val exported = round.entries(STANDARD)
        try {
            (exported as? MutableList<*>)?.clear()
        } catch (_: UnsupportedOperationException) {
            // 只读列表也可以直接拒绝修改。
        }
        assertEquals(listOf(1L, 2L), round.entries(STANDARD).map { it.number })
    }

    @Test
    fun `仅删除指定点阵的编号并按剩余记录重算方向`() {
        val mixed = QuickRound().add(STANDARD, MIDDLE, wider)!!
            .add(STANDARD, MIDDLE, narrower)!!
            .add(STANDARD, MIDDLE, Reading(53.0, 50.0, 0.06, Direction.WIDER))!!
        val wrongMode = mixed.remove(SMALL_MIRROR, 2L)
        assertEquals(RepeatStatus.MIXED, wrongMode.status(STANDARD, MIDDLE))
        val same = wrongMode.remove(STANDARD, 2L)
        assertEquals(listOf(1L, 3L), same.entries(STANDARD).map { it.number })
        assertEquals(RepeatStatus.SAME_DIRECTION, same.status(STANDARD, MIDDLE))
        val one = same.remove(STANDARD, 3L)
        assertEquals(RepeatStatus.ONE, one.status(STANDARD, MIDDLE))
        assertEquals(RepeatStatus.EMPTY, one.remove(STANDARD, 1L).status(STANDARD, MIDDLE))
        assertEquals(RepeatStatus.MIXED, mixed.status(STANDARD, MIDDLE))
    }

    @Test
    fun `相近是独立方向类别且不按相对差正负拆分`() {
        val similar = QuickRound().add(SMALL_MIRROR, SPOT, Reading(49.0, 50.0, -0.02, Direction.SIMILAR))!!
            .add(SMALL_MIRROR, SPOT, Reading(51.0, 50.0, 0.02, Direction.SIMILAR))!!
        assertEquals(RepeatStatus.SAME_DIRECTION, similar.status(SMALL_MIRROR, SPOT))
        val mixed = similar.add(SMALL_MIRROR, SPOT, wider)!!
        assertEquals(RepeatStatus.MIXED, mixed.status(SMALL_MIRROR, SPOT))
    }

    @Test
    fun `清空只影响所选点阵且全部清空后仍沿用下一编号`() {
        val both = QuickRound().add(SMALL_MIRROR, SPOT, narrower)!!.add(STANDARD, LOWER, wider)!!
        val cleared = both.clear(STANDARD)
        assertTrue(cleared.entries(STANDARD).isEmpty())
        assertEquals(listOf(QuickEntry(1L, SPOT, narrower)), cleared.entries(SMALL_MIRROR))
        val next = cleared.clear(SMALL_MIRROR).add(STANDARD, SPOT, wider)!!
        assertTrue(next.entries(SMALL_MIRROR).isEmpty())
        assertEquals(3L, next.entries(STANDARD).single().number)
        assertEquals(RepeatStatus.ONE, both.status(STANDARD, LOWER))
    }

    @Test
    fun `每套点阵最多十二条且满时保留原记录直到主动删除`() {
        var full = QuickRound()
        repeat(12) { full = full.add(STANDARD, UPPER, wider)!! }
        assertTrue(full.isFull(STANDARD))
        assertNull(full.add(STANDARD, LOWER, narrower))
        assertEquals((1L..12L).toList(), full.entries(STANDARD).map { it.number })
        assertFalse(full.isFull(SMALL_MIRROR))
        val freed = full.add(SMALL_MIRROR, UPPER, narrower)!!.remove(STANDARD, 12L)
        assertFalse(freed.isFull(STANDARD))
        val refilled = freed.add(STANDARD, LOWER, narrower)!!
        assertTrue(refilled.isFull(STANDARD))
        assertEquals(QuickEntry(14L, LOWER, narrower), refilled.entries(STANDARD).last())
        assertEquals(13L, refilled.entries(SMALL_MIRROR).single().number)
    }
}
