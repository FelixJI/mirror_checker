package org.mirrorchecker.probe

import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class QuickAimTest {
    private fun display(w: Int = 1080, h: Int = 2400) = DisplaySnapshot(w, h, 0, "portrait", 60.0)

    private fun QuickTarget.dots(centerOn: Boolean) = buildSet {
        forEachDot(centerOn) { x, y -> add(x to y) }
    }

    @Test
    fun `奇偶尺寸和短竖屏均以两帧共有的十二个圆心为准`() {
        val screens = listOf(display(), display(1080, 2401), display(1081, 2401), display(1080, 1205))
        for (screen in screens) for (mode in QuickMode.entries) {
            val grid = QuickTarget.forDisplay(screen, mode)
            val points = grid.dots(false) intersect grid.dots(true)
            assertEquals(12, points.size)
            val x = points.map { it.first + 0.5 }.average().toFloat()
            val y = points.map { it.second + 0.5 }.average().toFloat()
            val aim = QuickAim.forDisplay(screen, mode, 0.5f)
            assertEquals(x, aim.targetXPx, 0f)
            assertEquals(y, aim.targetYPx, 0f)
            assertEquals((screen.surfaceWidthPx / 2f + x) / 2f, aim.aimXPx, 0f)
            assertEquals((screen.surfaceHeightPx / 25f + y) / 2f, aim.aimYPx, 0.0001f)
        }
    }

    @Test
    fun `前摄左右移动只让对准标记横移一半，允许到达两端`() {
        val screen = display()
        for (mode in QuickMode.entries) {
            val center = QuickAim.forDisplay(screen, mode, 0.5f)
            for ((fraction, x) in listOf(0f to 0f, 0.25f to 270f, 0.75f to 810f, 1f to 1080f)) {
                val aim = QuickAim.forDisplay(screen, mode, fraction)
                assertEquals(x, aim.lensXPx, 0f)
                assertEquals(96f, aim.lensYPx, 0f)
                assertEquals(center.targetXPx, aim.targetXPx, 0f)
                assertEquals(center.targetYPx, aim.targetYPx, 0f)
                assertEquals((x - 540f) / 2f, aim.aimXPx - center.aimXPx, 0f)
                assertEquals(center.aimYPx, aim.aimYPx, 0f)
            }
        }
    }

    @Test
    fun `宽高相同但倒置或自然横屏时不沿用顶部前摄示意`() {
        val upright = display()
        val otherDirections = listOf(
            upright.copy(rotationDeg = 180),
            upright.copy(naturalOrientation = "landscape", rotationDeg = 90),
            upright.copy(naturalOrientation = "landscape", rotationDeg = 270),
        )
        for (mode in QuickMode.entries) {
            val expected = QuickTarget.forDisplay(upright, mode)
            for (other in otherDirections) {
                assertThrows(IllegalArgumentException::class.java) {
                    QuickAim.forDisplay(other, mode, 0.25f)
                }
                val actual = QuickTarget.forDisplay(other, mode)
                for (centerOn in listOf(false, true)) assertEquals(expected.dots(centerOn), actual.dots(centerOn))
            }
        }
    }

    @Test
    fun `拒绝越界和非有限的前摄位置`() {
        for (x in listOf(-0.01f, 1.01f, Float.NaN, Float.NEGATIVE_INFINITY, Float.POSITIVE_INFINITY)) {
            assertThrows(IllegalArgumentException::class.java) {
                QuickAim.forDisplay(display(), QuickMode.STANDARD, x)
            }
        }
    }

    @Test
    fun `横屏或点距不足或中心验证点被遮挡时不提供对准坐标`() {
        for (mode in QuickMode.entries) {
            val (x, y) = QuickTarget.forDisplay(display(), mode).dots(true).last()
            val blocked = display().copy(occlusionsPx = listOf(RectPx(x, y, 1, 1)))
            for (screen in listOf(display(2400, 1080), display(96, 320), blocked)) {
                assertThrows(IllegalArgumentException::class.java) {
                    QuickAim.forDisplay(screen, mode, 0.5f)
                }
            }
        }
    }
}
