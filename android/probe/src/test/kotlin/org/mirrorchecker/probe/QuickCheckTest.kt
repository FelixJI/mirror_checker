package org.mirrorchecker.probe

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.mirrorchecker.probe.QuickResult.Direction
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin
import kotlin.random.Random

class QuickCheckTest {
    private data class Point(val x: Double, val y: Double)
    private data class PairFrames(val off: CapturePixels, val on: CapturePixels, val marked: CapturePixels = on)

    // 先在图案坐标中变形，再投影到相机上。保留亚像素圆心，允许前摄交换或翻转坐标轴。
    private fun grid(
        dx: Double = 54.0,
        dy: Double = 50.0,
        angle: Double = 0.0,
        flip: Boolean = false,
    ): List<Point> {
        val radians = angle * PI / 180
        return List(12) { i ->
            val u = (i % 3 - 1) * dx
            val v = (i / 3 - 1.5) * dy
            val x = u * cos(radians) - v * sin(radians)
            val y = u * sin(radians) + v * cos(radians)
            Point(240 + if (flip) -x else x, 200 + y)
        }
    }

    private fun capture(
        points: List<Point> = grid(),
        radius: Double = 7.0,
        signal: Int = 150,
        noise: Int = 0,
        width: Int = 480,
        height: Int = 400,
        markerOffset: Double = 0.0,
        sideMarkers: Boolean = true,
        inside: (Double, Double) -> Boolean = { x, y -> x * x + y * y <= radius * radius },
    ): PairFrames {
        val random = Random(31)
        val dark = ByteArray(width * height) { (24 + it % 60).toByte() }
        val lit = if (noise == 0) dark.copyOf() else ByteArray(dark.size) {
            (dark[it] + 6 + random.nextInt(-noise, noise + 1)).toByte()
        }
        fun draw(image: ByteArray, point: Point) {
            val (cx, cy) = point
            val reach = radius.toInt() + 2
            for (y in maxOf(0, cy.toInt() - reach)..minOf(height - 1, cy.toInt() + reach)) {
                for (x in maxOf(0, cx.toInt() - reach)..minOf(width - 1, cx.toInt() + reach)) {
                    if (inside(x - cx, y - cy)) {
                        val index = y * width + x
                        image[index] = (image[index] + signal).toByte()
                    }
                }
            }
        }
        for (p in points) draw(lit, p)
        val marked = lit.copyOf()
        if (points.size == 12) {
            val a = points[4]
            val b = points[7]
            draw(marked, Point((a.x + b.x) / 2 + markerOffset, (a.y + b.y) / 2))
            if (sideMarkers) for (i in listOf(3, 4)) {
                val p = points[i]
                val q = points[i + 4]
                draw(lit, Point((p.x + q.x) / 2, (p.y + q.y) / 2))
            }
        }
        val on = CapturePixels(2, width, height, lit)
        return PairFrames(CapturePixels(1, width, height, dark), on, on.copy(raw8 = marked))
    }

    private fun check(a: PairFrames, b: PairFrames = a) = QuickCheck.analyze(
        a.off, a.on, b.off.copy(timestampNs = 3), b.marked.copy(timestampNs = 4),
    )

    private fun retry(result: QuickResult, reason: String) {
        assertTrue("预期提示“$reason”，实际为 $result", result is QuickResult.Retry && reason in result.advice)
    }

    @Test
    fun `等距和正负百分之三的边界都保留为相近`() {
        for (dx in listOf(97.0, 100.0, 103.0)) {
            val value = check(capture(grid(dx, 100.0), radius = 14.0)) as QuickResult.Reading
            assertEquals(Direction.SIMILAR, value.direction)
            assertEquals(dx / 100.0 - 1, value.relativeChange, 1e-9)
        }
    }

    @Test
    fun `旋转和翻转后仍按三列四行判断正负百分之八`() {
        for (angle in listOf(0.0, 94.0, 180.0, 265.0)) for (flip in listOf(true, false)) {
            for (dx in listOf(46.0, 54.0)) {
                val value = check(capture(grid(dx, angle = angle, flip = flip))) as QuickResult.Reading
                assertEquals(if (dx > 50) Direction.WIDER else Direction.NARROWER, value.direction)
                assertEquals(dx, value.horizontalPx, 0.25)
                assertEquals(50.0, value.verticalPx, 0.25)
                assertEquals(dx / 50 - 1, value.relativeChange, 0.005)
            }
        }
    }

    @Test
    fun `允许背景纹理与噪声和少量位移并合并两次点距`() {
        val a = capture(noise = 12)
        val b = capture(grid(55.0, 51.0).map { Point(it.x - 4, it.y + 2) }, noise = 9)
        a.on.raw8[99] = 220.toByte()
        val value = check(a, b) as QuickResult.Reading
        assertEquals(54.5, value.horizontalPx, 1e-6)
        assertEquals(50.5, value.verticalPx, 1e-6)
        assertEquals(54.5 / 50.5 - 1, value.relativeChange, 1e-6)
    }

    @Test
    fun `小点距与全高清帧中的大点距`() {
        val small = capture(grid(15.0, 15.0), radius = 2.1)
        val large = capture(grid(150.0, 150.0).map { Point(it.x + 650, it.y + 320) }, 21.0, width = 1920, height = 1080)
        for (pair in listOf(small, large)) assertEquals(Direction.SIMILAR, (check(pair) as QuickResult.Reading).direction)
    }

    @Test
    fun `低分辨率允许少数圆点占满像素框并保守处理边界`() {
        val rotated = capture(grid(17.0, 17.0, angle = 4.0), radius = 0.14 * 17)
        val narrow = capture(grid(13.8, 15.0), radius = 0.14 * 13.8)
        val boundary = capture(grid(18.54, 18.0), radius = 0.14 * 18)
        assertEquals(Direction.SIMILAR, (check(rotated) as QuickResult.Reading).direction)
        assertEquals(Direction.NARROWER, (check(narrow) as QuickResult.Reading).direction)
        assertEquals(Direction.SIMILAR, (check(boundary) as QuickResult.Reading).direction)
        retry(check(capture(grid(18.0, 18.0)) { x, y -> x in -2.0..2.0 && y in -2.0..2.0 }), "形状")
    }

    @Test
    fun `异常画幅缺字节与无效时间戳拒绝读取`() {
        val (d, l) = capture()
        val d2 = d.copy(timestampNs = 3)
        val l2 = l.copy(timestampNs = 4)
        retry(QuickCheck.analyze(d, l, d2.copy(width = d.height, height = d.width), l2), "画幅")
        retry(QuickCheck.analyze(d, l, d2, l2.copy(raw8 = ByteArray(1))), "画幅")
        retry(QuickCheck.analyze(d.copy(width = Int.MAX_VALUE), l, d2, l2), "画幅")
        retry(QuickCheck.analyze(d.copy(timestampNs = 0), l, d2, l2), "顺序")
        retry(QuickCheck.analyze(d, l, d, l), "顺序")
        retry(QuickCheck.analyze(d, l, d2, l2.copy(timestampNs = 3)), "顺序")
    }

    private fun stationary(
        source: PairFrames,
        pattern: CapturePixels,
        background: Int,
        dot: Int,
        gain: Int,
    ): PairFrames {
        val dark = ByteArray(source.off.raw8.size) {
            (if (pattern.raw8[it] == source.off.raw8[it]) background else dot).toByte()
        }
        val lit = ByteArray(dark.size) { minOf(255, (dark[it].toInt() and 255) * gain).toByte() }
        return PairFrames(source.off.copy(raw8 = dark), pattern.copy(raw8 = lit))
    }

    @Test
    fun `静态点阵仅随整帧曝光增亮不代表镜中出现了屏幕图案`() {
        val source = capture()
        for ((background, dot, gain) in listOf(Triple(18, 80, 2), Triple(16, 19, 13))) {
            retry(check(stationary(source, source.on, background, dot, gain)), "背景")
            retry(check(source, stationary(source, source.marked, background, dot, gain)), "背景")
        }
    }

    @Test
    fun `暗色图案随曝光消失而亮帧没有可见的亮点不能判读`() {
        val source = capture()
        // 增益翻倍，深色圆点与背景一同饱和，或仍然比背景暗。
        retry(check(stationary(source, source.on, 220, 150, 2)), "亮帧")
        retry(check(source, stationary(source, source.marked, 220, 115, 2)), "亮帧")
    }

    @Test
    fun `中心验证点只能在第二次亮屏出现且必须位于点阵中心`() {
        val base = capture()
        retry(check(base.copy(marked = base.on)), "多余")
        retry(check(base.copy(on = base.marked)), "验证点")
        retry(check(capture(markerOffset = 12.0)), "验证点")
    }

    // 同一个被动场景只改变曝光和机位。前两帧与后两帧没有按屏幕要求切换中心点。
    private fun background(
        index: Int,
        shift: Int,
        gain: Double,
        background: Int,
        dot: Int,
        center: Int = background,
        stripe: Int = background,
    ): CapturePixels {
        val pattern = capture(grid().map { Point(it.x + shift, it.y) }, sideMarkers = false)
        val pixels = ByteArray(pattern.on.raw8.size) {
            val x = it % 480 - shift
            val level = when {
                x in 194..304 && (x - 194) % 54 < 3 -> stripe
                pattern.on.raw8[it] != pattern.off.raw8[it] -> dot
                pattern.marked.raw8[it] != pattern.off.raw8[it] -> center
                else -> background
            }
            minOf(255, (gain * level).toInt()).toByte()
        }
        return CapturePixels(index.toLong(), 480, 400, pixels)
    }

    @Test
    fun `背景亮条紧贴静态点阵不能冒充屏幕反射`() {
        fun frame(n: Int) = background(n, 0, if (n % 2 == 0) 2.0 else 1.0, 18, 80, stripe = 220)
        retry(QuickCheck.analyze(frame(1), frame(2), frame(3), frame(4)), "验证点")
    }

    @Test
    fun `背景点阵平移同时整帧曝光改变不能冒充屏幕反射`() {
        fun frame(n: Int) = background(n, (n - 2) * 7, if (n % 2 == 0) 2.0 else 1.0, 18, 55)
        retry(QuickCheck.analyze(frame(1), frame(2), frame(3), frame(4)), "验证点")
    }

    @Test
    fun `两张亮图相同而暗图增益不同不能算中心验证点亮起`() {
        fun frame(n: Int, gain: Double) = background(n, 0, gain, 20, 84, center = 76, stripe = 220)
        retry(QuickCheck.analyze(frame(1, 1.5), frame(2, 2.0), frame(3, 1.0), frame(4, 2.0)), "验证点")
    }

    @Test
    fun `两张亮图增益不同并有位移也要核对相对的中心验证点`() {
        fun frame(n: Int, gain: Double) = background(n, (n - 2) * 7, gain, 18, 55, center = 32)
        retry(QuickCheck.analyze(frame(1, 1.0), frame(2, 2.0), frame(3, 1.0), frame(4, 4.0)), "验证点")
    }

    @Test
    fun `测量点因增益突变而饱和时不借此推断中心点亮起`() {
        fun frame(n: Int, gain: Double) = background(n, (n - 2) * 7, gain, 10, 50, center = 19)
        retry(QuickCheck.analyze(frame(1, 1.0), frame(2, 2.0), frame(3, 1.0), frame(4, 11.0)), "验证点")
        val mild = check(capture(signal = 125), capture(signal = 150))
        assertEquals(Direction.WIDER, (mild as QuickResult.Reading).direction)
    }

    @Test
    fun `紧贴条纹的静态点阵增益变化至单张削顶也要拒读`() {
        fun frame(n: Int, gain: Double) = background(n, 0, gain, 4, 100, center = 26, stripe = 245)
        retry(QuickCheck.analyze(frame(1, 1.0), frame(2, 2.25), frame(3, 1.0), frame(4, 8.0)), "验证点")
    }

    @Test
    fun `两亮帧测量点均饱和时不能把常亮中心当成新增反射`() {
        fun frame(n: Int, gain: Double) = background(n, 0, gain, 4, 100, center = 22, stripe = 245)
        retry(QuickCheck.analyze(frame(1, 1.0), frame(2, 2.6), frame(3, 1.0), frame(4, 10.0)), "验证点")
    }

    @Test
    fun `仅暗帧变化时即使差分点数和位置符合要求仍拒读`() {
        val base = capture()
        // 两张相同亮帧里三处都亮。第一张暗帧预先有中心，第二张暗帧预先有两侧。
        fun combine(a: CapturePixels, b: CapturePixels) = a.copy(raw8 = ByteArray(a.raw8.size) {
            maxOf(a.raw8[it].toInt() and 255, b.raw8[it].toInt() and 255).toByte()
        })
        val both = combine(base.on, base.marked)
        fun onlyMarkers(frame: CapturePixels) = base.off.copy(raw8 = ByteArray(frame.raw8.size) {
            if (base.on.raw8[it] != base.marked.raw8[it]) frame.raw8[it] else base.off.raw8[it]
        })
        val a = PairFrames(onlyMarkers(base.marked), both)
        val b = PairFrames(onlyMarkers(base.on), both)
        retry(check(a, b), "验证点")
        retry(check(base, b), "验证点")
        retry(check(a, base), "验证点")
    }

    @Test
    fun `错开两组点阵也要拒绝两张相同亮帧和单侧残留`() {
        val a = capture(radius = 5.0)
        val b = capture(grid().map { Point(it.x, it.y + 12) }, radius = 5.0)
        fun image(vararg layers: CapturePixels) = a.off.copy(raw8 = ByteArray(a.off.raw8.size) { i ->
            if (layers.any { it.raw8[i] != a.off.raw8[i] }) 180.toByte() else 20
        })

        val clean = image()
        val first = image(a.on)
        val second = image(b.marked)
        val both = image(a.on, b.marked)
        fun read(dark1: CapturePixels, lit1: CapturePixels, dark2: CapturePixels, lit2: CapturePixels) =
            QuickCheck.analyze(dark1, lit1.copy(timestampNs = 2), dark2.copy(timestampNs = 3), lit2.copy(timestampNs = 4))

        // 位移本身在允许范围内。两张亮图相同而暗图各自减去一套图案，也会产生相同的差分。
        assertEquals(Direction.WIDER, (read(clean, first, clean, second) as QuickResult.Reading).direction)
        retry(read(second, both, first, both), "验证点")
        retry(read(second, both, clean, second), "验证点")
        retry(read(clean, first, first, both), "验证点")
    }

    @Test
    fun `粗糙纹理中的微小亮斑不应被当成额外点阵`() {
        val base = capture()
        val random = Random(429)
        val grain = IntArray(base.off.raw8.size) { random.nextInt(-20, 21) }
        fun textured(frame: CapturePixels) = frame.copy(raw8 = ByteArray(grain.size) { i ->
            if (frame.raw8[i] == base.off.raw8[i]) (70 + grain[i] + random.nextInt(-4, 5)).toByte() else 200.toByte()
        })
        val noisy = PairFrames(textured(base.off), textured(base.on), textured(base.marked))
        assertEquals(Direction.WIDER, (check(noisy) as QuickResult.Reading).direction)
    }

    private fun overlay(
        background: CapturePixels, target: CapturePixels, ghost: CapturePixels, brightness: Int = 180,
    ): PairFrames {
        val dark = ByteArray(background.raw8.size) { i ->
            if (ghost.raw8[i] != background.raw8[i] && target.raw8[i] == background.raw8[i]) brightness.toByte() else 20
        }
        val lit = ByteArray(dark.size) { i ->
            if (target.raw8[i] != background.raw8[i]) 180.toByte() else dark[i]
        }
        return PairFrames(background.copy(raw8 = dark), target.copy(raw8 = lit))
    }

    private fun movingGhosts(
        x: Int, y: Int, firstRadius: Double, secondRadius: Double, level: Int, points: List<Point> = grid(),
    ): QuickResult {
        val first = capture(points, radius = firstRadius)
        val second = capture(points, radius = secondRadius)
        fun shifted(dx: Int, dy: Int, radius: Double) = capture(points.map { Point(it.x + dx, it.y + dy) }, radius)
        // 两个完整图案同向移动。每次暗帧各掩去一套，差分中的 12 个测量点看似原地不动。
        val a = overlay(first.off, first.on, shifted(-x, -y, secondRadius).marked, level)
        val b = overlay(second.off, second.marked, shifted(x, y, firstRadius).on, level)
        return check(a, b)
    }

    @Test
    fun `小圆点落在像素之间时不能漏掉只有八个像素的重影`() {
        for (angle in listOf(0.0, 90.0)) {
            fun shifted(offset: Double) = capture(
                grid(16.0, 14.0, angle).map {
                    if (angle == 0.0) Point(it.x + offset, it.y) else Point(it.x, it.y + offset)
                },
                radius = 1.78,
            )
            val a = shifted(-0.25)
            val b = shifted(0.25)
            assertEquals(Direction.WIDER, (check(a, b) as QuickResult.Reading).direction)
            // 同一套图案整体移动 99.75 像素。两处重影的圆心各落在半像素处。
            val left = overlay(a.off, a.on, shifted(-99.5).marked)
            val right = overlay(b.off, b.marked, shifted(99.5).on)
            retry(check(left, right), "重影")
        }
    }

    @Test
    fun `圆点随网格同比拉伸时额外的亮点可能只剩两行或两列`() {
        for (turn in listOf(false, true)) {
            fun shifted(x: Double, y: Double): PairFrames {
                val dots = grid(16.0, 14.0).map {
                    if (turn) Point(240 + (it.y - 200) + y, 200 + (it.x - 240) + x)
                    else Point(it.x + x, it.y + y)
                }
                return capture(dots, radius = 1.55) { u, v ->
                    val across = (if (turn) v else u) * 7 / 8
                    val down = if (turn) u else v
                    across * across + down * down <= 1.55 * 1.55
                }
            }

            val a = shifted(-0.4, -0.5)
            val b = shifted(0.4, 0.5)
            assertEquals(Direction.WIDER, (check(a, b) as QuickResult.Reading).direction)
            val first = overlay(a.off, a.on, shifted(-99.5, -0.5).marked)
            val second = overlay(b.off, b.marked, shifted(99.5, 0.5).on)
            retry(check(first, second), "重影")
        }
    }

    @Test
    fun `只有八个像素的主圆点不足以排除采样后只剩四个像素的重影`() {
        val grid = grid(16.0, 14.0).map { Point(it.x + 0.10, it.y + 0.05) }
        retry(check(capture(grid, radius = 1.49)), "靠近")
    }

    // 两套图案一起移动。暗图与相邻亮图有共同的那一套，帧差只留下目标。
    // 每个圆按给定的多层半径与亮度从外到内画出，保留亚像素位置。
    private fun verifyLayeredGhost(
        points: List<Point>,
        shift: Point,
        layers: List<Pair<Double, Int>>,
        columns: IntRange,
        rows: IntRange,
        floor: Int,
        dimming: Int = 0,
        backgroundY: Int = 1,
        fixedGhost: Boolean = false,
        texture: (PairFrames, PairFrames) -> Unit = { _, _ -> },
    ) {
        fun pattern(centers: List<Point>, centerOn: Boolean): ByteArray {
            val result = ByteArray(480 * 400) { 20 }
            for ((radius, level) in layers) {
                val frame = capture(centers, radius)
                val pixels = if (centerOn) frame.marked.raw8 else frame.on.raw8
                for (i in result.indices) if (pixels[i] != frame.off.raw8[i]) result[i] = level.toByte()
            }
            return result
        }
        fun pair(second: Boolean, doubled: Boolean): PairFrames {
            val sign = if (second && !fixedGhost) 1 else -1
            val target = pattern(points, second)
            val ghost = if (doubled) pattern(
                points.map { Point(it.x + sign * shift.x, it.y + sign * shift.y) }, !second && !fixedGhost,
            ) else ByteArray(target.size) { 20 }
            val dark = ByteArray(target.size) {
                if (ghost[it] == 20.toByte()) 20 else (ghost[it] - dimming).toByte()
            }
            val lit = ByteArray(target.size) { i ->
                val x = i % 480 - if (second) shift.x.toInt() else 0
                val y = i / 480 - if (second) backgroundY else 0
                val background = if (x in columns && y in rows) floor else 20
                maxOf(target[i].toInt() and 255, ghost[i].toInt() and 255, background).toByte()
            }
            return PairFrames(CapturePixels(1, 480, 400, dark), CapturePixels(2, 480, 400, lit))
        }
        fun read(doubled: Boolean): QuickResult {
            val a = pair(false, doubled)
            val b = pair(true, doubled)
            texture(a, b)
            return check(a, b)
        }
        assertEquals(Direction.WIDER, (read(false) as QuickResult.Reading).direction)
        retry(read(true), "重影")
    }

    @Test
    fun `亮心窄于外圈时不能漏掉错开整数或半像素的重影`() {
        fun shifted(pitch: Double) = grid(pitch + 4, pitch).map { Point(it.x + 1, it.y + 1) }
        for ((radius, offset) in listOf(2.5 to 0.0, 2.0 to 0.5)) {
            verifyLayeredGhost(
                shifted(48.0), Point(129 + offset, 1 - offset), listOf(7.0 to 55, radius to 180),
                20..322, 98..302, floor = 26,
            )
        }
        // 亮心落在像素之间，亮图背景升高到 42 后，只有暗图还能看清另一套。
        verifyLayeredGhost(
            shifted(24.0), Point(65.5, 0.5), listOf(3.0 to 54, 0.35 to 180),
            128..285, 148..252, floor = 42,
        )
    }

    @Test
    fun `主图亮心提高对比度门槛时仍可识别较暗的整套重影`() {
        // 亮心错开四分之一像素后，重影最亮的 2×2 区域只比周围亮 29。
        verifyLayeredGhost(
            grid(22.0, 20.0), Point(100.25, 0.25), listOf(3.0 to 54, 0.5 to 70, 0.25 to 250),
            100..280, 150..250, floor = 29, dimming = 9, backgroundY = 0,
        )
        // 亮心落在像素之间后，整套重影只剩比平滑背景亮 6 的外缘。
        verifyLayeredGhost(
            grid(18.0, 16.0), Point(40.2, 0.5), listOf(2.0 to 54, 0.5 to 70, 0.2 to 250),
            165..270, 165..235, floor = 48, dimming = 28,
        )
    }

    @Test
    fun `整列亮纹不能遮住二次反射的点阵`() {
        fun verify(
            period: Int, move: Int, sameDark: Boolean = false, fixed: Boolean = false,
            width: Int = 1, level: Int = 54, offset: Double = 0.25,
        ) {
            verifyLayeredGhost(
                grid(22.0, 20.0), Point(100 + offset, offset), listOf(2.0 to 54, 0.25 to 250),
                100..280, 150..250, floor = 29, dimming = 9, backgroundY = 0, fixedGhost = fixed,
            ) { first, second ->
                fun stripes(pair: PairFrames, shift: Int) {
                    val dark = pair.off.raw8
                    val lit = pair.on.raw8
                    for (i in dark.indices) {
                        val x = i % 480
                        if ((x in 100..180 || x in 300..380) && (x + shift) % period < width) {
                            dark[i] = maxOf(dark[i].toInt() and 255, level - 9).toByte()
                            lit[i] = maxOf(lit[i].toInt() and 255, level).toByte()
                        }
                    }
                }
                stripes(first, 0)
                stripes(second, move)
                if (sameDark) {
                    // 两张暗图中都保留副图。只有亮图相减才能看到移动。
                    val a = first.off.raw8
                    val b = second.off.raw8
                    for (i in a.indices) {
                        a[i] = maxOf(a[i].toInt() and 255, b[i].toInt() and 255).toByte()
                        b[i] = a[i]
                    }
                }
            }
        }
        verify(period = 3, move = 0)
        verify(period = 3, move = 1)
        verify(period = 5, move = 2)
        verify(period = 3, move = 0, sameDark = true)
        verify(period = 3, move = 1, sameDark = true)
        // 副图本身不移动，条纹可能比它更亮。
        verify(period = 3, move = 0, fixed = true)
        verify(period = 6, move = 0, fixed = true, width = 2, level = 60, offset = 0.5)
    }

    @Test
    fun `横向亮带盖住半个小圆时仍能辨认静止的副图`() {
        verifyLayeredGhost(
            grid(18.0, 16.0), Point(48.5, 0.5), listOf(2.0 to 54, 0.25 to 250),
            160..272, 168..232, floor = 29, dimming = 9, backgroundY = 0, fixedGhost = true,
        ) { a, b ->
            for (pair in listOf(a, b)) {
                for (y in 152..248) {
                    if ((y + 1) % 6 >= 3) continue
                    for (x in 160..216) {
                        val i = y * 480 + x
                        pair.off.raw8[i] = maxOf(pair.off.raw8[i].toInt() and 255, 45).toByte()
                        pair.on.raw8[i] = maxOf(pair.on.raw8[i].toInt() and 255, 54).toByte()
                    }
                }
            }
        }
    }

    @Test
    fun `有固定颗粒和局部增亮的单图仍能判读`() {
        val w = 336
        val h = 240
        val dots = grid(26.0, 24.0).map { Point(it.x - 240 + 169, it.y - 200 + 121) }
        val spot = capture(dots, radius = 3.0, width = w, height = h)
        val center = capture(dots, radius = 0.25, width = w, height = h)

        // 亮屏时只有一块区域增亮，第二次向下移一行。随机颗粒在四帧中固定。
        fun frame(n: Int, grain: IntArray): CapturePixels {
            val second = n > 2
            val light = if (second) spot.marked else spot.on
            val peak = if (second) center.marked else center.on
            val top = if (second) 69 else 68
            return CapturePixels(n.toLong(), w, h, ByteArray(w * h) { i ->
                val value = when {
                    n % 2 == 1 -> 20
                    peak.raw8[i] != center.off.raw8[i] -> 250
                    light.raw8[i] != spot.off.raw8[i] -> 54
                    i % w in 56..213 && i / w in top..(top + 104) -> 35
                    else -> 20
                }
                (value + grain[i]).coerceAtMost(255).toByte()
            })
        }
        fun verify(seed: Long, amplitude: Int) {
            val random = java.util.Random(seed)
            val grain = IntArray(w * h) { random.nextInt(2 * amplitude + 1) - amplitude }
            val result = QuickCheck.analyze(frame(1, grain), frame(2, grain), frame(3, grain), frame(4, grain))
            assertTrue(result.toString(), result is QuickResult.Reading && result.direction == Direction.WIDER)
        }
        verify(59381, 12)
        // 更强的颗粒偶然在四角与第四排附近出现，但两条轴线自身偏差过大。
        verify(9, 16)
    }

    @Test
    fun `全高清画面中的缓慢明暗变化不构成另一套点阵`() {
        val width = 1920
        val points = grid(25.92, 24.0, angle = 11.5).map { Point(it.x + 720, it.y + 340) }
        val pair = capture(points, radius = 3.36, width = width, height = 1080)
        fun verify(background: (Int, Int) -> Int) {
            fun shade(frame: CapturePixels) = frame.copy(raw8 = ByteArray(frame.raw8.size) { i ->
                if (frame.raw8[i] == pair.off.raw8[i]) background(i % width, i / width).toByte() else 215.toByte()
            })
            fun frames() = PairFrames(shade(pair.off), shade(pair.on), shade(pair.marked))
            assertEquals(Direction.WIDER, (check(frames(), frames()) as QuickResult.Reading).direction)
        }
        verify { x, y -> (60 + x / 100 + 5 * sin(y / 16.0)).toInt() }
        val noise = Random(31)
        verify { x, y -> 32 + x / 28 + y / 33 + noise.nextInt(-2, 3) }
        // 同时有暗纹和帧间噪声。明暗交界上的偶然相邻亮点不能当作第二套圆点。
        val texture = IntArray(pair.off.raw8.size) { noise.nextInt(-4, 5) }
        verify { x, y ->
            (60 + x / 19 + 15 * sin(y / 9.0)).toInt() + texture[y * width + x] + noise.nextInt(-4, 5)
        }
    }

    @Test
    fun `缩小后有颗粒的连续亮纹仍能读出主图`() {
        val w = 640
        val h = 480
        val pair = capture(grid(25.92, 24.0, angle = 11.5), radius = 3.36, width = w, height = h)
        val random = Random(947)
        val background = IntArray(w * h) { i ->
            (60 + (i % w) / 19 + 15 * sin((i / w) / 9.0)).toInt() + random.nextInt(-16, 17)
        }
        fun shade(frame: CapturePixels) = frame.copy(raw8 = ByteArray(w * h) { i ->
            val v = background[i] + random.nextInt(-4, 5)
            if (frame.raw8[i] == pair.off.raw8[i]) v.toByte() else 201.toByte()
        })
        fun frames() = PairFrames(shade(pair.off), shade(pair.on), shade(pair.marked))
        val result = check(frames(), frames())
        assertTrue(result.toString(), result is QuickResult.Reading && result.direction == Direction.WIDER)
    }

    private inner class SecondReflection {
        // 两暗帧亮度 24。第二套在亮帧中升到 55，正好低于单点差分门槛。
        private val main = capture(grid(28.0, 26.0), radius = 3.0)
        val separate = Point(100.5, 200.5)
        fun evaluate(
            angle: Double, level: Int, includeSecond: Boolean, fixed: Boolean = false, center: Point = separate,
            scale: Int = 1, switchMarkers: Boolean = true, edgeDrop: Int = 0,
            edgeVariation: Int = 0, illumination: (Int, Int, Boolean) -> Int = { _, _, _ -> 0 },
            secondBackground: ((Int, Int) -> Int)? = null, background: (Int, Int) -> Int = { _, _ -> 20 },
        ): QuickResult {
            val points = grid(14.0 * scale, 16.0 * scale, angle).map {
                Point(it.x - 240 + center.x, it.y - 200 + center.y)
            }
            val secondary = capture(points, radius = 2.0 * scale)
            val core = if (edgeDrop == 0) secondary else capture(points, radius = scale.toDouble())
            fun frame(second: Boolean, lit: Boolean): CapturePixels {
                val backdrop = if (second) secondBackground ?: background else background
                val primary = if (second) main.marked else main.on
                val marked = second && !fixed && switchMarkers
                val other = if (marked) secondary.marked else secondary.on
                val inner = if (marked) core.marked else core.on
                return primary.copy(raw8 = ByteArray(primary.raw8.size) { i ->
                    when {
                        lit && primary.raw8[i] != main.off.raw8[i] -> 180
                        includeSecond && (lit || fixed) && other.raw8[i] != secondary.off.raw8[i] -> {
                            val brightness = if (lit) level else level - 4
                            val x = i % primary.width
                            val y = i / primary.width
                            val inside = inner.raw8[i] != core.off.raw8[i]
                            val falloff = if (inside) 0 else edgeDrop + if ((x + y) % 2 == 0) edgeVariation else 0
                            brightness - falloff + illumination(x, y, inside)
                        }
                        lit -> backdrop(i % primary.width, i / primary.width)
                        else -> 24
                    }.toByte()
                })
            }
            return QuickCheck.analyze(
                frame(false, false).copy(timestampNs = 1), frame(false, true).copy(timestampNs = 2),
                frame(true, false).copy(timestampNs = 3), frame(true, true).copy(timestampNs = 4),
            )
        }
    }

    @Test
    fun `另一套点阵不能因点距和方向不同而被忽略`() = with(SecondReflection()) {
        assertEquals(Direction.WIDER, (evaluate(0.0, 55, false) as QuickResult.Reading).direction)
        retry(evaluate(0.0, 55, true), "重影")
        retry(evaluate(37.0, 40, true), "重影")
        retry(evaluate(0.0, 40, true, center = Point(240.0, 200.0)), "重影")
        retry(evaluate(90.0, 40, true, fixed = true), "重影")
        // 条纹穿过副图或只出现在画面上下两端，都不能掩盖另一套点阵。
        fun checkStripes(
            level: Int = 55, scale: Int = 1, center: Point = separate, background: (Int, Int) -> Int,
        ) {
            val one = evaluate(0.0, level, false, center = center, scale = scale, background = background) as QuickResult.Reading
            assertEquals(Direction.WIDER, one.direction)
            retry(evaluate(0.0, level, true, center = center, scale = scale, background = background), "重影")
        }
        // 渐变上叠加细密的交错纹，单像素差很大，但成组的圆点依然可辨。
        checkStripes { x, y -> if (x < 160) 20 + 4 * (y % 8 + (x + y) % 2) else 20 }
        checkStripes { x, y -> if (x < 160) 20 + 4 * (x % 8) + 6 * ((x + y) % 2) else 20 }
        checkStripes { x, y -> if (x < 160) 20 + 4 * (y % 8) + 2 * ((x + y) % 3) else 20 }
        checkStripes(scale = 2, center = Point(70.5, 150.5)) { x, y ->
            if (x < 160) 20 + 4 * (y % 8 + (x + y) % 2) else 20
        }
        // 外圈 53，交错纹峰值 52。四个中心像素既可能在差分门槛以下，也可能超过门槛。
        for (peak in listOf(55, 63)) {
            retry(evaluate(0.0, peak, true, edgeDrop = peak - 53) { x, y ->
                if (x < 160) 20 + 4 * (y % 8 + (x + y) % 2) else 20
            }, "重影")
        }
        // 圆心落在整像素上，外缘比部分亮纹更暗，且副图在两个亮帧中相同。
        retry(evaluate(0.0, 55, true, center = Point(100.0, 200.0), switchMarkers = false, edgeDrop = 12) { x, y ->
            if (x < 160) 20 + 4 * (x % 8 + (x + y) % 2) else 20
        }, "重影")
        // 亮纹在圆点外围，不能代表圆点本来的背景。
        fun offset(x: Int, y: Int) = if (x < 160) 23 + 4 * ((y + 2) % 8 + (x + y) % 2) else 20
        val single = evaluate(0.0, 55, false, edgeDrop = 6, background = ::offset) as QuickResult.Reading
        assertEquals(Direction.WIDER, single.direction)
        retry(evaluate(0.0, 55, true, edgeDrop = 6, background = ::offset), "重影")
        // 副图不随验证点切换，仍不能在其偏转、圆心偏离整像素时给出主图方向。
        for (angle in listOf(0.0, 17.0)) {
            retry(evaluate(angle, 55, true, switchMarkers = false, edgeDrop = 6, background = ::offset), "重影")
        }
        // 外圈随交错纹在 44 和 49 之间起伏，仍然有整套点阵。
        retry(evaluate(0.0, 55, true, edgeDrop = 6, edgeVariation = 5, background = ::offset), "重影")
        retry(evaluate(
            17.0, 55, true, switchMarkers = false, edgeDrop = 6, edgeVariation = 7, background = ::offset,
        ), "重影")
        // 一部分圆点被照得更亮，或同一圆点内的亮心也跟着底纹起伏。
        for (boost in listOf(5, 12, 32)) {
            retry(evaluate(
                0.0, 55, true, edgeDrop = 6, edgeVariation = 5,
                illumination = { _, y, inside -> if (inside && y < 200) boost else 0 }, background = ::offset,
            ), "重影")
            retry(evaluate(
                0.0, 55, true, switchMarkers = false, edgeDrop = 6, edgeVariation = 5,
                illumination = { x, y, inside -> if (inside && (x + y) % 2 == 0) boost else 0 }, background = ::offset,
            ), "重影")
        }
        // 明暗分界穿过圆点，外缘也会局部变亮。没有副图时同一背景仍可测。
        fun bands(x: Int, y: Int) = if (x < 160) 23 + 4 * (y % 8 + (x + y) % 2) else 20
        assertEquals(Direction.WIDER, (evaluate(0.0, 55, false, background = ::bands) as QuickResult.Reading).direction)
        retry(evaluate(
            0.0, 55, true, center = Point(100.25, 200.25), switchMarkers = false, edgeDrop = 6, edgeVariation = 5,
            illumination = { x, _, _ -> if (x < 100) 12 else 0 }, background = ::bands,
        ), "重影")
        // 交错纹贯穿整个圆点。亮心 55/64，外缘 44/58，部分外缘比暗一侧的亮心更亮。
        for (switch in listOf(false, true)) {
            retry(evaluate(
                0.0, 55, true, switchMarkers = switch, edgeDrop = 6, edgeVariation = 5,
                illumination = { x, y, _ -> if ((x + y) % 2 == 1) 9 else 0 }, background = ::bands,
            ), "重影")
        }
        retry(evaluate(
            17.0, 55, true, edgeDrop = 6, edgeVariation = 5,
            illumination = { x, y, _ -> if ((x + y) % 2 == 0) 17 else 0 }, background = ::bands,
        ), "重影")
        retry(evaluate(
            34.0, 55, true, center = Point(100.0, 200.0), edgeDrop = 6, edgeVariation = 5,
            illumination = { _, y, _ -> if (y % 2 == 1) 12 else 0 }, background = ::bands,
        ), "重影")
        // 点距翻倍或变为四倍，亮心和外缘同样被交错纹照亮。
        fun widerBands(x: Int, y: Int) = if (x < 190) 23 + 4 * (y % 8 + (x + y) % 2) else 20
        assertEquals(Direction.WIDER, (evaluate(0.0, 55, false, background = ::widerBands) as QuickResult.Reading).direction)
        for (scale in listOf(2, 4)) {
            retry(evaluate(
                0.0, 55, true, center = Point(112.5, 200.5), scale = scale, edgeDrop = 6, edgeVariation = 5,
                illumination = { x, y, _ -> if ((x + y) % 2 == 1) 17 else 0 }, background = ::widerBands,
            ), "重影")
        }
        // 远处的亮带可以改变整块的中值，但不应该淹没圆点自身的局部对比。
        fun sideLight(x: Int, y: Int) = if (x < 64) 64 else bands(x, y)
        assertEquals(Direction.WIDER, (evaluate(0.0, 55, false, background = ::sideLight) as QuickResult.Reading).direction)
        for (switch in listOf(false, true)) {
            retry(evaluate(
                0.0, 55, true, switchMarkers = switch, edgeDrop = 6, edgeVariation = 5,
                illumination = { x, y, _ -> if ((x + y) % 2 == 1) 9 else 0 }, background = ::sideLight,
            ), "重影")
        }
        // 外缘暗处低于周围均值，不能要求每个像素都变亮。
        retry(evaluate(
            0.0, 55, true, center = Point(100.0, 200.0), edgeDrop = 6, edgeVariation = 14,
            illumination = { x, y, _ -> if ((x + y) % 2 == 1) 9 else 0 }, background = ::bands,
        ), "重影")
        // 圆心既有靠近角落的，也有落在亮纹上的。只比较画面内的相邻区域。
        retry(evaluate(
            0.0, 55, true, center = Point(16.5, 26.5), edgeDrop = 6, edgeVariation = 9, background = ::offset,
        ), "重影")
        retry(evaluate(34.0, 55, true, switchMarkers = false, edgeDrop = 4, edgeVariation = 7) { x, y ->
            if (x < 160) 23 + 4 * ((x + 6) % 8 + (x + y) % 2) else 20
        }, "重影")
        // 亮纹峰值达到或略高于圆点时，仍能看清完整的圆心。
        checkStripes(level = 47) { x, y -> if (x < 160) 20 + 4 * (y % 8 + (x + y) % 2) else 20 }
        fun weave(x: Int, y: Int) = if (x < 160) 20 + 4 * (y % 8) + 9 * ((x + y) % 2) else 20
        checkStripes(background = ::weave)
        retry(evaluate(0.0, 55, true, edgeDrop = 2, background = ::weave), "重影")
        // 弱副图在两个亮帧中相同，不能依赖验证点跟随主图切换。
        retry(evaluate(0.0, 55, true, switchMarkers = false) { x, y ->
            if (x < 160) 20 + 4 * (y % 8 + (x + y) % 2) else 20
        }, "重影")
        // 渐变横纹以及稍倾斜的条纹。带噪时同时检查暗部截断和对角斜纹。
        val random = Random(31)
        val jitter = IntArray(160 * 400) { random.nextInt(-4, 5) }
        fun ramp(shift: (Int) -> Int, noisy: Boolean = false) {
            checkStripes { x, y ->
                val phase = (y + shift(x)) % 8
                val level = if (phase in 3..6) 9 + 6 * phase else 20
                if (x >= 160) 20 else level + if (noisy) jitter[160 * y + x] else 0
            }
        }
        ramp({ 0 })
        ramp({ it / 8 })
        ramp({ 0 }, noisy = true)
        ramp({ it }, noisy = true)
        // 亮带边缘和圆点等亮，不能只靠提取图中最亮的少数像素。
        checkStripes { x, y -> if (x < 160 && y % 8 >= 3) 27 + 4 * (y % 8) else 20 }
        checkStripes { x, _ ->
            val phase = (x + 5) % 7
            if (x < 160 && phase in 1..3) 25 + 6 * phase else 20
        }
        // 每排测量点和验证点均与细线相接，副图在画角仍完整入镜。
        for (right in listOf(false, true)) for (bottom in listOf(false, true)) {
            val center = Point(if (right) 461.5 else 17.5, if (bottom) 371.5 else 27.5)
            checkStripes(center = center) { x, y ->
                val u = if (right) 479 - x else x
                val v = if (bottom) 399 - y else y
                if (u < 164 && v % 8 == 6) 28 else 20
            }
        }
        // 细线与每一排弱光点相接，但仍能分辨线上更亮的各个圆点。
        checkStripes { x, y -> if (x < 164 && y % 16 == 3) 28 else 20 }
        // 相同亮度的竖带和更大的圆点也会与相邻的线粘连。
        checkStripes { x, _ -> if (x < 164 && (x + 12) % 14 in 3..6) 55 else 20 }
        checkStripes { x, _ ->
            val band = (x + 12) % 14
            if (x < 164 && band in 2..5) 36 + 3 * (band - 2) else 20
        }
        checkStripes(scale = 4) { x, y -> if (x < 180 && y % 64 == 49) 28 else 20 }
        checkStripes { x, y -> if (x < 164 && y % 8 < 4) 40 else 20 }
        checkStripes(level = 32) { x, y ->
            if (x < 164 && (y < 168 || y >= 232) && y % 6 < 3) 40 else 20
        }
        checkStripes { _, y -> if ((y < 136 || y >= 264) && y % 8 < 4) 50 else 20 }
    }

    @Test
    fun `重影外圈有深色像素时仍要核对圆心的位置`() = with(SecondReflection()) {
        // 两个外缘像素处在阴影里，但 2×2 亮心仍很清楚。验证点固定或跟随主图时都需拒读。
        fun bands(x: Int, y: Int) = if (x < 190) 23 + 4 * (y % 8 + (x + y) % 2) else 20
        fun shaded(x: Int, y: Int) = when {
            x < 64 -> 64
            x < 160 -> bands(x, y + 2)
            else -> 20
        }
        assertEquals(Direction.WIDER, (evaluate(0.0, 55, false, background = ::shaded) as QuickResult.Reading).direction)
        for (switch in listOf(false, true)) {
            retry(evaluate(
                0.0, 55, true, switchMarkers = switch, edgeDrop = 6, edgeVariation = 20,
                illumination = { x, y, _ -> if ((x + y) % 2 == 1) 3 else 0 }, background = ::shaded,
            ), "重影")
        }
        retry(evaluate(
            17.0, 55, true, center = Point(100.25, 200.5), edgeDrop = 6, edgeVariation = 24,
            background = ::shaded,
        ), "重影")
        // 规则底纹在相隔两行时可能恰好反相。既要拒绝有暗边的副图，也要保留同底纹单图。
        fun patterned(center: Point, background: (Int, Int) -> Int) {
            val single = evaluate(0.0, 55, false, center = center, background = background) as QuickResult.Reading
            assertEquals(Direction.WIDER, single.direction)
            for (switch in listOf(false, true)) {
                retry(evaluate(
                    0.0, 55, true, center = center, switchMarkers = switch, edgeDrop = 6, edgeVariation = 20,
                    illumination = { x, y, _ -> if ((x + y) % 2 == 1) 3 else 0 }, background = background,
                ), "重影")
            }
        }
        fun checker(x: Int, y: Int, value: Int) = if ((x / 2 + y / 2) % 2 == 0) value else -value
        for (value in listOf(2, -3)) {
            patterned(separate) { x, y -> shaded(x, y) + if (x in 64 until 160) checker(x, y, value) else 0 }
        }
        patterned(Point(100.25, 200.25)) { x, y ->
            shaded(x, y) + if (x !in 64 until 160) 0 else if ((x + y) % 3 == 0) 3 else -3
        }
        // 副图完整入镜，左上圆心距左边和上边各两个像素。
        patterned(Point(16.0, 26.0)) { x, y -> if (x < 160) bands(x, y) + checker(x, y, 2) else 20 }

        // 亮心低于最亮的条纹，或整套副图的点距放大四倍。
        retry(evaluate(
            17.0, 51, true, switchMarkers = false, edgeDrop = 6, edgeVariation = 20, background = ::shaded,
        ), "重影")
        retry(evaluate(
            0.0, 55, true, center = Point(112.5, 200.5), scale = 4, edgeDrop = 6, edgeVariation = 24,
            illumination = { x, y, _ -> if ((x + y) % 2 == 0) 3 else 0 }, background = ::bands,
        ), "重影")

        // 两次亮屏的颗粒不同，圆点和验证点都落在细条纹上。只改变副图的有无。
        fun texture(seed: Long): (Int, Int) -> Int {
            val random = java.util.Random(seed)
            val grain = IntArray(96 * 400) { random.nextInt(9) - 4 }
            return { x, y ->
                when {
                    x < 64 -> 64
                    x < 160 -> 23 + 4 * ((x + 4) % 8) + 8 * ((x + y) % 2) + grain[96 * y + x - 64]
                    else -> 20
                }
            }
        }
        fun noisy(double: Boolean) = evaluate(
            0.0, 51, double, center = Point(100.25, 200.25), edgeDrop = 6, edgeVariation = 20,
            background = texture(120836), secondBackground = texture(120838),
        )
        assertEquals(Direction.WIDER, (noisy(false) as QuickResult.Reading).direction)
        retry(noisy(true), "重影")
    }

    @Test
    fun `两套重影一起移动时不能只根据差分选出一套`() {
        for ((x, y) in listOf(12 to 0, 0 to -12, -10 to 10, 20 to 16, 93 to 82)) {
            for (level in listOf(180, 72, 52)) {
                retry(movingGhosts(x, y, 5.0, 5.0, level), "重影")
            }
        }
    }

    @Test
    fun `重合三排的两套点阵不能因第五排靠边或出画而被误认`() {
        // 平移一整行时，三排重叠。只有外侧多出的一排和未点亮的验证图案露出重影。
        for (sign in listOf(1, -1)) {
            retry(movingGhosts(0, sign * 76, 7.0, 7.0, 180, grid(82.0, 76.0)), "重影")
            retry(movingGhosts(sign * 92, 0, 9.0, 9.0, 180, grid(84.0, 92.0, angle = 90.0)), "重影")
            // 第五排完全出画，图案内还有不属于目标的验证点。
            retry(movingGhosts(0, sign * 88, 10.0, 10.0, 180, grid(94.0, 88.0)), "重影")
            val nearCorner = grid(82.0, 76.0).map { Point(it.x + sign * 148, it.y - sign * 76) }
            assertEquals(Direction.WIDER, (check(capture(nearCorner)) as QuickResult.Reading).direction)
        }
    }

    @Test
    fun `两组点距相同但重影粗细不同也要拒读`() {
        retry(movingGhosts(140, 0, 10.0, 5.0, 180), "重影")
        retry(movingGhosts(140, 0, 5.0, 10.0, 180), "重影")
        retry(movingGhosts(140, 0, 7.0, 9.0, 180), "重影")
        val clear = check(capture(radius = 6.0), capture(radius = 7.0))
        assertEquals(Direction.WIDER, (clear as QuickResult.Reading).direction)
        retry(check(capture(radius = 5.0), capture(radius = 10.0)), "大小")
    }

    @Test
    fun `局部背景变亮时两套低对比度重影不能冒充原地切换`() {
        val base = capture(radius = 5.0)
        fun shifted(dx: Int) = capture(grid().map { Point(it.x + dx, it.y) }, radius = 5.0)
        fun pair(pattern: CapturePixels, ghost: CapturePixels, start: Int, light: Int): PairFrames {
            val dark = ByteArray(base.off.raw8.size) { i ->
                if (ghost.raw8[i] == base.off.raw8[i]) 20 else light.toByte()
            }
            val lit = ByteArray(dark.size) { i ->
                when {
                    pattern.raw8[i] != base.off.raw8[i] || ghost.raw8[i] != base.off.raw8[i] -> light.toByte()
                    i % 480 in start..start + 238 && i / 480 in 101..299 -> 40
                    else -> 20
                }
            }
            return PairFrames(base.off.copy(raw8 = dark), pattern.copy(raw8 = lit))
        }

        // 同一批低对比度目标，去掉重影后仍允许读取。
        val cleanA = pair(base.on, base.off, 80, 70)
        val cleanB = pair(base.marked, base.off, 162, 70)
        assertEquals(Direction.WIDER, (check(cleanA, cleanB) as QuickResult.Reading).direction)

        // 最暗一档的帧间增亮达 50，但原图圆点相对局部背景只亮了 30。
        for (light in listOf(70, 72, 84)) {
            val first = pair(base.on, shifted(-82).marked, 80, light)
            val second = pair(base.marked, shifted(82).on, 162, light)
            retry(check(first, second), "重影")
        }
    }

    @Test
    fun `只要验证位置亮暗互换允许测量点亮度达到上限`() {
        val base = capture()
        fun clipped(frame: CapturePixels) = frame.copy(raw8 = ByteArray(frame.raw8.size) {
            if (frame.raw8[it] == base.off.raw8[it]) 0 else 255.toByte()
        })
        val active = PairFrames(clipped(base.off), clipped(base.on), clipped(base.marked))
        assertEquals(Direction.WIDER, (check(active) as QuickResult.Reading).direction)
        retry(check(capture(signal = 80), capture(signal = 150)), "光照")
    }

    @Test
    fun `无信号或暗亮帧出现相反的移动亮点`() {
        retry(check(capture(signal = 18)), "信号")
        val a = capture()
        retry(check(a, PairFrames(a.off, a.off.copy(timestampNs = 2))), "信号")
        val moved = capture(grid().map { Point(it.x + 22, it.y) })
        retry(check(PairFrames(a.on.copy(timestampNs = 1), moved.on)), "移动")
    }

    @Test
    fun `缺点截断或双重反射均不给出方向`() {
        retry(check(capture(grid().drop(1))), "不完整")
        retry(check(capture(grid().map { Point(it.x - 184, it.y) })), "边缘")
        retry(check(capture(grid() + grid().map { Point(it.x + 130, it.y) })), "多余")
    }

    @Test
    fun `同样数量的空心圈方块以及与点距不符的圆点无法充当目标`() {
        retry(check(capture { x, y -> x * x + y * y in 25.0..49.0 }), "形状")
        retry(check(capture { x, y -> x in -6.0..6.0 && y in -6.0..6.0 }), "形状")
        retry(check(capture(radius = 3.0)), "大小")
        retry(check(capture(grid(10.0, 10.0), radius = 2.0)), "点距")
        retry(check(capture(listOf(Point(120.0, 120.0)), radius = 60.0)), "亮区")
    }

    @Test
    fun `平面镜斜拍令照片看似宽窄时应提示摆正`() {
        // 手机中心在前摄下方 62 mm，点距 22 mm。把屏幕点关于距相机 250 mm 的平面反射后投影。
        fun tilted(degrees: Double): PairFrames {
            val angle = degrees * PI / 180
            val sy = sin(angle)
            val sz = cos(angle)
            fun depth(y: Double) = 2 * (250 - sy * y) * sz
            fun imageY(y: Double) = 910 * (y + 2 * (250 - sy * y) * sy) / depth(y)
            val points = List(12) { i ->
                val x = (i % 3 - 1) * 22
                val y = 62 + (i / 3 - 1.5) * 22
                Point(240 + 910 * x / depth(y), 200 + imageY(y) - imageY(62.0))
            }
            return capture(points, radius = 5.6)
        }
        for (sign in listOf(1, -1)) {
            assertEquals(Direction.SIMILAR, (check(tilted(sign * 2.0)) as QuickResult.Reading).direction)
            retry(check(tilted(sign * 10.0)), "平行")
        }
    }

    @Test
    fun `错位剪切透视及过度拉伸拒绝出值`() {
        val dots = grid()
        retry(check(capture(listOf(dots.first().copy(y = 140.0)) + dots.drop(1))), "间距")
        retry(check(capture(dots.map { Point(it.x + 0.18 * (it.y - 200), it.y) })), "倾斜")
        retry(check(capture(dots.map { Point(240 + (it.x - 240) * (1 + (it.y - 200) / 600), it.y) })), "间距")
        retry(check(capture(grid(65.0))), "间距")
    }

    @Test
    fun `两次都能识别但位置或比例变化过大不平均`() {
        val a = capture()
        retry(check(a, capture(grid().map { Point(it.x + 20, it.y) })), "位置")
        retry(check(a, capture(grid(58.0, 54.0))), "位置")
        retry(check(a, capture(grid(46.0))), "比例")
        retry(check(a, capture(grid(56.0))), "比例")
        retry(check(capture(grid(51.0)), capture(grid(52.0))), "比例")
    }
}
