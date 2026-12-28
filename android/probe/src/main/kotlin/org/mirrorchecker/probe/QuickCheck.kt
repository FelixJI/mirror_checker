package org.mirrorchecker.probe

import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.hypot
import kotlin.math.roundToInt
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
            val centerOn = index == 1
            val dots = ArrayList<Dot>(14)
            detector.findDots(dark.raw8, lit.raw8, centerOn, dots)?.let { return it }
            val grid = fit(dots) ?: return QuickResult.Retry("点阵倾斜或间距不均，请让手机与镜面平行后重试。")
            if (!grid.checkPositions(centerOn)) {
                return QuickResult.Retry("验证点位置不对，请避开干扰并保持手机平稳。")
            }
            // 8、9 像素的小圆随亚像素位置改变，另一套重影可能只剩 2×2 像素。
            // 少数点可以落在这样的边界上，不能用大批难以分辨的测量点给出方向。
            val unresolved = dots.count { (it.area < 10 || it.unresolved) && it.center in grid.centers }
            if (unresolved > MAX_UNRESOLVED_DOTS) {
                return QuickResult.Retry("圆点形状难以辨认，请稍微靠近镜面后重试。")
            }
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
        // 同一屏幕上始终是等大的圆点。除了组内检查，还要排除两次整体粗细不一致。
        if (maxOf(a.radius, b.radius) > sqrt(2.0) * minOf(a.radius, b.radius)) {
            return QuickResult.Retry("两次圆点大小相差过大，请避开重影，擦净镜头后重试。")
        }
        // 两套点阵错开时，差分可能各自只留下其中一套。另一张亮图里点亮的位置，
        // 在本张亮图的同一相机坐标也必须是暗的，不能只有平移后的相对位置符合要求。
        val first = signal(lit1, a, mustBeOff = listOf(b.center))
        val second = signal(lit2, b, mustBeOff = a.sides)
        if (!first.matches(centerOn = false) || !second.matches(centerOn = true)) {
            return QuickResult.Retry("验证点的明暗切换不清楚，请避开反光并支稳手机后重试。")
        }
        // 12 个测量点本身不切换。另行排除拍摄时大幅光照变化。
        if (abs(first.core - second.core) > MIN_CONTRAST || abs(first.ring - second.ring) > MIN_CONTRAST) {
            return QuickResult.Retry("两次拍摄的光照变化过大，请避开强光和阴影，稳定后重试。")
        }
        if (!rawPairMatches(dark1, lit1, a, first) || !rawPairMatches(dark2, lit2, b, second) ||
            !reflectionsAgree(dark1, lit1, dark2, lit2, a, b)
        ) {
            return QuickResult.Retry("亮图不清楚或有重影，请避开灯光反射，稍微退后，让点阵周围留出空间。")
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

    private data class Grid(
        val centers: List<Point>,
        val markers: List<Point>,
        val across: Point,
        val vertical: Double,
        val radius: Double,
    ) {
        val horizontal = across.length
        val center = mean(centers)
        // 同一条中线上，两个侧点和一个中心点明暗互换。翻转、旋转不影响这组位置。
        val sides = listOf(-0.5, 0.5).map { Point(center.x + it * across.x, center.y + it * across.y) }

        fun checkPositions(centerOn: Boolean): Boolean {
            val tolerance = maxOf(1.2, MAX_STEP_ERROR * minOf(horizontal, vertical))
            val expected = if (centerOn) listOf(center) else sides
            return expected.all { p -> markers.any { q -> (p - q).length <= tolerance } }
        }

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

    private data class PatternSignal(
        val core: Double,
        val ring: Double,
        val contrast: Double,
        val center: Spot,
        val crossSamples: List<Spot>,
        val sides: List<Spot>,
    ) {
        fun matches(centerOn: Boolean): Boolean {
            if (contrast < MIN_CONTRAST / 2) return false
            val darkLimit = 0.25 * contrast
            if (crossSamples.any { it.contrast > darkLimit }) return false
            return sides.all { side ->
                val on = if (centerOn) center else side
                val off = if (centerOn) side else center
                on.core - off.core >= MIN_CONTRAST / 2 &&
                    on.contrast >= 0.65 * contrast && off.contrast <= darkLimit
            }
        }
    }

    // 单看多出一个亮点会把曝光削顶误当成点亮。在每张原始亮帧自己的坐标中，
    // 要求中间与两侧的亮度次序反转，并分别按同帧测量点的局部对比度核实亮、暗。
    private fun signal(frame: CapturePixels, grid: Grid, mustBeOff: List<Point>): PatternSignal {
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
            median { it.core }, median { it.ring }, median { it.contrast },
            sample(grid.center), mustBeOff.map(::sample), grid.sides.map(::sample),
        )
    }

    // 帧差可能抹掉一整套重影。亮图须独立确认全部测量点和验证点，暗图应没有亮斑。
    // 两张原图都检查，避免局部背景在亮图中抬高后遮住暗图中清晰的第二套点阵。
    private fun rawPairMatches(dark: CapturePixels, lit: CapturePixels, grid: Grid, signal: PatternSignal): Boolean {
        val minDrop = (signal.contrast / 2).toInt().coerceIn(MIN_CONTRAST / 2, MIN_CONTRAST)
        return spotsMatch(lit, grid, minDrop, grid.centers + grid.markers) &&
            spotsMatch(dark, grid, minDrop, emptyList())
    }

    // 条纹会淹没单帧中的弱反射。用两张黑屏照片估计背景平移，再对齐两组画面。
    // 这一步只查找额外点阵，不改变测量点或读数。
    private fun reflectionsAgree(
        a: CapturePixels, litA: CapturePixels, b: CapturePixels, litB: CapturePixels,
        grid: Grid, other: Grid,
    ): Boolean {
        val w = a.width
        val h = a.height
        fun difference(i: Int, j: Int) = abs((a.raw8[i].toInt() and 255) - (b.raw8[j].toInt() and 255))

        // 在允许的手持位移内比较整数偏移。固定序列让每块的样点可复现，
        // 错开各块的取样相位，避免只采到条纹的同一列。总工作量随像素数线性增加。
        val radius = (MAX_MOTION * minOf(grid.horizontal, grid.vertical)).toInt()
        val step = 2 * radius + 1
        val cols = w / step
        val rows = h / step
        if (cols < 2 || rows < 2) return false
        val random = kotlin.random.Random(0)
        val samples = IntArray((cols - 1) * (rows - 1)) {
            val x = radius + it % (cols - 1) * step + random.nextInt(step)
            val y = radius + it / (cols - 1) * step + random.nextInt(step)
            y * w + x
        }
        fun cost(offset: Int): Int {
            var total = 0
            for (i in samples) total += minOf(MIN_CONTRAST, difference(i, i + offset))
            return total
        }
        var best = cost(0)
        var dx = 0
        var dy = 0
        if (best > 0) for (y in -radius..radius) for (x in -radius..radius) {
            if (x * x + y * y > radius * radius) continue
            val value = cost(y * w + x)
            if (value < best || value == best && x * x + y * y < dx * dx + dy * dy) {
                best = value
                dx = x
                dy = y
            }
        }

        val change = ByteArray(a.raw8.size)
        for (y in 0 until h) {
            val row = (y + dy).coerceIn(0, h - 1) * w
            for (x in 0 until w) {
                val i = y * w + x
                val j = row + (x + dx).coerceIn(0, w - 1)
                val litDiff = abs((litA.raw8[i].toInt() and 255) - (litB.raw8[j].toInt() and 255))
                change[i] = maxOf(difference(i, j), litDiff).toByte()
            }
        }
        // 只查已知位置外的成组变化。测量点不必有变化，验证点本来就会切换。
        val shift = Point(dx.toDouble(), dy.toDouble())
        val expected = grid.centers + grid.markers + (other.centers + other.markers).map { it - shift }
        return spotsMatch(a.copy(raw8 = change), grid, minDrop = null, expected = expected)
    }

    // 原图必须确认每个预期亮斑。比较帧间变化时没有单点门槛，只排查额外点阵。
    private fun spotsMatch(frame: CapturePixels, grid: Grid, minDrop: Int?, expected: List<Point>): Boolean {
        // 每个像素都作为窗口起点，取完整区域的均值。亮心比外缘窄时，稀疏取样
        // 会随平移忽略中心或只取到边缘，导致同一套点阵在某些位置消失。
        val pitch = sqrt(grid.horizontal * grid.vertical)
        val side = maxOf(2, (radiusFraction.start * pitch).roundToInt())
        val outer = (radiusFraction.endInclusive * pitch * 1.4).roundToInt()
        val diagonal = (outer / sqrt(2.0)).roundToInt()
        val w = frame.width - side + 1
        val h = frame.height - side + 1
        if (w <= 0 || h <= 0) return false
        val means = windowMeans(frame, side)
        val stepX = intArrayOf(outer, 0, diagonal, -diagonal)
        val stepY = intArrayOf(0, outer, diagonal, diagonal)
        val confirmed = BooleanArray(expected.size)
        fun value(x: Int, y: Int) = means[y.coerceIn(0, h - 1) * w + x.coerceIn(0, w - 1)].toInt() and 255

        // 四条直径都至少一端变暗，八个方向中至少六处变暗，排除线段和亮面边缘。
        fun isSpot(x: Int, y: Int, limit: Int): Boolean {
            if (limit < 0) return false
            var blocked = 0
            for (d in stepX.indices) {
                val left = value(x - stepX[d], y - stepY[d]) > limit
                val right = value(x + stepX[d], y + stepY[d]) > limit
                if (left && right) return false
                if (left || right) blocked++
            }
            return blocked <= 2
        }

        // 如果整圈背景都明显暗于亮心，且圈内的起伏小于最小明暗差，
        // 即使单个光点不够强，也保留它的位置用于检查整套图案。
        fun aboveTexture(x: Int, y: Int, core: Int): Boolean {
            var low = 255
            var high = 0
            for (d in stepX.indices) {
                val a = value(x - stepX[d], y - stepY[d])
                val b = value(x + stepX[d], y + stepY[d])
                high = maxOf(high, a, b)
                low = minOf(low, a, b)
                if (core - high <= high - low) return false
            }
            return true
        }

        val spots = ByteArray(means.size)
        var extra = 0
        val half = (side - 1) * 0.5
        val reach = 1.5 * grid.radius
        // 低对比度窗口可能只盖住已知圆点的边缘。窗口仍与该点相交时，不算额外证据。
        val windowReach = maxOf(reach, grid.radius + side / sqrt(2.0))
        for (y in 0 until h) {
            for (x in 0 until w) {
                val core = value(x, y)
                val strong = minDrop != null && isSpot(x, y, core - minDrop)
                if (!strong && !aboveTexture(x, y, core)) continue
                val tolerance = if (strong) reach else windowReach
                val match = expected.indexOfFirst {
                    val dx = it.x - (x + half)
                    val dy = it.y - (y + half)
                    dx * dx + dy * dy <= tolerance * tolerance
                }
                if (strong) {
                    if (match < 0) return false
                    confirmed[match] = true
                }
                if (match < 0) extra++
                spots[y * w + x] = if (match < 0) EXTRA else EXPECTED
            }
        }
        return (minDrop == null || confirmed.all { it }) && (extra < 3 || !secondGrid(spots, w, h, grid.centers))
    }

    private const val EXPECTED: Byte = 1
    private const val EXTRA: Byte = 2

    // 用实际 12 个测量点的相对位置做模板。至少三分之二的位置对应亮斑，
    // 多出至少一排的点数且新增多于缺失才视作另一套，允许两套点阵有部分重叠。
    private fun secondGrid(spots: ByteArray, w: Int, h: Int, centers: List<Point>): Boolean {
        val left = centers.minOf { it.x }
        val top = centers.minOf { it.y }
        val dx = centers.map { (it.x - left).roundToInt() }
        val dy = centers.map { (it.y - top).roundToInt() }
        val offsets = IntArray(centers.size) { dy[it] * w + dx[it] }
        val rows = h - dy.max()
        val columns = w - dx.max()
        for (y in 0 until rows) {
            candidate@ for (x in 0 until columns) {
                val origin = y * w + x
                var missing = 0
                var extra = 0
                for (offset in offsets) {
                    when (spots[origin + offset]) {
                        EXTRA -> extra++
                        EXPECTED -> Unit
                        else -> if (++missing > 4) continue@candidate
                    }
                }
                if (extra >= 3 && extra > missing) return true
            }
        }
        return false
    }

    // 按行更新每列的和，再水平滑动。每个窗口只需常数次运算，每个均值只占一个字节。
    private fun windowMeans(frame: CapturePixels, side: Int): ByteArray {
        val w = frame.width
        val columns = IntArray(w)
        val area = side * side
        val means = ByteArray((w - side + 1) * (frame.height - side + 1))
        var out = 0
        for (y in 0 until frame.height) {
            val row = y * w
            val old = (y - side) * w
            var sum = 0
            for (x in 0 until w) {
                columns[x] += frame.raw8[row + x].toInt() and 255
                if (old >= 0) columns[x] -= frame.raw8[old + x].toInt() and 255
                sum += columns[x]
                if (x >= side) sum -= columns[x - side]
                if (y >= side - 1 && x >= side - 1) means[out++] = ((sum + area / 2) / area).toByte()
            }
        }
        return means
    }

    private fun fit(dots: List<Dot>): Grid? {
        val points = dots.map { it.center }
        val center = mean(points)
        // 近矩形点阵的四角离中心最远。在允许的形变内，横边跨两段，短于跨三段的纵边。
        // 只用两边的投影给点分行、排序，旋转和镜像都不改变图案轴。
        val corners = points.sortedByDescending { (it - center).length }.take(4)
        val origin = corners.first()
        val (across, down) = corners.drop(1).map { it - origin }.sortedBy { it.length }
        // 两个外排和两个内排各有三点。中间多出的 1 或 2 个验证点单独验位，不参与点距估计。
        val ordered = points.sortedBy { it.dot(down) }
        val markers = ordered.subList(6, ordered.size - 6)
        val centers = ordered.take(6) + ordered.takeLast(6)
        val rows = centers.chunked(3).map { row -> row.sortedBy { it.dot(across) } }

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
        val radius = sqrt(dots.map { it.area }.sorted()[dots.size / 2] / PI)
        return Grid(centers, markers, x, y.length, radius).takeIf { abs(it.ratio - 1) <= MAX_STRETCH }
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

        fun findDots(dark: ByteArray, lit: ByteArray, centerOn: Boolean, dots: MutableList<Dot>): QuickResult.Retry? {
            val expected = if (centerOn) 13 else 14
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
                dots.size in 12 until expected -> QuickResult.Retry("点阵不完整或缺少验证点，请正对镜面并避开其他光点。")
                dots.size == expected -> null
                malformed -> QuickResult.Retry("圆点形状不清，请擦净前摄并拿稳手机后重试。")
                else -> QuickResult.Retry("点阵不完整，请正对镜面，确保全部亮点都在画面内。")
            }
        }
    }
}
