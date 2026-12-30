package org.mirrorchecker.probe

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.mirrorchecker.probe.QuickResult.Direction
import java.util.SplittableRandom
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.roundToInt
import kotlin.math.sin
import kotlin.random.Random
import kotlin.random.asKotlinRandom

class QuickNoiseTest {
    private fun scaledBackground(
        width: Int, height: Int, background: Int, random: Random, noise: Int = 4,
    ): ByteArray {
        val stride = width / 2 + 1
        val source = IntArray(stride * (height / 2 + 1)) { background + random.nextInt(-noise, noise + 1) }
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

    private fun CapturePixels.disc(x0: Double, y0: Double, radius: Double, paint: (Byte) -> Byte) {
        val reach = radius.toInt() + 1
        for (y in y0.toInt() - reach..y0.toInt() + reach) {
            for (x in x0.toInt() - reach..x0.toInt() + reach) {
                val u = x - x0
                val v = y - y0
                if (u * u + v * v <= radius * radius) {
                    val i = y * width + x
                    raw8[i] = paint(raw8[i])
                }
            }
        }
    }

    private fun CapturePixels.grid(cx: Int, dx: Double, dy: Double, radius: Double, signal: Int, centerOn: Boolean) {
        val cy = height / 2.0
        fun dot(x: Double, y: Double) = disc(x, y, radius) { (it + signal).toByte() }
        for (row in 0..3) for (col in -1..1) dot(cx + col * dx, cy + (row - 1.5) * dy)
        if (centerOn) {
            dot(cx.toDouble(), cy)
        } else {
            dot(cx - dx / 2, cy)
            dot(cx + dx / 2, cy)
        }
    }

    private fun analyze(
        width: Int, height: Int, ratio: Double, ghostFrame: Int? = null, ghostSignal: Int = 20,
        scaledNoise: Boolean = false, noise: Int = 5, litBackground: Int = 37,
    ): QuickResult {
        // 每次重放同一组噪声，四帧各取一段，圆点内也保留颗粒。
        val random = Random(59)
        fun frame(n: Int): CapturePixels {
            val lit = n % 2 == 0
            val background = if (lit) litBackground else 34
            val pixels = if (scaledNoise) {
                scaledBackground(width, height, background, random)
            } else {
                ByteArray(width * height) { (background + random.nextInt(-noise, noise + 1)).toByte() }
            }
            val image = CapturePixels(n.toLong(), width, height, pixels)
            if (lit) image.grid(width / 2, 32.0 * ratio, 32.0, 4.5, 152, centerOn = n == 4)
            // 副图最多增亮 20，即便两帧噪声相差 10，也不足以成为额外的差分测量点。
            if (n == ghostFrame) image.grid(width / 4, 18.0, 20.0, 2.8, ghostSignal, centerOn = n >= 3)
            return image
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
    fun `全高清独立颗粒变强时不应把相邻的颗粒误作实心小斑`() {
        val result = analyze(1920, 1080, 1.0, noise = 8)
        assertTrue(result.toString(), result is QuickResult.Reading && result.direction == Direction.SIMILAR)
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

    private fun primaryFrame(n: Int, litBackground: Byte = 37): CapturePixels {
        val size = 448
        val lit = n % 2 == 0
        val pixels = ByteArray(size * size) { if (lit) litBackground else 34 }
        val image = CapturePixels(n.toLong(), size, size, pixels)
        if (lit) image.grid(320, 32.0 * 1.08, 32.0, 4.5, 152, centerOn = n == 4)
        return image
    }

    private fun verifyDarkGrid(
        litBackground: Byte = 37, texture: (Int, Int) -> Byte, drawDot: CapturePixels.(Int, Int) -> Unit,
    ) {
        val dark = primaryFrame(1)
        for (y in 0 until dark.height) for (x in 0 until dark.width / 2) {
            dark.raw8[y * dark.width + x] = texture(x, y)
        }
        fun read() = QuickCheck.analyze(
            dark, primaryFrame(2, litBackground), primaryFrame(3), primaryFrame(4, litBackground),
        )
        val single = read()
        assertTrue(single.toString(), single is QuickResult.Reading && single.direction == Direction.WIDER)

        // 暗斑覆盖底纹。只有正帧差中多出一套亮点。
        for (row in 0..3) for (col in 0..2) dark.drawDot(col, row)
        val result = read()
        assertTrue("底纹中有重影，实际为 $result", result is QuickResult.Retry && "重影" in result.advice)
    }

    @Test
    fun `首张暗帧的规则底纹可读但其中另有一套小暗斑时要拒读`() {
        verifyDarkGrid(texture = { x, y -> if (x % 2 == 0 && y % 2 == 0) 22 else 34 }) { col, row ->
            disc(64.0 + col * 16, 200.5 + row * 16, 1.5) { 23 }
        }
    }

    @Test
    fun `首张暗帧的细纹可读但小暗斑与细纹相连时仍要拒读`() {
        verifyDarkGrid(texture = { x, y -> if (x % 3 == 0 && y % 5 < 2) 18 else 34 }) { col, row ->
            disc(63.0 + col * 18, 190.5 + row * 18, 1.5) { 22 }
        }
    }

    @Test
    fun `首张暗帧的多级交错底纹可读但其中另有一套小暗斑时要拒读`() {
        val drops = intArrayOf(3, 6, 9, 12, 12, 12, 12, 12)
        verifyDarkGrid(texture = { x, y ->
            if (x % 2 == 0 && y % 2 == 0) (34 - drops[(x / 2) % drops.size]).toByte() else 34
        }) { col, row ->
            disc(64.0 + col * 16, 200.5 + row * 16, 1.5) { 23 }
        }
    }

    @Test
    fun `首张暗帧的竖带与交错底纹可读但其中另有一套小暗斑时要拒读`() {
        checkVerticalStripes(34)
    }

    @Test
    fun `在暗斑之间再加入反向的亮竖纹也不能掩盖副图`() {
        checkVerticalStripes(43)
    }

    private fun verifyStripes(
        horizontal: Boolean = false, litBackground: Byte = 37, spot: CapturePixels.(Double, Double) -> Unit,
    ) {
        verifyDarkGrid(litBackground, texture = { x, y ->
            val u = (if (horizontal) y + 8 else x) % 16
            val dotted = x % 2 == 0 && y % 2 == 0 && u != 8 && u != 10
            when {
                u == 6 || u == 7 || dotted -> 22
                u in 2..5 -> 43
                u in 8..11 -> 51
                else -> 34
            }
        }) { col, row -> spot(64.0 + col * 16, 200.0 + row * 16) }
    }

    @Test
    fun `两档反向竖纹与交错底纹不能掩盖八像素小圆`() {
        verifyStripes { x, y -> disc(x, y + 0.5, 1.5) { 23 } }
    }

    @Test
    fun `圆心移动十分之一像素后剩七个像素仍要识别副图`() {
        verifyStripes { x, y -> disc(x, y + 0.6, 1.5) { 23 } }
    }

    @Test
    fun `亮屏时背景变暗仍要识别八像素小圆`() {
        // 暗帧底色 34，亮帧底色 28。斑内帧差只有 5，实际比周围高 11 级。
        verifyStripes(litBackground = 28) { x, y -> disc(x, y + 0.5, 1.5) { 23 } }
    }

    @Test
    fun `亮屏时背景变暗仍要识别七像素小斑`() {
        verifyStripes(litBackground = 29) { x, y -> disc(x, y + 0.6, 1.5) { 23 } }
    }

    @Test
    fun `帧差全为负的区域也不能漏过另一套点阵`() {
        // 左半幅最亮帧差为 −2。斑内 −3，仍高于背景中值 −14。
        verifyStripes(litBackground = 20) { x, y -> disc(x, y + 0.6, 1.5) { 23 } }
    }

    private fun checkSlantedGrain(
        litBackground: Byte, jitter: Int = 2,
        nextInt: (Int, Int) -> Int = Random(59)::nextInt,
        flatBands: Boolean = false,
        spot: CapturePixels.(Double, Double) -> Unit,
    ) {
        verifyDarkGrid(litBackground, texture = { x, y ->
            val u = x % 16
            val v = (y + 8) % 16
            val phase = (u + v) % 16
            val value = when {
                phase in 6..7 || (u + 2 * v) % 5 == 0 -> 22
                phase in 2..5 -> if (flatBands) 39 else 42 + phase - 2
                phase in 8..11 -> if (flatBands) 43 else 49 + phase - 8
                else -> 34
            }
            (value + nextInt(-jitter, jitter + 1)).toByte()
        }) { col, row -> spot(64.0 + col * 16, 200.0 + row * 16) }
    }

    @Test
    fun `亮帧压暗时斜纹交点不能拼成重影但同底上新增的暗斑仍需重拍`() {
        for (jitter in 0..2) {
            checkSlantedGrain(
                20, jitter, nextInt = SplittableRandom(721177)::nextInt, flatBands = true,
            ) { x, y -> disc(x, y + 0.6, 1.5) { 23 } }
        }
    }

    @Test
    fun `亮屏压暗且有斜纹颗粒时仍能辨认渐变的小斑`() {
        checkSlantedGrain(28) { x, y ->
            disc(x + 0.25, y + 0.5, 1.5) { 24 }
            disc(x + 0.25, y + 0.5, 1.0) { 20 }
            disc(x + 0.25, y + 0.5, 0.6) { 18 }
        }
    }

    @Test
    fun `小斑一侧的亮度增量较低也要识别两行连续的渐变`() {
        // 暗底 34，亮底 30，斑内两行帧差均为 3、8、6 或 4、10、8。
        for (stronger in listOf(false, true)) {
            checkSlantedGrain(30) { x, y ->
                disc(x + 0.25, y + 0.5, 1.5) { if (stronger) 26 else 27 }
                disc(x + 0.25, y + 0.5, 1.0) { if (stronger) 22 else 24 }
                disc(x + 0.25, y + 0.5, 0.6) { if (stronger) 20 else 22 }
            }
        }
    }

    @Test
    fun `斜纹颗粒加重时保留单图并复核两列渐变`() {
        checkSlantedGrain(32, jitter = 3) { x, y ->
            disc(x + 0.5, y + 0.25, 1.5) { 28 }
            disc(x + 0.5, y + 0.25, 1.0) { 25 }
            disc(x + 0.5, y + 0.25, 0.6) { 24 }
        }
    }

    @Test
    fun `小斑中心落在两列之间时允许最高两列等亮`() {
        // 两行帧差均为 2、8、8。左侧低于整斑门槛，中列并不比右列更亮。
        checkSlantedGrain(30) { x, y ->
            disc(x + 0.4, y + 0.5, 1.54) { 28 }
            disc(x + 0.4, y + 0.5, 1.0) { 22 }
        }
    }

    @Test
    fun `斑内和斜纹背景都有颗粒时仍要检出渐变小斑`() {
        // 分别固定底纹与斑内的颗粒，两次只改变渐变方向。
        for (vertical in listOf(false, true)) {
            val grain = SplittableRandom(811077)
            checkSlantedGrain(32, nextInt = SplittableRandom(721177)::nextInt) { x, y ->
                val cx = x + if (vertical) 0.5 else 0.25
                val cy = y + if (vertical) 0.25 else 0.5
                disc(cx, cy, 1.5) { 27 }
                disc(cx, cy, 1.0) { 24 }
                disc(cx, cy, 0.6) { 22 }
                disc(cx, cy, 1.5) { (it + grain.nextInt(-2, 3)).toByte() }
            }
        }
    }

    private fun CapturePixels.gradientSpot(x: Double, y: Double, plateau: Boolean) {
        if (plateau) {
            disc(x, y, 1.54) { 28 }
            disc(x, y, 1.0) { 22 }
        } else {
            disc(x, y, 1.5) { 27 }
            disc(x, y, 1.0) { 24 }
            disc(x, y, 0.6) { 22 }
        }
    }

    private fun checkShiftedSpot(litBackground: Byte, dx: Int, dy: Int) {
        for (plateau in listOf(false, true)) {
            checkSlantedGrain(litBackground, nextInt = SplittableRandom(721177)::nextInt) { x, y ->
                val cx = x + dx + if (plateau) 0.4 else 0.25
                val cy = y + dy + 0.5
                gradientSpot(cx, cy, plateau)
            }
        }
    }

    @Test
    fun `斑心第一排与底纹相连时仍要核对第二排`() {
        // 斑内每排帧差为 6、11、9 或 5、11、11。首排连成亮线，次排两边明显变暗。
        checkShiftedSpot(33, 0, 9)
    }

    @Test
    fun `双行斜纹穿过两个斑心时保留两排都有的渐暗边缘`() {
        checkShiftedSpot(30, 3, 3)
    }

    private fun bandLevel(x: Int, y: Int, vertical: Boolean, nearShade: Int, farShade: Int): Int {
        val u = if (vertical) x % 16 else (y + 8) % 16
        return when {
            u in 6..7 || (x % 2 == 0 && y % 2 == 0 && u != 8 && u != 10) -> 22
            u in 2..5 -> nearShade + 2 * (u - 2)
            u in 8..11 -> farShade + 2 * (u - 8)
            else -> 34
        }
    }

    private fun checkBands(
        farShade: Int, vertical: Boolean, spot: CapturePixels.(Int, Int) -> Unit,
    ) {
        val grain = SplittableRandom(if (vertical) 721173 else 721174)
        verifyDarkGrid(33, texture = { x, y ->
            (bandLevel(x, y, vertical, 45, farShade) + grain.nextInt(-2, 3)).toByte()
        }, drawDot = spot)
    }

    private fun checkVerticalBands(firstX: Double, farShade: Int, plateau: Boolean) {
        checkBands(farShade, vertical = true) { col, row ->
            val x = firstX + 16 * col
            val y = 205.0 + 16 * row + if (plateau) 0.4 else 0.25
            gradientSpot(x, y, plateau)
        }
    }

    @Test
    fun `深浅竖条之间的两列渐变也能揭示第二套点阵`() {
        checkVerticalBands(66.5, farShade = 56, plateau = false)
    }

    @Test
    fun `远处条纹变暗一级不能吞掉另一条纹里的渐变斑`() {
        // 斑点只覆盖第 3、4 列，变亮或变暗的是第 8 至 11 列（以 16 列为周期）。
        for (shade in listOf(43, 42)) checkVerticalBands(67.5, shade, plateau = false)
    }

    @Test
    fun `远处条纹变化时同样保留两列平顶斑`() {
        for (shade in listOf(43, 42)) checkVerticalBands(67.5, shade, plateau = true)
    }

    private fun checkPlaidBands(
        litBackground: Byte, vertical: Boolean = true, farShade: Int = 56, noise: Int = 1, ripple: Int = 2,
        drawDot: CapturePixels.(Int, Int) -> Unit,
    ) {
        val grain = SplittableRandom(if (vertical) 721173 else 721174)
        verifyDarkGrid(litBackground, texture = { x, y ->
            val stripe = bandLevel(x, y, vertical, nearShade = 45, farShade = farShade)
            val square = if ((x / 2 + y / 2) % 2 == 0) ripple else -ripple
            (stripe + square + grain.nextInt(-noise, noise + 1)).toByte()
        }, drawDot = drawDot)
    }

    private fun checkPlaidSpot(litBackground: Byte, plateau: Boolean, weak: Boolean = false) {
        checkPlaidBands(litBackground) { col, row ->
            val x = 67.5 + 16 * col
            val y = 205.0 + 16 * row + if (plateau) 0.4 else 0.25
            // 两列三行。较弱的两种斑形沿用竖纹对照，中心相对暗底分别降低 12 或 14 级。
            if (weak) {
                gradientSpot(x, y, plateau)
            } else if (plateau) {
                disc(x, y, 1.54) { 27 }
                disc(x, y, 1.0) { 20 }
            } else {
                disc(x, y, 1.5) { 26 }
                disc(x, y, 1.0) { 22 }
                disc(x, y, 0.6) { 20 }
            }
        }
    }

    @Test
    fun `竖纹叠加方格时亮帧整体变亮不能吞掉完整渐变副图`() {
        for (level in listOf<Byte>(33, 37)) checkPlaidSpot(level, plateau = false)
    }

    @Test
    fun `亮帧背景跨过暗底后方格内的两列平顶斑仍需重拍`() {
        for (level in listOf<Byte>(33, 37)) checkPlaidSpot(level, plateau = true)
    }

    @Test
    fun `隔点仍有方格起伏时保留较弱的副图`() {
        for (level in listOf<Byte>(33, 37)) {
            for (plateau in listOf(false, true)) checkPlaidSpot(level, plateau, weak = true)
        }
    }

    @Test
    fun `较强的方格起伏本身不应误报成重影`() {
        checkPlaidBands(33, farShade = 42, noise = 2, ripple = 3) { col, row ->
            gradientSpot(67.5 + 16 * col, 205.4 + 16 * row, plateau = true)
        }
    }

    @Test
    fun `斑点有一排贴在横向亮带上时仍能识别另一排`() {
        checkPlaidBands(37, vertical = false) { col, row ->
            // 亮带从第 206 行开始。小斑的第 205 行在两端和外侧都有明显回落。
            gradientSpot(69.4 + 16 * col, 205.5 + 16 * row, plateau = true)
        }
    }

    @Test
    fun `横纹与小斑内都有颗粒时保留渐暗的一列`() {
        // 斑内每行比暗底低 5、10、10 级，再分别叠加 ±2 级颗粒。
        val grain = SplittableRandom(812668)
        checkBands(farShade = 42, vertical = false) { col, row ->
            val x = 69.4 + 16 * col
            val y = 203.5 + 16 * row
            disc(x, y, 1.54) { 29 }
            disc(x, y, 1.0) { 24 }
            disc(x, y, 1.54) { (it + grain.nextInt(-2, 3)).toByte() }
        }
    }

    @Test
    fun `暗帧缓慢变亮时不能用整块的亮度跨度掩盖局部暗斑`() {
        for ((background, contrast) in listOf(20 to 16, 28 to 12)) {
            verifyDarkGrid(background.toByte(), texture = { x, _ -> (26 + x / 7).toByte() }) { col, row ->
                disc(64.0 + 20 * col, 190.5 + 20 * row, 2.8) { (it - contrast).toByte() }
            }
        }
    }

    @Test
    fun `暗帧沿水平方向先变亮再变暗仍能识别负帧差中的副图`() {
        verifyDarkGrid(16, texture = { x, _ -> (26 + minOf(x, 223 - x) / 7).toByte() }) { col, row ->
            disc(64.0 + 20 * col, 190.5 + 20 * row, 2.8) { (it - 12).toByte() }
        }
    }

    @Test
    fun `画面左缘的细纹不能遮住远处的弱副图`() {
        for (width in listOf(5, 6)) {
            verifyDarkGrid(16, texture = { x, y ->
                val stripe = when {
                    x >= width -> 0
                    (x + y) % 2 == 0 -> 2
                    else -> -2
                }
                (26 + x / 7 + stripe).toByte()
            }) { col, row ->
                disc(48.0 + 32 * col, 176.5 + 32 * row, 4.5) { (it - 12).toByte() }
            }
        }
    }

    @Test
    fun `两侧有独立颗粒且中间平滑时仍能区分单图和双图`() {
        val noise = SplittableRandom(764495)
        verifyDarkGrid(16, texture = { x, _ ->
            val grain = if (x < 21 || x >= 203) noise.nextInt(-4, 5) else 0
            (26 + minOf(x, 223 - x) / 7 + grain).toByte()
        }) { col, row ->
            disc(48.0 + 32 * col, 176.5 + 32 * row, 4.5) { (it - 16).toByte() }
        }
    }

    @Test
    fun `纹理围住一块平滑区域时区内的副图仍应重拍`() {
        verifyDarkGrid(20, texture = { x, y ->
            val frame = when {
                x in 48..144 && y in 176..305 -> 0
                (x + y) % 2 == 0 -> 2
                else -> -2
            }
            (26 + minOf(x, 223 - x) / 7 + frame).toByte()
        }) { col, row ->
            disc(64.0 + 32 * col, 192.5 + 32 * row, 4.5) { (it - 12).toByte() }
        }
    }

    @Test
    fun `缓坡中的副斑不能把自身算进亮端而漏过另一种分块的复核`() {
        for (radius in listOf(4.5, 5.0)) {
            verifyDarkGrid(16, texture = { x, _ -> (26 + x / 7).toByte() }) { col, row ->
                disc(48.0 + 32 * col, 176.5 + 32 * row, radius) { (it - 16).toByte() }
            }
        }
    }

    @Test
    fun `大副斑跨过分块边界时仍能和同底单图区分`() {
        verifyDarkGrid(20, texture = { x, _ -> (26 + minOf(x, 223 - x) / 7).toByte() }) { col, row ->
            disc(64.0 + 32 * col, 192.5 + 32 * row, 4.8) { (it - 12).toByte() }
        }
    }

    @Test
    fun `圆点占据大半个局部窗口也不能用圆内亮度估算背景`() {
        verifyDarkGrid(16, texture = { x, _ -> (26 + x / 7).toByte() }) { col, row ->
            disc(30.0 + 80 * col, 104.5 + 80 * row, 11.2) { (it - 16).toByte() }
        }
    }

    @Test
    fun `第二张暗帧的斜向阴影可读但横跨阴影的柔边副图要重拍`() {
        fun read(strength: Int): QuickResult {
            val noise = SplittableRandom(568050)
            val frames = (1..4).map { n ->
                val image = primaryFrame(n, litBackground = 16)
                val w = image.width
                for (i in image.raw8.indices) {
                    val x = i % w
                    val y = i / w
                    val band = if (n == 3 && x < w / 2 && (x + y / 3) / 41 % 2 == 0) 15 else 0
                    image.raw8[i] = (image.raw8[i] + band + noise.nextInt(-1, 2)).toByte()
                }
                image
            }
            val dark = frames[2]
            val angle = -63.28 * PI / 180
            for (row in 0..3) for (col in -1..1) {
                val dx = 1.08 * 36 * col
                val dy = 36 * (row - 1.5)
                val cx = 108.4 + dx * cos(angle) - dy * sin(angle)
                val cy = 222.5 + dx * sin(angle) + dy * cos(angle)
                for (y in cy.toInt() - 6..cy.toInt() + 6) for (x in cx.toInt() - 6..cx.toInt() + 6) {
                    val distance = kotlin.math.hypot(x - cx, y - cy)
                    val coverage = (0.5 + (36 * 0.14 - distance) / 1.6).coerceIn(0.0, 1.0)
                    val i = y * dark.width + x
                    dark.raw8[i] = (dark.raw8[i] - (strength * coverage).roundToInt()).toByte()
                }
            }
            return QuickCheck.analyze(frames[0], frames[1], frames[2], frames[3])
        }
        val single = read(0)
        assertTrue(single.toString(), single is QuickResult.Reading && single.direction == Direction.WIDER)
        for (strength in listOf(12, 16)) {
            val result = read(strength)
            assertTrue("斑内降低 $strength 级，实际为 $result", result is QuickResult.Retry && "重影" in result.advice)
        }
    }

    @Test
    fun `缓坡上四帧各有两级颗粒时要拦住大副斑`() {
        checkSlopingFrame(2, reversed = false)
    }

    @Test
    fun `缓坡上的独立颗粒不能拼成副图也不能盖住副图`() {
        for (noise in listOf(3, 5)) {
            checkSlopingFrame(noise, reversed = false)
            checkSlopingFrame(noise, reversed = true)
        }
    }

    private fun checkSlopingFrame(noise: Int, reversed: Boolean) {
        val grain = SplittableRandom(if (reversed) 2964256 else 2963285)
        val frames = (1..4).map { n ->
            val image = primaryFrame(n, litBackground = 16)
            val half = image.width / 2
            for (i in image.raw8.indices) {
                val x = i % image.width
                val distance = if (reversed) half - 1 - x else x
                val bias = if (n == 1 && x < half) distance / 7 - 8 else 0
                image.raw8[i] = (image.raw8[i] + bias + grain.nextInt(-noise, noise + 1)).toByte()
            }
            image
        }
        fun read() = QuickCheck.analyze(frames[0], frames[1], frames[2], frames[3])
        val context = "颗粒 ±$noise，反向 $reversed"
        val single = read()
        assertTrue("$context $single", single is QuickResult.Reading && single.direction == Direction.WIDER)
        for (row in 0..3) for (col in -1..1) {
            frames[0].disc(106.0 + 34 * col, 218.5 + 34 * (row - 1.5), 34 * 0.14) { (it - 16).toByte() }
        }
        val pair = read()
        assertTrue("$context $pair", pair is QuickResult.Retry && "重影" in pair.advice)
    }

    @Test
    fun `横向亮纹延伸到平坦区时纹理上的颗粒不能拼成另一套圆点`() {
        val frames = (1..4).map { n ->
            val image = primaryFrame(n, litBackground = 20)
            if (n % 2 == 1) {
                image.raw8.fill(24)
            } else {
                val grain = SplittableRandom(71972532)
                for (y in 0 until image.height) {
                    val band = y % 8
                    val value = if (band in 3..6) 9 + 6 * band else 20
                    for (x in 0 until 160) {
                        image.raw8[y * image.width + x] = (value + grain.nextInt(-4, 5)).toByte()
                    }
                }
            }
            image
        }
        fun read() = QuickCheck.analyze(frames[0], frames[1], frames[2], frames[3])
        val single = read()
        assertTrue(single.toString(), single is QuickResult.Reading && single.direction == Direction.WIDER)
        for (lit in listOf(frames[1], frames[3])) {
            for (row in 0..3) for (col in 0..2) {
                lit.disc(64.0 + 14 * col, 200.5 + 16 * row, 2.0) { 55 }
            }
        }
        val pair = read()
        assertTrue(pair.toString(), pair is QuickResult.Retry && "重影" in pair.advice)
    }

    @Test
    fun `小分块拟合超限后不能因另一种分块没有候选而放行`() {
        val size = 672
        fun frame(index: Int): CapturePixels {
            val lit = index % 2 == 0
            val image = CapturePixels(index.toLong(), size, size, ByteArray(size * size) { if (lit) 37 else 34 })
            if (lit) image.grid(520, 34.56, 32.0, 4.5, 152, centerOn = index == 4)
            return image
        }
        for (columns in listOf(0, 8, 9, 10)) {
            val dark = frame(1)
            // 两条水平带恰好占满 32 像素分块，换用 24 像素分块时会连同带外背景一起估噪。
            for (y in 0 until size) {
                if (y !in 32..63 && y !in 320..351) dark.raw8.fill(30, y * size, y * size + 384)
            }
            // 三簇 3×2 的小块。每加一列多出 9 个候选，均未超过单组的 96 点上限。
            for ((left, top) in listOf(64 to 44, 208 to 44, 64 to 332)) {
                for (col in 0 until columns) for (row in 0..2) for (dy in 0..1) {
                    val start = (top + row * 3 + dy) * size + left + col * 4
                    dark.raw8.fill(30, start, start + 3)
                }
            }
            val result = QuickCheck.analyze(dark, frame(2), frame(3), frame(4))
            if (columns <= 8) {
                assertTrue(result.toString(), result is QuickResult.Reading && result.direction == Direction.WIDER)
            } else {
                assertTrue("${columns * 9} 个小块的拟合已超限，实际为 $result", result is QuickResult.Retry && "重影" in result.advice)
            }
        }
    }

    @Test
    fun `平坦背景压暗后仍应按局部反差辨认完整的暗斑副图`() {
        // 斑内帧差从 +4 降到 +3、+2 或 −2，斑点相对背景仍高出十二或十六级。
        for ((background, spot) in listOf(26 to 22, 25 to 22, 20 to 18, 16 to 18)) {
            verifyDarkGrid(background.toByte(), texture = { _, _ -> 34 }) { col, row ->
                disc(64.0 + col * 20, 190.5 + row * 20, 2.8) { spot.toByte() }
            }
        }
    }

    @Test
    fun `四帧都有轻微颗粒时第二次曝光的负差里也能辨认暗斑点阵`() {
        val noise = SplittableRandom(12894127)
        val frames = List(4) { primaryFrame(it + 1, 16) }
        for (frame in frames) {
            val pixels = frame.raw8
            for (i in pixels.indices) pixels[i] = (pixels[i] + noise.nextInt(-2, 3)).toByte()
        }
        fun read() = QuickCheck.analyze(frames[0], frames[1], frames[2], frames[3])
        val single = read()
        assertTrue(single.toString(), single is QuickResult.Reading && single.direction == Direction.WIDER)
        for (row in 0..3) for (col in 0..2) {
            frames[2].disc(64.0 + col * 20, 190.5 + row * 20, 2.8) { (it - 12).toByte() }
        }
        val result = read()
        assertTrue(result.toString(), result is QuickResult.Retry && "重影" in result.advice)
    }

    @Test
    fun `缺一行后相邻行再缺中点仍有八个对齐的副斑`() {
        for (missing in 0..1) {
            verifyDarkGrid(texture = { _, _ -> 34 }) { col, row ->
                if (row != 2 && !(row == missing && col == 1)) {
                    disc(80.0 + 16 * col, 198.0 + 16 * row, 2.24) { 18 }
                }
            }
        }
    }

    @Test
    fun `倾斜的副图每行只剩两个光斑时也能核对八个实测位置`() {
        val missing = listOf(2, 1, 0, 1)
        val angle = 22 * PI / 180
        verifyDarkGrid(texture = { _, _ -> 34 }) { col, row ->
            if (col != missing[row]) {
                val u = 16.0 * (col - 1)
                val v = 16.0 * (row - 1.5)
                disc(96 + u * cos(angle) - v * sin(angle), 222 + u * sin(angle) + v * cos(angle), 2.24) { 18 }
            }
        }
    }

    private fun checkInterruptedGrid(rotated: Boolean, gap: Int) {
        fun read(shift: Double): QuickResult {
            val dark = primaryFrame(1)
            for (row in 0..3) for (col in -1..1) {
                // 缺中间一排，隔行的那排只剩两点。保留三对相邻点。
                val separated = row == (if (gap == 2) 3 else 0)
                if (row == gap || (separated && col == 0)) continue
                val u = 16.0 * col + if (separated) shift else 0.0
                val v = (row - 1.5) * 16.0
                val x = 96.0 + if (rotated) -v else u
                val y = 222.0 + if (rotated) u else v
                dark.disc(x, y, 2.24) { 18 }
            }
            return QuickCheck.analyze(dark, primaryFrame(2), primaryFrame(3), primaryFrame(4))
        }

        // 单凭三对位移相同的点不能判为重影。另两个点必须落在同一侧对应列。
        val offset = read(7.0)
        assertTrue(offset.toString(), offset is QuickResult.Reading && offset.direction == Direction.WIDER)
        val aligned = read(0.0)
        assertTrue(aligned.toString(), aligned is QuickResult.Retry && "重影" in aligned.advice)
    }

    @Test
    fun `副图中间缺一排时核对隔行两点而不误拒错位散点`() {
        checkInterruptedGrid(rotated = false, gap = 2)
        checkInterruptedGrid(rotated = true, gap = 1)
    }

    @Test
    fun `交错纹让斑心取整偏移时应按跨过的两格核对间距`() {
        // 点距 21，候选中心的行坐标为 191、211、253。前一格 20，后两格共 42。
        verifyDarkGrid(texture = { x, y -> if (x % 2 == 0 && y % 2 == 0) 22 else 34 }) { col, row ->
            if (row != 2 && !(row == 3 && col == 1)) {
                disc(75.0 + 21 * col, 190.5 + 21 * row, 2.94) { 18 }
            }
        }
    }

    @Test
    fun `副图旋转且横纵距不同时不重复计算行中点的偏差`() {
        val angle = 72.35 * PI / 180
        verifyDarkGrid(texture = { x, y -> if (x % 2 == 0 && y % 2 == 0) 22 else 34 }) { col, row ->
            // 某排亮心为 (92,223)、(97,239)、(103,257)，中点比两端的均值偏约 1.12 像素。
            if (row != 1 && !(row == 0 && col == 0)) {
                val u = (col - 1) * 19.0 * 0.93
                val v = (row - 1.5) * 19.0
                val x = 106.4 + u * cos(angle) - v * sin(angle)
                val y = 236.75 + u * sin(angle) + v * cos(angle)
                disc(x, y, 2.66) { 20 }
            }
        }
    }

    @Test
    fun `横纹盖住副图第三排时仍要辨认隔行亮心`() {
        val background = SplittableRandom(1446283)
        val grain = SplittableRandom(960786)
        verifyDarkGrid(29, texture = { x, y ->
            val value = bandLevel(x, y, vertical = false, nearShade = 39, farShade = 37)
            (value + background.nextInt(-1, 2)).toByte()
        }) { col, row ->
            // 斑心每行比条纹多移一格，第三排的两行像素都落在原本就亮的帧差上。
            val x = 57.22 + 17 * col
            val y = 188.5 + 17 * row
            disc(x, y, 1.51) { 28 }
            disc(x, y, 1.0) { 25 }
            disc(x, y, 0.6) { 24 }
            disc(x, y, 1.51) { (it + grain.nextInt(-1, 2)).toByte() }
        }
    }

    @Test
    fun `亮屏压暗的全高清单图不能把独立颗粒当成重影`() {
        val result = analyze(1920, 1080, 1.0, litBackground = 28)
        assertTrue(result.toString(), result is QuickResult.Reading && result.direction == Direction.SIMILAR)
    }

    @Test
    fun `横纹里跨两列的六像素小斑仍要重拍`() {
        verifyStripes(horizontal = true) { x, y -> disc(x + 0.5, y, 1.45) { 23 } }
    }

    @Test
    fun `交错纹穿过六像素斑心时不能漏过完整点阵`() {
        verifyStripes { x, y -> disc(x + 0.125, y + 0.125, 1.38) { 23 } }
    }

    @Test
    fun `暗斑边缘渐浅仍需拒读第二套点阵`() {
        // 从外到内覆盖。帧差中两端为 11，两侧四点为 15，中心两点为 19。
        verifyStripes { x, y ->
            disc(x, y + 0.5, 1.5) { 26 }
            disc(x, y + 0.5, 1.2) { 22 }
            disc(x, y + 0.5, 0.5) { 18 }
        }
    }

    @Test
    fun `渐变小斑跨两行且偏离列中心时仍要识别副图`() {
        // 半径 1.5，中心向右偏 1/4 像素。两行的帧差从左到右均为 10、15、13。
        verifyStripes { x, y ->
            disc(x + 0.25, y + 0.5, 1.5) { 27 }
            disc(x + 0.25, y + 0.5, 1.0) { 24 }
            disc(x + 0.25, y + 0.5, 0.6) { 22 }
        }
    }

    @Test
    fun `亮条与斜向短纹相交时不能把条纹边缘误作斑心`() {
        verifyDarkGrid(texture = { x, y ->
            val u = x % 16
            when {
                u == 6 || u == 7 || (x + 2 * y) % 5 < 2 -> 22
                u in 2..5 -> 39
                u in 8..11 -> 43
                else -> 34
            }
        }) { col, row ->
            disc(64.0 + col * 16, 200.5 + row * 16, 1.5) { 23 }
        }
    }

    @Test
    fun `渐变背景上的短线本身可读但不能掩盖暗斑点阵`() {
        verifyDarkGrid(texture = { x, y ->
            val drop = if ((x + 1) % 3 == 0 && y % 5 < 2) 15 else (3 * sin((x + y) * 0.184)).roundToInt()
            (34 - drop).toByte()
        }) { col, row ->
            disc(64.0 + col * 16, 200.5 + row * 16, 1.5) { 23 }
        }
    }

    @Test
    fun `原始暗帧中明暗方格与短线相交不应误报重影`() {
        verifyDarkGrid(texture = { x, y ->
            when {
                (x + 5) % 3 == 0 && (y + 2) % 5 < 2 -> 19
                (x / 3 + y / 3) % 2 == 0 -> 31
                else -> 37
            }
        }) { col, row ->
            disc(64.0 + col * 16, 200.5 + row * 16, 1.5) { 23 }
        }
    }

    private fun checkVerticalStripes(stripe: Byte) {
        verifyDarkGrid(texture = { x, y ->
            val phase = x % 16
            val dotted = x % 2 == 0 && y % 2 == 0 && phase != 8 && phase != 10
            when {
                phase == 11 -> stripe
                phase == 6 || phase == 7 || dotted -> 22
                else -> 34
            }
        }) { col, row ->
            disc(64.0 + col * 16, 200.5 + row * 16, 1.5) { 23 }
        }
    }

    @Test
    fun `明暗斜纹之间仍要检出带亮度起伏的第二套点阵`() {
        verifyDarkGrid(texture = { x, y ->
            val u = x % 16
            val v = (y + 8) % 16
            when ((u + v) % 16) {
                in 5..7 -> 22
                in 11..13 -> 42
                else -> if ((u + 2 * v) % 5 == 0) 22 else 34
            }
        }) { col, row ->
            val cx = 64 + col * 16
            val cy = 200 + row * 16
            for (dy in -2..2) for (dx in -2..2) {
                if (dx * dx + dy * dy <= 2.5 * 2.5) {
                    raw8[(cy + dy) * width + cx + dx] = if ((dx + dy) % 2 == 0) 22 else 24
                }
            }
        }
    }

    @Test
    fun `四帧独立颗粒中仍要识别首张暗帧里仅暗八级的小暗斑点阵`() {
        verifySmallDots(random = Random(3), noise = 5, litBackground = 37, x = 45.0, y = 85.5)
    }

    @Test
    fun `不同的独立颗粒序列不能把小暗斑当成缓坡滤掉`() {
        verifySmallDots(
            random = java.util.Random(3).asKotlinRandom(), noise = 5, litBackground = 37, x = 45.0, y = 85.5,
        )
    }

    @Test
    fun `八级弱亮斑只在首暗帧或同时出现在第一对帧时仍要重拍`() {
        val (dark1, lit1, dark2, lit2) = noisyFrames(Random(3), 5, 37) { centerOn ->
            grid(220, 34.56, 32.0, 4.5, 152, centerOn)
        }
        fun read() = QuickCheck.analyze(dark1, lit1, dark2, lit2)
        val single = read()
        assertTrue(single.toString(), single is QuickResult.Reading && single.direction == Direction.WIDER)

        // 先在暗帧增亮，副斑在帧差中变暗。再把同一副图加到亮帧，差分会抵消它。
        for (frame in listOf(dark1, lit1)) {
            frame.grid(64, 36.0, 36.0, 5.04, 8, centerOn = false)
            val result = read()
            assertTrue(result.toString(), result is QuickResult.Retry && "重影" in result.advice)
        }
    }

    @Test
    fun `亮屏背景被压暗时不能漏掉小暗斑也不能误拒单图`() {
        verifySmallDots(random = Random(423), noise = 4, litBackground = 32, x = 53.5, y = 94.0)
    }

    @Test
    fun `小点阵的主图边缘不能再拼成一套重影`() {
        val (dark1, lit1, dark2, lit2) = noisyFrames(random = Random(3), noise = 5, litBackground = 37) { centerOn ->
            grid(220, 20.0, 20.0, 2.8, 152, centerOn)
        }
        val result = QuickCheck.analyze(dark1, lit1, dark2, lit2)
        assertTrue(result.toString(), result is QuickResult.Reading && result.direction == Direction.SIMILAR)
    }

    @Test
    fun `紧邻主图且不重叠的小暗斑不能被当作主图边缘`() {
        verifyNearDots(seed = 6, noise = 5, scaledNoise = false, x = 207.0, radius = 1.8, signal = 10)
    }

    @Test
    fun `缩放颗粒中的小暗斑紧贴主图时仍要拒读`() {
        verifyNearDots(seed = 3, noise = 3, scaledNoise = true, x = 197.0, radius = 1.5, signal = 8)
    }

    private fun verifyNearDots(
        seed: Int, noise: Int, scaledNoise: Boolean, x: Double, radius: Double, signal: Int,
    ) {
        val (dark1, lit1, dark2, lit2) = noisyFrames(Random(seed), noise, 37, scaledNoise) { centerOn ->
            grid(220, 18.0, 20.0, 2.8, 152, centerOn)
        }
        fun read() = QuickCheck.analyze(dark1, lit1, dark2, lit2)
        val single = read()
        assertTrue(single.toString(), single is QuickResult.Reading && single.direction == Direction.NARROWER)

        // 圆心横向错开五像素，两套圆斑之间还留着一列背景。
        for (row in 0..3) for (col in 0..2) {
            dark1.disc(x + col * 18, 90.5 + row * 20, radius) { (it - signal).toByte() }
        }
        val result = read()
        assertTrue("近邻重影，实际为 $result", result is QuickResult.Retry && "重影" in result.advice)
    }

    @Test
    fun `双线性放大的颗粒可读但另有八级小暗斑点阵时要拒读`() {
        verifySmallDots(random = Random(59), noise = 3, litBackground = 37, x = 45.0, y = 85.5, scaledNoise = true)
        verifySmallDots(random = Random(3), noise = 4, litBackground = 37, x = 45.0, y = 85.5, scaledNoise = true)
    }

    @Test
    fun `缩放颗粒中仅暗帧变亮的小点阵也要拒读`() {
        // 暗帧背景 31–37，斑内为 39–45。亮帧减去暗帧后副图变暗。
        verifySmallDots(
            random = Random(3), noise = 3, litBackground = 37, x = 45.0, y = 85.5, scaledNoise = true, signal = 8,
        )
    }

    @Test
    fun `第二张暗帧里的小亮斑不能因缩放颗粒被忽略`() {
        verifySmallDots(
            random = Random(183), noise = 3, litBackground = 37, x = 45.0, y = 85.5, scaledNoise = true,
            signal = 8, extraFrames = 2..2,
        )
    }

    @Test
    fun `四帧都出现相同的小亮斑不能因相减抵消而读出方向`() {
        verifySmallDots(
            random = Random(59), noise = 4, litBackground = 37, x = 45.0, y = 85.5, scaledNoise = true,
            signal = 8, extraFrames = 0..3,
        )
    }

    private fun noisyFrames(
        random: Random, noise: Int, litBackground: Int, scaledNoise: Boolean = false,
        drawGrid: CapturePixels.(Boolean) -> Unit,
    ): List<CapturePixels> {
        return List(4) { i ->
            val lit = i % 2 == 1
            val background = if (lit) litBackground else 34
            val pixels = if (scaledNoise) {
                scaledBackground(320, 240, background, random, noise)
            } else {
                ByteArray(320 * 240) { (background + random.nextInt(-noise, noise + 1)).toByte() }
            }
            val image = CapturePixels(i + 1L, 320, 240, pixels)
            if (lit) image.drawGrid(i == 3)
            image
        }
    }

    private fun verifySmallDots(
        random: Random, noise: Int, litBackground: Int, x: Double, y: Double, scaledNoise: Boolean = false,
        signal: Int = -8, extraFrames: IntRange = 0..0,
    ) {
        val frames = noisyFrames(random, noise, litBackground, scaledNoise) { centerOn ->
            grid(220, 34.56, 32.0, 4.5, 152, centerOn)
        }
        val (dark1, lit1, dark2, lit2) = frames
        fun read() = QuickCheck.analyze(dark1, lit1, dark2, lit2)
        val single = read()
        assertTrue(single.toString(), single is QuickResult.Reading && single.direction == Direction.WIDER)

        for (i in extraFrames) for (row in 0..3) for (col in 0..2) {
            frames[i].disc(x + col * 18, y + row * 20, 1.5) { (it + signal).toByte() }
        }
        val result = read()
        assertTrue("颗粒中有重影，实际为 $result", result is QuickResult.Retry && "重影" in result.advice)
    }
}
