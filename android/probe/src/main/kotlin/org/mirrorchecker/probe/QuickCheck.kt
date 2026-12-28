package org.mirrorchecker.probe

import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.hypot
import kotlin.math.sqrt

sealed interface QuickResult {
    enum class Direction { WIDER, NARROWER, SIMILAR }

    /** 两次拍摄的平均点距，单位为相机像素。相对差为横向点距 / 纵向点距 - 1。 */
    data class Reading(
        val horizontalPx: Double,
        val verticalPx: Double,
        val relativeChange: Double,
        val direction: Direction,
    ) : QuickResult

    data class Retry(val advice: String) : QuickResult
}

/** 只描述当前画面中三列四行圆点的局部间距。假设屏幕与镜面近似平行。 */
object QuickCheck {
    // 下面是快检的经验门槛，尚未经真机标定，不能用作精度指标。
    private const val MAX_PIXELS = 1920 * 1080
    private const val MIN_CONTRAST = 32
    private const val MIN_AREA = 8
    private const val MAX_AREA = 4096
    private const val MAX_COMPACTNESS = 1.12
    private const val MAX_FILL = 0.94
    private const val MAX_UNRESOLVED_DOTS = 4
    private val radiusFraction = 0.085..0.20 // 屏幕上的半径约为点距的 0.14 倍
    private val pitchPx = 13.5..170.0
    private const val MAX_SKEW_COS = 0.10
    private const val MAX_STEP_ERROR = 0.06
    private const val MAX_STRETCH = 0.20
    private const val MAX_MOTION = 0.30 // 相对于较短点距
    private const val MAX_SCALE_DRIFT = 0.05
    private const val MAX_RATIO_DRIFT = 0.02
    private const val DEADBAND = 0.03
    private const val PITCH_MARGIN_PX = 0.25

    fun analyze(dark1: CapturePixels, lit1: CapturePixels, dark2: CapturePixels, lit2: CapturePixels): QuickResult {
        val frames = listOf(dark1, lit1, dark2, lit2)
        val w = dark1.width
        val h = dark1.height
        val size = w.toLong() * h
        if (w <= 0 || h <= 0 || size > MAX_PIXELS ||
            frames.any { it.width != w || it.height != h || it.raw8.size.toLong() != size }
        ) return QuickResult.Retry("相机画幅异常，请关闭其他相机应用后重试。")
        if (dark1.timestampNs <= 0 || frames.zipWithNext().any { (a, b) -> a.timestampNs >= b.timestampNs }) {
            return QuickResult.Retry("拍摄顺序异常，请保持应用在前台，重新拍摄。")
        }

        val detector = Detector(w, h)
        val grids = ArrayList<Grid>(2)
        for ((index, pair) in listOf(dark1 to lit1, dark2 to lit2).withIndex()) {
            val (dark, lit) = pair
            val marked = index == 1
            val dots = ArrayList<Dot>(13)
            detector.findDots(dark.raw8, lit.raw8, marked, dots)?.let { return it }

            // 第二次亮屏才会出现中心验证点。静态背景即使随增益或机位变化，也不能只凭同一组点通过。
            val marker = if (marked) {
                val center = mean(dots.map { it.center })
                dots.minBy { (it.center - center).length }
            } else null
            val measuring = if (marker == null) dots else dots - marker
            // 小圆有时会占满整个像素框。两组都只在测量点上应用相同的分辨率门槛。
            if (measuring.count { it.unresolved } > MAX_UNRESOLVED_DOTS) {
                return QuickResult.Retry("圆点形状难以辨认，请稍微靠近镜面后重试。")
            }
            val grid = fit(measuring) ?: return QuickResult.Retry("点阵倾斜或间距不均，请让手机与镜面平行后重试。")
            if (marker != null && (marker.center - mean(grid.centers)).length >
                maxOf(1.2, MAX_STEP_ERROR * minOf(grid.horizontal, grid.vertical))
            ) return QuickResult.Retry("中心验证点位置不对，请避开干扰并保持手机平稳。")
            if (grid.horizontal !in pitchPx || grid.vertical !in pitchPx) {
                return QuickResult.Retry("点距过小或过大，请调整手机与镜面的距离后重试。")
            }
            if (dots.any { sqrt(it.area / (PI * grid.horizontal * grid.vertical)) !in radiusFraction } ||
                dots.minOf { it.area } * 2 < dots.maxOf { it.area }
            ) return QuickResult.Retry("圆点大小异常，请擦净前摄并避开强光后重试。")
            grids.add(grid)
        }

        val (a, b) = grids
        if (a.direction != b.direction || abs(a.ratio - b.ratio) > MAX_RATIO_DRIFT) {
            return QuickResult.Retry("两次拍摄的横纵点距比例不一致，请保持手机平稳、正对镜面后重试。")
        }
        val allowedMotion = MAX_MOTION * minOf(a.horizontal, a.vertical)
        if (a.centers.any { p -> b.centers.none { q -> (p - q).length <= allowedMotion } } ||
            abs(a.horizontal / b.horizontal - 1) > MAX_SCALE_DRIFT ||
            abs(a.vertical / b.vertical - 1) > MAX_SCALE_DRIFT
        ) return QuickResult.Retry("两次拍摄的点阵位置变化过大，请固定手机后重试。")
        val first = signal(lit1, a)
        val second = signal(lit2, b)
        if (!first.matches(marked = false) || !second.matches(marked = true)) {
            return QuickResult.Retry("中心验证点的明暗变化不清楚，请避开反光并支稳手机后重试。")
        }
        // 测量点本身不切换。大幅增益变化或饱和会使常亮的中心点看起来像刚刚点亮。
        if (abs(first.core - second.core) > MIN_CONTRAST || abs(first.ring - second.ring) > MIN_CONTRAST) {
            return QuickResult.Retry("两次拍摄的光照变化过大，请避开强光和阴影，稳定后重试。")
        }
        val horizontal = (a.horizontal + b.horizontal) / 2
        val vertical = (a.vertical + b.vertical) / 2
        return QuickResult.Reading(horizontal, vertical, horizontal / vertical - 1, a.direction)
    }

    private data class Point(val x: Double, val y: Double) {
        operator fun minus(other: Point) = Point(x - other.x, y - other.y)
        fun dot(other: Point) = x * other.x + y * other.y
        val length get() = hypot(x, y)
    }

    private data class Dot(val center: Point, val area: Int, val unresolved: Boolean)

    private data class Grid(val centers: List<Point>, val horizontal: Double, val vertical: Double) {
        val ratio = horizontal / vertical
        // 小圆点的离散像素会使圆心偏移。仅在分方向时给点距留 1/4 像素余量，原始读数不改。
        private val margin = DEADBAND + PITCH_MARGIN_PX / vertical
        val direction = when {
            ratio > 1 + margin -> QuickResult.Direction.WIDER
            ratio < 1 - margin -> QuickResult.Direction.NARROWER
            else -> QuickResult.Direction.SIMILAR
        }
    }

    private fun mean(points: List<Point>) = Point(
        points.sumOf { it.x } / points.size,
        points.sumOf { it.y } / points.size,
    )

    private data class Spot(val core: Double, val ring: Double) {
        val contrast get() = core - ring
    }

    private data class PatternSignal(val core: Double, val ring: Double, val contrast: Double, val marker: Double) {
        fun matches(marked: Boolean): Boolean {
            if (contrast < MIN_CONTRAST / 2) return false
            val relative = marker / contrast
            return if (marked) relative >= 0.65 else relative <= 0.25
        }
    }

    // 帧差里多出一个圆点并不能证明它亮起了，曝光变化也会让旧亮点刚好跨过阈值。
    // 在每张原始亮帧自己的坐标中取样，以测量点的局部对比度为参考，避免把平移当成变化。
    private fun signal(frame: CapturePixels, grid: Grid): PatternSignal {
        val pitch = minOf(grid.horizontal, grid.vertical)
        val reach = (pitch * 0.30).toInt() + 1
        val core = (pitch * 0.07).let { it * it }
        val ringStart = (pitch * 0.21).let { it * it }
        val ringEnd = (pitch * 0.30).let { it * it }

        fun sample(center: Point): Spot {
            var inner = 0
            var outer = 0
            var innerCount = 0
            var outerCount = 0
            val cx = center.x.toInt()
            val cy = center.y.toInt()
            for (y in maxOf(0, cy - reach)..minOf(frame.height - 1, cy + reach)) {
                val dy = y - center.y
                for (x in maxOf(0, cx - reach)..minOf(frame.width - 1, cx + reach)) {
                    val dx = x - center.x
                    val r2 = dx * dx + dy * dy
                    val value = frame.raw8[y * frame.width + x].toInt() and 255
                    if (r2 <= core) {
                        inner += value
                        innerCount++
                    } else if (r2 >= ringStart && r2 <= ringEnd) {
                        outer += value
                        outerCount++
                    }
                }
            }
            if (innerCount == 0 || outerCount == 0) return Spot(0.0, 0.0)
            return Spot(inner.toDouble() / innerCount, outer.toDouble() / outerCount)
        }

        val samples = grid.centers.map(::sample)
        fun median(value: (Spot) -> Double): Double {
            val sorted = samples.map(value).sorted()
            return (sorted[5] + sorted[6]) / 2
        }
        return PatternSignal(
            median { it.core }, median { it.ring }, median { it.contrast }, sample(mean(grid.centers)).contrast,
        )
    }

    private fun fit(dots: List<Dot>): Grid? {
        val centers = dots.map { it.center }
        val center = mean(centers)
        // 近矩形点阵的四角离中心最远。在允许的形变内，横边跨两段，短于跨三段的纵边。
        // 只用两边的投影给点分行、排序，旋转和镜像都不改变图案轴。
        val corners = centers.sortedByDescending { (it - center).length }.take(4)
        val origin = corners.first()
        val (across, down) = corners.drop(1).map { it - origin }.sortedBy { it.length }
        val rows = centers.sortedBy { it.dot(down) }.chunked(3).map { row -> row.sortedBy { it.dot(across) } }

        // 单段的变化可能很小，但整幅梯形仍会被误读为宽窄差。用两条对边各自的完整跨度复核。
        fun unequal(a: Double, b: Double) = abs(a - b) > maxOf(1.0, 0.03 * (a + b) / 2)
        val top = rows.first()
        val bottom = rows.last()
        if (unequal((top.last() - top.first()).length, (bottom.last() - bottom.first()).length) ||
            unequal((bottom.first() - top.first()).length, (bottom.last() - top.last()).length)
        ) return null

        // 逐段校验全部 8 条横向、9 条纵向邻边，防止平均值掩盖透视、弯曲或错配。
        val h = rows.flatMap { row -> row.zipWithNext { left, right -> right - left } }
        val v = rows.zipWithNext { top, bottom -> bottom.zip(top) { b, t -> b - t } }.flatten()
        val x = mean(h)
        val y = mean(v)
        if (abs(x.dot(y)) > MAX_SKEW_COS * x.length * y.length ||
            h.any { (it - x).length > maxOf(1.2, MAX_STEP_ERROR * x.length) } ||
            v.any { (it - y).length > maxOf(1.2, MAX_STEP_ERROR * y.length) }
        ) return null
        return Grid(centers, x.length, y.length).takeIf { abs(it.ratio - 1) <= MAX_STRETCH }
    }

    /** 两组共用一张差分掩膜和定长连通域队列，不为每个像素分配对象。 */
    private class Detector(private val width: Int, private val height: Int) {
        private val mask = BooleanArray(width * height)
        private val queue = IntArray(MAX_AREA)

        // 用同一差分候选区域分别检查两帧中的亮点，排除增益变化或背景饱和造成的假信号。
        private fun dotContrast(frame: ByteArray, area: Int, left: Int, top: Int, right: Int, bottom: Int): Double {
            var total = 0
            for (i in 0 until area) total += frame[queue[i]].toInt() and 255
            val inside = total.toDouble() / area
            // 分别检查四边，明暗条纹或单个边缘不能算作暗帧中的圆点。
            fun contrast(xs: IntRange, ys: IntRange): Double {
                var sum = 0
                var count = 0
                for (y in ys) for (x in xs) {
                    sum += frame[y * width + x].toInt() and 255
                    count++
                }
                return if (count > 0) inside - sum.toDouble() / count else 0.0
            }
            val dx = (right - left + 1) / 2
            val dy = (bottom - top + 1) / 2
            return minOf(
                contrast(left..right, maxOf(0, top - dy) until top),
                contrast(left..right, bottom + 1..minOf(height - 1, bottom + dy)),
                contrast(maxOf(0, left - dx) until left, top..bottom),
                contrast(right + 1..minOf(width - 1, right + dx), top..bottom),
            )
        }

        fun findDots(dark: ByteArray, lit: ByteArray, marked: Boolean, dots: MutableList<Dot>): QuickResult.Retry? {
            val expected = if (marked) 13 else 12
            fun delta(i: Int) = (lit[i].toInt() and 255) - (dark[i].toInt() and 255)

            val counts = IntArray(511)
            for (i in mask.indices) counts[delta(i) + 255]++
            fun quantile(rank: Int): Int {
                var sum = 0
                for (i in counts.indices) {
                    sum += counts[i]
                    if (sum > rank) return i - 255
                }
                return 255
            }

            // 中位数扣除背景整体亮度漂移，四分位距估计噪声；同时要求有足够的正向增亮。
            val median = quantile(mask.size / 2)
            val spread = quantile(mask.size * 3 / 4) - quantile(mask.size / 4)
            val contrast = maxOf(MIN_CONTRAST, 4 * spread)
            val threshold = maxOf(0, median) + contrast
            var bright = 0
            var faded = 0
            for (i in counts.indices) {
                if (i - 255 >= threshold) bright += counts[i]
                if (i - 255 <= minOf(0, median) - contrast) faded += counts[i]
            }
            if (bright < 12 * MIN_AREA) return QuickResult.Retry("亮点信号太弱，请把屏幕朝向镜子，别遮住前摄并避开强光。")
            if (faded > bright / 2) return QuickResult.Retry("画面变化过大，请固定手机，避开移动物体后重试。")
            for (i in mask.indices) mask[i] = delta(i) >= threshold

            var malformed = false
            var existing = 0
            var indistinct = false
            for (start in mask.indices) {
                if (!mask[start]) continue
                var head = 0
                var area = 1
                queue[0] = start
                mask[start] = false
                var minX = width
                var maxX = 0
                var minY = height
                var maxY = 0
                var sumX = 0.0
                var sumY = 0.0
                var sumSq = 0.0
                while (head < area) {
                    val i = queue[head++]
                    val x = i % width
                    val y = i / width
                    sumX += x
                    sumY += y
                    sumSq += x.toDouble() * x + y.toDouble() * y
                    minX = minOf(x, minX)
                    maxX = maxOf(x, maxX)
                    minY = minOf(y, minY)
                    maxY = maxOf(y, maxY)
                    for (ny in maxOf(0, y - 1)..minOf(height - 1, y + 1)) {
                        for (nx in maxOf(0, x - 1)..minOf(width - 1, x + 1)) {
                            val j = ny * width + nx
                            if (!mask[j]) continue
                            if (area == queue.size) return QuickResult.Retry("亮区连成一片，请避开眩光，稍微退后重试。")
                            queue[area++] = j
                            mask[j] = false
                        }
                    }
                }
                if (area < MIN_AREA) continue
                if (minX == 0 || minY == 0 || maxX == width - 1 || maxY == height - 1) {
                    return QuickResult.Retry("亮点靠近画面边缘，请稍微退后，让完整点阵入镜。")
                }

                val center = Point(sumX / area, sumY / area)
                val w = maxX - minX + 1
                val h = maxY - minY + 1
                val fill = area.toDouble() / (w * h)
                // 同面积的实心圆二阶中心矩最小，归一化后约为 1。排除空环、细长和方形亮区。
                val compactness = 2 * PI * (sumSq / area - center.dot(center)) / area
                if (compactness > MAX_COMPACTNESS || fill < 0.48 || (fill > MAX_FILL && maxOf(w, h) > 5)) {
                    malformed = true
                    continue
                }
                if (dotContrast(dark, area, minX, minY, maxX, maxY) > 0) existing++
                if (dotContrast(lit, area, minX, minY, maxX, maxY) < MIN_CONTRAST / 2) indistinct = true
                dots.add(Dot(center, area, unresolved = fill > MAX_FILL))
                if (dots.size > expected) return QuickResult.Retry("发现多余亮点，请避开重影和其他反光物后重试。")
            }
            return when {
                dots.size >= 12 && existing >= 8 -> QuickResult.Retry("背景中已有相似亮点，请换个位置，避开反光和灯阵。")
                dots.size >= 12 && indistinct -> QuickResult.Retry("亮帧中的圆点不清楚，请避开强光，换个位置重试。")
                marked && dots.size == 12 -> QuickResult.Retry("未找到中心验证点，请确认屏幕正对镜子，避开其他光点。")
                dots.size == expected -> null
                malformed -> QuickResult.Retry("圆点形状不清，请擦净前摄并拿稳手机后重试。")
                else -> QuickResult.Retry("点阵不完整，请正对镜面，确保全部亮点都在画面内。")
            }
        }
    }
}
