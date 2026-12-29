package org.mirrorchecker.probe

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.mirrorchecker.probe.QuickResult.Direction
import kotlin.random.Random

class QuickNoiseTest {
    private fun scaledBackground(width: Int, height: Int, background: Int, random: Random): ByteArray {
        val stride = width / 2 + 1
        val source = IntArray(stride * (height / 2 + 1)) { background + random.nextInt(-4, 5) }
        return ByteArray(width * height) { i ->
            val x = i % width
            val y = i / width
            // 双线性放大两倍。偶数坐标复用原采样点，奇数坐标取相邻两点的均值。
            val left = y / 2 * stride + x / 2
            val right = left + x % 2
            val down = y % 2 * stride
            ((source[left] + source[right] + source[left + down] + source[right + down] + 2) / 4).toByte()
        }
    }

    private fun analyze(
        width: Int, height: Int, ratio: Double, ghostFrame: Int? = null, ghostSignal: Int = 20,
        scaledNoise: Boolean = false,
    ): QuickResult {
        // 每次重放同一组噪声，四帧各取一段，圆点内也保留颗粒。
        val random = Random(59)
        fun frame(n: Int): CapturePixels {
            val lit = n % 2 == 0
            val background = if (lit) 37 else 34
            val pixels = if (scaledNoise) {
                scaledBackground(width, height, background, random)
            } else {
                ByteArray(width * height) { (background + random.nextInt(-5, 6)).toByte() }
            }
            fun grid(cx: Int, dx: Double, dy: Double, radius: Double, signal: Int) {
                val cy = height / 2.0
                fun dot(x0: Double, y0: Double) {
                    val reach = radius.toInt() + 1
                    for (y in y0.toInt() - reach..y0.toInt() + reach) {
                        for (x in x0.toInt() - reach..x0.toInt() + reach) {
                            val u = x - x0
                            val v = y - y0
                            if (u * u + v * v <= radius * radius) {
                                val i = y * width + x
                                pixels[i] = (pixels[i] + signal).toByte()
                            }
                        }
                    }
                }
                for (row in 0..3) for (col in -1..1) dot(cx + col * dx, cy + (row - 1.5) * dy)
                if (n <= 2) {
                    dot(cx - dx / 2, cy)
                    dot(cx + dx / 2, cy)
                } else {
                    dot(cx.toDouble(), cy)
                }
            }
            if (lit) grid(width / 2, 32.0 * ratio, 32.0, 4.5, 152)
            // 副图最多增亮 20，即便两帧噪声相差 10，也不足以成为额外的差分测量点。
            if (n == ghostFrame) grid(width / 4, 18.0, 20.0, 2.8, ghostSignal)
            return CapturePixels(n.toLong(), width, height, pixels)
        }
        return QuickCheck.analyze(frame(1), frame(2), frame(3), frame(4))
    }

    private fun expectReading(
        width: Int, height: Int, ratio: Double, direction: Direction, scaledNoise: Boolean = false,
    ) {
        val result = analyze(width, height, ratio, scaledNoise = scaledNoise)
        assertTrue("${width}×$height 单图误拒读，实际为 $result", result is QuickResult.Reading)
        val reading = result as QuickResult.Reading
        assertEquals(direction, reading.direction)
        assertEquals(32.0 * ratio, reading.horizontalPx, 0.25)
        assertEquals(32.0, reading.verticalPx, 0.25)
    }

    @Test
    fun `高清四帧的独立颗粒不妨碍判读横距偏窄`() {
        expectReading(1280, 720, 0.92, Direction.NARROWER)
    }

    @Test
    fun `全高清四帧的独立颗粒不妨碍判读等距`() {
        expectReading(1920, 1080, 1.0, Direction.SIMILAR)
    }

    @Test
    fun `同一组偏宽主图和噪声中仅一张暗帧或亮帧出现不同点距的弱副图也要拒读`() {
        expectReading(480, 400, 1.08, Direction.WIDER)
        for (n in 1..4) {
            val result = analyze(480, 400, 1.08, ghostFrame = n)
            assertTrue("第 $n 帧有重影，实际为 $result", result is QuickResult.Retry && "重影" in result.advice)
        }
    }

    @Test
    fun `首张暗帧中的浅暗斑只在正帧差中形成亮点阵时也要拒读`() {
        expectReading(320, 240, 1.08, Direction.WIDER)
        val result = analyze(320, 240, 1.08, ghostFrame = 1, ghostSignal = -10)
        assertTrue("正帧差中有重影，实际为 $result", result is QuickResult.Retry && "重影" in result.advice)
    }

    @Test
    fun `双线性放大后的颗粒不应误报重影也不能掩盖亮帧中的弱副图`() {
        expectReading(640, 480, 1.08, Direction.WIDER, scaledNoise = true)
        val result = analyze(640, 480, 1.08, ghostFrame = 2, ghostSignal = 10, scaledNoise = true)
        assertTrue("首张亮帧有重影，实际为 $result", result is QuickResult.Retry && "重影" in result.advice)
    }
}
