package org.mirrorchecker.probe

import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import org.mirrorchecker.probe.QuickResult.Direction

class QuickTargetTest {
    private fun display(w: Int = 1080, h: Int = 2400) = DisplaySnapshot(w, h, 0, "portrait", 60.0)

    private fun QuickTarget.dots(centerOn: Boolean): List<Pair<Int, Int>> = buildList {
        forEachDot(centerOn) { x, y -> add(x to y) }
    }

    private fun QuickTarget.assertPattern(
        columns: List<Int>,
        rows: List<Int>,
        sides: List<Pair<Int, Int>>,
        center: Pair<Int, Int>,
        radius: Int,
    ) {
        val grid = rows.flatMap { y -> columns.map { x -> x to y } }
        assertEquals(grid + sides, dots(centerOn = false))
        assertEquals(grid + center, dots(centerOn = true))
        assertEquals(radius, radiusPx)
    }

    @Test
    fun `标准模式保留奇偶尺寸下每个测量点和验证点的原坐标`() {
        // 奇数点距下，高度多一像素时原布局仍从同一行开始。
        for (h in listOf(2400, 2401)) {
            QuickTarget.forDisplay(display(1080, h), QuickMode.STANDARD).assertPattern(
                listOf(180, 539, 898), listOf(661, 1020, 1379, 1738),
                listOf(359 to 1199, 718 to 1199), 539 to 1199, radius = 50,
            )
        }
        QuickTarget.forDisplay(display(1081, 2401), QuickMode.STANDARD).assertPattern(
            listOf(180, 540, 900), listOf(660, 1020, 1380, 1740),
            listOf(360 to 1200, 720 to 1200), 540 to 1200, radius = 50,
        )
    }

    @Test
    fun `小镜模式横纵等距缩小并上移到屏幕四分之一处，两帧只切换验证点`() {
        QuickTarget.forDisplay(display(), QuickMode.SMALL_MIRROR).assertPattern(
            listOf(324, 539, 754), listOf(277, 492, 707, 922),
            listOf(431 to 599, 646 to 599), 539 to 599, radius = 30,
        )
    }

    @Test
    fun `短竖屏下小镜点距向下取整且首行保留半个点距`() {
        QuickTarget.forDisplay(display(1080, 1205), QuickMode.SMALL_MIRROR).assertPattern(
            listOf(359, 539, 719), listOf(90, 270, 450, 630),
            listOf(449 to 360, 629 to 360), 539 to 360, radius = 25,
        )
    }

    @Test
    fun `远距按宽度或短竖屏高度放大，奇偶点距均居中等距且只切换验证点`() {
        QuickTarget.forDisplay(display(720, 1600), QuickMode.FAR).assertPattern(
            listOf(51, 359, 667), listOf(337, 645, 953, 1261),
            listOf(205 to 799, 513 to 799), 359 to 799, radius = 43,
        )
        QuickTarget.forDisplay(display(1081, 1205), QuickMode.FAR).assertPattern(
            listOf(179, 540, 901), listOf(60, 421, 782, 1143),
            listOf(359 to 601, 720 to 601), 540 to 601, radius = 51,
        )
    }

    @Test
    fun `远距在最小屏和宽高限制交界处也大于标准且所有圆边留在屏内`() {
        val screens = listOf(
            display(97, 129), display(97, 137), display(97, 138), display(97, 139),
            display(1080, 1205), display(1081, 2401), display(Int.MAX_VALUE - 1, Int.MAX_VALUE),
        )
        for (screen in screens) {
            val target = QuickTarget.forDisplay(screen, QuickMode.FAR)
            val r = target.radiusPx
            assertTrue(r > QuickTarget.forDisplay(screen, QuickMode.STANDARD).radiusPx)
            for ((x, y) in target.dots(false) + target.dots(true).last()) {
                assertTrue(x in r until (screen.surfaceWidthPx - r))
                assertTrue(y in r until (screen.surfaceHeightPx - r))
            }
        }
    }

    @Test
    fun `任一测量点或验证点单独被遮住一个边缘像素也拒绝开始拍摄`() {
        for (mode in QuickMode.entries) {
            val target = QuickTarget.forDisplay(display(), mode)
            val points = target.dots(false) + target.dots(true).last()
            for ((x, y) in points) {
                val pixel = RectPx(x + target.radiusPx, y, 1, 1)
                val error = assertThrows(IllegalArgumentException::class.java) {
                    QuickTarget.forDisplay(display().copy(occlusionsPx = listOf(pixel)), mode)
                }
                assertTrue(error.message.orEmpty().contains("遮挡"))
            }
        }
    }

    @Test
    fun `测量点旁的空矩形与半开边界不遮挡，超长矩形不能溢出漏判`() {
        val clear = listOf(RectPx(180, 661, 0, 1), RectPx(180, 661, 1, 0), RectPx(0, 661, 130, 1))
        QuickTarget.forDisplay(display().copy(occlusionsPx = clear), QuickMode.STANDARD)
        val blocked = RectPx(180, 661, Int.MAX_VALUE, Int.MAX_VALUE)
        assertThrows(IllegalArgumentException::class.java) {
            QuickTarget.forDisplay(display().copy(occlusionsPx = listOf(blocked)), QuickMode.STANDARD)
        }
    }

    @Test
    fun `各模式均拒绝横屏、标准点距或自身点距不足三十二像素的屏幕`() {
        for (mode in QuickMode.entries) {
            assertThrows(IllegalArgumentException::class.java) {
                QuickTarget.forDisplay(display(2400, 1080), mode)
            }
            val minWidth = if (mode == QuickMode.SMALL_MIRROR) 163 else 97
            val minHeight = if (mode == QuickMode.SMALL_MIRROR) 217 else 129
            assertThrows(IllegalArgumentException::class.java) {
                QuickTarget.forDisplay(display(minWidth - 1, 320), mode)
            }
            QuickTarget.forDisplay(display(minWidth, 320), mode)
            assertThrows(IllegalArgumentException::class.java) {
                QuickTarget.forDisplay(display(minWidth, minHeight - 1), mode)
            }
            QuickTarget.forDisplay(display(minWidth, minHeight), mode)
        }
    }

    @Test
    fun `示例只接受三种水平点距并返回对应方向`() {
        for ((step, direction) in listOf(46 to Direction.NARROWER, 50 to Direction.SIMILAR, 54 to Direction.WIDER)) {
            assertEquals(direction, (QuickTarget.example(step) as QuickResult.Reading).direction)
        }
        for (step in listOf(Int.MIN_VALUE, 49, Int.MAX_VALUE)) {
            assertThrows(IllegalArgumentException::class.java) { QuickTarget.example(step) }
        }
    }
}
