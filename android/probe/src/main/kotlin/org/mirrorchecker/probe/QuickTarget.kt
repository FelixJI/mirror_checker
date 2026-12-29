package org.mirrorchecker.probe

import kotlin.math.roundToInt

enum class QuickMode { STANDARD, SMALL_MIRROR }

/** 三列对应手机横向，四行对应纵向。以相同的整数像素间距排布，避免按屏幕长宽拉伸。 */
class QuickTarget private constructor(
    private val x0: Int,
    private val y0: Int,
    private val dx: Int,
    private val dy: Int,
) {
    val radiusPx = (0.14 * minOf(dx, dy)).roundToInt()

    fun forEachDot(centerOn: Boolean, draw: (Int, Int) -> Unit) {
        for (row in 0..3) for (col in 0..2) draw(x0 + col * dx, y0 + row * dy)
        forEachMarker(centerOn, draw)
    }

    private fun forEachMarker(centerOn: Boolean, draw: (Int, Int) -> Unit) {
        val y = y0 + 3 * dy / 2
        if (centerOn) {
            draw(x0 + dx, y)
        } else {
            draw(x0 + dx / 2, y)
            draw(x0 + dx + dx / 2, y)
        }
    }

    companion object {
        fun forDisplay(display: DisplaySnapshot, mode: QuickMode): QuickTarget {
            val w = display.surfaceWidthPx
            val h = display.surfaceHeightPx
            require(h > w) { "请竖握手机，关闭横屏锁定后重试。" }
            val standardStep = minOf((w - 1) / 3, (h - 1) / 4)
            val step = when (mode) {
                QuickMode.STANDARD -> standardStep
                QuickMode.SMALL_MIRROR -> standardStep * 3 / 5
            }
            require(step >= 32) { "屏幕区域太小，请全屏打开。" }
            val top = when (mode) {
                // 标准模式保留原来的取整顺序，避免奇数点距时偏移一像素。
                QuickMode.STANDARD -> (h - 1 - 3 * step) / 2
                // 小镜模式让中心验证点靠近屏幕上方，短竖屏也给首行留出半个点距。
                QuickMode.SMALL_MIRROR -> maxOf((h - 1) / 4, 2 * step) - 3 * step / 2
            }
            val grid = QuickTarget((w - 1) / 2 - step, top, step, step)
            val r = grid.radiusPx
            fun requireVisible(x: Int, y: Int) {
                require(display.occlusionsPx.none {
                    it.widthPx > 0 && it.heightPx > 0 &&
                        x + r >= it.leftPx && x - r < it.leftPx.toLong() + it.widthPx &&
                        y + r >= it.topPx && y - r < it.topPx.toLong() + it.heightPx
                }) { "点阵被遮挡，请调整显示区域后重试。" }
            }
            grid.forEachDot(centerOn = false, ::requireVisible)
            grid.forEachMarker(centerOn = true, ::requireVisible)
            return grid
        }

        /** 只从用户主动选择的示例入口调用，与拍摄结果的状态分开。 */
        fun example(horizontalStep: Int): QuickResult {
            require(horizontalStep == 46 || horizontalStep == 50 || horizontalStep == 54) {
                "请选择横向点距为 46、50 或 54 像素的示例。"
            }
            val w = 240
            val h = 256
            val grid = QuickTarget(w / 2 - horizontalStep, 53, horizontalStep, 50)
            val off = ByteArray(w * h) { 22 }
            fun frame(n: Long): CapturePixels {
                val pixels = off.copyOf()
                val r = grid.radiusPx
                if (n == 2L || n == 4L) grid.forEachDot(centerOn = n == 4L) { cx, cy ->
                    for (y in -r..r) for (x in -r..r) {
                        if (x * x + y * y <= r * r) pixels[(cy + y) * w + cx + x] = 210.toByte()
                    }
                }
                return CapturePixels(n, w, h, pixels)
            }
            return QuickCheck.analyze(frame(1), frame(2), frame(3), frame(4))
        }
    }
}
