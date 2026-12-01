package org.mirrorchecker.probe

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.double
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.mirrorchecker.contracts.Contracts
import org.mirrorchecker.contracts.JsonUtil
import org.mirrorchecker.contracts.SessionPackage
import java.io.File
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.floor
import kotlin.math.roundToInt
import kotlin.math.sqrt

/**
 * H05 标定采集配方：不可变、与 PR-04 五帧并存、只用既有 recipe 1.0 字段；
 * 屏幕点像素中心可按规则复算，编码点阵在无实物模拟中可唯一还原，会话包通过两端同一校验。
 * 所有帧均为测试内渲染的合成数据，不代表任何真实设备。
 */
class CalibrationCaptureRecipeTest {
    @get:Rule val directory = TemporaryFolder()

    private val camera = CameraSnapshot(
        cameraId = "1", facing = "front", hardwareLevel = "limited", capabilities = listOf("backward_compatible"),
        sensorOrientationDeg = 270, timestampSource = "REALTIME", physicalIds = emptyList(),
        activeArrayWidthPx = null, activeArrayHeightPx = null, preCorrectionArrayWidthPx = null,
        preCorrectionArrayHeightPx = null, pixelArrayWidthPx = null, pixelArrayHeightPx = null,
        physicalWidthMm = null, physicalHeightMm = null, exposureTimeRangeNs = null, sensitivityRangeIso = null,
        maxFrameDurationNs = null, aeModes = listOf("on"), afModes = listOf("off"), minFocusDistanceDiopters = 0.0,
        yuvSizes = listOf(YuvSize(80, 160)), fpsRanges = listOf(FpsRange(30, 30)), distortionCorrectionAvailable = false,
        videoStabilizationAvailable = false, requestKeys = emptyList(), resultKeys = emptyList(), maxDigitalZoom = null,
    )
    private val stream = StreamCandidate(YuvSize(80, 160), 30, FpsRange(30, 30))
    private val request = TrialRequest("auto", null, null)
    private val manual = TrialRequest("manual", 10_000_000L, 100)
    private val display = DisplaySnapshot(400, 800, 0, "portrait", 60.0)
    private val platform = buildJsonObject {}

    // ------------------------------------------------------------------ 配方内容

    @Test
    fun `配方是 17 帧不可变序列且只用既有 recipe 1_0 字段`() {
        val recipe = CalibrationCaptureRecipe
        assertEquals("calibration-illumination", recipe.recipeId)
        assertEquals(1, recipe.recipeVersion)
        assertEquals(17, recipe.patterns.size)
        assertEquals(
            listOf("cal_black", "cal_white") + CalibrationCaptureRecipe.grayLevels.map { "cal_gray$it" } +
                (0 until 4).map { "cal_mask_b$it" } + listOf("cal_fringe_h8", "cal_fringe_v8"),
            recipe.patterns.map { it.patternId },
        )
        assertEquals(listOf(26, 51, 77, 102, 128, 153, 179, 204, 230), recipe.patterns.filter { it.kind == PatternKind.GRAY }.map { it.level })
        assertEquals(listOf(0, 1, 2, 3), recipe.patterns.filter { it.kind == PatternKind.MASK }.map { it.codeBit })
        assertEquals(listOf(0, 90), recipe.patterns.filter { it.kind == PatternKind.FRINGE }.map { it.directionDeg })

        val json = recipe.toJson("a".repeat(64), request, null)
        val body = JsonObject(json - "recipe_hash")
        assertEquals(JsonUtil.canonicalSha256(body), json["recipe_hash"]!!.jsonPrimitive.content)
        assertEquals(setOf(
            "schema_version", "provenance", "recipe_id", "recipe_version", "patterns", "display", "camera",
            "wait_strategy", "repeats", "quality_gates", "applicable_calibration_id", "applicable_device_config_hash",
            "screen_points", "notes", "recipe_hash",
        ), json.keys)
        // screen_points：规则 + 点表
        val spec = json["screen_points"]!!.jsonObject
        assertEquals("coded-dots-v1", spec["encoding"]!!.jsonPrimitive.content)
        assertEquals(10, spec["points"]!!.jsonArray.size)
        assertEquals(0.012, spec["dot_radius_fraction"]!!.jsonPrimitive.double, 0.0)
        assertEquals(4, spec["min_dot_radius_px"]!!.jsonPrimitive.content.toInt())
        assertEquals(4, spec["code_bits"]!!.jsonPrimitive.content.toInt())
        assertTrue(spec["pixel_rule"]!!.jsonPrimitive.content.contains("floor"))
        val first = spec["points"]!!.jsonArray[0].jsonObject
        assertEquals(setOf("code", "id", "u", "v"), first.keys)
        // 每个 mask 图案只多出 mask{encoding, code_bit}，其余字段与 1.0 一致
        recipe.patterns.forEachIndexed { index, pattern ->
            val item = json["patterns"]!!.jsonArray[index].jsonObject
            assertEquals(index, item["display_order"]!!.jsonPrimitive.content.toInt())
            when (pattern.kind) {
                PatternKind.MASK -> assertEquals(setOf("pattern_id", "kind", "display_order", "mask"), item.keys)
                PatternKind.GRAY -> assertEquals(setOf("pattern_id", "kind", "display_order", "level"), item.keys)
                PatternKind.FRINGE -> assertEquals(setOf("pattern_id", "kind", "display_order", "direction_deg", "frequency_cycles_per_pattern", "phase_shift_rad"), item.keys)
                else -> assertEquals(setOf("pattern_id", "kind", "display_order"), item.keys)
            }
        }
        // 数值只用短小数，避免两端规范 JSON 对科学计数法文本处理不一致
        JsonUtil.canonicalJson(body).let { text -> assertTrue(text, !text.contains("E") && !text.contains("e-")) }
        // 质量门与固定曝光说明
        val gates = json["quality_gates"]!!.jsonObject
        assertEquals("required_for_gray_response", gates["exposure_fixed"]!!.jsonPrimitive.content)
        assertEquals("displayed_screen_points_in_attempt", gates["screen_points"]!!.jsonPrimitive.content)
        assertEquals(JsonPrimitive(false), json["camera"]!!.jsonObject["ae_locked"])
        assertEquals(JsonPrimitive(true), recipe.toJson("a".repeat(64), manual, null)["camera"]!!.jsonObject["ae_locked"])
        assertEquals("固定曝光：manual 10 ms / ISO 100", recipe.exposureNote(manual).substringBefore("（"))
        assertTrue(recipe.exposureNote(request).contains("不支持手动曝光"))
    }

    @Test
    fun `PR04 诊断五帧保持不变且没有标定配方的附加字段`() {
        val patterns = DiagnosticCaptureRecipe.patterns
        assertEquals(
            listOf("diag_black", "diag_white", "diag_gray128", "diag_fringe_h8", "diag_fringe_v8"),
            patterns.map { it.patternId },
        )
        assertEquals(PatternKind.GRAY, patterns[2].kind)
        val json = DiagnosticCaptureRecipe.toJson("a".repeat(64), request, null)
        assertEquals(
            setOf(
                "schema_version", "provenance", "recipe_id", "recipe_version", "patterns", "display", "camera",
                "wait_strategy", "repeats", "quality_gates", "applicable_calibration_id", "applicable_device_config_hash",
                "recipe_hash",
            ),
            json.keys,
        )
        assertEquals("diagnostic-illumination", json["recipe_id"]!!.jsonPrimitive.content)
        assertEquals(setOf("timestamp_match", "stationarity", "saturation"), json["quality_gates"]!!.jsonObject.keys)
        assertNull(DiagnosticCaptureRecipe.attemptExtras(display))
        assertEquals(JsonPrimitive(false), json["camera"]!!.jsonObject["ae_locked"])
    }

    // ------------------------------------------------------------------ 像素中心与编码

    @Test
    fun `像素中心按规则复算且圆点互不重叠并完全落在 Surface 内`() {
        val sizes = listOf(1080 to 1920, 1920 to 1080, 1280 to 800, 800 to 1280, 768 to 1024, 2000 to 1200)
        for ((w, h) in sizes) {
            val radius = ScreenDot.radiusPx(w, h)
            assertEquals(maxOf(4, (0.012 * minOf(w, h)).roundToInt()), radius)
            val shown = CalibrationCaptureRecipe.pointsFor(w, h)
            assertEquals(CalibrationCaptureRecipe.points, shown.map { it.point })
            for (p in shown) {
                // 名义坐标所在像素：floor(u×W)；像素中心与名义坐标相差不到一个像素
                assertEquals(floor(p.point.u * w).toInt(), p.px)
                assertEquals(floor(p.point.v * h).toInt(), p.py)
                assertTrue(abs(p.u - p.point.u) <= 1.0 / w + 1e-12)
                assertTrue(abs(p.v - p.point.v) <= 1.0 / h + 1e-12)
                assertEquals((p.px + 0.5) / w, p.u, 0.0)
                assertEquals((p.py + 0.5) / h, p.v, 0.0)
                // 圆盘完全在 Surface 内
                assertTrue("r=$radius px=${p.px} w=$w", p.px - radius >= 0 && p.px + radius <= w - 1)
                assertTrue("r=$radius py=${p.py} h=$h", p.py - radius >= 0 && p.py + radius <= h - 1)
            }
            // 两两不重叠（留 2 px 间隙）
            for (i in shown.indices) for (j in i + 1 until shown.size) {
                val a = shown[i]
                val b = shown[j]
                val dx = (a.px - b.px).toDouble()
                val dy = (a.py - b.py).toDouble()
                assertTrue("$w×$h ${a.point.id}/${b.point.id}", sqrt(dx * dx + dy * dy) > 2 * radius + 2)
            }
        }
        // 半径很小但仍保证最小 4 px
        assertEquals(4, ScreenDot.radiusPx(50, 50))
        assertEquals(12, ScreenDot.radiusPx(1000, 1000))
    }

    @Test
    fun `编码唯一且每个点在 2 到 3 帧点亮`() {
        val points = CalibrationCaptureRecipe.points
        assertEquals(points.size, points.map { it.code }.toSet().size)
        assertEquals(4, points.maxOf { it.code.length })
        for (bit in 0 until 4) {
            val lit = points.count { it.code[bit] == '1' }
            assertTrue("bit $bit lights $lit", lit in 6..7)
        }
        points.forEach { point ->
            val weight = point.code.count { it == '1' }
            assertTrue("${point.id} ${point.code}", weight in 2..3)
        }
        // 解码按同一位置在 4 帧 mask 的点亮序列逐点进行，故两点码字互补不影响唯一性；
        // 但整幅点亮/熄灭互换（全局反转）不能得到另一组合法码字，否则亮暗不可分。
        val codes = points.map { it.code }.toSet()
        fun flip(code: String) = code.map { if (it == '1') '0' else '1' }.joinToString("")
        assertTrue(points.any { flip(it.code) !in codes })
        assertTrue(codes.map { flip(it) }.toSet() != codes)
        // 每一帧的点亮像素集合与编码一致
        val w = 400
        val h = 800
        for (bit in 0 until 4) {
            val pattern = CalibrationCaptureRecipe.patterns.first { it.kind == PatternKind.MASK && it.codeBit == bit }
            val expectedLit = CalibrationCaptureRecipe.pointsFor(w, h).filter { it.point.code[bit] == '1' }
            expectedLit.forEach { p -> assertEquals(255, PatternRenderer.luminanceAt(pattern, p.px, p.py, w, h)) }
            CalibrationCaptureRecipe.pointsFor(w, h).filter { it.point.code[bit] == '0' }.forEach { p ->
                assertEquals(0, PatternRenderer.luminanceAt(pattern, p.px, p.py, w, h))
            }
        }
    }

    @Test
    fun `点表在多种宽高比下都不关于镜像或旋转对称`() {
        val aspects = listOf(1 to 1, 9 to 16, 9 to 19, 16 to 9, 3 to 4, 10 to 16)
        for ((aw, ah) in aspects) {
            val w = aw * 100
            val h = ah * 50
            val pixels = CalibrationCaptureRecipe.pointsFor(w, h)
            val set = pixels.map { it.px to it.py }.toSet()
            assertEquals(10, set.size)
            // 对 u 取镜像、对 v 取镜像、旋转 180° 后的点集都与原点集不同（按最近像素比较）
            val mirroredU = pixels.map { ScreenDot.pixelFor(1 - it.u - 1.0 / w, it.v, w, h).let { p -> p.first to p.second } }
            assertTrue("$aw:$ah u-mirror", mirroredU.any { it !in set })
            val mirroredV = pixels.map { ScreenDot.pixelFor(it.u, 1 - it.v - 1.0 / h, w, h).let { p -> p.first to p.second } }
            assertTrue("$aw:$ah v-mirror", mirroredV.any { it !in set })
            val rotated = pixels.map { ScreenDot.pixelFor(1 - it.u - 1.0 / w, 1 - it.v - 1.0 / h, w, h).let { p -> p.first to p.second } }
            assertTrue("$aw:$ah rotate", rotated.any { it !in set })
            // 每个点到其他点的距离多元集互异：即使没有编码，点表也没有对称重合
            val rows = pixels.map { a -> pixels.map { b -> hypot((a.px - b.px).toDouble(), (a.py - b.py).toDouble()) }.sorted() }
            assertEquals(rows.size, rows.map { it.map { v -> (v * 100).roundToInt() } }.toSet().size)
        }
    }

    @Test
    fun `圆盘渲染确定且关于像素中心对称`() {
        val pattern = CalibrationCaptureRecipe.patterns.first { it.kind == PatternKind.MASK && it.codeBit == 0 }
        val w = 300
        val h = 500
        val radius = ScreenDot.radiusPx(w, h)
        val a = PatternRenderer.renderRowMajor(pattern, w, h)
        val b = PatternRenderer.renderRowMajor(pattern, w, h)
        assertArrayEquals(a, b)
        var lit = 0
        for (y in 0 until h) for (x in 0 until w) {
            val expected = if (ScreenDot.isLit(CalibrationCaptureRecipe.points, 0, x, y, w, h)) 255 else 0
            assertEquals(expected, a[y * w + x].toInt() and 0xff)
            if (expected == 255) lit++
        }
        // 单个圆盘面积 ≈ π r²，总点亮像素 ≈ 点数 × 圆面积（圆盘互不重叠）
        val discArea = (0 until h).sumOf { y -> (0 until w).count { x -> (x - 10) * (x - 10) + (y - 10) * (y - 10) <= radius * radius } }
        assertEquals(CalibrationCaptureRecipe.points.count { it.code[0] == '1' } * discArea, lit)
        assertEquals((PI * radius * radius).toInt().toFloat().let { true }, abs(lit - CalibrationCaptureRecipe.points.count { it.code[0] == '1' } * PI * radius * radius) < 0.1 * lit)
        // 圆心像素点亮、圆外一格为 0
        for (p in CalibrationCaptureRecipe.pointsFor(w, h).filter { it.point.code[0] == '1' }) {
            assertEquals(255, a[p.py * w + p.px].toInt() and 0xff)
            assertEquals(255, a[p.py * w + p.px + radius].toInt() and 0xff)
            assertEquals(0, a[p.py * w + p.px + radius + 1].toInt() and 0xff)
            assertEquals(0, a[(p.py + radius + 1) * w + p.px].toInt() and 0xff)
        }
    }

    // ------------------------------------------------------------------ 无实物模拟：镜面成像后编码点可唯一还原

    @Test
    fun `模拟镜像透视成像后各屏幕点按编码唯一还原且位置与像素中心一致`() {
        val w = 400
        val h = 800
        val cw = 200
        val ch = 400
        // 屏幕 → 相机：u 方向镜像（镜面翻转手性）、v 不翻转，缩小 0.5，再加轻微透视
        val m = doubleArrayOf(-0.5, 0.0, 200.0, 0.0, 0.5, 0.0, 2.0e-4, -1.0e-4, 1.0)
        fun project(mx: DoubleArray, x: Double, y: Double): Pair<Double, Double> {
            val s = mx[6] * x + mx[7] * y + mx[8]
            return (mx[0] * x + mx[1] * y + mx[2]) / s to (mx[3] * x + mx[4] * y + mx[5]) / s
        }
        val inverse = invert(m)
        val screenPoints = CalibrationCaptureRecipe.pointsFor(w, h)

        val clusters = ArrayList<MutableList<Pair<Int, Pair<Double, Double>>>>() // (bit, centroid)
        for (bit in 0 until 4) {
            val pattern = CalibrationCaptureRecipe.patterns.first { it.kind == PatternKind.MASK && it.codeBit == bit }
            val screen = PatternRenderer.renderRowMajor(pattern, w, h)
            val frame = ByteArray(cw * ch)
            for (cy in 0 until ch) for (cx in 0 until cw) {
                val (sx, sy) = project(inverse, cx + 0.5, cy + 0.5)
                val ix = (sx - 0.5).roundToInt()
                val iy = (sy - 0.5).roundToInt()
                frame[cy * cw + cx] = if (ix in 0 until w && iy in 0 until h) screen[iy * w + ix] else 0
            }
            // 连通域质心
            val visited = BooleanArray(cw * ch)
            for (start in 0 until cw * ch) {
                if (visited[start] || frame[start].toInt() and 0xff < 128) continue
                val stack = ArrayDeque<Int>()
                stack.add(start)
                visited[start] = true
                var sumX = 0.0
                var sumY = 0.0
                var count = 0
                while (stack.isNotEmpty()) {
                    val p = stack.removeLast()
                    val x = p % cw
                    val y = p / cw
                    sumX += x + 0.5
                    sumY += y + 0.5
                    count++
                    for (dy in -1..1) for (dx in -1..1) {
                        val nx = x + dx
                        val ny = y + dy
                        if (nx !in 0 until cw || ny !in 0 until ch) continue
                        val np = ny * cw + nx
                        if (!visited[np] && frame[np].toInt() and 0xff >= 128) {
                            visited[np] = true
                            stack.add(np)
                        }
                    }
                }
                if (count < 3) continue
                val centroid = sumX / count to sumY / count
                val cluster = clusters.firstOrNull { c -> c.any { (_, q) -> hypot(q.first - centroid.first, q.second - centroid.second) <= 3.0 } }
                if (cluster == null) clusters.add(mutableListOf(bit to centroid)) else cluster.add(bit to centroid)
            }
        }
        // 每个聚类在且仅在其码字为 1 的帧出现；码字唯一对应
        val codesByBits = CalibrationCaptureRecipe.points.associateBy { it.code }
        val recovered = HashMap<String, Pair<Double, Double>>()
        for (cluster in clusters) {
            val bits = cluster.map { it.first }.toSet()
            val candidates = CalibrationCaptureRecipe.points.filter { p -> (0 until 4).filter { p.code[it] == '1' }.toSet() == bits }
            assertEquals("bits=$bits candidates=${candidates.map { it.id }}", 1, candidates.size)
            val code = candidates.single().code
            assertNull("重复还原 ${code}", recovered[code])
            recovered[code] = cluster.map { it.second }.let { pts -> pts.map { it.first }.average() to pts.map { it.second }.average() }
        }
        assertEquals(codesByBits.keys, recovered.keys)
        // 还原位置 = 像素中心经同一成像映射（±1.5 px：透视使小圆盘略变形）
        for (p in screenPoints) {
            val (ex, ey) = project(m, p.px + 0.5, p.py + 0.5)
            val (ax, ay) = recovered.getValue(p.point.code)
            assertTrue("${p.point.id}: expected $ex,$ey got $ax,$ay", hypot(ax - ex, ay - ey) <= 1.5)
        }
        // 对照：若只用单帧（bit 0），亮起的 6 个点无法与档案点唯一对应
        val bit0 = clusters.filter { c -> c.any { it.first == 0 } }
        assertEquals(CalibrationCaptureRecipe.points.count { it.code[0] == '1' }, bit0.size)
    }

    // ------------------------------------------------------------------ 会话包：两端同一校验

    @Test
    fun `标定配方会话记录实际屏幕像素点并通过契约校验`() {
        val sessions = DiagnosticSessionStore(directory.newFolder())
        val saved = captureCalibration(sessions).publish()
        val archive = directory.newFile()
        archive.outputStream().use { sessions.writeZip(saved, it) }
        val parsed = SessionPackage.open(archive)
        assertEquals("diagnostic", parsed.supportStatus)
        assertEquals(17, parsed.totalFrames)
        val recipe = Json.parseToJsonElement(readEntry(archive) { it == "recipe.json" }).jsonObject
        assertEquals("calibration-illumination", recipe["recipe_id"]!!.jsonPrimitive.content)
        assertEquals(JsonNull, recipe["applicable_calibration_id"])
        val attemptText = readEntry(archive) { it.endsWith("/attempt.json") }
        val attempt = Json.parseToJsonElement(attemptText).jsonObject
        assertEquals(
            CalibrationCaptureRecipe.patterns.map { it.patternId },
            attempt["frames"]!!.jsonArray.map { it.jsonObject["pattern_id"]!!.jsonPrimitive.content },
        )
        assertFalse(hasEntry(archive, "calibration/index.json"))

        val dir = File("build/tmp/pc-crosscheck").apply { mkdirs() }
        val dump = File(dir, "calibration-session.zip")
        dump.outputStream().use { sessions.writeZip(saved, it) }
        assertTrue(readEntry(archive) { it == "session.json" }.isNotEmpty())

        val shown = attempt["displayed_screen_points"]!!.jsonObject
        assertEquals(400, shown["surface_width_px"]!!.jsonPrimitive.content.toInt())
        assertEquals(800, shown["surface_height_px"]!!.jsonPrimitive.content.toInt())
        assertEquals(ScreenDot.radiusPx(400, 800), shown["dot_radius_px"]!!.jsonPrimitive.content.toInt())
        val recorded = shown["points"]!!.jsonArray.map { it.jsonObject }
        assertEquals(CalibrationCaptureRecipe.points.map { it.id }, recorded.map { it["id"]!!.jsonPrimitive.content })
        // 与配方规则独立复算一致（PC 侧只凭 device.json 尺寸与 recipe.json 规则）
        for (p in CalibrationCaptureRecipe.pointsFor(400, 800)) {
            val r = recorded.first { it["id"]!!.jsonPrimitive.content == p.point.id }
            assertEquals(p.px, r["px"]!!.jsonPrimitive.content.toInt())
            assertEquals(p.py, r["py"]!!.jsonPrimitive.content.toInt())
            assertEquals(floor(p.point.u * 400).toInt(), r["px"]!!.jsonPrimitive.content.toInt())
            assertEquals(floor(p.point.v * 800).toInt(), r["py"]!!.jsonPrimitive.content.toInt())
        }
        // 灰阶帧按固定曝光口径记录（本测试相机为 auto：exposure_time_ns 为 null 仅诊断会话允许）
        val grays = attempt["frames"]!!.jsonArray.map { it.jsonObject }.filter { it["pattern_id"]!!.jsonPrimitive.content.startsWith("cal_gray") }
        assertEquals(9, grays.size)
    }

    @Test
    fun `标定配方会话即使配置不匹配也在 begin 阶段报告且不写入任何帧`() {
        val root = directory.newFolder()
        val sessions = DiagnosticSessionStore(root)
        val profile = CalibrationProfileArchive.read(
            java.io.ByteArrayInputStream(zipOf(indexOf(hash = "b".repeat(64)), "camera_intrinsics.json" to "{}".toByteArray())),
        )
        val error = try {
            captureCalibration(sessions, calibration = profile)
            null
        } catch (e: IllegalStateException) {
            e
        }
        assertNotNull(error)
        assertTrue(error!!.message!!.contains("标定/配置不匹配"))
        assertTrue(root.listFiles().orEmpty().isEmpty())
    }

    // ------------------------------------------------------------------ 辅助

    private fun hypot(a: Double, b: Double) = sqrt(a * a + b * b)

    /** 3×3 矩阵逆（伴随矩阵法）。 */
    private fun invert(m: DoubleArray): DoubleArray {
        val (a, b, c) = listOf(m[0], m[1], m[2])
        val (d, e, f) = listOf(m[3], m[4], m[5])
        val (g, h, i) = listOf(m[6], m[7], m[8])
        val det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
        return doubleArrayOf(
            (e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det,
            (f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det,
            (d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det,
        )
    }

    private fun indexOf(hash: String): ByteArray = JsonUtil.canonicalJson(buildJsonObject {
        put("schema_version", "1.0.0")
        put("provenance", "device")
        put("calibration_id", "cal-other-0001")
        put("created_utc", "2026-11-01T00:00:00Z")
        put("items", buildJsonArray {
            add(buildJsonObject { put("kind", "camera_intrinsics"); put("status", "preliminary"); put("file", "camera_intrinsics.json") })
        })
        put("applicable_conditions", buildJsonObject { put("device_config_hash", hash) })
    }).encodeToByteArray()

    private fun zipOf(index: ByteArray, vararg entries: Pair<String, ByteArray>): ByteArray {
        val out = java.io.ByteArrayOutputStream()
        CalibrationProfileArchive.write(index, entries.toList(), out)
        return out.toByteArray()
    }

    private fun readEntry(zip: File, pick: (String) -> Boolean): String {
        java.util.zip.ZipFile(zip).use { z ->
            val name = z.entries().asSequence().map { it.name }.first(pick)
            return z.getInputStream(z.getEntry(name)).reader().readText()
        }
    }

    private fun hasEntry(zip: File, name: String): Boolean = java.util.zip.ZipFile(zip).use { it.getEntry(name) != null }

    /** 渲染屏幕图案（400×800），经「镜像 + 缩小」成像到 80×160 相机帧，按标定配方写入会话。 */
    private fun captureCalibration(
        store: DiagnosticSessionStore,
        calibration: CalibrationProfile? = null,
        request: TrialRequest = this.request,
        captureResult: (Int) -> JsonObject = { JsonObject(emptyMap()) },
    ): DiagnosticSessionStore.Attempt {
        val attempt = store.begin(
            "test-device", "test-model", camera, stream, request, display, platform, calibration,
            CaptureNotes("tester", emptyList()), CalibrationCaptureRecipe,
        )
        for ((index, pattern) in CalibrationCaptureRecipe.patterns.withIndex()) {
            val posted = 1L + index * 1_000_000_000L
            val frame = render(pattern)
            attempt.append(
                pattern, posted, posted + 300_000_000L,
                DiagnosticFrame(
                    CapturePixels(posted + 500_000_000L, 80, 160, frame),
                    CaptureMetadata(posted + 500_000_000L, 10_000_000L, captureResult(index)),
                ),
            )
        }
        attempt.prepare()
        return attempt
    }

    /** 屏幕 400×800 → 相机 80×160：u 镜像、v 不翻转、缩小 5 倍（最近邻）。 */
    private fun render(pattern: DiagnosticPattern): ByteArray {
        val w = 400
        val h = 800
        val cw = 80
        val ch = 160
        val screen = PatternRenderer.renderRowMajor(pattern, w, h)
        val frame = ByteArray(cw * ch)
        for (cy in 0 until ch) for (cx in 0 until cw) {
            val sx = ((cw - 1 - cx) * 5 + 2).coerceIn(0, w - 1)
            val sy = (cy * 5 + 2).coerceIn(0, h - 1)
            frame[cy * cw + cx] = screen[sy * w + sx]
        }
        return frame
    }
}
