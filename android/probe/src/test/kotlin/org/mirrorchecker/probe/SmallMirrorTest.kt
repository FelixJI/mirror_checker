package org.mirrorchecker.probe

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.hypot
import kotlin.math.roundToInt

/** 理想平行平面镜。前摄和发光面共面，不模拟对焦、畸变或曝光，不代表实镜精度。 */
class SmallMirrorTest {
    private data class Phone(
        val w: Int, val h: Int, val widthMm: Double, val lensOffsetMm: Double, val lensTopMm: Double,
    )
    private data class Point(val x: Double, val y: Double)

    @Test
    fun `三种手机在三十五毫米圆镜的六十种摆位中至少四十八种照全且读为相近`() {
        val phones = listOf(
            Phone(720, 1600, 54.0, 0.0, 4.0),
            Phone(1080, 2412, 66.0, -13.0, 6.0),
            Phone(1080, 2400, 60.0, 18.0, 7.0),
        )
        val offsets = listOf(Point(0.0, 0.0), Point(5.0, 0.0), Point(-5.0, 0.0), Point(0.0, 5.0), Point(0.0, -5.0))
        var completeReadings = 0
        for (phone in phones) {
            val display = DisplaySnapshot(phone.w, phone.h, 0, "portrait", 60.0)
            val target = QuickTarget.forDisplay(display, QuickMode.SMALL_MIRROR)
            val mm = phone.widthMm / phone.w
            val radius = target.radiusPx * mm
            val lensX = phone.widthMm / 2 + phone.lensOffsetMm
            // 以实际前摄为原点，将两次亮屏中的每个圆心换算成毫米。
            fun dots(center: Boolean) = buildList<Point> {
                target.forEachDot(center) { x, y ->
                    add(Point((x + 0.5) * mm - lensX, (y + 0.5) * mm - phone.lensTopMm))
                }
            }
            val first = dots(false)
            val second = dots(true)
            val all = first + second
            // 光线在镜面上的交点是屏幕点到前摄的中点。镜子中心对准点阵中心与前摄的中点。
            val aimX = (all.minOf { it.x } + all.maxOf { it.x }) / 4
            val aimY = (all.minOf { it.y } + all.maxOf { it.y }) / 4
            val visible = offsets.count { (dx, dy) ->
                all.all { (x, y) -> hypot(x / 2 - aimX - dx, y / 2 - aimY - dy) + radius / 2 <= 17.5 }
            }
            // 点阵完整时，平移镜子不改变虚像，五种摆位共用同一组照片。切边不计入成功数。
            for (distance in listOf(170.0, 220.0)) for (focal in listOf(580.0, 760.0)) {
                val scale = focal / (2 * distance)
                val result = QuickCheck.analyze(
                    frame(1), frame(2, first, radius, scale),
                    frame(3), frame(4, second, radius, scale),
                )
                if (result is QuickResult.Reading) {
                    assertEquals("$phone d=$distance f=$focal", QuickResult.Direction.SIMILAR, result.direction)
                    completeReadings += visible
                }
            }
        }
        assertTrue("完整且间距相近 $completeReadings/60", completeReadings >= 48)
    }

    private fun frame(
        time: Long,
        dots: List<Point> = emptyList(),
        radiusMm: Double = 0.0,
        scale: Double = 0.0,
    ): CapturePixels {
        val width = 560
        val height = 760
        val pixels = ByteArray(width * height) { if (dots.isEmpty()) 27 else 30 }
        val radius = radiusMm * scale
        val reach = radius.toInt() + 2
        for ((x, y) in dots) {
            // 选择非整数主点，避免所有光点碰巧落在像素中心。
            val cx = 275.25 + x * scale
            val cy = 364.4 + y * scale
            for (j in cy.toInt() - reach..cy.toInt() + reach) for (i in cx.toInt() - reach..cx.toInt() + reach) {
                if (i !in 0 until width || j !in 0 until height) continue
                // 用 1.6 像素的线性过渡带近似圆周的部分覆盖。
                val intensity = ((radius + 0.8 - hypot(i - cx, j - cy)) / 1.6).coerceIn(0.0, 1.0)
                pixels[j * width + i] = (30 + (165 * intensity).roundToInt()).toByte()
            }
        }
        return CapturePixels(time, width, height, pixels)
    }
}
