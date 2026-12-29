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
        // 尖亮心和整片抬升的光斑分别拟合，避免两类噪点凑出一套点阵。
        private val smallGrid = SmallGrid(width, height, scores)
        private val broadGrid = SmallGrid(width, height, scores)
        private val softCenters = ArrayList<Point>()
        private val hist = IntArray(256)

        // 小圆可能只有两个像素的半径。按圆心的位置枚举亮心和紧贴它的八个外圈像素。
        // 亮心占十字、相邻的两三个像素，或像素间的 2×2。偏移量只在每次快检时算一次。
        private class Profile(val core: IntArray, val edge: IntArray)
        private val profiles = ArrayList<Profile>().apply {
            for (dy in -1..1) for (dx in -1..1) {
                val core = ArrayList<Int>()
                val edge = arrayListOf(-width - 1, -width + 1, width - 1, width + 1)
                for (d in intArrayOf(-width, -1, 1, width)) {
                    if ((dx == 0 && dy == 0) || d == dx || d == dy * width) {
                        core.add(d)
                        edge.add(2 * d)
                    } else edge.add(d)
                }
                add(Profile(core.toIntArray(), edge.toIntArray()))
            }
            add(Profile(
                intArrayOf(1, width, width + 1),
                intArrayOf(-width, -width + 1, -1, width - 1, 2, width + 2, 2 * width, 2 * width + 1),
            ))
        }

        private fun quantile(rank: Int): Int {
            var count = 0
            for (i in hist.indices) {
                count += hist[i]
                if (count >= rank) return i
            }
            return 255
        }

        // 条纹和斜坡会拉大亮度分位差。用相邻两行的水平差之差估计噪声，
        // 横竖纹和线性斜坡会相消。复用直方图，须在亮度分位数取完后再算。
        private fun noiseLevel(frame: ByteArray, before: ByteArray?, x0: Int, y0: Int, x1: Int, y1: Int): Int {
            // 估计噪声时保留负的帧差，截为零会把暗部误判为无噪声。
            fun slope(image: ByteArray, i: Int) = (image[i].toInt() and 255) - (image[i - 1].toInt() and 255)
            fun residual(image: ByteArray, i: Int) = slope(image, i) - slope(image, i - width)
            hist.fill(0)
            for (y in y0 + 1 until y1) for (x in x0 + 1 until x1) {
                val i = y * width + x
                val change = residual(frame, i) - if (before == null) 0 else residual(before, i)
                hist[abs(change).coerceAtMost(255)]++
            }
            return quantile((x1 - x0 - 1) * (y1 - y0 - 1) / 2)
        }

        // 大区块能容纳大光点，小区块能避开远处的条纹。
        // 直接检查原始亮度，避免微弱小点与旁边的亮纹被窗口平均到一起。
        // 同样检查正向帧差，找出固定纹理中随屏幕切换的光点。
        fun detect(frame: ByteArray, grid: Grid, known: List<Point>, before: ByteArray? = null): Boolean {
            fun check(side: Int): Boolean? {
                softCenters.clear()
                localMask(frame, before, side)
                if (softCenters.size > MAX_EXTRA_SPOTS) return null
                return clustered(grid, known)
            }
            // 局部阈值在分块处跳变，可能把一条亮纹截成许多小斑点。
            // 只在小区块检出时，换一个分块复核。任何一次扫描超限都拒读。
            smallGrid.reset()
            broadGrid.reset()
            if (check(LARGE_TILE) != false) return true
            // clustered 扫完后 scores 已经清空，复用这张掩码索引原图上的小圆点。
            if (before == null) {
                if (smallGrid.matches { clearKnown(grid, known) }) return true
                // 两次拟合共用掩码，不能让上一组的候选参与下一组的位置查找。
                scores.fill(0)
                if (broadGrid.matches { clearKnown(grid, known) }) return true
            }
            return when (check(32)) {
                null -> true
                false -> false
                true -> check(24) != false
            }
        }

        private fun localMask(frame: ByteArray, before: ByteArray?, side: Int) {
            fun signal(i: Int): Int {
                val base = if (before == null) 0 else before[i].toInt() and 255
                return ((frame[i].toInt() and 255) - base).coerceAtLeast(0)
            }

            // 普通光斑要求亮心内部、外圈内部各自亮度相近。复核原图小点阵时，
            // 同一圆点也可能明暗不均，按亮心最暗的像素估计对比，避免单个高光抬高读数。
            // 取符合条件的各个亮心中对比最强的一个，随后还要核对整套点阵。
            fun roundPeak(i: Int, background: Int = -1): Int {
                val strict = background < 0
                val value = signal(i)
                var best = 0
                next@ for (profile in profiles) {
                    var low = value
                    var high = value
                    for (d in profile.core) {
                        val v = signal(i + d)
                        low = minOf(low, v)
                        high = maxOf(high, v)
                        if (strict && high - low > 3) continue@next
                        if (!strict && low < background + 8) continue@next
                    }
                    // 正差里的零值可能来自截断，不能作为外圈亮度一致的证据。
                    var total = 0
                    var brighter = 0
                    var least = 255
                    var most = 0
                    for (d in profile.edge) {
                        val v = signal(i + d)
                        if (!strict) {
                            if (v < background - 8) continue@next
                            // 明暗分界可能穿过圆点，允许一处外缘比亮心更亮。
                            if (v > low + 2 && ++brighter > 1) continue@next
                            total += v
                            continue
                        }
                        if (v == 0 || v >= low) continue@next
                        least = minOf(least, v)
                        most = maxOf(most, v)
                        if (most - least > 4) continue@next
                    }
                    if (strict) return low
                    // 八个外圈像素平均至少低两级，按中心一份、外圈三份加权仍高出背景四级。
                    val darker = total <= 8 * (low - 2)
                    if (darker && 3 * total + 8 * low >= 32 * (background + 4)) {
                        if (low == value) return low
                        best = maxOf(best, low)
                    }
                }
                return best
            }

            fun patchSum(i: Int): Int {
                var sum = 0
                for (dy in -1..1) for (dx in -1..1) sum += signal(i + dy * width + dx)
                return sum
            }

            // 与沿八个方向平移三到六像素的 3×3 片区比较，排除延续的亮纹。
            // 阶梯斜纹可能在不同侧延续。若两侧整片都明显不同，即使单个像素
            // 恰好与一侧接近也保留。画面边缘只用看得见的一侧。
            fun inspectSpot(i: Int, middle: Int, value: Int) {
                val peak = roundPeak(i, middle)
                // 交错纹可能使一半外缘比部分亮心更亮。另查整片亮度，不依赖单像素的次序。
                val core = patchSum(i)
                val broad = core >= 9 * (middle + 7)
                if (!broad && peak == 0) return
                val px = i % width
                val py = i / width
                fun visible(x: Int, y: Int) = x in 1 until width - 1 && y in 1 until height - 1
                fun different(dx: Int, dy: Int): Boolean {
                    val left = visible(px - dx, py - dy)
                    val right = visible(px + dx, py + dy)
                    val d = dx + dy * width
                    var minus = 0
                    var plus = 0
                    var nearest = 0
                    for (v in -1..1) for (u in -1..1) {
                        val j = i + v * width + u
                        val a = signal(j)
                        val b = if (left) abs(a - signal(j - d)) else 255
                        val c = if (right) abs(a - signal(j + d)) else 255
                        minus += b
                        plus += c
                        nearest += minOf(b, c)
                        if (nearest > 18 || minOf(minus, plus) > 45) return true
                    }
                    return false
                }
                for (d in 3..6) {
                    if (!different(d, 0) || !different(0, d) || !different(d, d) || !different(d, -d)) return
                }
                // 也排除沿斜向每两格偏移一格的条纹。
                for (d in 2..3) {
                    if (!different(2 * d, d) || !different(2 * d, -d) ||
                        !different(d, 2 * d) || !different(d, -2 * d)
                    ) return
                }
                var surround = 0
                var count = 0
                for (v in maxOf(-py, -7)..minOf(height - 1 - py, 7)) {
                    for (u in maxOf(-px, -7)..minOf(width - 1 - px, 7)) {
                        if (abs(u) <= 3 && abs(v) <= 3) continue
                        surround += signal(i + v * width + u)
                        count++
                    }
                }
                if (count == 0 || surround > count * (value - 7)) return
                // 颗粒噪声常把深色像素夹在高光中间。允许一个边角落在暗底纹上。
                var dim = 0
                val local = surround / count
                for (dy in -1..1) for (dx in -1..1) {
                    val sample = signal(i + dy * width + dx)
                    if (sample < local - 8 && ++dim > 1) return
                }

                // 点状反射在四条轴线上都应比相邻两片的平均亮度高至少三级。
                // 这样连续亮带上的颗粒和缓变斜坡不会仅因局部增亮而被当成光斑。
                fun aboveSides(dx: Int, dy: Int): Boolean {
                    val left = visible(px - dx, py - dy)
                    val right = visible(px + dx, py + dy)
                    if (!left && !right) return false
                    val offset = dy * width + dx
                    val a = if (left) patchSum(i - offset) else 0
                    val b = if (right) patchSum(i + offset) else 0
                    val sides = if (left && right) 2 else 1
                    return a + b <= sides * (core - 9 * 3)
                }
                if (broad && (core - 9 * 8) * count >= 9 * surround &&
                    aboveSides(3, 0) && aboveSides(0, 3) && aboveSides(3, 3) && aboveSides(3, -3)
                ) broadGrid.add(i)
                // 若亮心本身明显突出，仍允许边缘更暗。
                if (peak > 0 && surround <= count * (peak - 7)) {
                    val margin = if (surround <= count * (peak - 13)) 3 else 5
                    if ((core - 9 * margin) * count >= 9 * surround) smallGrid.add(i)
                }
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
                val round = roundPeak(i)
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
                        val p = Point(x.toDouble(), y.toDouble())
                        if (softCenters.none { (it - p).length < 3.0 }) softCenters.add(p)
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
            fun peak(x: Int, y: Int, value: Int): Boolean {
                val i = y * width + x
                val limit = value - 5
                val right = width - 1 - x
                val down = height - 1 - y

                // 沿原方向看到最后一个有效像素。近处已有足够背景时，
                // 不要求远处的备用样点也在画面内，画外也不算暗色。
                fun falls(stride: Int, distance: Int, available: Int) =
                    signal(i + stride * minOf(distance, available)) <= limit

                fun drop(d: Int, step: Int, back: Int, ahead: Int): Boolean {
                    val a = falls(-d, step, back)
                    val b = falls(d, step, ahead)
                    return (a || b) &&
                        (a || falls(-d, 2 * step, back) || falls(-d, 3 * step, back)) &&
                        (b || falls(d, 2 * step, ahead) || falls(d, 3 * step, ahead))
                }
                // 副图大小未知，按 4、8、16、32 像素检查。
                var step = 4
                while (step <= 32) {
                    val diag = step * 3 / 4
                    if (drop(1, step, x, right) && drop(width, step, y, down) &&
                        drop(width + 1, diag, minOf(x, y), minOf(right, down)) &&
                        drop(width - 1, diag, minOf(right, y), minOf(x, down))
                    ) return true
                    step *= 2
                }
                return false
            }

            val nx = maxOf(1, (width + side / 2) / side)
            val ny = maxOf(1, (height + side / 2) / side)
            for (ty in 0 until ny) for (tx in 0 until nx) {
                val x0 = tx * width / nx
                val x1 = (tx + 1) * width / nx
                val y0 = ty * height / ny
                val y1 = (ty + 1) * height / ny
                hist.fill(0)
                for (y in y0 until y1) for (x in x0 until x1) {
                    val i = y * width + x
                    val value = signal(i)
                    hist[value]++
                    scores[i] = value.toByte()
                }
                val n = (x1 - x0) * (y1 - y0)
                // 取局部第 70 百分位为背景，按其两侧各 15 个百分点中较小的亮度差估计噪声。
                // 若一侧跨过明暗纹的分界，不把整条明暗落差当成噪声。
                val level = quantile(n * 7 / 10)
                val spread = minOf(quantile(n * 17 / 20) - level, level - quantile(n * 11 / 20))
                val bright = quantile(n * 19 / 20)
                val middle = quantile(n / 2)
                val flat = hist[middle] > n * 3 / 5
                val noise = if (spread == 0) 0 else noiseLevel(frame, before, x0, y0, x1, y1)
                // 明显亮于绝大部分背景的零散光点仍可独立成斑。
                val threshold = minOf(level + maxOf(4, 5 * spread), bright + maxOf(4, noise))
                // 与亮纹相连时另找亮心，仍须满足八个方向的亮度变化。
                val floor = middle + if (flat) 5 else maxOf(5, 6 * minOf(spread, noise))
                // 被普通门槛过滤的亮心须高出背景中值至少八级，同时超过较亮的背景纹理。
                val coreLimit = maxOf(middle + 8, level + 2)
                var checkCore = false
                for (y in y0 until y1) for (x in x0 until x1) {
                    val i = y * width + x
                    val value = scores[i].toInt() and 255
                    // 原图里较弱的小亮心可能混在底纹中。只采集一次，不沿用截断的正差。
                    if (before == null && side == LARGE_TILE && value >= middle + 8 &&
                        !smallGrid.full && !broadGrid.full && x in 2 until width - 2 && y in 2 until height - 2
                    ) {
                        inspectSpot(i, middle, value)
                    }
                    if (value < threshold) scores[i] = 0
                    // 恰在阈值上的像素可能已经与亮纹连成一片，也需要查亮心。
                    if (value in coreLimit..threshold) checkCore = true
                    peaks.mask[i] = if (value >= floor && peak(x, y, value)) 1 else 0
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
        }

        private fun clearKnown(grid: Grid, known: List<Point>) {
            // 先扣掉已知光斑及其柔化边缘，避免较暗的副图与主图粘成一个区域。
            val r = grid.radius + 1.5
            for (spot in known) {
                for (y in maxOf(0, (spot.y - r).toInt())..minOf(height - 1, (spot.y + r).toInt())) {
                    val dy = spot.y - y
                    for (x in maxOf(0, (spot.x - r).toInt())..minOf(width - 1, (spot.x + r).toInt())) {
                        val dx = spot.x - x
                        if (dx * dx + dy * dy <= r * r) {
                            scores[y * width + x] = 0
                            peaks.mask[y * width + x] = 0
                        }
                    }
                }
            }
        }

        // null 表示无法完整扫描，调用方应拒读。
        private fun clustered(grid: Grid, known: List<Point>): Boolean? {
            clearKnown(grid, known)
            val centers = ArrayList<Point>()
            for (parts in listOf(regions, peaks)) {
                for (i in parts.mask.indices) {
                    if (parts.mask[i].toInt() == 0) continue
                    if (!parts.collect(i, allowLarge = true)) return null
                    val w = parts.right - parts.left + 1
                    val h = parts.bottom - parts.top + 1
                    if (parts.area !in 6..MAX_AREA || maxOf(w, h) > 2 * minOf(w, h) || 2 * parts.area < w * h) {
                        continue
                    }
                    val spot = Point((parts.left + parts.right) / 2.0, (parts.top + parts.bottom) / 2.0)
                    if (known.any { (it - spot).length < grid.radius * 1.5 }) continue
                    // 同一光斑的整体与亮心可能略有偏移，只保留一次。
                    if (parts === peaks && centers.any { (it - spot).length < 3.0 }) continue
                    centers.add(spot)
                    // 避免在任意数量的光点中穷举，不截断候选后继续给读数。
                    if (centers.size > MAX_EXTRA_SPOTS) return null
                }
            }
            centers.sortBy { it.y }
            if (repeated(centers)) return true
            // 小亮心只参与符合其尺寸的短点距检查，避免长纹上的噪点相隔很远仍被配对。
            // 两类候选各自限量，短点距复核完整检查两者的并集，最多 2 × MAX_EXTRA_SPOTS。
            val size = centers.size
            for (p in softCenters) {
                if (known.none { (it - p).length < grid.radius * 1.5 } && centers.none { (it - p).length < 3.0 }) {
                    centers.add(p)
                }
            }
            if (size == centers.size) return false
            centers.sortBy { it.y }
            return repeated(centers, SOFT_RADIUS / radiusFraction.start)
        }

        // 两套图可能共用中心或一些光点，不能要求内点全部可见。至少八个剩余光斑中，
        // 若有两种近似正交、长度相近的位移各出现四次，就不选其中一套给读数。
        // 距离和容差是像素域的重拍条件。按 y 排序后只查目标行附近，限制搜索量。
        private fun repeated(points: List<Point>, maxPitch: Double = 180.0): Boolean {
            if (points.size < 8) return false
            val steps = ArrayList<Point>()
            var start = 0
            for (i in points.indices) {
                while (points[i].y - points[start].y > maxPitch) start++
                for (j in start until i) {
                    val step = points[i] - points[j]
                    val pitch = step.length
                    if (pitch !in 12.0..maxPitch) continue
                    val tolerance = maxOf(1.75, 0.08 * pitch)
                    val d2 = tolerance * tolerance
                    if (steps.any { (it - step).length < tolerance }) continue
                    var matches = 0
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
                                matches++
                                break
                            }
                        }
                        if (matches >= 4) break
                    }
                    if (matches < 4) continue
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
