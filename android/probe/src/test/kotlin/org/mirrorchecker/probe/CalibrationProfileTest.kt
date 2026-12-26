package org.mirrorchecker.probe

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.mirrorchecker.contracts.ContractException
import org.mirrorchecker.contracts.JsonUtil
import org.mirrorchecker.contracts.SessionPackage
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.UUID
import java.util.concurrent.Callable
import java.util.concurrent.Executors
import java.util.zip.ZipEntry
import java.util.zip.ZipFile
import java.util.zip.ZipOutputStream

private const val ID = "cal-test-0001"

/**
 * PR-06：档案离线导入、配置匹配、持久化与会话绑定；observed_camera 用 PC `observed_camera_conditions()` 的真实输出形状，
 * source_device 用源会话 device.json 实际导出的字段（device_id/model/android.version_release/sdk_int）。
 * 样例全部在测试内构造；标注 device/preliminary 只为覆盖契约分支，不代表任何真实设备标定。
 */
class CalibrationProfileTest {
    @get:Rule val directory = TemporaryFolder()

    private val camera = CameraSnapshot(
        cameraId = "1", facing = "front", hardwareLevel = "limited", capabilities = listOf("backward_compatible"),
        sensorOrientationDeg = 270, timestampSource = "REALTIME", physicalIds = emptyList(),
        activeArrayWidthPx = null, activeArrayHeightPx = null, preCorrectionArrayWidthPx = null,
        preCorrectionArrayHeightPx = null, pixelArrayWidthPx = null, pixelArrayHeightPx = null,
        physicalWidthMm = null, physicalHeightMm = null, exposureTimeRangeNs = null, sensitivityRangeIso = null,
        maxFrameDurationNs = null, aeModes = listOf("on"), afModes = listOf("off"), minFocusDistanceDiopters = 0.0,
        yuvSizes = listOf(YuvSize(2, 2)), fpsRanges = listOf(FpsRange(30, 30)), distortionCorrectionAvailable = false,
        videoStabilizationAvailable = false, requestKeys = emptyList(), resultKeys = emptyList(), maxDigitalZoom = null,
    )
    private val stream = StreamCandidate(YuvSize(2, 2), 30, FpsRange(30, 30))
    private val request = TrialRequest("auto", null, null)
    private val display = DisplaySnapshot(100, 200, 0, "portrait", 60.0)
    private val platform = buildJsonObject { put("version_release", "13"); put("sdk_int", 33) }
    private val raw = byteArrayOf(1, 2, 3, -1)

    /** 与采集完全相同的设备配置计算（重用原有口径，不另造 hash）。 */
    private val configHash: String = DiagnosticSessionStore.deviceConfig(camera, request, stream, display).second

    private val deviceId = "android:0123456789abcdef"
    private val model = "test-model"

    // ------------------------------------------------------------------ 构造样例（PC 产物形状）

    private fun canonical(obj: JsonObject) = JsonUtil.canonicalJson(obj).encodeToByteArray()

    /** 条目体：与 PC `calibrate` 产物相同的头部字段（schema_version/kind/status/provenance/device_config_hash/calibration_id/...）。 */
    private fun entryBody(
        kind: String,
        status: String = "preliminary",
        provenance: String = "device",
        id: String = ID,
        hash: String = configHash,
        schema: String = "1.0.0",
        withHeader: Boolean = true,
    ): ByteArray = canonical(buildJsonObject {
        put("schema_version", schema)
        if (withHeader) {
            put("kind", kind)
            put("status", status)
            put("provenance", provenance)
            put("device_config_hash", hash)
            put("calibration_id", id)
        }
        put("note", "测试构造：$kind")
    })

    private fun index(
        entries: List<Pair<String, ByteArray>>,
        id: String = ID,
        hash: String = configHash,
        provenance: String = "device",
        schemaVersion: String = "1.0.0",
        observed: JsonElement? = null,
        sourceDevice: JsonElement? = null,
        itemOverrides: List<JsonObject>? = null,
    ): ByteArray = canonical(buildJsonObject {
        put("schema_version", schemaVersion)
        put("provenance", provenance)
        put("calibration_id", id)
        put("created_utc", "2026-11-01T00:00:00Z")
        put("items", buildJsonArray {
            entries.forEachIndexed { i, (name, bytes) ->
                val kind = name.removeSuffix(".json")
                if (itemOverrides != null && i < itemOverrides.size) add(itemOverrides[i]) else add(buildJsonObject {
                    put("kind", kind)
                    put("status", "preliminary")
                    put("file", name)
                })
            }
        })
        put("applicable_conditions", buildJsonObject {
            put("device_config_hash", hash)
            put("missing_kinds", buildJsonArray { })
            put("quantitative_ready", false)
            observed?.let { put("observed_camera", it) }
            sourceDevice?.let { put("source_device", it) }
            put("notes", "测试构造")
        })
    })

    private fun zip(index: ByteArray, vararg entries: Pair<String, ByteArray>, extra: List<Pair<String, ByteArray>> = emptyList(), directory: Boolean = false): ByteArray {
        val out = ByteArrayOutputStream()
        ZipOutputStream(out).use { zip ->
            zip.putNextEntry(ZipEntry("index.json"))
            zip.write(index)
            zip.closeEntry()
            entries.forEach { (name, bytes) ->
                zip.putNextEntry(ZipEntry(name))
                zip.write(bytes)
                zip.closeEntry()
            }
            if (directory) {
                zip.putNextEntry(ZipEntry("calibration/"))
                zip.closeEntry()
            }
            extra.forEach { (name, bytes) ->
                zip.putNextEntry(ZipEntry(name))
                zip.write(bytes)
                zip.closeEntry()
            }
        }
        return out.toByteArray()
    }

    /** PC `observed_camera_conditions()` 的真实形状：fixed 字段带 value；diagnostic_review 字段 value=null 并附 reason/统计。 */
    private fun observed(
        focus: JsonElement? = null,
        distortion: JsonElement? = null,
        crop: JsonElement? = null,
        frames: Int = 17,
        missing: Map<String, Int> = emptyMap(),
    ): JsonObject {
        fun review(name: String): JsonObject = buildJsonObject {
            put("status", "diagnostic_review")
            put("value", JsonNull)
            put("reason", "全部 $frames 帧的 capture_result 都没有 $name（相机未上报或采集端未写入）")
            put("missing_frames", frames)
            put("distinct_values", 0)
            put("observed_distinct_values", buildJsonArray { })
        }
        val values = linkedMapOf(
            "focus_distance_diopters" to focus,
            "distortion_correction_mode" to distortion,
            "crop_region_px" to crop,
        )
        val fields = buildJsonObject {
            values.forEach { (name, value) ->
                put(name, if (value == null) review(name) else buildJsonObject { put("status", "fixed"); put("value", value) })
            }
        }
        val fixed = values.filterValues { it != null }.keys.toList()
        val reviewList = values.filterValues { it == null }.keys.toList()
        return buildJsonObject {
            put("source", "attempt.frames[*].capture_result（逐帧 CaptureResult 实际值，device_config_hash 不覆盖）")
            put("frames_checked", frames)
            put("fields", fields)
            put("fixed", buildJsonArray { fixed.sorted().forEach { add(JsonPrimitive(it)) } })
            put("diagnostic_review", buildJsonArray { reviewList.sorted().forEach { add(JsonPrimitive(it)) } })
            put("status", if (reviewList.isEmpty()) "fixed" else "diagnostic_review")
            put(
                "note",
                if (reviewList.isEmpty()) "焦点/裁切/畸变校正已记为固定条件，条件改变后须重新验证"
                else "焦点/裁切/畸变校正未全部建立固定条件：diagnostic_review 字段待复核，不得视为已匹配；几何条目与灰度响应只在三者固定的采集条件下有效",
            )
        }
    }

    private val fixedFocus = JsonPrimitive(2.0)
    private val fixedMode = JsonPrimitive(2)
    private val fixedCrop = buildJsonObject { put("left", 0); put("top", 0); put("width", 4000); put("height", 3000) }

    /** 帧的 capture_result（与采集端写入的同名字段）。 */
    private fun result(
        focus: Double? = 2.0,
        mode: Int? = 2,
        crop: JsonObject? = fixedCrop,
    ): JsonObject = buildJsonObject {
        focus?.let { put("focus_distance_diopters", it) }
        mode?.let { put("distortion_correction_mode", it) }
        crop?.let { put("crop_region_px", it) }
    }

    /** 源会话 device.json 实际导出的设备标识（PC 原样复制到 applicable_conditions.source_device）。 */
    private fun sourceDevice(
        id: String? = deviceId,
        model: String? = this@CalibrationProfileTest.model,
        release: String? = "13",
        sdkInt: Int? = 33,
        fingerprint: String? = null,
        operator: String? = "pc-owner",
        extra: JsonObject = buildJsonObject {},
    ): JsonObject = buildJsonObject {
        id?.let { put("device_id", it) }
        model?.let { put("model", it) }
        put("android", buildJsonObject {
            release?.let { put("version_release", it) }
            sdkInt?.let { put("sdk_int", it) }
        })
        fingerprint?.let { put("build_fingerprint", it) }
        operator?.let { put("operator", it) }
        extra.forEach { (k, v) -> put(k, v) }
    }

    /** 两条件目档案（screen_mapping + gray_response），可带 observed_camera / source_device。 */
    private fun profileZip(
        observed: JsonElement? = null,
        sourceDevice: JsonElement? = null,
        id: String = ID,
        hash: String = configHash,
        entryOverride: Pair<String, ByteArray>? = null,
    ): ByteArray {
        val a = "screen_mapping.json" to entryBody("screen_mapping", id = id, hash = hash)
        val b = "gray_response.json" to entryBody("gray_response", id = id, hash = hash)
        val entries = if (entryOverride == null) listOf(a, b) else listOf(a, entryOverride)
        // index 经规范 JSON 排序对象键，fields 顺序随之变化；PC 与 Android 均按 fields 顺序逐项比较 fixed/diagnostic_review 列表，
        // 故列表同样按排序后的名字给出（真实 PC 产物 fields 与列表同序，两端读取原文件一致）。
        return zip(index(entries, id = id, hash = hash, observed = observed, sourceDevice = sourceDevice), a, entries[1])
    }

    private fun read(bytes: ByteArray) = CalibrationProfileArchive.read(ByteArrayInputStream(bytes))

    // 两个入口共用同一份合成分析。四个每像素数值手算，避免用待测公式生成期望值。
    private val analyses by lazy { Json.parseToJsonElement(File("../testdata/pc-analysis.json").readText()).jsonObject }

    // device/preliminary 仅为导入测试替身。
    private fun pcZip(
        geometry: List<String> = emptyList(),
        edit: (String, JsonObject) -> JsonObject = { _, body -> body },
    ): ByteArray {
        fun json(bytes: ByteArray) = Json.parseToJsonElement(bytes.decodeToString()).jsonObject
        val analyzed = listOf("screen_mapping", "gray_response", "display_exposure_timing")
        val entries = (analyzed + geometry).map { kind ->
            val body = buildJsonObject {
                json(entryBody(kind)).forEach { (key, value) -> put(key, value) }
                put("operator", if (kind in analyzed) "测试记录人" else "几何工具")
                put("source", buildJsonObject {
                    put("generator", if (kind in analyzed) "mirror_cli calibrate (PR-06)" else "external")
                    put("session_id", if (kind in analyzed) "source-test" else "independent")
                })
                if (kind in analyzed) {
                    put("created_utc", "2026-11-01T00:00:00Z")
                    put("qualification", buildJsonObject { put("validated", false) })
                }
                analyses[kind]?.jsonObject?.forEach { (key, value) -> put(key, value) }
            }
            "$kind.json" to canonical(edit(kind, body))
        }
        val doc = json(index(entries))
        val missing = listOf("screen_extrinsics", "camera_intrinsics") - geometry.toSet()
        val conditions = doc.getValue("applicable_conditions").jsonObject +
            ("missing_kinds" to buildJsonArray { missing.forEach { add(JsonPrimitive(it)) } })
        val updated = JsonObject(doc + ("applicable_conditions" to edit("conditions", JsonObject(conditions))))
        return zip(canonical(edit("index", updated)), *entries.toTypedArray())
    }

    private fun rejectPc(kind: String, field: String, edit: (JsonObject) -> JsonObject) {
        val bytes = pcZip { name, body -> if (name == kind) edit(body) else body }
        val error = assertThrows(ContractException::class.java) { read(bytes) }
        val file = if (kind == "conditions") "index.json" else "$kind.json"
        assertTrue(error.message, error.message!!.contains(file) && error.message!!.contains(field))
    }

    @Test
    fun `PC 档缺项须与实际条目一致且不可声明定量资格`() {
        val a = JsonPrimitive("camera_intrinsics")
        val b = JsonPrimitive("screen_extrinsics")
        for (wrong in listOf(
            JsonArray(emptyList()), JsonArray(listOf(a, a)), JsonArray(listOf(a, b, b)),
            JsonArray(listOf(a, b, JsonPrimitive("screen_mapping"))), JsonArray(listOf(a, JsonNull)), a, JsonNull,
        )) {
            rejectPc("conditions", "missing_kinds") { JsonObject(it + ("missing_kinds" to wrong)) }
        }
        for (key in listOf("missing_kinds", "quantitative_ready")) rejectPc("conditions", key) { JsonObject(it - key) }
        for (wrong in listOf(JsonPrimitive(true), JsonPrimitive("false"), JsonPrimitive(0), JsonNull)) {
            rejectPc("conditions", "quantitative_ready") { JsonObject(it + ("quantitative_ready" to wrong)) }
        }
    }

    @Test
    fun `PC 档允许独立几何和乱序缺项，选用前可核对来源和实际缺口`() {
        val intrinsics = "camera_intrinsics"
        val extrinsics = "screen_extrinsics"
        val both = listOf(intrinsics, extrinsics)
        for (geometry in listOf(emptyList(), listOf(intrinsics), listOf(extrinsics), both)) {
            val profile = read(pcZip(geometry))
            assertEquals(both.toSet() - geometry.toSet(), profile.evidence.missingKinds)
            val note = profile.evidenceNote()
            for (part in listOf("source-test", "测试记录人", "仅诊断", "复核") + (both - geometry.toSet())) {
                assertTrue(note, note.contains(part))
            }
            if (geometry == both) assertTrue(note.contains("缺项为无"))
        }
        // 旧式结构的 missing_kinds=[] 不可靠，仍按登记条目计算，不推断其分析来源或展示未核对的拟合。
        val oldGray = Json.parseToJsonElement(entryBody("gray_response").decodeToString()).jsonObject
        val fit = buildJsonObject { put("gamma", 2.345) }
        val old = read(profileZip(entryOverride = "gray_response.json" to canonical(JsonObject(oldGray + ("gamma_fit" to fit)))))
        assertFalse((old.summary() + old.evidenceNote()).contains("2.345"))
        assertEquals(setOf(intrinsics, extrinsics, "display_exposure_timing"), old.evidence.missingKinds)
        assertTrue(old.evidenceNote().contains("来源会话未知"))
        assertTrue(old.evidenceNote().contains("display_exposure_timing"))
    }

    @Test
    fun `PC 档的极简旧索引可以缺两项声明，仍核对三项正文`() {
        fun minimal(corrupt: Boolean) = pcZip { name, body ->
            when {
                name == "conditions" -> JsonObject(body.filterKeys { it == "device_config_hash" })
                corrupt && name == "gray_response" -> JsonObject(body - "source")
                else -> body
            }
        }
        val old = read(minimal(false))
        assertTrue(old.evidenceNote().contains("旧索引未声明"))
        assertTrue(old.evidenceNote().contains("camera_intrinsics"))
        assertTrue(old.evidenceNote().contains("source-test"))
        val error = assertThrows(ContractException::class.java) { read(minimal(true)) }
        assertTrue(error.message!!.contains("source.generator"))
        rejectPc("conditions", "quantitative_ready") {
            JsonObject(it - "missing_kinds" - "quantitative_ready" + ("source_device" to sourceDevice()))
        }
    }

    @Test
    fun `PC 档三份分析须来自同一会话并有完整声明`() {
        for (field in listOf("schema_version", "kind", "status", "provenance", "calibration_id", "device_config_hash",
            "created_utc", "operator", "qualification", "source", "usable_for_quantitative_phase")) {
            rejectPc("gray_response", field) { JsonObject(it - field) }
        }
        for ((key, value) in listOf("generator" to "other", "session_id" to "other", "session_id" to " ")) {
            rejectPc("gray_response", "source.$key") {
                val source = it.getValue("source").jsonObject + (key to JsonPrimitive(value))
                JsonObject(it + ("source" to JsonObject(source)))
            }
        }
        for (key in listOf("created_utc", "operator")) {
            rejectPc("screen_mapping", key) { JsonObject(it + (key to JsonPrimitive("other"))) }
        }
        for (invalid in listOf(JsonPrimitive(true), JsonPrimitive("false"), JsonPrimitive(0), JsonNull)) {
            rejectPc("gray_response", "qualification.validated") {
                JsonObject(it + ("qualification" to buildJsonObject { put("validated", invalid) }))
            }
            rejectPc("gray_response", "usable_for_quantitative_phase") {
                JsonObject(it + ("usable_for_quantitative_phase" to invalid))
            }
        }
        rejectPc("gray_response", "m_per_px_y") { JsonObject(it + ("m_per_px_y" to JsonPrimitive(0.00016875))) }
    }

    @Test
    fun `PC 档删除全部来源或额外挂靠到旧条目也不能跳过分析核对`() {
        val stripped = pcZip { _, doc -> JsonObject(doc - "source") }
        val missing = assertThrows(ContractException::class.java) { read(stripped) }
        assertTrue(missing.message!!.contains("source.generator"))

        val disguised = pcZip(listOf("renamed")) { name, doc ->
            if (name == "renamed") JsonObject(doc + ("usable_for_quantitative_phase" to JsonPrimitive(false))) else doc
        }
        val renamed = assertThrows(ContractException::class.java) { read(disguised) }
        assertTrue(renamed.message!!.contains("renamed.json"))
        assertTrue(renamed.message!!.contains("kind"))
    }

    @Test
    fun `PC 档像素尺寸按实测记录核对`() {
        fun change(key: String, value: JsonElement) =
            rejectPc("screen_mapping", key) { JsonObject(it + (key to value)) }
        for (key in listOf("m_per_px_x", "m_per_px_y", "uncertainty_m_per_px_x", "uncertainty_m_per_px_y")) {
            change(key, JsonPrimitive(0.0009))
        }
        change("uncertainty_m_per_px_x", JsonPrimitive(7.8125000001e-7))
        for (bad in listOf(JsonPrimitive(0), JsonPrimitive(1280.0), JsonPrimitive("1280"), JsonPrimitive(false))) {
            change("surface_width_px", bad)
        }
        change("rotation_at_capture_deg", JsonPrimitive(0))
        change("rotation_at_measurement_deg", JsonPrimitive(45))
        change("rotation_at_measurement_deg", JsonPrimitive("90"))
        change("rotation_at_measurement_deg", JsonPrimitive(false))
        for ((key, bad) in listOf(
            "value" to JsonPrimitive(-1), "value" to Json.parseToJsonElement("1e999"),
            "error_estimate_m" to JsonPrimitive(0), "tool" to JsonPrimitive(" "), "resolution_m" to JsonNull,
        )) {
            rejectPc("screen_mapping", key) {
                val height = it.getValue("effective_luminous_height_m").jsonObject + (key to bad)
                JsonObject(it + ("effective_luminous_height_m" to JsonObject(height)))
            }
        }
        val rounded = pcZip { name, body ->
            if (name != "screen_mapping") body else JsonObject(body + mapOf(
                "rotation_at_capture_deg" to JsonNull, "uncertainty_m_per_px_x" to JsonPrimitive(7.812500000001e-7),
            ))
        }
        assertEquals(ID, read(rounded).calibrationId)
    }

    @Test
    fun `独立屏幕外参如有尺寸须落在对应实测误差内`() {
        val kind = "screen_extrinsics"
        fun archive(key: String, value: JsonElement) = pcZip(listOf(kind)) { name, body ->
            if (name == kind) JsonObject(body + (key to value)) else body
        }
        assertEquals(ID, read(archive("width_m", JsonPrimitive(0.2005))).calibrationId)
        assertEquals(ID, read(archive("height_m", JsonPrimitive(0.1345))).calibrationId)
        for ((key, value) in listOf(
            "width_m" to JsonPrimitive(0.202), "height_m" to JsonPrimitive(0.133),
            "width_m" to JsonNull, "height_m" to JsonPrimitive("0.135"),
        )) {
            val error = assertThrows(ContractException::class.java) { read(archive(key, value)) }
            assertTrue(error.message, error.message!!.contains("$kind.json") && error.message!!.contains(key))
        }
    }

    @Test
    fun `几何图像尺寸须相同且容纳灰阶取样区`() {
        val size = JsonArray(listOf(JsonPrimitive(32), JsonPrimitive(16)))
        fun archive(camera: JsonElement, screen: JsonElement = size) =
            pcZip(listOf("camera_intrinsics", "screen_extrinsics")) { name, doc ->
                when (name) {
                    "camera_intrinsics" -> doc.changed("image_size_px", camera)
                    "screen_extrinsics" -> doc.changed("image_size_px", screen)
                    else -> doc
                }
            }
        assertEquals(ID, read(archive(size)).calibrationId)
        for (invalid in listOf(JsonNull, JsonArray(size.take(1)), Json.parseToJsonElement("[0,16]"),
            Json.parseToJsonElement("[32.0,16]"), Json.parseToJsonElement("[64,16]"))) {
            val error = assertThrows(ContractException::class.java) { read(archive(invalid)) }
            assertTrue(error.message, error.message!!.contains("image_size_px"))
        }
        val small = Json.parseToJsonElement("[32,15]")
        val error = assertThrows(ContractException::class.java) { read(archive(small, small)) }
        assertTrue(error.message, error.message!!.contains("roi"))
    }

    private fun singlePoint(mean: Int, stats: String, pixels: Int = 128): JsonObject {
        val frame = Json.parseToJsonElement(stats).jsonObject + buildJsonObject {
            put("attempt", "P1/A1")
            put("frame_index", 0)
            put("pattern_id", "gray127")
            put("n_pixels", pixels)
            put("mean_y", mean)
        }
        return buildJsonObject {
            put("level", 127)
            put("mean_y", mean)
            put("n_frames", 1)
            put("frames", JsonArray(listOf(JsonObject(frame))))
        }
    }

    @Test
    fun `有图像尺寸时默认取样区必须位于中央，自选取样区允许偏移`() {
        fun archive(size: String?, x: Int, y: Int, w: Int, h: Int, source: String = " default_center_half：合成") =
            pcZip(listOf("camera_intrinsics")) { kind, doc ->
                when {
                    kind == "camera_intrinsics" && size != null -> doc.changed("image_size_px", Json.parseToJsonElement(size))
                    kind == "gray_response" -> doc.changed("points.0", singlePoint(120, "{}", w * h)).changed("roi", buildJsonObject {
                        put("source", source)
                        put("x0", x); put("x1", x + w); put("width_px", w)
                        put("y0", y); put("y1", y + h); put("height_px", h)
                    })
                    else -> doc
                }
            }
        val size = "[64,48]"
        assertEquals(ID, read(archive(size, 16, 12, 32, 24)).calibrationId)
        assertEquals(ID, read(archive("[65,49]", 16, 12, 33, 25)).calibrationId)
        assertEquals(ID, read(archive(size, 0, 9, 32, 24, "operator")).calibrationId)
        assertEquals(ID, read(archive(null, 0, 9, 32, 24)).calibrationId)
        for (invalid in listOf(archive(size, 0, 9, 32, 24), archive(size, 16, 12, 31, 24),
            archive(size, 16, 12, 32, 23))) {
            val error = assertThrows(ContractException::class.java) { read(invalid) }
            assertTrue(error.message, error.message!!.contains("default_center_half"))
        }
    }

    @Test
    fun `PC 档曝光期间屏幕稳定性未知`() {
        for (bad in listOf(JsonPrimitive(true), JsonPrimitive(false), JsonPrimitive("stable"), JsonNull)) {
            rejectPc("display_exposure_timing", "display_stable_during_exposure") {
                JsonObject(it + ("display_stable_during_exposure" to bad))
            }
        }
    }

    @Test
    fun `PC 时序不把字符串当成已验证的时钟关系`() {
        rejectPc("display_exposure_timing", "clock_domain_relation_verified") {
            JsonObject(it + ("clock_domain_relation_verified" to JsonPrimitive("false")))
        }
    }

    @Test
    fun `PC 时序验证不能省略验证方法`() {
        rejectPc("display_exposure_timing", "clock_domain_method") {
            JsonObject(it + ("clock_domain_relation_verified" to JsonPrimitive(true)))
        }
    }

    @Test
    fun `PC 时序的曝光范围须从逐帧数据复算`() {
        val reversed = buildJsonObject { put("min", 900000000); put("max", 5000000) }
        rejectPc("display_exposure_timing", "exposure_time_ns") { JsonObject(it + ("exposure_time_ns" to reversed)) }
    }

    @Test
    fun `PC 灰阶的 ROI 必须有正向宽高`() {
        rejectPc("gray_response", "roi") {
            val roi = it.getValue("roi").jsonObject + ("x1" to JsonPrimitive(11))
            JsonObject(it + ("roi" to JsonObject(roi)))
        }
    }

    @Test
    fun `PC 灰阶的级数与实际灰阶一致`() {
        rejectPc("gray_response", "distinct_levels") { JsonObject(it + ("distinct_levels" to JsonPrimitive(100))) }
    }

    @Test
    fun `PC 灰阶单级不能声称拟合出伽马`() {
        rejectPc("gray_response", "gamma_fit") {
            JsonObject(it + ("gamma_fit" to buildJsonObject { put("gamma", -5) }))
        }
    }

    /** 在同一份小样本里只改一个值，包括某一帧内的字段。 */
    private fun JsonObject.changed(path: String, value: JsonElement): JsonObject {
        val keys = path.split('.')
        fun update(node: JsonElement, depth: Int): JsonElement {
            if (depth == keys.size) return value
            val key = keys[depth]
            return when (node) {
                is JsonObject -> JsonObject(node + (key to if (depth == keys.lastIndex) value else update(node.getValue(key), depth + 1)))
                is JsonArray -> JsonArray(node.toMutableList().apply {
                    val i = key.toInt()
                    this[i] = update(this[i], depth + 1)
                })
                else -> error("无效的测试路径 $path")
            }
        }
        return update(this, 0).jsonObject
    }

    @Test
    fun `PC 时序逐帧核对次数、来源和时长`() {
        val timing = "display_exposure_timing"
        val first = "attempts.0.frames.0"
        for ((path, wrong) in listOf(
            "attempts.0.n_frames" to JsonPrimitive(1), "frames_total" to JsonPrimitive(4),
            "attempts.0.attempt" to JsonPrimitive(" "), "$first.frame_index" to JsonPrimitive(1),
            "$first.timestamp_source" to JsonPrimitive("other"), "$first.pattern_id" to JsonPrimitive(""),
            "timestamp_sources" to JsonArray(listOf(JsonPrimitive("REALTIME"))),
            "$first.exposure_time_ns" to JsonPrimitive(5000000), "$first.exposure_time_ns" to JsonPrimitive("-1"),
            "$first.exposure_time_ns" to JsonPrimitive("1" + "0".repeat(309)),
            "$first.callback_wait_ns" to JsonPrimitive("-0"), "$first.callback_wait_ns" to JsonPrimitive("01"),
            "callback_wait_ns" to buildJsonObject { put("min", 0); put("max", 0) },
        )) {
            rejectPc(timing, path.substringAfterLast('.')) { it.changed(path, wrong) }
        }
        rejectPc(timing, "clock_domain_relation_verified") {
            it.changed("clock_domain_relation_verified", JsonPrimitive(true)).changed("clock_domain_method", JsonPrimitive("合成验证"))
        }
        rejectPc(timing, "attempt") {
            val attempts = it.getValue("attempts").jsonArray
            it.changed("attempts", JsonArray(attempts + attempts))
        }
    }

    @Test
    fun `PC 时序每轮独立核对帧序、来源、等待范围与传感器时间戳`() {
        val range = buildJsonObject { put("min", 0); put("max", 0) }
        for ((path, wrong) in listOf(
            "frames.2.frame_index" to JsonPrimitive(7),
            "frames.1.sensor_timestamp_ns" to JsonPrimitive("10000000"),
            "frames.0.sensor_timestamp_ns" to JsonPrimitive("-1"),
            "frames.2.sensor_timestamp_ns" to JsonPrimitive(30000001),
            "timestamp_sources" to JsonArray(listOf(JsonPrimitive("REALTIME"))),
            "callback_wait_ns" to range, "frame_interval_ns" to range,
        )) {
            rejectPc("display_exposure_timing", path.substringAfterLast('.')) {
                it.changed("attempts.0.$path", wrong)
            }
        }
    }

    @Test
    fun `PC 时序不能把未知汇总改为通过，也不能未核对时钟就声明曝光先后`() {
        for ((path, wrong) in listOf(
            "callback_wait_meets_recipe_min_gap" to JsonPrimitive(true),
            "recipe_wait_strategy.min_gap_ns" to JsonPrimitive(-1),
            "exposure_after_request_submit" to JsonPrimitive(false),
            "attempts.0.frames.0.exposure_after_request_submit" to JsonPrimitive(true),
            "exposure_known" to JsonPrimitive(true), "clock_domain_method" to JsonPrimitive(" "),
        )) {
            rejectPc("display_exposure_timing", path.substringAfterLast('.')) { it.changed(path, wrong) }
        }
    }

    private fun readTiming(timing: JsonObject) = read(pcZip { kind, doc ->
        if (kind == "display_exposure_timing") JsonObject(doc + timing) else doc
    })

    private fun rejectTiming(timing: JsonObject, path: String, value: JsonElement) {
        val error = assertThrows(ContractException::class.java) { readTiming(timing.changed(path, value)) }
        assertTrue(error.message, error.message!!.contains(path.substringAfterLast('.')))
    }

    @Test
    fun `已确认时钟映射时混合来源仍允许局部比较，任何反例优先于未知`() {
        val waits = buildJsonObject { put("min", 9); put("max", 9) }
        val timing = analyses.getValue("display_exposure_timing").jsonObject
            .changed("clock_domain_method", JsonPrimitive("合成验证"))
            .changed("attempts.0.frames.0.callback_wait_ns", JsonPrimitive("9"))
            .changed("attempts.0.callback_wait_ns", waits).changed("callback_wait_ns", waits)
            .changed("callback_wait_meets_recipe_min_gap", JsonPrimitive(false))
            .changed("attempts.0.frames.0.exposure_after_request_submit", JsonPrimitive(true))
            .changed("attempts.0.frames.1.exposure_after_request_submit", JsonPrimitive(false))
            .changed("exposure_after_request_submit", JsonPrimitive(false))
        assertEquals(ID, readTiming(timing).calibrationId)
        rejectTiming(timing, "attempts.0.frames.0.exposure_after_request_submit", JsonNull)
        rejectTiming(timing, "attempts.0.frames.0.sensor_timestamp_ns", JsonPrimitive("8"))
        val early = timing.changed("attempts.0.frames.0.exposure_after_request_submit", JsonPrimitive(false))
        assertEquals(ID, readTiming(early.changed("attempts.0.frames.0.sensor_timestamp_ns", JsonPrimitive("8"))).calibrationId)
        rejectTiming(timing, "attempts.0.frames.2.exposure_after_request_submit", JsonPrimitive(true))
        rejectTiming(timing, "exposure_after_request_submit", JsonNull)
        rejectTiming(timing, "callback_wait_meets_recipe_min_gap", JsonNull)
        val incomplete = timing.changed("recipe_wait_strategy.min_gap_ns", JsonPrimitive("9"))
            .changed("callback_wait_meets_recipe_min_gap", JsonNull)
        assertEquals(ID, readTiming(incomplete).calibrationId)
        rejectTiming(incomplete, "callback_wait_meets_recipe_min_gap", JsonPrimitive(true))
    }

    @Test
    fun `全帧同源且有等待时可通过，帧间隔中位数按 Python 偶数项舍入`() {
        val realtime = JsonArray(listOf(JsonPrimitive("REALTIME")))
        val waits = buildJsonObject { put("min", 10); put("max", 12) }
        val intervals = buildJsonObject { put("min", 10000000); put("max", 10000001); put("median", 10000000.5) }
        var timing = analyses.getValue("display_exposure_timing").jsonObject
            .changed("clock_domain_method", JsonPrimitive("合成验证"))
            .changed("clock_domain_relation_verified", JsonPrimitive(true))
            .changed("attempts.0.frames.2.timestamp_source", JsonPrimitive("REALTIME"))
            .changed("timestamp_sources", realtime).changed("attempts.0.timestamp_sources", realtime)
            .changed("attempts.0.frame_interval_ns", intervals)
            .changed("attempts.0.callback_wait_ns", waits).changed("callback_wait_ns", waits)
            .changed("callback_wait_meets_recipe_min_gap", JsonPrimitive(true))
            .changed("exposure_after_request_submit", JsonPrimitive(true))
        for (i in 0..2) {
            timing = timing.changed("attempts.0.frames.$i.callback_wait_ns", JsonPrimitive((10 + i).toString()))
                .changed("attempts.0.frames.$i.exposure_after_request_submit", JsonPrimitive(true))
        }
        assertEquals(ID, readTiming(timing).calibrationId)
        rejectTiming(timing, "clock_domain_relation_verified", JsonPrimitive(false))
        rejectTiming(timing, "exposure_after_request_submit", JsonNull)
        rejectTiming(timing, "attempts.0.callback_wait_ns", JsonNull)
        rejectTiming(timing, "attempts.0.frame_interval_ns.median", JsonPrimitive(10000000))
        // 首帧提交等待恰等于传感器时间戳，之后的间隔超过双精度整数精确表示范围。
        val large = timing.changed("attempts.0.frames.0.sensor_timestamp_ns", JsonPrimitive("10"))
            .changed("attempts.0.frames.1.sensor_timestamp_ns", JsonPrimitive("9007199254741002"))
            .changed("attempts.0.frames.2.sensor_timestamp_ns", JsonPrimitive("18014398509481996"))
            .changed("attempts.0.frame_interval_ns", buildJsonObject {
                put("min", 9007199254740992L)
                put("max", 9007199254740994L)
                put("median", 9007199254740992.0)
            })
        assertEquals(ID, readTiming(large).calibrationId)
        rejectTiming(large, "attempts.0.frame_interval_ns.median", JsonPrimitive(9007199254740993L))
    }

    @Test
    fun `PC 等待策略如声明超时时长须保留会话纳秒格式`() {
        val timing = analyses.getValue("display_exposure_timing").jsonObject
        for (invalid in listOf(JsonPrimitive("-1"), JsonPrimitive("01"), JsonPrimitive(1000), JsonNull)) {
            rejectTiming(timing, "recipe_wait_strategy.timeout_ns", invalid)
        }
    }

    @Test
    fun `未记录观测时可显式为 null，未声明时钟方法及曝光完整性时保留未知`() {
        val profile = read(pcZip { name, body ->
            when (name) {
                "conditions" -> JsonObject(body + ("observed_camera" to JsonNull))
                "display_exposure_timing" -> JsonObject(body - "exposure_known" - "clock_domain_method")
                else -> body
            }
        })
        assertNull(profile.observedCamera)
    }

    @Test
    fun `PC 相机观测计数应与标定档时序对应`() {
        val observed = observed(frames = 3)
        fun JsonObject.withObservation(value: JsonObject) = JsonObject(this + ("observed_camera" to value))
        assertEquals(ID, read(pcZip { name, body ->
            if (name == "conditions") body.withObservation(observed) else body
        }).calibrationId)
        for ((path, wrong) in listOf(
            "frames_checked" to JsonPrimitive(4),
            "fields.crop_region_px.missing_frames" to JsonPrimitive(4),
            "fields.crop_region_px.distinct_values" to JsonPrimitive(1),
            "fields.crop_region_px.distinct_values" to JsonPrimitive(-1),
        )) {
            rejectPc("conditions", path.substringAfterLast('.')) { it.withObservation(observed.changed(path, wrong)) }
        }
    }

    @Test
    fun `PC 固定相机条件与待复核条件不能矛盾`() {
        val observed = observed(fixedFocus, frames = 3)
        val fixed = "fields.focus_distance_diopters"
        val review = "fields.crop_region_px"
        fun reject(value: JsonObject) = rejectPc("conditions", "observed_camera") { it.changed("observed_camera", value) }
        reject(observed(fixedFocus, fixedMode, frames = 3)
            .changed("fields.distortion_correction_mode.value", Json.parseToJsonElement("1e1")))
        reject(observed.changed("$fixed.missing_frames", JsonPrimitive(3)))
        reject(observed.changed("$fixed.distinct_values", JsonPrimitive(2)))
        reject(observed.changed("$fixed.observed_distinct_values", JsonArray(listOf(JsonPrimitive(3.0)))))
        reject(observed.changed("status", JsonPrimitive("fixed")))
        reject(observed.changed("$review.missing_frames", JsonPrimitive(2)))
        reject(observed.changed("$review.observed_distinct_values", JsonArray(listOf(fixedCrop))))
        val one = observed.changed("$review.missing_frames", JsonPrimitive(0))
            .changed("$review.distinct_values", JsonPrimitive(1))
            .changed("$review.observed_distinct_values", JsonArray(listOf(fixedCrop)))
        reject(one)
        val partial = one.changed("$review.missing_frames", JsonPrimitive(1))
        assertEquals(ID, read(pcZip { name, doc ->
            if (name == "conditions") doc.changed("observed_camera", partial) else doc
        }).calibrationId)
        reject(partial.changed("$review.observed_distinct_values", JsonArray(listOf(JsonPrimitive(0)))))
        reject(partial.changed("$review.distinct_values", JsonPrimitive(2))
            .changed("$review.observed_distinct_values", JsonArray(listOf(fixedCrop, fixedCrop))))
    }

    @Test
    fun `PC 图案周期和各次尝试须完整，帧时长不允许负值`() {
        val timing = analyses.getValue("display_exposure_timing").jsonObject
        rejectTiming(timing, "attempts.0.capture_status", JsonPrimitive("aborted"))
        rejectTiming(timing, "repeats", JsonPrimitive(Int.MAX_VALUE))
        rejectTiming(timing, "repeats", JsonPrimitive(3))
        rejectTiming(timing, "attempts.0.frames.2.pattern_id", JsonPrimitive("gray127"))
        val duration = "attempts.0.frames.0.frame_duration_ns"
        rejectTiming(timing, duration, JsonPrimitive("-1"))
        rejectTiming(timing, duration, JsonPrimitive(1))
        assertEquals(ID, readTiming(timing.changed(duration, JsonPrimitive("1" + "0".repeat(310)))).calibrationId)
    }

    @Test
    fun `PC 多轮同图案的灰阶引用必须完整且归入同一级`() {
        val timing = analyses.getValue("display_exposure_timing").jsonObject
        val first = timing.getValue("attempts").jsonArray.single().jsonObject
        val second = first.changed("attempt", JsonPrimitive("P1/A2"))
        val two = timing.changed("attempts", JsonArray(listOf(first, second))).changed("frames_total", JsonPrimitive(6))
        val gray = analyses.getValue("gray_response").jsonObject
        val point = gray.getValue("points").jsonArray.single().jsonObject
        val frames = point.getValue("frames").jsonArray
        val more = JsonArray(frames.map { it.jsonObject.changed("attempt", JsonPrimitive("P1/A2")) })
        val all = gray.changed("points.0.frames", JsonArray(frames + more)).changed("points.0.n_frames", JsonPrimitive(4))
        fun open(g: JsonObject, t: JsonObject = two) = read(pcZip { kind, doc ->
            when (kind) {
                "gray_response" -> JsonObject(doc + g)
                "display_exposure_timing" -> JsonObject(doc + t)
                else -> doc
            }
        })
        assertEquals(ID, open(all).calibrationId)
        assertThrows(ContractException::class.java) { open(gray) }
        // 同一轮重复两次，第二个周期的帧号紧接第一个周期。
        val cycle = first.getValue("frames").jsonArray
        val repeated = JsonArray(cycle + cycle.mapIndexed { i, value ->
            value.jsonObject.changed("frame_index", JsonPrimitive(i + 3))
                .changed("sensor_timestamp_ns", JsonPrimitive((40000000 + i).toString()))
        })
        val attempt = first.changed("frames", repeated).changed("n_frames", JsonPrimitive(6))
        val twice = two.changed("repeats", JsonPrimitive(2)).changed("attempts", JsonArray(listOf(attempt)))
        val again = JsonArray(frames + frames.mapIndexed { i, value ->
            value.jsonObject.changed("frame_index", JsonPrimitive(i + 3))
        })
        val complete = all.changed("points.0.frames", again)
        assertEquals(ID, open(complete, twice).calibrationId)
        assertThrows(ContractException::class.java) { open(gray, twice) }
        val wrong = twice.changed("attempts.0.frames.5.pattern_id", JsonPrimitive("other"))
        assertThrows(ContractException::class.java) { open(complete, wrong) }
        val next = point.changed("level", JsonPrimitive(128)).changed("frames", more)
        val split = gray.changed("levels", Json.parseToJsonElement("[127,128]"))
            .changed("distinct_levels", JsonPrimitive(2)).changed("points", JsonArray(listOf(point, next)))
        assertThrows(ContractException::class.java) { open(split) }
        assertThrows(ContractException::class.java) { open(all, two.changed("attempts.1.frames.2.pattern_id", JsonPrimitive("other"))) }
    }

    @Test
    fun `奇数边长 ROI 按各块实际面积核对均值，单帧没有重复离散度`() {
        // 9×9 中右下 5×5 为 81，其余像素为 0，整帧均值为 25。
        val level = Json.parseToJsonElement("""
            {"level":127,"mean_y":25,"n_frames":1,"repeat_std_y":null,"frames":[
              {"attempt":"P1/A1","frame_index":0,"pattern_id":"gray127","n_pixels":81,
               "mean_y":25,"block_means_y_2x2":[[0,0],[0,81]],"max_block_spread_y":81,
               "min_y":0,"max_y":81,"std_y":37.416573867739416,"zero_fraction":0.691358024691358,
               "row_mean_range_y":45,"max_adjacent_row_jump_y":45}
            ]}
        """.trimIndent()).jsonObject
        fun odd(doc: JsonObject, point: JsonObject) = doc.changed("roi.width_px", JsonPrimitive(9))
            .changed("roi.height_px", JsonPrimitive(9)).changed("roi.x1", JsonPrimitive(25))
            .changed("roi.y1", JsonPrimitive(17)).changed("points.0", point)
        assertEquals(ID, read(pcZip { name, doc -> if (name == "gray_response") odd(doc, level) else doc }).calibrationId)
        rejectPc("gray_response", "repeat_std_y") { odd(it, level.changed("repeat_std_y", JsonPrimitive(0))) }
    }

    @Test
    fun `行间极差和方差须与相邻行及上下两半的均值相容`() {
        for ((mean, stats) in listOf(
            25 to """{"row_mean_range_y":8,"max_adjacent_row_jump_y":1}""",
            25 to """{"row_mean_range_y":49,"block_means_y_2x2":[[0,0],[50,50]]}""",
            25 to """{"std_y":24,"block_means_y_2x2":[[0,0],[50,50]]}""",
            1 to """{"std_y":10,"min_y":0,"max_y":100}""",
            10 to """{"min_y":10,"max_y":20}""",
            20 to """{"min_y":10,"max_y":20}""",
        )) {
            rejectPc("gray_response", "frames[0]") { it.changed("points.0", singlePoint(mean, stats)) }
        }
    }

    @Test
    fun `截止比例须对应像素整数计数，且不能与均值矛盾`() {
        for ((mean, stats) in listOf(
            0 to """{"zero_fraction":1,"min_y":0,"max_y":0}""",
            255 to """{"full_scale_fraction":1,"min_y":255,"max_y":255}""",
            10 to """{"min_y":10}""", 10 to """{"max_y":10}""",
        )) {
            val profile = read(pcZip { kind, doc ->
                if (kind == "gray_response") doc.changed("points.0", singlePoint(mean, stats)) else doc
            })
            assertEquals(ID, profile.calibrationId)
        }
        for ((mean, stats) in listOf(
            0 to """{"zero_fraction":0.5}""",
            255 to """{"full_scale_fraction":0.5}""",
            128 to """{"zero_fraction":0.5}""",
            127 to """{"full_scale_fraction":0.5}""",
            100 to """{"zero_fraction":0.001}""",
            100 to """{"full_scale_fraction":0.001}""",
        )) {
            rejectPc("gray_response", "fraction") { it.changed("points.0", singlePoint(mean, stats)) }
        }
    }

    @Test
    fun `PC 不采信与帧或图块相矛盾的像素统计`() {
        val first = "points.0.frames.0"
        for ((path, value) in listOf(
            "$first.min_y" to 119, "$first.max_y" to 117, "points.0.min_y" to 117, "points.0.max_y" to 125,
            "points.0.repeat_std_y" to 0, "points.0.pooled_std_y" to 0,
            "points.0.max_zero_fraction" to 1, "points.0.max_block_spread_y" to 3,
            "$first.zero_fraction" to 1, "$first.full_scale_fraction" to 1,
            "$first.std_y" to 3, "$first.block_means_y_2x2.0.0" to 117,
            "$first.max_block_spread_y" to 2, "$first.max_adjacent_row_jump_y" to 1, "$first.max_jump_row_px" to 16,
        )) {
            rejectPc("gray_response", "points") { it.changed(path, JsonPrimitive(value)) }
        }
    }

    @Test
    fun `PC 灰阶逐帧核对像素数、均值和时序引用`() {
        val first = "points.0.frames.0"
        for ((path, wrong) in listOf(
            "roi.source" to JsonPrimitive(" "), "roi.width_px" to JsonPrimitive(8),
            "points.0.level" to JsonPrimitive(255), "points.0.n_frames" to JsonPrimitive(1),
            "points.0.mean_y" to JsonPrimitive(121.000001), "white_level_y" to JsonPrimitive(255),
            "$first.mean_y" to JsonPrimitive(256), "$first.n_pixels" to JsonPrimitive(127),
            "$first.attempt" to JsonPrimitive("other"), "$first.pattern_id" to JsonPrimitive("stripes"),
            "$first.frame_index" to JsonPrimitive(1),
        )) {
            rejectPc("gray_response", path.substringAfterLast('.')) { it.changed(path, wrong) }
        }
    }

    @Test
    fun `PC 灰阶允许合成六级拟合，时序允许异常负等待并精确比较超长时长`() {
        val values = listOf(0, 51, 102, 153, 204, 255)
        // 六点恰好满足 Y = 3 + 225 × (level/255)^2。
        val means = listOf(3, 12, 39, 84, 147, 228)
        val levels = JsonArray(values.map { JsonPrimitive(it) })
        val largest = "18446744073709551617"
        val other = "18446744073709551616"
        fun record(i: Int, level: Int) = buildJsonObject {
            put("attempt", "P1/A1")
            put("frame_index", i)
            put("pattern_id", "solid-$level")
            put("mean_y", means[i])
            put("n_pixels", 128)
            put("zero_fraction", 0)
            put("full_scale_fraction", 0)
            put("timestamp_source", "REALTIME")
            put("sensor_timestamp_ns", "1844674407370955162$i")
            put("exposure_after_request_submit", true)
            put("exposure_time_ns", "5000000")
            put("callback_wait_ns", when (i) { 0 -> "-2"; 1 -> largest; else -> other })
        }
        val frames = values.mapIndexed(::record)
        val points = values.mapIndexed { i, level ->
            buildJsonObject {
                put("level", level)
                put("mean_y", means[i])
                put("n_frames", 1)
                put("frames", JsonArray(listOf(frames[i])))
            }
        }
        val gray = buildJsonObject {
            put("levels", levels)
            put("points", JsonArray(points))
            put("distinct_levels", 6)
            put("black_level_y", 3)
            put("white_level_y", 228)
            put("contrast_y", 225)
            put("saturation", buildJsonObject { put("black_zero_fraction", 0); put("white_full_scale_fraction", 0) })
            put("gamma_fit", buildJsonObject {
                put("gamma", 2)
                put("a", 3)
                put("b", 225)
                put("rms_residual_y", 0)
                put("levels_used", levels)
                put("conditions", buildJsonObject {
                    put("brightness", 0.7)
                    put("camera_mode", "manual")
                    put("sensitivity_iso", 100)
                    put("exposure_time_ns", "5000000")
                })
            })
        }
        val waits = buildJsonObject { put("min", -2); put("max", Json.parseToJsonElement(largest)) }
        val realtime = JsonArray(listOf(JsonPrimitive("REALTIME")))
        val timing = buildJsonObject {
            put("clock_domain_relation_verified", true)
            put("clock_domain_method", "合成验证")
            put("frames_total", 7)
            put("repeats", 1)
            put("timestamp_sources", realtime)
            put("exposure_time_ns", buildJsonObject { put("min", 5000000); put("max", 5000000) })
            put("exposure_known", false)
            put("callback_wait_ns", waits)
            put("recipe_wait_strategy", buildJsonObject { put("min_gap_ns", "0") })
            put("callback_wait_meets_recipe_min_gap", false)
            put("exposure_after_request_submit", JsonNull)
            put("attempts", buildJsonArray {
                add(buildJsonObject {
                    put("attempt", "P1/A1")
                    put("capture_status", "complete")
                    put("n_frames", 7)
                    put("timestamp_sources", realtime)
                    put("frame_interval_ns", buildJsonObject { put("min", 1); put("max", 1); put("median", 1) })
                    put("callback_wait_ns", waits)
                    // 同一个周期内，条纹帧不参与拟合，曝光和回调时刻可以未知。
                    val stripe = buildJsonObject {
                        put("frame_index", 6)
                        put("pattern_id", "stripes")
                        put("sensor_timestamp_ns", "18446744073709551626")
                        put("timestamp_source", "REALTIME")
                        put("exposure_time_ns", JsonNull)
                        put("callback_wait_ns", JsonNull)
                        put("exposure_after_request_submit", JsonNull)
                    }
                    put("frames", JsonArray(frames + stripe))
                })
            })
        }
        fun archive(g: JsonObject = gray, t: JsonObject = timing) = pcZip { kind, doc ->
            when (kind) {
                "gray_response" -> JsonObject(doc + g)
                "display_exposure_timing" -> JsonObject(doc + t)
                else -> doc
            }
        }
        assertEquals(ID, read(archive()).calibrationId)
        val late = timing.changed("callback_wait_ns.max", Json.parseToJsonElement(other))
        val error = assertThrows(ContractException::class.java) { read(archive(t = late)) }
        assertTrue(error.message!!.contains("callback_wait_ns"))
        for ((path, value) in listOf(
            "gamma_fit.gamma" to JsonPrimitive(-5), "gamma_fit.rms_residual_y" to JsonPrimitive(-0.1),
            "gamma_fit.conditions" to JsonNull,
            "gamma_fit.conditions.brightness" to JsonPrimitive(0),
            "gamma_fit.conditions.brightness" to Json.parseToJsonElement("1e999"),
            "gamma_fit.conditions.camera_mode" to JsonPrimitive("auto"),
            "gamma_fit.conditions.sensitivity_iso" to JsonPrimitive(0),
            "gamma_fit.conditions.sensitivity_iso" to JsonPrimitive(100.0),
            "gamma_fit.conditions.exposure_time_ns" to JsonPrimitive(5000000),
            "gamma_fit.conditions.exposure_time_ns" to JsonPrimitive("0"),
            "gamma_fit.conditions.exposure_time_ns" to JsonPrimitive("5000001"),
            "gamma_fit.gamma" to JsonPrimitive(1.995), "gamma_fit.gamma" to JsonPrimitive(2.001),
            "gamma_fit.a" to JsonPrimitive(3.01), "gamma_fit.b" to JsonPrimitive(224.9),
            "gamma_fit.rms_residual_y" to JsonPrimitive(0.01),
            "saturation.black_zero_fraction" to JsonPrimitive(0.5), "saturation.white_full_scale_fraction" to JsonPrimitive(0.2),
            "gamma_fit.levels_used" to JsonArray(levels.reversed()), "contrast_y" to JsonPrimitive(200),
            "black_level_y" to JsonPrimitive(1), "white_level_y" to JsonPrimitive(254),
        )) {
            val invalid = assertThrows(ContractException::class.java) { read(archive(g = gray.changed(path, value))) }
            assertTrue(invalid.message, invalid.message!!.contains(path.substringAfterLast('.')))
        }
        val locked = gray.changed("gamma_fit.conditions.camera_mode", JsonPrimitive("ae_lock"))
        assertEquals(ID, read(archive(g = locked)).calibrationId)
        val exposure = "attempts.0.frames.5.exposure_time_ns"
        val drift = timing.changed(exposure, JsonPrimitive("5000001")).changed("exposure_time_ns.max", JsonPrimitive(5000001))
        for (changed in listOf(timing.changed(exposure, JsonNull), drift)) {
            val invalid = assertThrows(ContractException::class.java) { read(archive(t = changed)) }
            assertTrue(invalid.message, invalid.message!!.contains("exposure_time_ns"))
        }
    }

    @Test
    fun `PC 档在后续会话可重用，坏档不覆盖且重开能定位字段`() {
        val root = directory.newFolder()
        val store = CalibrationProfileStore(root)
        val good = read(pcZip())
        store.import(good)
        val bad = pcZip { name, body ->
            if (name == "screen_mapping") JsonObject(body + ("m_per_px_y" to JsonPrimitive(0.0009))) else body
        }
        assertThrows(ContractException::class.java) { store.import(read(bad)) }
        val reopened = store.find(ID)!!
        assertArrayEquals(good.indexBytes, reopened.indexBytes)
        val sessions = DiagnosticSessionStore(directory.newFolder())
        val saved = capture(sessions, calibration = reopened, confirmed = true).publish()
        val archive = directory.newFile()
        archive.outputStream().use { sessions.writeZip(saved, it) }
        val pkg = SessionPackage.open(archive)
        assertTrue(pkg.sessionId != "source-test")
        assertEquals("diagnostic", pkg.supportStatus)
        assertEquals(ID, saved.calibrationId)

        store.import(read(profileZip(id = "neighbor")))
        val file = File(root, "profile-$ID/screen_mapping.json")
        val original = Json.parseToJsonElement(file.readText()).jsonObject
        val corrupted = JsonObject(original + ("m_per_px_x" to JsonPrimitive(0.0009))).toString()
        file.writeText(corrupted)
        val listing = CalibrationProfileStore(root).list()
        assertEquals(listOf("neighbor"), listing.profiles.map { it.calibrationId })
        val conflict = assertThrows(IllegalStateException::class.java) { store.import(good) }
        for (report in listOf(listing.problems.single(), conflict.message!!)) {
            for (part in listOf("profile-$ID", "screen_mapping.json", "m_per_px_x")) assertTrue(report, report.contains(part))
        }
        assertEquals(corrupted, file.readText())
    }

    // ------------------------------------------------------------------ 档案解包与校验

    @Test
    fun `合法 device preliminary 档案可解包且条目字节原样`() {
        val a = "camera_intrinsics.json" to entryBody("camera_intrinsics")
        val b = "screen_mapping.json" to entryBody("screen_mapping")
        val profile = read(zip(index(listOf(a, b)), a, b))
        assertEquals(ID, profile.calibrationId)
        assertEquals(configHash, profile.deviceConfigHash)
        assertEquals(
            listOf("calibration/index.json", "calibration/${a.first}", "calibration/${b.first}"),
            profile.sessionFiles().map { it.first },
        )
        assertArrayEquals(b.second, profile.items[1].bytes)
        assertEquals("camera_intrinsics:preliminary、screen_mapping:preliminary", profile.summary())
        assertTrue(profile.matches(configHash))
        assertFalse(profile.matches("0".repeat(64)))
        assertFalse(profile.matches(null))
        val mismatch = profile.matchMessage("0".repeat(64))
        assertTrue(mismatch.contains("配置不匹配"))
        assertTrue(mismatch.contains("000000000000"))
        // 旧档案：没有 observed_camera / source_device，卡片明确提示
        assertNull(profile.observedCamera)
        assertNull(profile.sourceDevice)
        assertTrue(profile.observationNote().contains("未记录观测条件"))
        assertTrue(profile.deviceNote().contains("未记录源设备标识"))
        assertTrue(profile.deviceNote().contains("仅诊断"))
    }

    @Test
    fun `合成与 validated 档案不能套用到真机`() {
        val a = "camera_intrinsics.json" to entryBody("camera_intrinsics")
        val b = "screen_mapping.json" to entryBody("screen_mapping")
        val synthetic = assertThrows(ContractException::class.java) { read(zip(index(listOf(a, b), provenance = "synthetic"), a, b)) }
        assertTrue(synthetic.message!!.contains("provenance=synthetic"))
        val validated = assertThrows(ContractException::class.java) {
            read(zip(index(listOf(a, b), itemOverrides = listOf(
                buildJsonObject { put("kind", "camera_intrinsics"); put("status", "validated"); put("file", "camera_intrinsics.json") },
            )), a, b))
        }
        assertTrue(validated.message!!.contains("validated"))
        assertTrue(validated.message!!.contains("PR-12"))
        val itemSynthetic = assertThrows(ContractException::class.java) {
            val s = "camera_intrinsics.json" to entryBody("camera_intrinsics", status = "synthetic")
            read(zip(index(listOf(s, b), itemOverrides = listOf(
                buildJsonObject { put("kind", "camera_intrinsics"); put("status", "synthetic"); put("file", "camera_intrinsics.json") },
            )), s, b))
        }
        assertTrue(itemSynthetic.message!!.contains("不能套用到真机"))
        val badId = assertThrows(ContractException::class.java) {
            read(zip(index(listOf(a, b), id = "cal/../x"), a, b))
        }
        assertTrue(badId.message!!.contains("受限标识"))
    }

    @Test
    fun `损坏、越界、超限与版本不兼容的档案被明确拒绝`() {
        val a = "camera_intrinsics.json" to entryBody("camera_intrinsics")
        val b = "screen_mapping.json" to entryBody("screen_mapping")
        fun reject(bytes: ByteArray, vararg fragments: String) {
            val error = assertThrows(ContractException::class.java) { read(bytes) }
            fragments.forEach { assertTrue("实际：${error.message}", error.message!!.contains(it)) }
        }
        reject(zip(index(listOf(a, b)), a, b, extra = listOf("stray.json" to "{}".toByteArray())), "未登记条目")
        reject(zip(index(listOf(a, b)), a), "screen_mapping.json", "不在包内")
        reject(zip("not json".toByteArray(), a, b), "JSON 解析失败")
        reject(zip(index(listOf(a, b), schemaVersion = "2.0.0"), a, b), "不支持的 schema_version")
        reject(zip(index(listOf(a, b)), a, b, directory = true), "目录条目")
        reject(zip(index(listOf(a, b)), "../evil.json" to "{}".toByteArray(), a, b), "安全文件名")
        reject(zip(index(listOf(a, b)), "calibration/x.json" to "{}".toByteArray(), a, b), "安全文件名")
        reject(storedZip("camera_intrinsics.json" to a.second, "camera_intrinsics.json" to b.second), "重名条目")
        reject(zip(index(listOf(a, b), hash = "abc"), a, b), "device_config_hash")
        val oversized = ByteArray(CalibrationProfileArchive.MAX_ENTRY_BYTES.toInt() + 1)
        val big = "camera_intrinsics.json" to oversized
        reject(zip(index(listOf(big, b)), big, b), "字节上限")
        val tooMany = (1..CalibrationProfileArchive.MAX_ENTRIES + 1).map { "f$it.json" to "{}".toByteArray() }
        reject(zip(index(listOf(a, b)), a, b, extra = tooMany), "条目数超过上限")
    }

    @Test
    fun `档案索引拒绝重复 kind 和 file 及 index 自引用`() {
        fun item(kind: String, file: String) = buildJsonObject {
            put("kind", kind)
            put("status", "preliminary")
            put("file", file)
        }
        val body = "{}".toByteArray()
        val a = "camera_intrinsics.json" to body
        val b = "screen_mapping.json" to body
        fun reject(second: JsonObject, expected: String, vararg files: Pair<String, ByteArray>) {
            val indexBytes = index(listOf(a, b), itemOverrides = listOf(item("camera_intrinsics", a.first), second))
            val error = assertThrows(ContractException::class.java) { read(zip(indexBytes, *files)) }
            assertTrue("实际：${error.message}", error.message!!.contains(expected))
        }
        reject(item("camera_intrinsics", b.first), "kind=camera_intrinsics 重复", a, b)
        reject(item("screen_mapping", a.first), "条目文件名重复", a)
        reject(item("screen_mapping", "index.json"), "与 index.json 冲突", a)
    }

    @Test
    fun `条目体与索引的绑定字段不一致被拒绝，1_0 旧包没有这些字段仍接受`() {
        val a = "camera_intrinsics.json" to entryBody("camera_intrinsics")
        val other = "screen_mapping.json" to entryBody("screen_mapping")
        fun rejectEntry(entry: Pair<String, ByteArray>, fragment: String) {
            val error = assertThrows(ContractException::class.java) { read(zip(index(listOf(entry, other)), entry, other)) }
            assertTrue("实际：${error.message}", error.message!!.contains(fragment))
        }
        // kind / status / provenance / calibration_id / device_config_hash / schema_version 与索引不一致
        fun bodyWith(mutate: JsonObject.() -> JsonObject): ByteArray =
            canonical(Json.parseToJsonElement(entryBody("camera_intrinsics").decodeToString()).jsonObject.mutate())
        rejectEntry("camera_intrinsics.json" to bodyWith { JsonObject(this + ("kind" to JsonPrimitive("screen_mapping"))) }, "kind=screen_mapping")
        rejectEntry("camera_intrinsics.json" to bodyWith { JsonObject(this + ("status" to JsonPrimitive("validated"))) }, "status=validated")
        rejectEntry("camera_intrinsics.json" to bodyWith { JsonObject(this + ("provenance" to JsonPrimitive("synthetic"))) }, "provenance=synthetic")
        rejectEntry("camera_intrinsics.json" to bodyWith { JsonObject(this + ("calibration_id" to JsonPrimitive("cal-other-0009"))) }, "calibration_id=cal-other-0009")
        rejectEntry("camera_intrinsics.json" to bodyWith { JsonObject(this + ("device_config_hash" to JsonPrimitive("f".repeat(64)))) }, "device_config_hash=ffff")
        rejectEntry("camera_intrinsics.json" to bodyWith { JsonObject(this + ("schema_version" to JsonPrimitive("2.0.0"))) }, "不支持的 schema_version")
        rejectEntry("camera_intrinsics.json" to bodyWith { JsonObject(this + ("device_config_hash" to JsonNull)) }, "device_config_hash=null")
        // 1.0 旧包：条目体没有这些字段 → 接受（完整性由既有会话清单负责，标定档不新增条目级/整包摘要）
        val legacy = "{}".toByteArray()
        val ok = read(zip(index(listOf("camera_intrinsics.json" to legacy, other)), "camera_intrinsics.json" to legacy, other))
        assertEquals(2, ok.items.size)
        // items[] 若带 sha256（PC 中间版本产物）仅忽略，不核对也不生成
        val withDigest = read(zip(index(listOf(a, other), itemOverrides = listOf(
            buildJsonObject { put("kind", "camera_intrinsics"); put("status", "preliminary"); put("file", "camera_intrinsics.json"); put("sha256", "0".repeat(64)) },
            buildJsonObject { put("kind", "screen_mapping"); put("status", "preliminary"); put("file", "screen_mapping.json"); put("sha256", "f".repeat(64)) },
        )), a, other))
        assertEquals(2, withDigest.items.size)
    }

    private fun sourceWithSdk(sdk: JsonElement, id: String? = deviceId) = sourceDevice(
        id = id, fingerprint = "test-firmware-private",
        extra = buildJsonObject { put("android", JsonObject(platform + ("sdk_int" to sdk))) },
    )

    @Test
    fun `导入先核对索引条目自身的标定绑定，不写入冲突档案`() {
        val root = directory.newFolder()
        val store = CalibrationProfileStore(root)
        val entry = "screen_mapping.json" to entryBody("screen_mapping")
        for ((field, bad) in mapOf(
            "calibration_id" to "cal-other", "provenance" to "synthetic",
            "device_config_hash" to "d".repeat(64), "schema_version" to "1.0.1",
        )) {
            val item = buildJsonObject {
                put("kind", "screen_mapping")
                put("file", entry.first)
                put("status", "preliminary")
                put(field, bad)
            }
            val bytes = zip(index(listOf(entry), itemOverrides = listOf(item)), entry)
            val error = assertThrows(ContractException::class.java) { store.import(read(bytes)) }
            for (part in listOf("index.json", "items[0]", field)) assertTrue(error.message, error.message!!.contains(part))
            assertTrue(root.listFiles()!!.isEmpty())
        }
    }

    @Test
    fun `导入拒绝索引与正文中的非法 JSON 或无效 UTF8，最大嵌套深度与会话相同`() {
        val entry = "screen_mapping.json" to entryBody("screen_mapping")
        val index = index(listOf(entry))
        fun extra(doc: ByteArray, value: String) = doc.decodeToString()
            .replaceFirst("{", "{\"extra\":$value,").encodeToByteArray()
        fun nested(n: Int) = "[".repeat(n) + "null" + "]".repeat(n)
        fun invalidUtf8(doc: ByteArray) = "{\"extra\":\"".encodeToByteArray() + byteArrayOf(-1) +
            "\",".encodeToByteArray() + doc.copyOfRange(1, doc.size)
        for ((path, data) in listOf("index.json" to index, entry)) {
            fun archive(bytes: ByteArray) = if (path == "index.json") zip(bytes, entry) else zip(index, path to bytes)
            assertEquals(ID, read(archive(extra(data, nested(63)))).calibrationId)
            for (invalid in listOf(extra(data, "NaN"), extra(data, "\"a\tb\""), invalidUtf8(data), extra(data, nested(64)))) {
                val error = assertThrows(ContractException::class.java) { read(archive(invalid)) }
                assertTrue(error.message, error.message!!.contains(path))
                assertTrue(error.message, error.message!!.contains("JSON 解析失败"))
            }
        }
    }

    @Test
    fun `档案来源与配置必须为字符串并返回可定位的契约错误`() {
        val entry = "screen_mapping.json" to entryBody("screen_mapping")
        val index = index(listOf(entry)).decodeToString()
        for ((field, bad) in mapOf(
            "provenance" to "{}", "status" to "[]", "device_config_hash" to "1".repeat(64),
            "calibration_id" to "\" \"", "schema_version" to "\"1.0.1\"",
        )) {
            val value = when (field) {
                "provenance" -> "device"
                "status" -> "preliminary"
                "device_config_hash" -> configHash
                "calibration_id" -> ID
                else -> "1.0.0"
            }
            val bytes = index.replaceFirst("\"$field\":\"$value\"", "\"$field\":$bad").encodeToByteArray()
            val error = assertThrows(ContractException::class.java) { read(zip(bytes, entry)) }
            assertTrue(error.message, error.message!!.contains(field))
        }
    }

    @Test
    fun `源设备已知时拒绝超出 Int 的 SDK 整数，保留未知旧档及十进制字符串核对`() {
        val root = directory.newFolder()
        val store = CalibrationProfileStore(root)
        for (sdk in listOf(2_147_483_648L, -2_147_483_649L)) {
            val error = assertThrows(ContractException::class.java) {
                store.import(read(profileZip(sourceDevice = sourceWithSdk(JsonPrimitive(sdk)))))
            }
            for (part in listOf("sdk_int", "核对", "档案", "源设备")) assertTrue(error.message, error.message!!.contains(part))
            assertFalse(error.message!!.contains("test-firmware-private"))
            assertTrue(root.listFiles()!!.isEmpty())
        }
        val old = read(profileZip(sourceDevice = sourceWithSdk(JsonPrimitive(2_147_483_648L), id = " ")))
        assertFalse(old.sourceDevice!!.usable)
        val mismatch = read(profileZip(sourceDevice = sourceWithSdk(JsonPrimitive("34"))))
        val sessions = directory.newFolder()
        val error = assertThrows(IllegalStateException::class.java) {
            capture(DiagnosticSessionStore(sessions), calibration = mismatch, confirmed = true)
        }
        assertTrue(error.message, error.message!!.contains("SDK"))
        assertTrue(sessions.listFiles()!!.isEmpty())
    }

    @Test
    fun `指数表示的 SDK 在源档和本机均按实际版本核对，冲突先于采集拒绝`() {
        val root = directory.newFolder()
        val sessions = DiagnosticSessionStore(root)
        for (literal in listOf("34e0", "340e-1", "\"34e0\"", "3.4e1", "\" 34e0 \"", "\"\\t340e-1\"", "\"34\\n\"")) {
            val otherSdk = Json.parseToJsonElement(literal)
            val profile = read(profileZip(sourceDevice = sourceWithSdk(otherSdk)))
            assertEquals(34, profile.sourceDevice!!.sdkInt)
            val error = assertThrows(IllegalStateException::class.java) {
                capture(sessions, calibration = profile, confirmed = true)
            }
            assertTrue(error.message, error.message!!.contains("SDK"))
        }
        val same = read(profileZip(sourceDevice = sourceWithSdk(JsonPrimitive("\r 330E-1\n"))))
        assertEquals(33, same.sourceDevice!!.sdkInt)
        for (literal in listOf("3.4e1", "2147483648e0")) {
            val current = JsonObject(platform + ("sdk_int" to Json.parseToJsonElement(literal)))
            assertThrows(IllegalStateException::class.java) {
                capture(sessions, calibration = same, confirmed = true, platform = current)
            }
        }
        assertTrue(root.listFiles()!!.isEmpty())
        val saved = capture(sessions, calibration = same, confirmed = true).publish()
        assertEquals(ID, saved.calibrationId)
    }

    @Test
    fun `重开时隔离旧坏档，合法档案仍可绑定采集并导出`() {
        val root = directory.newFolder()
        val good = read(profileZip(sourceDevice = sourceWithSdk(JsonPrimitive("+033"))))
        val store = CalibrationProfileStore(root)
        store.import(good)
        val other = read(profileZip(id = "cal-other"))
        store.import(other)
        val indexFile = File(root, "profile-cal-other/index.json")
        val initial = other.indexBytes.decodeToString()
        for ((value, field) in listOf(
            initial.replaceFirst("\"items\":[{", "\"items\":[{\"calibration_id\":\"$ID\",") to "calibration_id",
            initial.replaceFirst("{", "{\"extra\":" + "[".repeat(64) + "0" + "]".repeat(64) + ",") to "64",
        )) {
            indexFile.writeText(value)
            val reopened = CalibrationProfileStore(root)
            val listing = reopened.list()
            assertEquals(listOf(ID), listing.profiles.map { it.calibrationId })
            assertTrue(listing.problems.single().contains(field))
            assertNull(reopened.find("cal-other"))
            assertEquals(value, indexFile.readText())
        }

        val profile = CalibrationProfileStore(root).find(ID)!!
        assertEquals(33, profile.sourceDevice!!.sdkInt)
        assertArrayEquals(good.indexBytes, profile.indexBytes)
        val sessions = DiagnosticSessionStore(directory.newFolder())
        val saved = capture(sessions, calibration = profile, confirmed = true).publish()
        assertEquals(ID, saved.calibrationId)
        val listing = sessions.listing()
        assertTrue(listing.problems.isEmpty())
        assertEquals(saved, listing.completed.single())
        val archive = directory.newFile()
        archive.outputStream().use { sessions.writeZip(saved, it) }
        assertEquals(5, SessionPackage.open(archive).totalFrames)
    }

    @Test
    fun `observed_camera 按 PC 真实形状解析，结构损坏被拒绝`() {
        val all = read(profileZip(observed = observed(fixedFocus, fixedMode, fixedCrop)))!!.observedCamera!!
        assertEquals(listOf("focus_distance_diopters", "distortion_correction_mode", "crop_region_px"), all.fixed)
        assertTrue(all.review.isEmpty())
        assertTrue(all.hasFixed)
        assertEquals(17, all.framesChecked)
        assertTrue(all.summary().contains("2.000 D"))
        val review = read(profileZip(observed = observed()))!!.observedCamera!!
        assertTrue(review.fixed.isEmpty())
        assertEquals(3, review.review.size)
        assertFalse(review.hasFixed)
        assertTrue(review.summary().contains("待复核"))
        assertTrue(review.verify(result()).isEmpty()) // 待复核字段不核对、也不视为匹配
        assertTrue(read(profileZip(observed = observed(fixedFocus)))!!.observationNote().contains("待复核"))

        fun reject(element: JsonElement, fragment: String) {
            val error = assertThrows(ContractException::class.java) { read(profileZip(observed = element)) }
            assertTrue("实际：${error.message}", error.message!!.contains(fragment))
        }
        reject(JsonObject(observed() - "diagnostic_review"), "缺少 diagnostic_review 列表")
        reject(JsonPrimitive("fixed"), "必须是含 fields 的对象")
        reject(buildJsonObject { put("fields", buildJsonObject { put("focus_distance_diopters", buildJsonObject { put("status", "fixed") }) }) }, "必须带固定值")
        reject(
            buildJsonObject { put("fields", buildJsonObject { put("crop_region_px", buildJsonObject { put("status", "diagnostic_review"); put("value", fixedCrop) }) }) },
            "diagnostic_review 的字段 value 必须为 null",
        )
        reject(
            buildJsonObject {
                put("fields", buildJsonObject {
                    put("focus_distance_diopters", buildJsonObject { put("status", "fixed"); put("value", JsonPrimitive("2.0")) })
                })
            },
            "固定值必须是数值",
        )
        reject(
            buildJsonObject {
                put("fields", buildJsonObject {
                    put("distortion_correction_mode", buildJsonObject { put("status", "fixed"); put("value", fixedMode) })
                })
                put("fixed", buildJsonArray { })
            },
            "fixed 列表",
        )
        reject(JsonObject(observed() + ("fixed" to JsonPrimitive("none"))), "fixed 列表")
        reject(JsonObject(observed() + ("fixed" to buildJsonArray { add(buildJsonObject { }) })), "fixed 列表")
        reject(observed(focus = JsonPrimitive(-1.0)), "有限、非负")
        reject(observed(crop = JsonObject(fixedCrop + ("width" to JsonPrimitive(0)))), "固定值必须是")
    }

    @Test
    fun `source_device 按源会话 device 字段解析，结构损坏被拒绝`() {
        val source = read(profileZip(sourceDevice = sourceDevice()))!!.sourceDevice!!
        assertTrue(source.usable)
        assertEquals(deviceId, source.deviceId)
        assertEquals(model, source.model)
        assertEquals("13", source.release)
        assertEquals(33, source.sdkInt)
        assertNull(source.buildFingerprint)
        assertEquals("pc-owner", source.operator)
        assertTrue(source.summary().contains("device_id=$deviceId"))
        assertTrue(source.summary().contains("Android 13"))
        assertTrue(read(profileZip(sourceDevice = sourceDevice()))!!.deviceNote().contains("须确认同一实物设备"))
        // 仅 device_id 也可用；缺少 device_id 则不可用但可导入（只能凭确认绑定）
        assertTrue(read(profileZip(sourceDevice = buildJsonObject { put("device_id", deviceId) }))!!.sourceDevice!!.usable)
        val unusable = read(profileZip(sourceDevice = sourceDevice(id = null)))!!.sourceDevice!!
        assertFalse(unusable.usable)
        assertTrue(read(profileZip(sourceDevice = sourceDevice(id = null)))!!.deviceNote().contains("缺少 device_id"))

        val notObject = assertThrows(ContractException::class.java) { read(profileZip(sourceDevice = JsonPrimitive(deviceId))) }
        assertTrue(notObject.message!!.contains("source_device 必须是对象"))
        val badType = assertThrows(ContractException::class.java) { read(profileZip(sourceDevice = buildJsonObject { put("device_id", 42) })) }
        assertTrue(badType.message!!.contains("device_id 必须是字符串"))
    }

    @Test
    fun `PC calibrate 合成产物形状在 Kotlin 中复现，合成来源被拒绝且 observed_camera 可解析`() {
        // 按 PC `make-sample` + `calibrate` 的实际输出形状复现（实跑记录见 docs/human/h05 §8：synthetic、cal-fixture-0001、
        // 18 帧、observed_camera 三项 diagnostic_review、无 source_device）；仓库不保存 PC 中间产物 ZIP。
        val id = "cal-fixture-0001"
        val camera = "camera_intrinsics.json" to entryBody("camera_intrinsics", status = "synthetic", provenance = "synthetic", id = id)
        val screen = "screen_mapping.json" to entryBody("screen_mapping", status = "synthetic", provenance = "synthetic", id = id)
        fun item(name: String, kind: String, bytes: ByteArray) = buildJsonObject {
            put("kind", kind); put("status", "synthetic"); put("file", name); put("sha256", JsonUtil.sha256Hex(bytes))
        }
        val indexBytes = index(
            listOf(camera, screen), id = id, provenance = "synthetic", observed = observed(frames = 18),
            itemOverrides = listOf(item(camera.first, "camera_intrinsics", camera.second), item(screen.first, "screen_mapping", screen.second)),
        )
        // 合成档案按规则拒绝套用；observed_camera 结构可解析且与 PC 结论一致
        val rejected = assertThrows(ContractException::class.java) { read(zip(indexBytes, camera, screen)) }
        assertTrue(rejected.message!!.contains("provenance=synthetic"))
        val conditions = Json.parseToJsonElement(indexBytes.decodeToString()).jsonObject["applicable_conditions"]!!.jsonObject
        val parsed = ObservedCamera.parse(conditions["observed_camera"], "pc")!!
        assertEquals(18, parsed.framesChecked)
        assertTrue(parsed.fixed.isEmpty())
        assertEquals(3, parsed.review.size)
        assertTrue(parsed.fields.getValue("focus_distance_diopters").reason!!.contains("全部 18 帧"))
        // PC 当前产物未写入 source_device：按旧档处理（需人工确认同一实物设备，仅诊断）
        assertNull(SourceDevice.parse(conditions["source_device"], "pc"))
    }

    // ------------------------------------------------------------------ 持久化：冲突或损坏保留旧档

    @Test
    fun `导入落盘可离线列出，目录名为受限 ID，冲突与损坏保留旧档`() {
        val root = directory.newFolder()
        val store = CalibrationProfileStore(root)
        val good = read(profileZip())!!
        store.import(good)
        val dir = File(root, "profile-$ID")
        assertTrue(dir.isDirectory)
        assertEquals("profile-$ID", store.directoryName(ID))
        assertEquals(listOf(ID), store.list().profiles.map { it.calibrationId })
        assertTrue(store.list().problems.isEmpty())
        assertArrayEquals(good.items[1].bytes, store.find(ID)!!.items[1].bytes)
        // 非法 ID 不能作目录名
        assertThrows(IllegalArgumentException::class.java) { store.directoryName("cal/01") }

        // 同 ID 同内容：幂等；同 ID 不同内容：拒绝且旧档原样保留
        store.import(good)
        assertEquals(1, root.listFiles()!!.count { it.isDirectory })
        val other = read(zip(index(listOf("screen_mapping.json" to entryBody("screen_mapping"), "gray_response.json" to "{}".toByteArray())), "screen_mapping.json" to entryBody("screen_mapping"), "gray_response.json" to "{}".toByteArray()))!!
        val conflict = assertThrows(IllegalStateException::class.java) { store.import(other) }
        assertTrue(conflict.message!!.contains("未覆盖"))
        assertTrue(conflict.message!!.contains("新的 calibration_id"))
        assertArrayEquals(good.items[1].bytes, store.find(ID)!!.items[1].bytes)

        // 进程中断遗留的暂存目录被回收；无关目录不动。
        val orphan = File(root, "importing-${UUID.randomUUID()}").apply { check(mkdir()); resolve("index.json").writeText("{}") }
        val unrelated = File(root, "importing-unrelated").apply { check(mkdir()) }
        CalibrationProfileStore(root).recoverInterrupted()
        assertFalse(orphan.exists())
        assertTrue(unrelated.isDirectory)

        // 已落盘档案损坏：跳过并报告问题，其他档案仍可读；同 ID 再导入被拒绝，损坏目录原样保留（不删除、不覆盖）
        File(dir, "gray_response.json").writeText("broken")
        val listing = store.list()
        assertTrue(listing.profiles.isEmpty())
        assertTrue(listing.problems.single { it.contains(dir.name) }.contains("无法读取"))
        assertEquals(2, listing.problems.size)
        assertTrue(listing.problems.contains("无关条目 importing-unrelated，已忽略"))
        val refused = assertThrows(IllegalStateException::class.java) { store.import(good) }
        assertTrue(refused.message!!.contains("无法读取"))
        assertTrue(refused.message!!.contains("未覆盖"))
        assertEquals("broken", File(dir, "gray_response.json").readText())
        // 其他 ID 的档案仍可导入
        val second = read(profileZip(id = "cal-second-0002"))!!
        store.import(second)
        assertEquals(listOf("cal-second-0002"), store.list().profiles.map { it.calibrationId })
        assertTrue(root.listFiles()!!.count { it.name.startsWith("importing-") && it.name != unrelated.name } == 0)
        // 目录名与 index 的 calibration_id 不一致：报问题不静默
        File(root, "profile-cal-mismatch-0003").apply { mkdir() }
        File(root, "profile-cal-mismatch-0003/index.json").writeBytes(second.indexBytes)
        File(root, "profile-cal-mismatch-0003/screen_mapping.json").writeBytes(second.items[0].bytes)
        File(root, "profile-cal-mismatch-0003/gray_response.json").writeBytes(second.items[1].bytes)
        val mismatched = store.list()
        assertTrue(mismatched.problems.single { it.contains("cal-mismatch-0003") }.contains("与目录名不一致"))
        assertEquals(1, mismatched.profiles.size)
    }

    @Test
    fun `并发导入同 ID 档案互斥，不丢档不覆盖`() {
        val root = directory.newFolder()
        val good = read(profileZip())!!
        val changedBytes = profileZip(entryOverride = "gray_response.json" to canonical(buildJsonObject { put("note", "changed") }))
        val changed = read(changedBytes)!!
        assertArrayEquals(good.indexBytes, changed.indexBytes)
        val pool = Executors.newFixedThreadPool(8)
        try {
            val tasks = (0 until 24).map { i ->
                val p = if (i % 2 == 0) good else changed
                pool.submit(Callable<Boolean> { runCatching { CalibrationProfileStore(root).import(p) }.isSuccess })
            }
            assertEquals(12, tasks.count { it.get() })
        } finally {
            pool.shutdownNow()
        }
        val dirs = root.listFiles()!!.filter { it.isDirectory }
        assertEquals(listOf("profile-$ID"), dirs.map { it.name })
        val stored = CalibrationProfileStore(root).list()
        assertEquals(listOf(ID), stored.profiles.map { it.calibrationId })
        assertTrue(stored.problems.isEmpty())
        val keep = stored.profiles.single()
        // 再次导入同内容幂等、不同内容拒绝，与串行语义一致
        fun grayResponse(profile: CalibrationProfile) = profile.items.single { it.file == "gray_response.json" }.bytes
        val winner = listOf(good, changed).single { grayResponse(it).contentEquals(grayResponse(keep)) }
        val loser = if (winner === good) changed else good
        assertArrayEquals(winner.indexBytes, keep.indexBytes)
        CalibrationProfileStore(root).import(winner)
        assertThrows(IllegalStateException::class.java) { CalibrationProfileStore(root).import(loser) }
        assertArrayEquals(grayResponse(winner), grayResponse(CalibrationProfileStore(root).find(ID)!!))
    }

    // ------------------------------------------------------------------ 会话绑定

    @Test
    fun `绑定旧档案须经确认同一实物设备，写入原样标定且会话仍为 diagnostic 并通过两端同一校验`() {
        val sessions = DiagnosticSessionStore(directory.newFolder())
        val profile = read(profileZip())!! // 旧档案：无 observed_camera、无 source_device
        val indexBytes = profile.indexBytes
        val itemBytes = profile.items[1].bytes

        // 未确认：拒绝绑定且不写入任何帧
        val unconfirmed = DiagnosticSessionStore(directory.newFolder())
        val error = assertThrows(IllegalStateException::class.java) { capture(unconfirmed, calibration = profile) }
        assertTrue(error.message!!.contains("未记录源设备标识"))
        assertTrue(error.message!!.contains("确认「同一实物设备」"))
        assertTrue(unconfirmed.completed().isEmpty())

        val saved = capture(sessions, calibration = profile, confirmed = true).publish()
        assertEquals(ID, saved.calibrationId)
        assertTrue(saved.bindingNote!!.contains("操作者确认同一实物设备"))
        assertTrue(saved.bindingNote!!.contains("未经核验，仅诊断"))
        assertTrue(saved.bindingNote!!.contains("未记录观测条件"))
        val archive = directory.newFile()
        archive.outputStream().use { sessions.writeZip(saved, it) }
        val parsed = SessionPackage.open(archive)
        assertEquals("diagnostic", parsed.supportStatus)
        assertEquals(configHash, sessions.configHashOf(saved))
        ZipFile(archive).use { zip ->
            fun text(name: String) = zip.getInputStream(zip.getEntry(name)).reader().readText()
            val session = Json.parseToJsonElement(text("session.json")).jsonObject
            assertEquals(JsonPrimitive(true), session["calibration"]!!.jsonObject["present"])
            assertEquals(JsonPrimitive(ID), session["calibration"]!!.jsonObject["calibration_id"])
            assertArrayEquals(indexBytes, zip.getInputStream(zip.getEntry("calibration/index.json")).readBytes())
            assertArrayEquals(itemBytes, zip.getInputStream(zip.getEntry("calibration/gray_response.json")).readBytes())
            assertEquals(JsonPrimitive(ID), Json.parseToJsonElement(text("recipe.json")).jsonObject["applicable_calibration_id"])
            val attemptPath = zip.entries().asSequence().map { it.name }.first { it.endsWith("/attempt.json") }
            assertEquals(JsonPrimitive(ID), Json.parseToJsonElement(text(attemptPath)).jsonObject["calibration_id"])
            val binding = Json.parseToJsonElement(text("experiment.json")).jsonObject["entries"]!!.jsonArray.single().jsonObject
            assertEquals(JsonPrimitive(true), binding["bound"])
            assertEquals(JsonPrimitive("absent"), binding["device_evidence"])
            assertEquals(JsonPrimitive(true), binding["same_device_confirmed"])
            assertEquals(JsonPrimitive(false), binding["observed_camera_checked"])
        }
        assertEquals(saved.bindingNote, sessions.completed().single().bindingNote)
    }

    @Test
    fun `配置不匹配明确报告两侧取值且不写入任何帧`() {
        val root = directory.newFolder()
        val sessions = DiagnosticSessionStore(root)
        val other = read(profileZip(hash = "a".repeat(64), sourceDevice = sourceDevice()))!!
        val error = assertThrows(IllegalStateException::class.java) { capture(sessions, calibration = other, confirmed = true) }
        assertTrue(error.message!!.contains("标定/配置不匹配"))
        assertTrue(error.message!!.contains("a".repeat(64)))
        assertTrue(error.message!!.contains(configHash))
        assertTrue(root.listFiles().orEmpty().isEmpty())
    }

    @Test
    fun `源设备标识一致且经确认才绑定，固件或设备不同不能静默绑定`() {
        val profile = read(profileZip(sourceDevice = sourceDevice()))!!
        // (a) 标识一致但未经确认：拒绝，不写入
        val rootA = directory.newFolder()
        val a = assertThrows(IllegalStateException::class.java) { capture(DiagnosticSessionStore(rootA), calibration = profile) }
        assertTrue(a.message!!.contains("同型号同固件的多台设备标识相同"))
        assertTrue(rootA.listFiles().orEmpty().isEmpty())
        // (b) 标识一致 + 确认：绑定，并在 experiment.json 记录证据
        val sessionsB = DiagnosticSessionStore(directory.newFolder())
        val savedB = capture(sessionsB, calibration = profile, confirmed = true).publish()
        assertTrue(savedB.bindingNote!!.contains("源设备标识一致"))
        assertTrue(savedB.bindingNote!!.contains("操作者已确认同一实物设备"))
        val archive = directory.newFile()
        archive.outputStream().use { sessionsB.writeZip(savedB, it) }
        ZipFile(archive).use { zip ->
            val binding = Json.parseToJsonElement(zip.getInputStream(zip.getEntry("experiment.json")).reader().readText())
                .jsonObject["entries"]!!.jsonArray.single().jsonObject
            assertEquals(JsonPrimitive("matched"), binding["device_evidence"])
            assertEquals(JsonPrimitive(deviceId), binding["source_device_id"])
            assertEquals(JsonPrimitive(true), binding["same_device_confirmed"])
            assertEquals(JsonPrimitive(true), binding["bound"])
        }
        // (c) 固件更新（device_id 由新指纹派生）即使确认也拒绝
        val c = assertThrows(IllegalStateException::class.java) {
            capture(DiagnosticSessionStore(directory.newFolder()), calibration = profile, confirmed = true, deviceId = "android:fedcba9876543210")
        }
        assertTrue(c.message!!.contains("device_id=android:0123456789abcdef ≠ 本机 android:fedcba9876543210"))
        assertTrue(c.message!!.contains("系统更新"))
        // (d) 型号不同 / (e) Android 版本不同 / (f) 固件指纹不同
        val d = assertThrows(IllegalStateException::class.java) {
            capture(DiagnosticSessionStore(directory.newFolder()), calibration = profile, confirmed = true, model = "other-model")
        }
        assertTrue(d.message!!.contains("型号=other-model") || d.message!!.contains("型号=$model"))
        val e = assertThrows(IllegalStateException::class.java) {
            capture(DiagnosticSessionStore(directory.newFolder()), calibration = profile, confirmed = true, platform = buildJsonObject { put("version_release", "14"); put("sdk_int", 34) })
        }
        assertTrue(e.message!!.contains("Android 版本"))
        val withPrint = read(profileZip(sourceDevice = sourceDevice(fingerprint = "vendor/test/device:13/build")))!!
        val f = assertThrows(IllegalStateException::class.java) {
            capture(DiagnosticSessionStore(directory.newFolder()), calibration = withPrint, confirmed = true, fingerprint = "vendor/test/device:13/other")
        }
        assertTrue(f.message!!.contains("固件指纹"))
        val samePrint = capture(
            DiagnosticSessionStore(directory.newFolder()), calibration = withPrint, confirmed = true, fingerprint = "vendor/test/device:13/build",
        ).publish()
        assertEquals(ID, samePrint.calibrationId)
        // (g) 源设备记录缺 device_id：只能凭确认绑定，并明确标注未经核验
        val unusable = read(profileZip(sourceDevice = sourceDevice(id = null)))!!
        assertThrows(IllegalStateException::class.java) { capture(DiagnosticSessionStore(directory.newFolder()), calibration = unusable) }
        val g = capture(DiagnosticSessionStore(directory.newFolder()), calibration = unusable, confirmed = true).publish()
        assertTrue(g.bindingNote!!.contains("缺少 device_id"))
        assertTrue(g.bindingNote!!.contains("未经核验，仅诊断"))
    }

    @Test
    fun `固定观测条件一致时绑定生效，不一致或无法核对时不套用`() {
        val profile = read(profileZip(observed = observed(fixedFocus, fixedMode, fixedCrop), sourceDevice = sourceDevice()))!!
        assertTrue(profile.observedCamera!!.hasFixed)
        assertTrue(profile.observationNote().contains("固定条件"))
        assertNull(profile.reviewNote())

        fun run(label: String, results: List<JsonObject?>): Pair<DiagnosticSessionStore.Completed, File> {
            val sessions = DiagnosticSessionStore(directory.newFolder())
            val saved = capture(sessions, calibration = profile, confirmed = true, captureResult = { results[it] }).publish()
            val archive = directory.newFile()
            archive.outputStream().use { sessions.writeZip(saved, it) }
            return saved to archive
        }
        fun assertUnbound(label: String, saved: DiagnosticSessionStore.Completed, archive: File, vararg fragments: String) {
            assertNull("$label calibration_id", saved.calibrationId)
            val note = saved.bindingNote!!
            fragments.forEach { assertTrue("$label：$note", note.contains(it)) }
            ZipFile(archive).use { zip ->
                assertNull("$label calibration files", zip.getEntry("calibration/index.json"))
                val session = Json.parseToJsonElement(zip.getInputStream(zip.getEntry("session.json")).reader().readText()).jsonObject
                assertEquals(JsonPrimitive(false), session["calibration"]!!.jsonObject["present"])
                assertEquals(JsonNull, session["calibration"]!!.jsonObject["calibration_id"])
                val recipe = Json.parseToJsonElement(zip.getInputStream(zip.getEntry("recipe.json")).reader().readText()).jsonObject
                assertEquals(JsonNull, recipe["applicable_calibration_id"])
                val attemptPath = zip.entries().asSequence().map { it.name }.first { it.endsWith("/attempt.json") }
                assertEquals(JsonNull, Json.parseToJsonElement(zip.getInputStream(zip.getEntry(attemptPath)).reader().readText()).jsonObject["calibration_id"])
                val binding = Json.parseToJsonElement(zip.getInputStream(zip.getEntry("experiment.json")).reader().readText())
                    .jsonObject["entries"]!!.jsonArray.single().jsonObject
                assertEquals(JsonPrimitive(false), binding["bound"])
                assertTrue(binding["problems"]!!.jsonArray.isNotEmpty())
                assertEquals(JsonPrimitive(true), binding["observed_camera_checked"])
            }
        }
        // 全部一致（焦点在容差内）→ 绑定生效
        val (ok, _) = run("ok", listOf(result(focus = 2.01), result(), result(), result(), result()))
        assertEquals(ID, ok.calibrationId)
        assertTrue(ok.bindingNote!!.contains("固定条件一致"))
        assertFalse(ok.bindingNote!!.contains("待复核"))
        // 第 3 帧焦点切换 → 不套用
        val (focus, focusZip) = run("focus", listOf(result(), result(), result(focus = 1.0), result(), result()))
        assertUnbound("focus", focus, focusZip, "未套用", "第 3 帧 focus_distance_diopters", "1.000 D", "2.000 D", "重新采集")
        // 帧缺少 crop_region_px → 无法核对
        val (missing, missingZip) = run("missing", listOf(result(), result(crop = null), result(), result(), result()))
        assertUnbound("missing", missing, missingZip, "第 2 帧 crop_region_px", "无法核对")
        // 裁切或畸变校正不同 → 不套用
        val (crop, cropZip) = run("crop", listOf(result(), result(), result(), result(crop = buildJsonObject { put("left", 0); put("top", 0); put("width", 2000); put("height", 1500) }), result()))
        assertUnbound("crop", crop, cropZip, "第 4 帧 crop_region_px", "width=2000")
        val (mode, modeZip) = run("mode", listOf(result(), result(mode = 0), result(), result(), result()))
        assertUnbound("mode", mode, modeZip, "第 2 帧 distortion_correction_mode", "0(OFF)", "2(HIGH_QUALITY)")
        val strings = JsonObject(result() + mapOf(
            "focus_distance_diopters" to JsonPrimitive("2.0"),
            "distortion_correction_mode" to JsonPrimitive("2"),
        ))
        val (wrongType, wrongTypeZip) = run("wrongType", listOf(strings, result(), result(), result(), result()))
        assertUnbound("wrongType", wrongType, wrongTypeZip, "2 处", "第 1 帧 focus_distance_diopters", "无法核对")
        // 不套用的会话仍通过两端同一校验
        assertEquals("diagnostic", SessionPackage.open(focusZip).supportStatus)
    }

    @Test
    fun `无法识别的新固定条件阻止套用档案并保留诊断数据`() {
        val profile = read(profileZip(observed = buildJsonObject {
            put("fields", buildJsonObject {
                put("future_camera_condition", buildJsonObject {
                    put("status", "fixed")
                    put("value", 1)
                })
            })
            put("fixed", buildJsonArray { add(JsonPrimitive("future_camera_condition")) })
            put("diagnostic_review", buildJsonArray { })
        }))
        val sessions = DiagnosticSessionStore(directory.newFolder())
        val saved = capture(sessions, calibration = profile, confirmed = true).publish()
        assertNull(saved.calibrationId)
        assertTrue(saved.bindingNote!!.contains("不识别的条件 future_camera_condition"))
        val archive = directory.newFile()
        archive.outputStream().use { sessions.writeZip(saved, it) }
        assertEquals("diagnostic", SessionPackage.open(archive).supportStatus)
        ZipFile(archive).use { assertNull(it.getEntry("calibration/index.json")) }
    }

    @Test
    fun `待复核字段不视为已匹配但允许绑定并提示`() {
        val review = read(profileZip(observed = observed(), sourceDevice = sourceDevice()))!!
        assertFalse(review.observedCamera!!.hasFixed)
        val sessions = DiagnosticSessionStore(directory.newFolder())
        val saved = capture(sessions, calibration = review, confirmed = true).publish()
        assertEquals(ID, saved.calibrationId)
        assertTrue(saved.bindingNote!!.contains("待复核"))
        assertTrue(saved.bindingNote!!.contains("未核验，仅诊断"))
        assertFalse(saved.bindingNote!!.contains("固定条件一致"))
        // 部分 fixed、部分 review：fixed 核对生效，review 仍提示待复核
        val partial = read(profileZip(observed = observed(fixedFocus, fixedMode), sourceDevice = sourceDevice()))!!
        val partialSaved = capture(
            DiagnosticSessionStore(directory.newFolder()), calibration = partial, confirmed = true, captureResult = { result() },
        ).publish()
        assertEquals(ID, partialSaved.calibrationId)
        assertTrue(partialSaved.bindingNote!!.contains("固定条件一致"))
        assertTrue(partialSaved.bindingNote!!.contains("待复核：裁切区域"))
        val partialBad = capture(
            DiagnosticSessionStore(directory.newFolder()), calibration = partial, confirmed = true,
            captureResult = { listOf(result(), result(mode = 1), result(), result(), result())[it] },
        ).publish()
        assertNull(partialBad.calibrationId)
        assertTrue(partialBad.bindingNote!!.contains("第 2 帧 distortion_correction_mode"))
    }

    @Test
    fun `诊断采集继续支持无标定并记录人工操作条目`() {
        val sessions = DiagnosticSessionStore(directory.newFolder())
        val saved = capture(
            sessions,
            notes = CaptureNotes("tester", listOf(buildJsonObject {
                put("kind", "calibration_capture")
                put("purpose", "holdout")
                put("pose_label", "右上倾斜")
                put("note", "留出姿态")
            })),
        ).publish()
        val archive = directory.newFile()
        archive.outputStream().use { sessions.writeZip(saved, it) }
        assertEquals("diagnostic", SessionPackage.open(archive).supportStatus)
        assertNull(saved.calibrationId)
        assertNull(saved.bindingNote)
        ZipFile(archive).use { zip ->
            fun text(name: String) = zip.getInputStream(zip.getEntry(name)).reader().readText()
            assertNull(zip.getEntry("calibration/index.json"))
            val session = Json.parseToJsonElement(text("session.json")).jsonObject
            assertEquals(JsonPrimitive(false), session["calibration"]!!.jsonObject["present"])
            assertEquals(JsonNull, Json.parseToJsonElement(text("recipe.json")).jsonObject["applicable_calibration_id"])
            val experiment = Json.parseToJsonElement(text("experiment.json")).jsonObject
            assertEquals(JsonPrimitive("tester"), experiment["operator"])
            val entry = experiment["entries"]!!.jsonArray.single().jsonObject
            assertEquals(JsonPrimitive("holdout"), entry["purpose"])
            assertEquals(JsonPrimitive("右上倾斜"), entry["pose_label"])
        }
    }

    @Test
    fun `连续采集的拟合和留出姿态分别出包且可沿用设备尺寸`() {
        val sessions = DiagnosticSessionStore(directory.newFolder())
        val size = MeasuredScreenSize(140.0, 210.0)
        val fit = calibrationCaptureNotes("tester", CalibrationCapturePurpose.FIT, "cal-01", "正视居中", size)
        val holdout = calibrationCaptureNotes("tester", CalibrationCapturePurpose.HOLDOUT, "cal-02", "右上倾斜", size)
        for ((notes, expected) in listOf(fit to listOf("fit", "cal-01", "正视居中"), holdout to listOf("holdout", "cal-02", "右上倾斜"))) {
            val saved = capture(sessions, notes = notes).publish()
            val archive = directory.newFile()
            archive.outputStream().use { sessions.writeZip(saved, it) }
            ZipFile(archive).use { zip ->
                val text = zip.getInputStream(zip.getEntry("experiment.json")).reader().use { it.readText() }
                val entries = Json.parseToJsonElement(text).jsonObject.getValue("entries").jsonArray.map { it.jsonObject }
                assertEquals(listOf("pose", "setup"), entries.map { it.getValue("kind").jsonPrimitive.content })
                val (pose, setup) = entries
                assertEquals(expected, listOf("purpose", "run_label", "pose_label").map { pose.getValue(it).jsonPrimitive.content })
                assertEquals(
                    buildJsonObject { put("present", true); put("width_mm", 140.0); put("height_mm", 210.0) },
                    setup["screen_measured_mm"],
                )
            }
        }
        val unknown = calibrationCaptureNotes("", CalibrationCapturePurpose.FIT, "", "", null)
        assertEquals("unknown", unknown.operator)
        assertEquals(JsonPrimitive("unknown"), unknown.entries[0]["pose_label"])
        assertEquals(buildJsonObject { put("present", false) }, unknown.entries[1]["screen_measured_mm"])
    }

    // ------------------------------------------------------------------ 辅助

    private fun capture(
        store: DiagnosticSessionStore,
        calibration: CalibrationProfile? = null,
        notes: CaptureNotes = CaptureNotes(),
        deviceId: String = this.deviceId,
        model: String = this.model,
        platform: JsonObject = this.platform,
        fingerprint: String? = null,
        confirmed: Boolean = false,
        captureResult: (Int) -> JsonObject? = { JsonObject(emptyMap()) },
    ): DiagnosticSessionStore.Attempt {
        val attempt = store.begin(deviceId, model, camera, stream, request, display, platform, calibration, notes, DiagnosticCaptureRecipe, confirmed, fingerprint)
        for ((index, pattern) in DiagnosticCaptureRecipe.patterns.withIndex()) {
            val posted = 1L + index * 1_000_000_000L
            attempt.append(
                pattern, posted, posted + 300_000_000L,
                DiagnosticFrame(
                    CapturePixels(posted + 500_000_000L, 2, 2, raw),
                    CaptureMetadata(posted + 500_000_000L, null, captureResult(index) ?: JsonObject(emptyMap())),
                ),
            )
        }
        attempt.prepare()
        return attempt
    }

    /** 手工拼装不压缩 ZIP（stored，小端字节序），用于构造 ZipOutputStream 拒绝写入的重名条目。 */
    private fun storedZip(vararg entries: Pair<String, ByteArray>): ByteArray {
        val out = ByteArrayOutputStream()
        val central = ByteArrayOutputStream()
        val crc = java.util.zip.CRC32()
        fun le16(b: ByteArrayOutputStream, v: Int) {
            b.write(v and 0xff)
            b.write((v shr 8) and 0xff)
        }
        fun le32(b: ByteArrayOutputStream, v: Int) {
            le16(b, v)
            le16(b, v shr 16)
        }
        fun header(b: ByteArrayOutputStream, signature: Int, centralOnly: Boolean, nameBytes: ByteArray, size: Int, offset: Int) {
            le32(b, signature)
            le16(b, if (centralOnly) 0x031e else 0x0014)
            if (centralOnly) le16(b, 0x0014)
            le16(b, 0)
            le16(b, 0)
            le16(b, 0)
            le16(b, 0x21)
            le32(b, crc.value.toInt())
            le32(b, size)
            le32(b, size)
            le16(b, nameBytes.size)
            le16(b, 0)
            if (centralOnly) {
                le16(b, 0)
                le16(b, 0)
                le32(b, 0)
                le32(b, offset)
            }
            b.write(nameBytes)
        }
        val indexBytes = index(entries.toList())
        listOf("index.json" to indexBytes, *entries).forEach { (name, bytes) ->
            crc.reset()
            crc.update(bytes)
            val offset = out.size()
            val nameBytes = name.encodeToByteArray()
            header(out, 0x04034b50, centralOnly = false, nameBytes, bytes.size, offset)
            out.write(bytes)
            header(central, 0x02014b50, centralOnly = true, nameBytes, bytes.size, offset)
        }
        val centralBytes = central.toByteArray()
        out.write(centralBytes)
        val centralOffset = out.size() - centralBytes.size
        le32(out, 0x06054b50)
        le16(out, 0)
        le16(out, 0)
        le16(out, entries.size + 1)
        le16(out, entries.size + 1)
        le32(out, centralBytes.size)
        le32(out, centralOffset)
        le16(out, 0)
        return out.toByteArray()
    }
}
