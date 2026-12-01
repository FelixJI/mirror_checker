package org.mirrorchecker.probe

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.mirrorchecker.contracts.JsonUtil

/**
 * H05 标定采集配方（不可变，recipe_id=calibration-illumination，version=1）。
 *
 * 与 PR-04 诊断五帧（[DiagnosticCaptureRecipe]）并存，常规诊断屏仍用五帧；本配方只在标定引导采集时使用。
 * 只用既有 recipe 1.0 字段表达，经同一 Kotlin/Python 校验器：
 * - black、white、9 级均匀灰（26…230）：固定曝光下供 PC 估计灰阶响应与黑白场；
 * - mask ×4：黑底上点亮编码位为 1 的屏幕点（时间编码 + 空间不对称），使屏幕点 ↔ 相机像素可唯一对应；
 * - fringe_h/fringe_v（8 周期）：供 PC 做聚焦与混帧检查。
 *
 * 屏幕点几何（真实 Surface 像素中心 ↔ 归一化坐标）写在 recipe.json 的 screen_points 中（规则见 [ScreenDot]），
 * 采集时的实际像素中心写入 attempt.json 的 displayed_screen_points；PC 用 device.json 的 Surface 尺寸即可复算，
 * 无实物时按同一规则模拟。
 */
object CalibrationCaptureRecipe : SessionRecipe("calibration-illumination", 1) {
    const val NOTE =
        "H05 标定采集：黑/白/9 级均匀灰用于固定曝光下的灰阶响应；4 帧 mask 为编码点阵（每帧点亮 code[code_bit]=='1' 的点），" +
            "屏幕点名义坐标见 screen_points.points，像素中心规则见 pixel_rule；fringe_h/fringe_v 为 8 周期条纹，供聚焦与混帧检查。" +
            "灰阶响应仅在逐帧 exposure_time_ns 相同时有效。"

    /** 9 级均匀灰（0..255，不含黑白端点；黑白由独立图案给出）。 */
    val grayLevels: List<Int> = listOf(26, 51, 77, 102, 128, 153, 179, 204, 230)

    /** 编码位数 = mask 帧数。 */
    const val CODE_BITS = 4

    /**
     * 不对称屏幕点表：手工给定、位于 [0.08, 0.92]² 内，u/v 不关于 0.5 对称；
     * 编码重量 2–3（每点在 2 或 3 帧点亮，没有全暗或全亮的点），码字唯一。
     */
    val points: List<ScreenPoint> = listOf(
        ScreenPoint("p01", 0.10, 0.10, "1100"),
        ScreenPoint("p02", 0.90, 0.14, "1010"),
        ScreenPoint("p03", 0.14, 0.88, "1001"),
        ScreenPoint("p04", 0.86, 0.84, "0110"),
        ScreenPoint("p05", 0.30, 0.24, "0101"),
        ScreenPoint("p06", 0.66, 0.60, "0011"),
        ScreenPoint("p07", 0.52, 0.82, "1110"),
        ScreenPoint("p08", 0.24, 0.48, "1101"),
        ScreenPoint("p09", 0.78, 0.34, "1011"),
        ScreenPoint("p10", 0.42, 0.70, "0111"),
    )

    override val patterns: List<DiagnosticPattern> = buildList {
        add(DiagnosticPattern("cal_black", PatternKind.BLACK))
        add(DiagnosticPattern("cal_white", PatternKind.WHITE))
        grayLevels.forEach { add(DiagnosticPattern("cal_gray$it", PatternKind.GRAY, level = it)) }
        repeat(CODE_BITS) { bit -> add(DiagnosticPattern("cal_mask_b$bit", PatternKind.MASK, codeBit = bit, maskPoints = points)) }
        add(DiagnosticPattern("cal_fringe_h8", PatternKind.FRINGE, directionDeg = 0, cycles = FRINGE_CYCLES))
        add(DiagnosticPattern("cal_fringe_v8", PatternKind.FRINGE, directionDeg = 90, cycles = FRINGE_CYCLES))
    }

    const val FRINGE_CYCLES = 8

    /** 采集时实际点亮的屏幕点：像素 (px, py)、像素中心的归一化坐标。 */
    data class DisplayedPoint(val point: ScreenPoint, val px: Int, val py: Int, val u: Double, val v: Double)

    /** 按实际 Surface 尺寸求各点的像素中心（与 ScreenDot 规则一致；PC 复算同一公式）。 */
    fun pointsFor(width: Int, height: Int): List<DisplayedPoint> = points.map { point ->
        val (px, py) = ScreenDot.pixelFor(point, width, height)
        DisplayedPoint(point, px, py, ScreenDot.centerU(px, width), ScreenDot.centerV(py, height))
    }

    /** attempt.json 附加记录：displayed_screen_points。 */
    fun displayedScreenPoints(width: Int, height: Int): JsonObject = buildJsonObject {
        put("encoding", ScreenDot.ENCODING)
        put("surface_width_px", width)
        put("surface_height_px", height)
        put("dot_radius_px", ScreenDot.radiusPx(width, height))
        put("points", buildJsonArray {
            pointsFor(width, height).forEach { dp ->
                add(buildJsonObject {
                    put("id", dp.point.id)
                    put("code", dp.point.code)
                    put("px", dp.px)
                    put("py", dp.py)
                    put("u", dp.u)
                    put("v", dp.v)
                })
            }
        })
    }

    override fun attemptExtras(display: DisplaySnapshot): JsonObject? =
        displayedScreenPoints(display.surfaceWidthPx, display.surfaceHeightPx)

    /** recipe.json 的 screen_points：规则、编码与本配方的点表。 */
    fun screenPointsSpec(): JsonObject = buildJsonObject {
        put("encoding", ScreenDot.ENCODING)
        put("frame", "显示 Surface 归一化坐标：原点在 Surface 左上角，u 向右、v 向下；尺寸取 device.json display.surface_width_px/height_px")
        put("pixel_rule", "px = floor(u × surface_width_px)，py = floor(v × surface_height_px)；像素中心 = ((px + 0.5) / surface_width_px, (py + 0.5) / surface_height_px)")
        put("dot_rule", "黑底；以像素 (px, py) 为圆心、半径 r 的实心圆：(x - px)² + (y - py)² ≤ r² 的像素为 255。" +
            "r = max(min_dot_radius_px, round(dot_radius_fraction × min(surface_width_px, surface_height_px)))；圆盘关于像素中心对称，质心即像素中心")
        put("dot_radius_fraction", ScreenDot.DOT_RADIUS_FRACTION)
        put("min_dot_radius_px", ScreenDot.MIN_DOT_RADIUS_PX)
        put("code_bits", CODE_BITS)
        put("code_rule", "第 j 个 mask 图案（mask.code_bit = j）点亮 code[j] == '1' 的点；码字唯一，重量 2–3；点表空间不对称，故点 ↔ 码字 ↔ 像素中心一一对应")
        put("points", buildJsonArray {
            points.forEach { p ->
                add(buildJsonObject {
                    put("id", p.id)
                    put("u", p.u)
                    put("v", p.v)
                    put("code", p.code)
                })
            }
        })
    }

    override fun extrasJson(): Map<String, JsonElement> = mapOf(
        "screen_points" to screenPointsSpec(),
        "notes" to JsonPrimitive(NOTE),
    )

    override fun qualityGatesJson(): JsonObject = buildJsonObject {
        put("timestamp_match", "exact")
        put("stationarity", "operator_fixed_mount")
        put("saturation", "record_y_endpoints")
        put("exposure_fixed", "required_for_gray_response")
        put("screen_points", "displayed_screen_points_in_attempt")
    }

    /** 标定配方下 ae_locked 按实际请求模式记录（manual/ae_lock 视为锁定；auto 表示设备不支持固定曝光）。 */
    override fun cameraJson(request: TrialRequest): JsonObject =
        JsonObject(super.cameraJson(request) + ("ae_locked" to JsonPrimitive(request.mode != "auto")))

    /** 人工提示：固定曝光能力与灰阶参考的限制。 */
    fun exposureNote(request: TrialRequest): String = if (request.mode == "manual") {
        "固定曝光：manual ${request.requestedExposureTimeNs?.div(1_000_000)} ms / ISO ${request.requestedSensitivityIso}（以相机范围夹紧），灰阶响应可用于 PC 估计"
    } else {
        "本机相机不支持手动曝光（${request.mode}）：逐帧曝光可能变化，灰阶仅作参考，PC 按逐帧 exposure_time_ns 核对；编码点与条纹不受影响"
    }

    /** 规范 JSON 的 SHA-256（recipe_hash），供测试与 PC 复算对照。 */
    fun hashOf(body: JsonObject): String = JsonUtil.canonicalSha256(body)
}
