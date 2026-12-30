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
    private const val MAX_EXTRA_SPOTS = 96
    private const val LARGE_TILE = 112
    private const val SOFT_RADIUS = 4
    private const val PEAK_MASK = 1
    private const val BLOCK_MASK = 2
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
        val extra = ExtraGrid(w, h)
        if (!rawPairMatches(dark1, lit1, a, first, extra) || !rawPairMatches(dark2, lit2, b, second, extra)) {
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
    private fun rawPairMatches(
        dark: CapturePixels, lit: CapturePixels, grid: Grid, signal: PatternSignal, extra: ExtraGrid,
    ): Boolean {
        val minDrop = (signal.contrast / 2).toInt().coerceIn(MIN_CONTRAST / 2, MIN_CONTRAST)
        val known = grid.centers + grid.markers
        return spotsMatch(lit, grid, minDrop, known) && spotsMatch(dark, grid, minDrop, emptyList()) &&
            !extra.detect(lit.raw8, grid, known, before = dark.raw8) &&
            !extra.detect(lit.raw8, grid, known) && !extra.detect(dark.raw8, grid, emptyList())
    }

    private fun spotsMatch(
        frame: CapturePixels, grid: Grid, minDrop: Int, expected: List<Point>,
    ): Boolean {
        // 每个像素都作为窗口起点，取完整区域的均值。亮心比外缘窄时，稀疏取样
        // 会随平移忽略中心或只取到边缘，导致同一套点阵在某些位置消失。
        val pitch = sqrt(grid.horizontal * grid.vertical)
        // 至少覆盖中心像素及其两侧，避免较窄的亮纹完全占满小窗口。
        val side = maxOf(3, (radiusFraction.start * pitch).roundToInt())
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

        // 条纹可能恰好经过取样位置。沿同一条射线再向外查看两个窗口，
        // 要求八个方向都能找到更暗的背景，以排除贯穿画面的亮线。
        val halfStep = (side + 1) / 2
        val strideX = intArrayOf(side, 0, halfStep, -halfStep)
        val strideY = intArrayOf(0, side, halfStep, halfStep)
        fun darkerBeyond(x: Int, y: Int, dx: Int, dy: Int, limit: Int) =
            value(x + dx, y + dy) <= limit || value(x + 2 * dx, y + 2 * dy) <= limit

        fun peak(x: Int, y: Int, core: Int): Byte {
            var low = 255
            var high = 0
            var isolated = true
            val limit = core - MIN_CONTRAST / 8
            for (d in stepX.indices) {
                val dx = stepX[d]
                val dy = stepY[d]
                val a = value(x - dx, y - dy)
                val b = value(x + dx, y + dy)
                high = maxOf(high, a, b)
                low = minOf(low, a, b)
                if (isolated) {
                    isolated = (a <= limit || darkerBeyond(x - dx, y - dy, -strideX[d], -strideY[d], limit)) &&
                        (b <= limit || darkerBeyond(x + dx, y + dy, strideX[d], strideY[d], limit))
                }
                if (core <= high && !isolated) return NONE
            }
            // 亮心仅略高于周围，或依靠更远的背景才能辨认时，
            // 只把它用作近乎完整的第二套点阵中的弱证据。
            return if (core - high > high - low) EXTRA else WEAK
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
                val strong = isSpot(x, y, core - minDrop)
                val kind = if (strong) EXTRA else peak(x, y, core)
                if (kind == NONE) continue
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
                spots[y * w + x] = if (match < 0) kind else EXPECTED
            }
        }
        return confirmed.all { it } && (extra < 3 || !secondGrid(spots, w, h, grid.centers))
    }

    private const val NONE: Byte = 0
    private const val EXPECTED: Byte = 1
    private const val EXTRA: Byte = 2
    private const val WEAK: Byte = 3

    // 用实际 12 个测量点的相对位置做模板。允许两套点阵有部分重叠。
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
                var weak = 0
                for (offset in offsets) {
                    when (spots[origin + offset]) {
                        WEAK -> weak++
                        EXTRA -> extra++
                        EXPECTED -> Unit
                        else -> if (++missing > 4) continue@candidate
                    }
                }
                // 排除弱峰后，至少匹配 8 处，多出至少一排且新增多于缺失。
                val gaps = missing + weak
                if (extra >= 3 && gaps <= 4 && extra > gaps) return true
                // 条纹里的微弱亮点只有在至少 11 处匹配，且其中至少 8 处
                // 位于已知点阵之外时才足以拒读，减少零散纹理造成的误判。
                if (missing <= 1 && extra + weak >= 8) return true
            }
        }
        return false
    }

    // 同一幅画面还可能有点距或朝向不同的反射。这里不用主图点距做模板。
    // 这里只能提示重拍，不降低测量点的判读要求。
    private class ExtraGrid(private val width: Int, private val height: Int) {
        private val regions = BrightRegions(width, height, MAX_AREA)
        private val peaks = BrightRegions(width, height, MAX_AREA)
        private val scores = regions.mask
        private val weakSpots = WeakSpots(width, height, scores)
        private val softCenters = ArrayList<Point>()
        // 帧差和 2×2 最小帧差取 -255..255，计数时平移到非负。交叉差绝对值沿用 0..255。
        private val hist = IntArray(511)
        // 同一张图里可能有不同尺寸的圆。每档扩大一倍，中间加一档，减少恰好采到斑内或邻斑。
        private val peakOffsets = intArrayOf(4, 6, 8, 12, 16, 24, 32)

        private fun quantile(rank: Int): Int {
            var count = 0
            for (i in hist.indices) {
                count += hist[i]
                if (count >= rank) return i
            }
            return hist.lastIndex
        }

        // 滑动直方图窗口，找能装下指定数量像素的最小亮度跨度。
        // 两端各扫一次，统计量不依赖亮条和暗条落在第几个分位。
        private fun denseWidth(count: Int): Int {
            var low = 0
            var size = 0
            var width = hist.size
            for (high in hist.indices) {
                size += hist[high]
                while (size >= count) {
                    width = minOf(width, high - low)
                    if (width == 0) return 0
                    size -= hist[low++]
                }
            }
            return width
        }

        // 条纹和斜坡会拉大亮度分位差。用相隔 stride 行的两段水平差之差估计噪声，
        // 横竖纹和线性斜坡会相消。复用直方图，须在亮度分位数取完后再算。
        private fun noiseLevel(
            frame: ByteArray, before: ByteArray?,
            x0: Int, y0: Int, x1: Int, y1: Int,
            stride: Int = 1,
        ): Int {
            // 估计噪声时保留负的帧差，截为零会把暗部误判为无噪声。
            fun slope(image: ByteArray, i: Int) = (image[i].toInt() and 255) - (image[i - stride].toInt() and 255)
            fun residual(image: ByteArray, i: Int) = slope(image, i) - slope(image, i - stride * width)
            hist.fill(0)
            for (y in y0 + stride until y1) for (x in x0 + stride until x1) {
                val i = y * width + x
                val change = residual(frame, i) - if (before == null) 0 else residual(before, i)
                hist[abs(change).coerceAtMost(255)]++
            }
            return quantile((x1 - x0 - stride) * (y1 - y0 - stride) / 2)
        }

        // 大区块能容纳大光点，小区块能避开远处的条纹。
        // 直接检查原始亮度，避免微弱小点与旁边的亮纹被窗口平均到一起。
        // 同样检查正向帧差，找出固定纹理中随屏幕切换的光点。
        fun detect(frame: ByteArray, grid: Grid, known: List<Point>, before: ByteArray? = null): Boolean {
            fun check(side: Int): Boolean? {
                softCenters.clear()
                val hasBlocks = localMask(frame, before, side, grid, known)
                if (softCenters.size > MAX_EXTRA_SPOTS) return null
                return clustered(grid, known, hasBlocks)
            }
            // 局部阈值在分块处跳变，可能把一条亮纹截成许多小斑点。
            // 只在小区块检出时，换一个分块复核。任何一次扫描超限都拒读。
            if (check(LARGE_TILE) != false) return true
            if (before == null && weakSpots.detect(frame) { scale -> clearKnown(grid, known, scale) }) return true
            return when (check(32)) {
                null -> true
                false -> false
                true -> check(24) != false
            }
        }

        // 返回亮心掩膜中是否还存有一份独立的亮块标记。
        private fun localMask(
            frame: ByteArray, before: ByteArray?, side: Int,
            grid: Grid, known: List<Point>,
        ): Boolean {
            var hasBlocks = false
            fun change(i: Int): Int {
                val base = if (before == null) 0 else before[i].toInt() and 255
                return (frame[i].toInt() and 255) - base
            }

            fun signal(i: Int) = change(i).coerceAtLeast(0)

            // 大圆点的边缘也会出现小亮心。排除已知点后再计数，超限标记保留到本轮结束。
            val centerExclusion = grid.radius * 1.5
            // 均值窗口最远伸出两像素。它碰到主图扣除区时，要复核窗口里真正发亮的位置。
            val patchReach = knownRadius(grid) + 2
            fun keepSoftCenter(x: Int, y: Int) {
                if (softCenters.size > MAX_EXTRA_SPOTS) return
                val p = Point(x.toDouble(), y.toDouble())
                if (known.none { (it - p).length < centerExclusion } &&
                    softCenters.none { (it - p).length < 3.0 }
                ) softCenters.add(p)
            }

            // 颗粒会把微弱的圆点切碎。用 3×3 均值补查，负差也要计入，避免把暗部起伏截成亮斑。
            fun raisedPatch(
                x: Int, y: Int, limit: Int, between: Boolean, maskWith: Int? = null,
            ): Boolean {
                if (x == 0 || y == 0 || x + 1 == width || y + 1 == height) return false
                fun sample(j: Int): Int {
                    // 近邻复核时用局部背景替代主图像素。拟合半径外再留一像素容纳离散边缘，
                    // 同时避开每个测量点和验证点，不能由窗口里一个很亮的主图像素抬高均值。
                    if (maskWith != null) {
                        val u = j % width
                        val v = j / width
                        if (known.any { hypot(u - it.x, v - it.y) <= grid.radius + 1.0 }) return maskWith
                    }
                    return change(j)
                }
                val i = width * y + x
                val row = sample(i - 1) + sample(i) + sample(i + 1)
                val edges = sample(i - width) + sample(i + width)
                val right = sample(i - width + 1)
                val bottom = sample(i + width - 1)
                val common = row + edges + sample(i + width + 1)
                if (common + right + bottom + sample(i - width - 1) >= 9 * limit) return true
                if (!between) return false
                // 圆心也可能落在两行或两列之间。沿长轴按 1、3、3、1 个像素取样，
                // 与上面的窗口共用六个值。样本少一个，均值门槛多留一级。
                val halfPixelLimit = 8 * (limit + 1)
                if (y + 2 < height && common + bottom + sample(i + 2 * width) >= halfPixelLimit) return true
                return x + 2 < width && common + right + sample(i + 2) >= halfPixelLimit
            }

            // 缓坡的亮端可能整片超过分块门槛，细颗粒就会被拼成另一套点阵。
            // 比较中心与两端的 3×3 均值。两端对称取样能抵消线性坡度。
            fun raisedOnSlope(x: Int, y: Int, drop: Int): Boolean {
                if (x < 1 || y < 1 || x + 1 >= width || y + 1 >= height) return true
                val i = y * width + x
                fun sum(j: Int): Int {
                    fun row(k: Int) = change(k - 1) + change(k) + change(k + 1)
                    return row(j - width) + row(j) + row(j + width)
                }
                val limit = 2 * (sum(i) - 9 * drop)
                fun below(step: Int) = sum(i - step) + sum(i + step) <= limit
                var d = 4
                while (d <= 32) {
                    val across = x > d && x + d + 1 < width
                    val down = y > d && y + d + 1 < height
                    // 贴边时在最小间距检查画面内可用的方向。扩大间距则两轴都要能复核，
                    // 否则沿亮带看不见回落，也会凭另一方向的落差误判成亮斑。
                    if (d > 4 && (!across || !down)) break
                    if ((!across || below(d)) && (!down || below(d * width))) return true
                    d *= 2
                }
                return false
            }

            // 缓坡上的大圆可能占满小分块，连背景中值都取到斑内。直接查带符号的帧差。
            // 同一个跨度、四条直径的两端都须至少低三级，且每对平均低七级。
            // 两侧可以不等亮，但沿着连续亮条的方向不应满足条件。
            fun localPeak(x: Int, y: Int, value: Int, confirm: Boolean, limit: Int): Boolean {
                val i = y * width + x
                if (confirm) {
                    // 较大的圆内应有连续的亮心。先用十字上的五个像素排除孤立颗粒。
                    if (x == 0 || y == 0 || x + 1 >= width || y + 1 >= height) return false
                    if (change(i - 1) < limit || change(i + 1) < limit ||
                        change(i - width) < limit || change(i + width) < limit
                    ) return false
                }
                fun below(offset: Int): Boolean {
                    val a = value - change(i - offset)
                    val b = value - change(i + offset)
                    return minOf(a, b) >= 3 && a + b >= 14
                }
                // 纹理中复核亮心和两端。沿直径各取三个像素，两端均值都须低至少七级。
                fun lowerMean(offset: Int, step: Int): Boolean {
                    fun sum(j: Int) = change(j - step) + change(j) + change(j + step)
                    val middle = value + change(i - step) + change(i + step)
                    return middle - maxOf(sum(i - offset), sum(i + offset)) >= 3 * 7
                }
                for (distance in peakOffsets) {
                    val reach = if (confirm) distance + 1 else distance
                    if (x < reach || y < reach || x + reach >= width || y + reach >= height) break
                    if (!below(distance) || !below(distance * width) ||
                        !below(distance * (width - 1)) || !below(distance * (width + 1))
                    ) continue
                    if (!confirm) return true
                    if (lowerMean(distance, 1) && lowerMean(distance * width, width) &&
                        lowerMean(distance * (width - 1), width - 1) && lowerMean(distance * (width + 1), width + 1)
                    ) return true
                }
                return false
            }

            // 用每个 2×2 中最小的帧差衡量四个像素一起变亮的程度。负值也计入，
            // 否则自动曝光压暗亮帧时会丢失背景的起伏。相邻窗口共用一列。
            fun blockThreshold(x0: Int, y0: Int, x1: Int, y1: Int, correlated: Boolean): Int {
                hist.fill(0)
                for (y in y0 + 1 until y1) {
                    val row = y * width
                    var left = minOf(change(row + x0), change(row + x0 - width))
                    for (x in x0 + 1 until x1) {
                        val i = row + x
                        val right = minOf(change(i), change(i - width))
                        hist[minOf(left, right) + 255]++
                        left = right
                    }
                }
                val n = (x1 - x0 - 1) * (y1 - y0 - 1)
                // 用最小值的第 5 至 95 百分位估计背景跨度。门槛在亮端之上
                // 再留跨度的四分之三，且至少四级。缩放颗粒容易成片，多留两级。
                // 不直接加跨像素的落差，周期纹的落差可能大于圆点信号。
                val low = quantile(n / 20) - 255
                val high = quantile(n * 19 / 20) - 255
                val margin = if (correlated) 6 else 4
                return high + maxOf(margin, 3 * (high - low) / 4)
            }

            // 交错底纹会抬高交叉差，八像素小圆的 3×3 均值又会被背景拉低。
            // 只保留属于完整 2×2 亮块的像素，去掉粘连的细线。仍须连成至少六个像素的光斑。
            fun inBrightBlock(x: Int, y: Int, limit: Int): Boolean {
                val i = y * width + x
                fun bright(j: Int) = change(j) >= limit
                fun filled(dx: Int): Boolean {
                    if (!bright(i + dx)) return false
                    return (y > 0 && bright(i - width) && bright(i - width + dx)) ||
                        (y < height - 1 && bright(i + width) && bright(i + width + dx))
                }
                return (x > 0 && filled(-1)) || (x < width - 1 && filled(1))
            }

            // 光斑向外渐暗时，正对圆心的十字或跨圆心的 2×2 应比周围的背景亮。
            // 这两种取样分别对应圆心落在像素上或像素之间。
            fun raised(x: Int, y: Int, limit: Int, rim: Int): Boolean {
                val radius = SOFT_RADIUS
                if (x < radius || y < radius || x + radius >= width || y + radius >= height) return false
                val i = y * width + x
                val left = signal(i - 1)
                val right = signal(i + 1)
                val top = signal(i - width)
                val bottom = signal(i + width)
                val cross = minOf(minOf(left, right), minOf(top, bottom))
                val upper = maxOf(minOf(left, top, signal(i - width - 1)), minOf(right, top, signal(i - width + 1)))
                val lower = maxOf(minOf(left, bottom, signal(i + width - 1)), minOf(right, bottom, signal(i + width + 1)))
                val peak = minOf(signal(i), maxOf(cross, upper, lower))
                val round = weakSpots.roundPeak(i, frame, before)
                val broad = peak >= limit && rim >= limit - 4
                if (round == 0 && !broad) return false
                // 外围是 9×9 去掉中间 5×5。用外围均值排除缓变背景上的噪声。
                var total = 0
                var highest = 0
                for (dy in -radius..radius) for (dx in -radius..radius) {
                    if (abs(dx) <= 2 && abs(dy) <= 2) continue
                    val outer = signal(i + dy * width + dx)
                    total += outer
                    highest = maxOf(highest, outer)
                }
                val side = 2 * radius + 1
                val count = side * side - 25
                if (round > 0 && total <= count * (round - 7)) return true
                if (!broad || total > count * (peak - 8)) return false
                if (highest < signal(i) && highest <= peak + 2) return true

                // 细纹的单个像素可能更亮。这时中心八个像素都要亮于外围每个 2×2 均值。
                fun darker(j: Int) = signal(j) + signal(j + 1) + signal(j + width) + signal(j + width + 1) < 4 * rim
                for (d in -radius until radius) {
                    if (!darker(i + d - radius * width) || !darker(i + d + (radius - 1) * width) ||
                        !darker(i + d * width - radius) || !darker(i + d * width + radius - 1)
                    ) return false
                }
                return true
            }

            // 交错纹可能抬高单像素的噪声估计。3×3 至少八个像素成片发亮时，
            // 分别检查亮度一致的圆心和边缘逐渐变暗的圆心。
            fun keepCore(x: Int, y: Int, limit: Int, threshold: Int, x0: Int, y0: Int, x1: Int, y1: Int) {
                val value = signal(y * width + x)
                if (value < limit) return
                // 排除一个离群像素，rim 是剩余八个像素的最低亮度。
                // 紧贴小圆心的外圈可暗至局部背景中值，但不能是一片截断到零的帧差。
                var least = 255
                var rim = 255
                var missing = 0
                var below = 0
                var above = 0
                for (dy in -1..1) for (dx in -1..1) {
                    val sample = signal((y + dy) * width + x + dx)
                    if (sample < rim) {
                        rim = maxOf(least, sample)
                        least = minOf(least, sample)
                        if (rim < limit - 8 || rim == 0) return
                    }
                    when {
                        sample == value -> continue
                        sample == value + 1 -> above++
                        sample == value - 1 && sample >= limit -> below++
                        else -> missing++
                    }
                }
                if (missing + minOf(above, below) > 1) {
                    if (x in x0 until x1 && y in y0 until y1 &&
                        softCenters.size <= MAX_EXTRA_SPOTS && raised(x, y, limit, rim)
                    ) {
                        keepSoftCenter(x, y)
                    }
                    return
                }
                if (value > threshold) return
                val low = if (below > above) value - 1 else value
                for (ny in maxOf(y0, y - 1)..minOf(y1 - 1, y + 1)) {
                    for (nx in maxOf(x0, x - 1)..minOf(x1 - 1, x + 1)) {
                        val i = ny * width + nx
                        if (signal(i) in low..low + 1) scores[i] = 1
                    }
                }
            }

            // 细纹能把整排光点连成长条。另找局部亮心，四条直径各至少一侧变暗，
            // 另一侧允许跨过贴着圆点的细纹，但沿着亮线一直不变暗时就排除。
            fun peak(x: Int, y: Int, value: Int, compact: Boolean = false): Boolean {
                val i = y * width + x
                val limit = value - 5
                val right = width - 1 - x
                val down = height - 1 - y

                // 沿原方向看到最后一个有效像素。近处已有足够背景时，
                // 不要求远处的备用样点也在画面内，画外也不算暗色。
                fun falls(stride: Int, distance: Int, available: Int) =
                    change(i + stride * minOf(distance, available)) <= limit

                fun drop(d: Int, step: Int, back: Int, ahead: Int): Boolean {
                    val a = falls(-d, step, back)
                    val b = falls(d, step, ahead)
                    return (a || b) &&
                        (a || falls(-d, 2 * step, back) || falls(-d, 3 * step, back)) &&
                        (b || falls(d, 2 * step, ahead) || falls(d, 3 * step, ahead))
                }
                fun around(step: Int, diag: Int) =
                    drop(1, step, x, right) && drop(width, step, y, down) &&
                        drop(width + 1, diag, minOf(x, y), minOf(right, down)) &&
                        drop(width - 1, diag, minOf(right, y), minOf(x, down))

                // 小斑紧贴交错纹时，偶数步长可能始终落在同一条亮纹上。
                if (compact && around(3, 3)) return true
                // 副图大小未知，按 4、8、16、32 像素检查。
                var step = 4
                while (step <= 32) {
                    if (around(step, step * 3 / 4)) return true
                    step *= 2
                }
                return false
            }

            // 相邻 2×2 的交叉差能揭示小圆弧，但缩放会让一次变化出现在多个窗口。
            // 在 5×5 内至少三处突变，且分布在两行两列以上、超出单个 2×2 范围。
            fun hasSharpEdges(x: Int, y: Int): Boolean {
                if (x < 2 || y < 2 || x + 2 >= width || y + 2 >= height) return false
                val i = y * width + x
                var count = 0
                var left = 2
                var right = -1
                var top = 2
                for (v in -1..2) for (u in -1..2) {
                    val j = i + v * width + u
                    val slope = change(j) - change(j - 1)
                    val above = change(j - width) - change(j - width - 1)
                    if (abs(slope - above) < 5) continue
                    count++
                    left = minOf(left, u)
                    right = maxOf(right, u)
                    top = minOf(top, v)
                    // 逐行扫描，v 就是当前最下行。单行或单列的跨度积为 0，2×2 内至多为 1。
                    if (count >= 3 && (right - left) * (v - top) >= 2) return true
                }
                return false
            }

            // 圆心落在像素间时，亮斑可能只剩两排各三个像素或十字加一个角。
            // 允许边缘渐暗，仍须有六个相邻像素成片发亮，且从斑心向四周能看到回落。
            fun compactPatch(
                x: Int, y: Int, limit: Int, edgeDrop: Int = 0, surroundDrop: Int = 0,
            ): Boolean {
                val taper = edgeDrop > 0
                if (x == 0 || y == 0 || x + 1 >= width || y + 1 >= height) return false
                val i = y * width + x
                fun bright(d: Int) = change(i + d) >= limit
                if (!bright(1) || !bright(width)) return false
                val left = bright(-1)
                val top = bright(-width)
                val corner = bright(width + 1)
                val rows = left && corner && bright(width - 1)
                val columns = top && corner && bright(1 - width)
                val cross = left && top && (corner || bright(1 - width) || bright(width - 1) || bright(-width - 1))
                if (!rows && !columns && !cross) return false

                // 两个中心都落在同一条亮纹上时，沿纹可能一直看不到回落。按两排的均值
                // 比较中间与两端（用和免去舍入）。至少一端要比中心暗，差值严格超过
                // 底纹起伏且大于四级。紧邻矩形的四边也都要各有一处同样的回落。
                if (taper && x >= 2 && y >= 2 && x + 2 < width && y + 2 < height) {
                    fun fades(d: Int, next: Int): Boolean {
                        val center = change(i) + change(i + next)
                        val edgeLimit = center - 2 * edgeDrop
                        fun dim(j: Int) = 2 * change(i + j) < edgeLimit
                        fun edge(j: Int) = change(i + j) + change(i + j + next) < edgeLimit
                        fun outside(j: Int) = dim(j) || dim(j + next)
                        return (edge(d) || edge(-d)) && outside(2 * d) && outside(-2 * d) &&
                            (dim(-next) || dim(-next + d) || dim(-next - d)) &&
                            (dim(2 * next) || dim(2 * next + d) || dim(2 * next - d))
                    }
                    if ((rows && fades(1, width)) || (columns && fades(width, 1))) return true
                }

                // 亮纹沿同一方向贯穿矩形的两个中心时也能拼出六个亮点。
                // 渐暗斑若有第七点支持（十字同时成立）可交给 peak 复核。
                // 仅靠局部反差补查的矩形须能排除贯穿亮纹，画面边缘没有足够余量。
                val extendsAcross = cross && (rows || columns)
                val surrounded = surroundDrop > 0
                val canCheckStripe = x >= 3 && y >= 3 && x + 4 < width && y + 4 < height
                if (surrounded && (!canCheckStripe || (!rows && !columns))) return false
                if (canCheckStripe && (surrounded || (taper && !extendsAcross))) {
                    fun through(offset: Int, d: Int) =
                        bright(offset - 2 * d) && bright(offset - d) && bright(offset + d) && bright(offset + 2 * d) &&
                            (bright(offset - 3 * d) || bright(offset + 3 * d))
                    fun stripe(d: Int) = through(0, d) && (!rows || through(width, d)) && (!columns || through(1, d))
                    if (stripe(1) || stripe(width) || stripe(width - 1) || stripe(width + 1)) return false
                }

                // 亮帧整体明暗变化时，亮端和均值门槛的相对位置可能改变。
                // 直接按带符号的帧差检查高出背景的六点，外侧落差须严格超过局部噪声。
                if (surrounded) {
                    fun enclosed(d: Int, next: Int): Boolean {
                        // 一排可能恰与亮纹相连，另一排的两端和外侧仍须明显变暗。
                        fun exposed(offset: Int, outward: Int): Boolean {
                            val j = i + offset
                            val edge = minOf(change(j), change(j + d), change(j - d)) - surroundDrop
                            return change(j + outward) < edge &&
                                change(j + 2 * d) < edge && change(j - 2 * d) < edge
                        }
                        return exposed(0, -next) || exposed(next, next)
                    }
                    return (rows && enclosed(1, width)) || (columns && enclosed(width, 1))
                }
                return peak(x, y, change(i), compact = true) ||
                    (rows && peak(x, y + 1, change(i + width))) ||
                    (columns && peak(x + 1, y, change(i + 1)))
            }

            // 多级亮暗条纹能同时抬高噪声、亮块和均值门槛。另查紧凑的实心圆。
            // 按 3×3 或 1、3、3、1 逐点核对。允许中心上下四级的颗粒，
            // 减少把渐变条纹算成实心圆的机会。跨行或跨列时至少一个中心要向四周变暗。
            fun solidPatch(x: Int, y: Int, limit: Int): Boolean {
                if (x == 0 || y == 0 || x + 1 >= width || y + 1 >= height) return false
                val i = y * width + x
                val center = change(i)
                val low = maxOf(limit, center - 4)
                fun bright(d: Int) = change(i + d) in low..(center + 4)
                if (!bright(-1) || !bright(1) || !bright(-width) || !bright(width)) return false
                val bottom = bright(width + 1) && bright(width - 1)
                val right = bright(width + 1) && bright(1 - width)
                val square = bottom && right && bright(-1 - width)
                val tall = bottom && y + 2 < height && bright(2 * width)
                val wide = right && x + 2 < width && bright(2)
                return ((square || tall || wide) && peak(x, y, center)) ||
                    (tall && peak(x, y + 1, change(i + width))) ||
                    (wide && peak(x + 1, y, change(i + 1)))
            }

            val nx = maxOf(1, (width + side / 2) / side)
            val ny = maxOf(1, (height + side / 2) / side)
            for (ty in 0 until ny) for (tx in 0 until nx) {
                val x0 = tx * width / nx
                val x1 = (tx + 1) * width / nx
                val y0 = ty * height / ny
                val y1 = (ty + 1) * height / ny
                hist.fill(0)
                var zeros = 0
                for (y in y0 until y1) for (x in x0 until x1) {
                    val i = y * width + x
                    val signed = change(i)
                    hist[signed + 255]++
                    if (signed <= 0) zeros++
                }
                val n = (x1 - x0) * (y1 - y0)
                // 取局部第 70 百分位为背景，按其两侧各 15 个百分点中较小的亮度差估计噪声。
                // 若一侧跨过明暗纹的分界，不把整条明暗落差当成噪声。
                fun positive(rank: Int) = (quantile(rank) - 255).coerceAtLeast(0)
                val level = positive(n * 7 / 10)
                val spread = minOf(positive(n * 17 / 20) - level, level - positive(n * 11 / 20))
                val signedBright = quantile(n * 19 / 20) - 255
                val bright = signedBright.coerceAtLeast(0)
                val signedMiddle = quantile(n / 2) - 255
                val middle = signedMiddle.coerceAtLeast(0)
                val flat = (if (middle == 0) zeros else hist[middle + 255]) > n * 3 / 5
                // 明、暗条纹并存时，两端的分位数都可能落到条纹里。取至少约三分之一
                // 像素所在的最窄区间，估计背景或条纹自身的波动。留一倍余量。
                val signedDark = if (before == null) 0 else quantile(n / 20) - 255
                val darkSpread = if (before == null) 0 else minOf(
                    signedMiddle - signedDark,
                    2 * denseWidth(maxOf(1, n / 3)),
                )
                val largeDifference = before != null && side == LARGE_TILE
                // 六个相邻颗粒更容易偶然连成小斑。用最密集四分之一的跨度估计同一底色的起伏。
                val compactSpan = if (largeDifference) denseWidth(maxOf(1, n / 4)) else 0
                // 负帧差截为零、分位数取到同一级时，spread 可能为零。
                // 所有分块都按带符号的分位数复核亮端，避免在负差区域把斜纹交点当成光斑。
                val checkNoise = spread != 0 || !flat || (before != null && bright >= 4) ||
                    (before != null && signedBright - signedMiddle >= 4)
                val noise = if (checkNoise) noiseLevel(frame, before, x0, y0, x1, y1) else 0
                // 平坦背景可能占大半块，交叉差中值看不出另一侧条纹上的颗粒。
                // 复用相邻交叉差直方图，第 95 百分位明显偏大时再复核圆心与周边。
                val mixedGrain = largeDifference && checkNoise && flat &&
                    quantile((x1 - x0 - 1) * (y1 - y0 - 1) * 19 / 20) >= maxOf(5, noise * 4)
                // 独立颗粒在相减后更明显。若交错纹抬高了交叉差，取中值到暗端的跨度封顶。
                // 两者都用未截断的帧差，亮屏使相机自动压暗时也能估计背景起伏。
                val jitter = minOf(noise, darkSpread)
                val independent = if (before == null) 0 else minOf(bright + 1, middle + 3 * jitter / 2)
                // 缩放后相邻像素常常一起变化。近邻差接近零时跨过 3×3 亮心再估计一次。
                // 成片颗粒更容易连成斑，采用较高的单点门槛，但不超过亮端加四级。
                val coarse = if (!flat && noise <= 1) noiseLevel(frame, before, x0, y0, x1, y1, stride = 3) else 0
                val grain = maxOf(independent, minOf(bright + 4, middle + 3 * coarse + 2))
                val threshold = maxOf(grain, minOf(level + maxOf(4, 5 * spread), bright + maxOf(4, noise)))
                // 与亮纹相连时另找亮心，仍须满足八个方向的亮度变化。
                val floor = maxOf(grain, middle + if (flat) 5 else maxOf(5, 6 * minOf(spread, noise)))
                // 暗帧里的弱亮斑在正差分里可能变暗或抵消。原始帧的大分块中，如果
                // 亮端落在颗粒估值附近（取整留一级），也用邻域均值补查断开的轮廓。
                val rawPatch = before == null && side == LARGE_TILE && bright - middle in noise..(noise + 1)
                val checkPatch = coarse > 0 || (noise >= 4 && (before != null || rawPatch))
                // 独立颗粒把门槛推过背景亮端时，弱小点可能凑不齐六个相邻的亮像素。
                // 在大分块用原始均值补查亮心，仍需向外变暗且沿两个方向重复排列。
                val patchCenter = largeDifference && noise >= 4 && independent > bright
                // 缓慢渐变叠加短线也可能产生非零交叉差。只有跨三像素的波动
                // 大于近邻时，才有额外的缩放颗粒证据。原始帧和帧差都可能因
                // 跨距估噪而提高门槛，尤其暗帧中的小亮斑在正差分里可能消失。
                val scaledCenter = side == LARGE_TILE && coarse > noise
                val checkSmall = patchCenter || scaledCenter
                val patchLimit = (if (patchCenter) signedMiddle else middle) + maxOf(5, noise)
                val candidateLimit = if (checkSmall) patchLimit - 1 else patchLimit
                // 亮屏时相机可能整体压暗。保留带符号的背景和像素，按斑点相对背景的增量判断。
                val solidLimit = signedMiddle + 7
                // 同一条亮纹上的颗粒也可能连成六个像素。仅在交错纹使交叉差
                // 明显超过同一底色的起伏时补查。按含首尾的亮度级数留两倍余量，兼顾渐暗的边缘。
                val levels = compactSpan + 1
                val compactLimit = if (noise > 2 * compactSpan) {
                    signedMiddle + maxOf(5, 2 * levels)
                } else 256
                // 交错纹抬高相邻像素的交叉差，隔一个像素再测通常会明显降低。
                // 独立颗粒在两种间距下的波动接近，不靠远处条纹的明暗跨度决定是否补查。
                // 隔点后还有颗粒时，六点中渐暗的边缘留一级余量。中心仍须达到 solidLimit。
                val noisyDifference = largeDifference && noise >= 4
                val spaced = if (noisyDifference) {
                    noiseLevel(frame, before, x0, y0, x1, y1, stride = 2)
                } else 0
                val taperLimit = if (noisyDifference) {
                    when {
                        spaced in 1..(noise / 2) -> signedMiddle + 4
                        spaced == 0 || noise > 2 * levels -> signedMiddle + 5
                        else -> 256
                    }
                } else 256
                // 缩放颗粒下，落在两行或两列之间的亮心不一定正好对准最大值。
                // 有边缘和均值支持时，向外检查允许回落到背景中值上两级（peak 内再减五）。
                val peakLevel = if (scaledCenter) middle + 7 else patchLimit

                // 四角附近隔点采样，限制单个亮点的影响。平均帧差相差至少两级，
                // 颗粒较强时还要达到估噪的三分之一，避免把平坦背景上的弱副图当成缓坡。
                fun varyingBackground(): Boolean {
                    val r = minOf(16, width / 2, height / 2)
                    fun sample(cx: Int, cy: Int): Int {
                        val left = (cx - r).coerceIn(0, width - 2 * r)
                        val top = (cy - r).coerceIn(0, height - 2 * r)
                        var sum = 0
                        for (v in top until top + 2 * r step 2) for (u in left until left + 2 * r step 2) {
                            sum += (change(v * width + u) - signedMiddle).coerceIn(-noise, noise)
                        }
                        return sum
                    }
                    val a = sample(x0, y0)
                    val b = sample(x1, y0)
                    val c = sample(x0, y1)
                    val d = sample(x1, y1)
                    val span = maxOf(a, b, maxOf(c, d)) - minOf(a, b, minOf(c, d))
                    return span >= maxOf(2, noise / 3) * r * r
                }
                // 独立颗粒的两种间隔估噪应接近，取整留一级。两端都有起伏，且亮端
                // 在三倍估噪内才复核坡度。更亮的条带可能被邻域筛选切成一串孤立亮斑。
                val checkSlope = noisyDifference && abs(spaced - noise) <= 1 &&
                    darkSpread >= noise && signedBright - signedMiddle in noise..(3 * noise) && varyingBackground()
                // 自动曝光可使整块帧差为负。缓慢的明暗变化会抬高大分块的门槛，
                // 小分块也要按带符号的局部背景查 2×2 亮块，仍须换一种分块复核。
                val dimmed = before != null && signedMiddle < 0
                val blockLimit = if (before != null && (bright >= 4 || dimmed)) {
                    val limit = blockThreshold(x0, y0, x1, y1, correlated = coarse > 0)
                    // 连续亮条也能填满 2×2。暗端平稳或交叉差较大时，限制亮条对门槛的影响。
                    // 暗端跨度取两倍，至少留七级。
                    val ceiling = signedMiddle + maxOf(7, 2 * darkSpread)
                    // 低于原正差下限时，每个像素相对背景的反差还应超过交叉差中值，
                    // 避免交错的斜纹被分割成成排的亮块。原本够亮的斑不提高门槛。
                    val minimum = if (dimmed) minOf(4, signedMiddle + maxOf(4, noise + 1)) else 4
                    maxOf(minimum, if (noise >= darkSpread) minOf(limit, ceiling) else limit)
                } else 256
                // 颗粒或条纹可能只占分块一角。估计值高时对圆点复核邻域，整块仍可检出亮心。
                // 第 5 百分位只用于略过较暗的像素。
                val confirmPeak = mixedGrain || noise > 3 || coarse > 2
                val localPeakLimit = if (largeDifference) signedDark + 7 else 256
                // 被普通门槛过滤的亮心须高出背景中值至少八级，同时超过较亮的背景纹理。
                val coreLimit = maxOf(middle + 8, level + 2)
                var checkCore = false
                for (y in y0 until y1) for (x in x0 until x1) {
                    val i = y * width + x
                    val signed = change(i)
                    val value = signed.coerceAtLeast(0)
                    val checkCenter = value >= middle + 3
                    // 先给紧邻主图或处在缩放颗粒里的亮心留一级余量。普通轮廓仍用原门槛，
                    // 缩放颗粒中的弱亮心还要有清楚的边缘，碰到主图则扣除主图再查。
                    val checkMean = patchCenter || (checkCenter && (scaledCenter || value < threshold))
                    val candidate = checkPatch && checkMean &&
                        raisedPatch(x, y, candidateLimit, between = checkSmall)
                    val supported = candidate && (!checkSmall || raisedPatch(x, y, patchLimit, between = patchCenter))
                    scores[i] = if (value >= threshold ||
                        (checkCenter && supported && (!checkSlope || raisedOnSlope(x, y, noise)))
                    ) value.toByte() else 0
                    // 原图里大块交替明暗的亮面也能形成重复亮心。补查原图时，
                    // 中心还须比本分块的背景（第 70 百分位）亮，不能只超过中值。
                    if (candidate && (before != null || value > level) &&
                        (patchCenter || (scaledCenter && hasSharpEdges(x, y))) &&
                        peak(x, y, maxOf(value, peakLevel))
                    ) {
                        val near = known.any { hypot(x - it.x, y - it.y) < patchReach }
                        val separate = if (near) {
                            raisedPatch(x, y, candidateLimit, between = true, maskWith = signedMiddle)
                        } else scaledCenter || supported
                        if (separate && (!checkSlope || raisedOnSlope(x, y, noise))) keepSoftCenter(x, y)
                    }
                    if (noisyDifference && signed >= solidLimit &&
                        (solidPatch(x, y, solidLimit) ||
                            compactPatch(x, y, solidLimit, surroundDrop = noise) ||
                            (signed >= compactLimit && compactPatch(x, y, compactLimit)) ||
                            (signed >= taperLimit && compactPatch(x, y, taperLimit, edgeDrop = maxOf(4, compactSpan)))) &&
                        (!checkSlope || raisedOnSlope(x, y, noise))
                    ) {
                        keepSoftCenter(x, y)
                    }
                    // 恰在阈值上的像素可能已经与亮纹连成一片，也需要查亮心。
                    if (value in coreLimit..threshold) checkCore = true
                    val isPeak = (value >= floor && peak(x, y, value)) ||
                        (signed >= localPeakLimit && localPeak(x, y, signed, confirmPeak, localPeakLimit))
                    var flags = if (isPeak) PEAK_MASK else 0
                    if (signed >= blockLimit && inBrightBlock(x, y, blockLimit)) {
                        flags = flags or BLOCK_MASK
                        hasBlocks = true
                    }
                    peaks.mask[i] = flags.toByte()
                }
                // 分块边缘的圆心可能在邻块，只回填当前块的像素。
                if (checkCore) {
                    for (y in maxOf(1, y0 - 1)..minOf(height - 2, y1)) {
                        for (x in maxOf(1, x0 - 1)..minOf(width - 2, x1)) {
                            keepCore(x, y, coreLimit, threshold, x0, y0, x1, y1)
                        }
                    }
                }
            }
            return hasBlocks
        }

        private fun knownRadius(grid: Grid, scale: Int = 1) = grid.radius / scale + 1.5

        private fun clearKnown(grid: Grid, known: List<Point>, scale: Int = 1) {
            // 已知圆心按缩小后的像素中心换算。原图上还需从亮心掩膜里扣掉这些点。
            val w = (width + scale - 1) / scale
            val h = (height + scale - 1) / scale
            val r = knownRadius(grid, scale)
            for (spot in known) {
                val cx = (spot.x + 0.5) / scale - 0.5
                val cy = (spot.y + 0.5) / scale - 0.5
                for (y in maxOf(0, (cy - r).toInt())..minOf(h - 1, (cy + r).toInt())) {
                    val dy = y - cy
                    for (x in maxOf(0, (cx - r).toInt())..minOf(w - 1, (cx + r).toInt())) {
                        val dx = x - cx
                        if (dx * dx + dy * dy <= r * r) {
                            scores[y * w + x] = 0
                            if (scale == 1) peaks.mask[y * w + x] = 0
                        }
                    }
                }
            }
        }

        // null 表示无法完整扫描，调用方应拒读。
        private fun clustered(grid: Grid, known: List<Point>, hasBlocks: Boolean): Boolean? {
            clearKnown(grid, known)
            val centers = ArrayList<Point>()
            fun collect(parts: BrightRegions, secondary: Boolean): Boolean {
                for (i in parts.mask.indices) {
                    if (parts.mask[i].toInt() == 0) continue
                    if (!parts.collect(i, allowLarge = true)) return false
                    val w = parts.right - parts.left + 1
                    val h = parts.bottom - parts.top + 1
                    if (parts.area !in 6..MAX_AREA || maxOf(w, h) > 2 * minOf(w, h) || 2 * parts.area < w * h) {
                        continue
                    }
                    val spot = Point((parts.left + parts.right) / 2.0, (parts.top + parts.bottom) / 2.0)
                    if (known.any { (it - spot).length < grid.radius * 1.5 }) continue
                    // 同一光斑的轮廓、亮心与亮块可能略有偏移，只保留一次。
                    if (secondary && centers.any { (it - spot).length < 3.0 }) continue
                    centers.add(spot)
                    // 避免在任意数量的光点中穷举，不截断候选后继续给读数。
                    if (centers.size > MAX_EXTRA_SPOTS) return false
                }
                return true
            }
            if (!collect(regions, secondary = false)) return null
            // 亮心和去掉细线的亮块先共用一个字节，扣除主图时同时清空。
            // 普通光斑扫描完毕，复用其已清空的掩膜，分别查连通区域，合并计数。
            if (hasBlocks) {
                for (i in scores.indices) {
                    val flags = peaks.mask[i].toInt()
                    scores[i] = (flags and BLOCK_MASK).toByte()
                    peaks.mask[i] = (flags and PEAK_MASK).toByte()
                }
            }
            if (!collect(peaks, secondary = true)) return null
            if (hasBlocks && !collect(regions, secondary = true)) return null
            centers.sortBy { it.y }
            val match = repeated(centers)
            if (match != false) return match
            // 小亮心只参与符合其尺寸的短点距检查，避免长纹上的噪点相隔很远仍被配对。
            // 两类候选各自限量，短点距复核完整检查两者的并集，最多 2 × MAX_EXTRA_SPOTS。
            val size = centers.size
            for (p in softCenters) {
                if (centers.none { (it - p).length < 3.0 }) centers.add(p)
            }
            if (size == centers.size) return false
            centers.sortBy { it.y }
            return repeated(centers, SOFT_RADIUS / radiusFraction.start)
        }

        // 把实测亮心投到两条近似正交的位移上。原点右方和下方各有一个已知点，
        // 因此三列四行的点阵只可能覆盖列 −1..2、行 −2..3 中的六个窗口之一。
        // 每个位置只记一次，既不补点也不把相邻窗口的散点拼起来。
        private fun partialGrid(
            points: List<Point>, origin: Point, across: Point, down: Point, tolerance: Double,
        ): Boolean {
            val det = across.x * down.y - across.y * down.x
            var cells = 0
            for (p in points) {
                val x = p.x - origin.x
                val y = p.y - origin.y
                val col = ((x * down.y - y * down.x) / det).roundToInt()
                if (col !in -1..2) continue
                val row = ((across.x * y - across.y * x) / det).roundToInt()
                if (row !in -2..3) continue
                val dx = x - col * across.x - row * down.x
                val dy = y - col * across.y - row * down.y
                if (dx * dx + dy * dy <= tolerance * tolerance) {
                    cells = cells or (1 shl ((row + 2) * 4 + col + 1))
                }
            }
            if (cells.countOneBits() < 8) return false
            for (y in 0..2) for (x in 0..1) {
                val window = 0b0111_0111_0111_0111 shl (y * 4 + x)
                if ((cells and window).countOneBits() >= 8) return true
            }
            return false
        }

        // 两套图可能共用中心或一些光点。检查两种近似正交、长度相近的位移
        // 是否各出现四次。缺行或缺列时，另查能否在一个三列四行窗口内实测到八个点。
        // 按 y 排序后只查目标行附近。拟合超限返回 null，不能由另一种分块的阴性结果覆盖。
        private fun repeated(points: List<Point>, maxPitch: Double = 180.0): Boolean? {
            if (points.size < 8) return false
            val steps = ArrayList<Point>()
            var fits = 0
            var start = 0
            for (i in points.indices) {
                while (points[i].y - points[start].y > maxPitch) start++
                for (j in start until i) {
                    val step = points[i] - points[j]
                    val pitch = step.length
                    if (pitch !in 12.0..maxPitch) continue
                    val tolerance = maxOf(1.75, 0.08 * pitch)
                    val d2 = tolerance * tolerance
                    var pairs = 0
                    var first = 0
                    // 三列四行的最远两点相隔两列、三行。即使横纵距相差约三成，
                    // 五个点距仍能容纳整组。不能把画面远端的巧合间距拼进来。
                    val origin = points[j]
                    val reach = 5.0 * pitch
                    for (p in points) {
                        if (p.y > origin.y + reach) break
                        val offsetX = p.x - origin.x
                        val offsetY = p.y - origin.y
                        if (offsetX * offsetX + offsetY * offsetY > reach * reach) continue
                        val tx = p.x + step.x
                        val ty = p.y + step.y
                        while (first < points.size && points[first].y < ty - tolerance) first++
                        for (k in first until points.size) {
                            val dy = points[k].y - ty
                            if (dy > tolerance) break
                            val dx = points[k].x - tx
                            if (dx * dx + dy * dy <= d2) {
                                pairs++
                                break
                            }
                        }
                        if (pairs >= 4) break
                    }
                    // 八点分到三列时，至少有两对纵向相邻点。取一对作纵轴，
                    // 同排另一点可以在一格或两格外。相同位移也要核对不同的起点。
                    if (pairs < 2) continue
                    for (q in points) {
                        val dx = q.x - origin.x
                        val dy = q.y - origin.y
                        val span = hypot(dx, dy)
                        val columns = if (span > 1.3 * pitch) 2 else 1
                        val columnPitch = span / columns
                        if (columnPitch !in 12.0..maxPitch || abs(columnPitch - pitch) >= 0.3 * pitch ||
                            abs(step.x * dx + step.y * dy) >= columns * 0.2 * pitch * pitch
                        ) continue
                        // 每次最多投影 192 个亮心，限制整组拟合次数，超限重拍。
                        if (++fits > MAX_EXTRA_SPOTS * MAX_EXTRA_SPOTS) return null
                        val across = Point(dx / columns, dy / columns)
                        // 跨行推算时起点和步长都有取整误差，给单步容差额外留一半余量。
                        if (partialGrid(points, origin, across, step, 1.5 * tolerance)) return true
                    }
                    if (pairs < 4 || steps.any { (it - step).length < tolerance }) continue
                    if (steps.any { abs(it.length - pitch) < 0.3 * pitch && abs(step.dot(it)) < 0.2 * pitch * pitch }) {
                        return true
                    }
                    steps.add(step)
                }
            }
            return false
        }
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
        private val regions = BrightRegions(width, height, MAX_AREA)
        private val mask = regions.mask
        private val queue = regions.pixels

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
            for (i in mask.indices) mask[i] = if (delta(i) >= threshold) 1 else 0

            var malformed = false
            var existing = 0
            var indistinct = false
            for (start in mask.indices) {
                if (mask[start].toInt() == 0) continue
                if (!regions.collect(start, allowLarge = false)) {
                    return QuickResult.Retry("亮区连成一片，请避开眩光，稍微退后重试。")
                }
                val area = regions.area
                if (area < MIN_AREA) continue
                val minX = regions.left
                val minY = regions.top
                val maxX = regions.right
                val maxY = regions.bottom
                var sumX = 0.0
                var sumY = 0.0
                var sumSq = 0.0
                for (i in 0 until area) {
                    val x = queue[i] % width
                    val y = queue[i] / width
                    sumX += x
                    sumY += y
                    sumSq += x.toDouble() * x + y.toDouble() * y
                }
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
