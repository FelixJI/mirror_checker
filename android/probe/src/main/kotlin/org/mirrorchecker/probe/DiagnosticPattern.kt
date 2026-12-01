package org.mirrorchecker.probe

import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.roundToInt

/**
 * 诊断图案定义与像素级渲染（PR-03：像素确定的全屏图案）。
 *
 * 图案定义在「当前显示 Surface 的像素坐标」中：原点在左上角，
 * x 向右、y 向下，与渲染缓冲区的行主序字节一一对应。
 * [renderRowMajor] 是渲染的唯一真值来源：应用端不得缩放、旋转、滤波
 * 或按 dpi 换算，只能把返回的字节按行填入 Surface（验收：渲染坐标与参考图一致）。
 * 旋转或窗口变化会改变 Surface 尺寸，必须用新的尺寸重新渲染，
 * 并按 [DisplaySnapshot] 的失效规则中止旧配置（实施方案 §3.3）。
 *
 * MASK（H05 标定配方）同样在 Surface 像素坐标中定义：黑底，点亮编码位为 1 的屏幕点所在的实心圆，
 * 圆心是 [ScreenDot.pixelFor] 给出的像素中心，规则见 [ScreenDot] 与 docs/human/h05-android-calibration.md。
 */
enum class PatternKind(val wireName: String) {
    BLACK("black"),
    WHITE("white"),
    GRAY_STEPS("gray_steps"),
    GRAY("gray"),
    FRINGE("fringe"),
    /** 编码点阵（H05 标定配方）：黑底上点亮 [codeBit] 位为 1 的屏幕点。 */
    MASK("mask"),
}

/**
 * 屏幕（Surface）归一化坐标中的标定点：名义位置 (u, v)，u 向右、v 向下，原点在显示 Surface 左上角。
 * 实际像素中心由 [ScreenDot.pixelFor] 在采集时的 Surface 尺寸下确定，并写入导出包。
 * [code] 为跨各 mask 图案的 0/1 序列（第 j 位对应 mask.code_bit = j），同一配方内唯一。
 */
data class ScreenPoint(val id: String, val u: Double, val v: Double, val code: String)

/**
 * 编码点阵的像素规则（H05 §5.3）：名义归一化坐标 → 实际像素中心 → 圆点。
 * 纯函数，安卓渲染与电脑端复算（recipe.json 的 screen_points 规则文本）必须得到同一结果。
 */
object ScreenDot {
    const val ENCODING = "coded-dots-v1"

    /** 圆点半径 = max(MIN_DOT_RADIUS_PX, round(DOT_RADIUS_FRACTION × min(Surface 宽, 高)))。 */
    const val DOT_RADIUS_FRACTION = 0.012
    const val MIN_DOT_RADIUS_PX = 4

    fun radiusPx(width: Int, height: Int): Int {
        require(width > 0 && height > 0) { "尺寸必须为正：${width}x$height" }
        return maxOf(MIN_DOT_RADIUS_PX, (DOT_RADIUS_FRACTION * minOf(width, height)).roundToInt())
    }

    /** 名义归一化坐标所在的像素 (px, py) = (floor(u × 宽), floor(v × 高))，夹在 Surface 内。 */
    fun pixelFor(u: Double, v: Double, width: Int, height: Int): Pair<Int, Int> {
        require(width > 0 && height > 0) { "尺寸必须为正：${width}x$height" }
        val px = (u * width).toLong().toInt().coerceIn(0, width - 1)
        val py = (v * height).toLong().toInt().coerceIn(0, height - 1)
        return px to py
    }

    fun pixelFor(point: ScreenPoint, width: Int, height: Int): Pair<Int, Int> = pixelFor(point.u, point.v, width, height)

    /** 像素中心的归一化坐标：(px + 0.5) / 宽，(py + 0.5) / 高。 */
    fun centerU(px: Int, width: Int): Double = (px + 0.5) / width
    fun centerV(py: Int, height: Int): Double = (py + 0.5) / height

    /** 点亮判定：像素 (x, y) 落在某个 code[bit] == '1' 的点的圆内（(x-px)² + (y-py)² ≤ r²）。 */
    fun isLit(points: List<ScreenPoint>, codeBit: Int, x: Int, y: Int, width: Int, height: Int): Boolean {
        val radius = radiusPx(width, height)
        val radiusSq = radius * radius
        for (point in points) {
            if (point.code[codeBit] != '1') continue
            val (px, py) = pixelFor(point, width, height)
            val dx = x - px
            val dy = y - py
            if (dx * dx + dy * dy <= radiusSq) return true
        }
        return false
    }
}

data class DiagnosticPattern(
    val patternId: String,
    val kind: PatternKind,
    /**
     * FRINGE 条纹法线方向（度）：0 = 亮度沿 +x 变化（竖直条纹），
     * 90 = 亮度沿 +y 变化（水平条纹）。只允许 0/90，其他角度报错。
     */
    val directionDeg: Int = 0,
    /** FRINGE：沿变化方向整个范围内的完整周期数（正整数）。 */
    val cycles: Int = 4,
    /** FRINGE：相位偏移（弧度），用于诊断显示—曝光混帧时可作边缘编码的相位基准。 */
    val phaseShiftRad: Double = 0.0,
    /** GRAY_STEPS：灰阶带数量（>=2）。 */
    val steps: Int = 8,
    /** GRAY：均匀灰阶 0..255（PR-04 诊断用 128；H05 标定配方逐级指定）。 */
    val level: Int = SOLID_GRAY_LEVEL,
    /** MASK：本帧点亮的编码位（code[codeBit] == '1' 的点亮）。 */
    val codeBit: Int = -1,
    /** MASK：全部屏幕点（含名义位置与编码），由配方持有并原样传入每一 mask 帧。 */
    val maskPoints: List<ScreenPoint> = emptyList(),
) {
    init {
        require(patternId.isNotEmpty()) { "patternId 不能为空" }
        when (kind) {
            PatternKind.FRINGE -> {
                require(directionDeg == 0 || directionDeg == 90) {
                    "directionDeg 只允许 0/90，实际为 $directionDeg"
                }
                require(cycles >= 1) { "cycles 必须是正整数，实际为 $cycles" }
            }
            PatternKind.GRAY_STEPS -> require(steps >= 2) { "steps 必须 >=2，实际为 $steps" }
            PatternKind.GRAY -> require(level in 0..255) { "level 必须在 0..255，实际为 $level" }
            PatternKind.MASK -> {
                require(codeBit >= 0) { "MASK 必须指定 codeBit（>= 0），实际为 $codeBit" }
                require(maskPoints.isNotEmpty()) { "MASK 必须携带屏幕点表" }
                require(maskPoints.all { it.code.length > codeBit && it.code.all { ch -> ch == '0' || ch == '1' } }) {
                    "屏幕点编码必须是长度大于 codeBit 的 0/1 序列"
                }
                require(maskPoints.all { it.u > 0.0 && it.u < 1.0 && it.v > 0.0 && it.v < 1.0 }) {
                    "屏幕点名义坐标必须位于 (0, 1) 开区间"
                }
                require(maskPoints.map { it.id }.toSet().size == maskPoints.size) { "屏幕点 id 重复" }
                require(maskPoints.map { it.code }.toSet().size == maskPoints.size) { "屏幕点编码必须唯一，否则不能唯一对应" }
            }
            else -> Unit
        }
    }

    fun toJson(): JsonObject = buildJsonObject {
        put("pattern_id", patternId)
        put("kind", kind.wireName)
        when (kind) {
            PatternKind.FRINGE -> {
                put("direction_deg", directionDeg)
                put("cycles", cycles)
                put("phase_shift_rad", phaseShiftRad)
            }
            PatternKind.GRAY_STEPS -> put("steps", steps)
            PatternKind.GRAY -> put("level", level)
            PatternKind.MASK -> put("mask", buildJsonObject {
                put("encoding", ScreenDot.ENCODING)
                put("code_bit", codeBit)
            })
            else -> Unit
        }
    }

    companion object {
        const val SOLID_GRAY_LEVEL = 128

        /** PR-03 内置诊断配方：黑白、灰阶与两个方向的低频条纹（§5.1）。 */
        fun builtIn(): List<DiagnosticPattern> = listOf(
            DiagnosticPattern("diag_black", PatternKind.BLACK),
            DiagnosticPattern("diag_white", PatternKind.WHITE),
            DiagnosticPattern("diag_gray8", PatternKind.GRAY_STEPS, steps = 8),
            DiagnosticPattern("diag_fringe_h8", PatternKind.FRINGE, directionDeg = 0, cycles = 8),
            DiagnosticPattern("diag_fringe_v8", PatternKind.FRINGE, directionDeg = 90, cycles = 8),
        )
    }
}

object PatternRenderer {

    /**
     * 计算图案在 (x, y) 处的 8 位亮度（0..255）。
     * 纯函数：同一图案与尺寸永远得到同一字节，便于与应用渲染结果逐字节比对。
     */
    fun luminanceAt(pattern: DiagnosticPattern, x: Int, y: Int, width: Int, height: Int): Int {
        require(width > 0 && height > 0) { "尺寸必须为正：${width}x$height" }
        require(x in 0 until width && y in 0 until height) { "像素坐标越界：($x,$y) 不在 ${width}x$height 内" }
        return when (pattern.kind) {
            PatternKind.BLACK -> 0
            PatternKind.WHITE -> 255
            PatternKind.GRAY -> pattern.level
            PatternKind.GRAY_STEPS -> {
                val band = (y.toLong() * pattern.steps / height).toInt().coerceAtMost(pattern.steps - 1)
                (255.0 * band / (pattern.steps - 1)).roundToInt()
            }
            PatternKind.FRINGE -> {
                val alongX = pattern.directionDeg == 0
                val u = if (alongX) x else y
                val extent = if (alongX) width else height
                val phase = 2.0 * PI * pattern.cycles * u / extent + pattern.phaseShiftRad
                (127.5 + 127.5 * cos(phase)).roundToInt().coerceIn(0, 255)
            }
            PatternKind.MASK -> if (ScreenDot.isLit(pattern.maskPoints, pattern.codeBit, x, y, width, height)) 255 else 0
        }
    }

    /**
     * 渲染为行主序 8 位亮度数组（长度 width*height，行 y 占 [y*width, (y+1)*width)）。
     * 应用端按 1:1 像素写入 Surface；任何重采样都会破坏与该参考输出的一致性。
     */
    fun renderRowMajor(pattern: DiagnosticPattern, width: Int, height: Int): ByteArray {
        require(width > 0 && height > 0) { "尺寸必须为正：${width}x$height" }
        val out = ByteArray(width * height)
        var index = 0
        for (y in 0 until height) {
            for (x in 0 until width) {
                out[index++] = luminanceAt(pattern, x, y, width, height).toByte()
            }
        }
        return out
    }
}
