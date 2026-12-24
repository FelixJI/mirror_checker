package org.mirrorchecker.contracts

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.File
import java.util.zip.ZipEntry
import java.util.zip.ZipInputStream
import java.util.zip.ZipOutputStream

/**
 * 与 Python 端（tests/python/test_session_validate.py）对应的契约校验测试。
 * 两端读取同一份 tests/fixtures/synthetic_session_v1.zip（PR-01 验收项）。
 */
class SessionPackageTest {

    private val fixturePath: String =
        requireNotNull(System.getProperty("mirror.fixture")) { "缺少 mirror.fixture 系统属性" }

    private fun fixtureFile(): File = File(fixturePath)

    private fun readEntries(file: File): LinkedHashMap<String, ByteArray> {
        val entries = LinkedHashMap<String, ByteArray>()
        ZipInputStream(file.inputStream().buffered()).use { stream ->
            while (true) {
                val entry = stream.nextEntry ?: break
                if (!entry.isDirectory) entries[entry.name] = stream.readBytes()
            }
        }
        return entries
    }

    /** 生成被篡改的会话副本；fixManifest=true 时同步修复清单哈希以暴露更深层契约错误。 */
    private fun rewritten(
        changes: Map<String, ByteArray?>,
        fixManifest: Boolean = true,
        block: (File) -> Unit,
    ) {
        val entries = readEntries(fixtureFile())
        for ((name, content) in changes) {
            if (content == null) entries.remove(name) else entries[name] = content
        }
        if (fixManifest && entries.containsKey("session.json")) {
            val session = Json.parseToJsonElement(entries.getValue("session.json").decodeToString()) as JsonObject
            val files = entries.filterKeys { it != "session.json" }.map { (path, content) ->
                buildJsonObject {
                    put("path", path)
                    put("sha256", JsonUtil.sha256Hex(content))
                    put("size_bytes", content.size)
                }
            }
            val updated = withObject(session, "files", JsonArray(files))
            entries["session.json"] = prettyJson(updated).encodeToByteArray()
        }
        val temp = File.createTempFile("tampered", ".zip").apply { deleteOnExit() }
        ZipOutputStream(temp.outputStream().buffered()).use { stream ->
            for ((name, content) in entries) {
                stream.putNextEntry(ZipEntry(name))
                stream.write(content)
                stream.closeEntry()
            }
        }
        block(temp)
    }

    private fun prettyJson(obj: JsonObject): String {
        // 测试辅助：与生成器的缩进形式保持一致即可，校验只依赖解析结果
        return obj.toString()
    }

    private fun editSessionJson(mutate: (JsonObject) -> JsonObject): ByteArray {
        val session = Json.parseToJsonElement(readEntries(fixtureFile()).getValue("session.json").decodeToString()) as JsonObject
        return prettyJson(mutate(session)).encodeToByteArray()
    }

    private fun editJson(path: String, mutate: (JsonObject) -> JsonObject): ByteArray {
        val obj = Json.parseToJsonElement(readEntries(fixtureFile()).getValue(path).decodeToString()) as JsonObject
        return prettyJson(mutate(obj)).encodeToByteArray()
    }

    private fun withObject(obj: JsonObject, key: String, value: JsonElement): JsonObject =
        JsonObject(obj.toMutableMap().apply { put(key, value) })

    @Test
    fun `纳秒时间戳仅接受 JSON 字符串`() {
        val ns = "9007199254740993"
        assertEquals(ns, Contracts.checkNsTimestamp(JsonPrimitive(ns), "timestamp", "frame"))
        try {
            Contracts.checkNsTimestamp(Json.parseToJsonElement(ns), "timestamp", "frame")
            fail("JSON 数值必须被拒绝")
        } catch (e: ContractException) {
            assertTrue(e.message!!.contains("frame: timestamp"))
        }
    }

    @Test
    fun `范例会话在 Android 端可解析并校验通过`() {
        val pkg = SessionPackage.open(fixtureFile())
        assertEquals("5f2c1a4e-8b3d-4c6a-9e0f-1a2b3c4d5e6f", pkg.sessionId)
        assertEquals("synthetic", pkg.provenance)
        assertEquals("complete", pkg.captureStatus)
        assertEquals(1, pkg.attemptCount)
        assertEquals(18, pkg.totalFrames)
        assertTrue(pkg.manifestFileCount > 0)
    }

    @Test
    fun `会话和已登记的元数据都拒绝非 JSON 字面值与未转义控制符`() {
        val entries = readEntries(fixtureFile())
        fun extra(path: String, value: String): ByteArray {
            val source = entries.getValue(path).decodeToString()
            return source.replaceFirst("{", "{\"extra\":[$value],").encodeToByteArray()
        }
        for (invalid in listOf("UNKNOWN", "True", "01", "+1", "-.2", "1.", "3e-", "NaN", "\"a\tb\"", "\"a\u0000b\"")) {
            rewritten(mapOf("session.json" to extra("session.json", invalid)), fixManifest = false) { file ->
                val error = assertThrows(ContractException::class.java) { SessionPackage.open(file) }
                assertTrue(error.message, error.message!!.contains("session.json"))
            }
        }
        // 同步更新既有文件登记，以验证即便文件字节与清单一致也要检查正文。
        rejects(mapOf("experiment.json" to extra("experiment.json", "3e-")), "experiment.json", "JSON")
    }

    @Test
    fun `会话头及坐标说明必须是非空字符串`() {
        fun reject(session: ByteArray, key: String) {
            rewritten(mapOf("session.json" to session), fixManifest = false) { file ->
                val error = assertThrows(ContractException::class.java) { SessionPackage.open(file) }
                assertTrue(error.message, error.message!!.contains(key))
            }
        }
        for (key in listOf("session_id", "created_utc", "provenance", "transfer_status")) {
            reject(editSessionJson { JsonObject(it - key) }, key)
        }
        for (bad in listOf(null, JsonPrimitive("ms"), JsonPrimitive(1))) {
            reject(editSessionJson { session ->
                val units = session.getValue("units") as JsonObject
                withObject(session, "units", if (bad == null) JsonObject(units - "time") else withObject(units, "time", bad))
            }, "time")
        }
        for (key in listOf("image_coordinates", "screen_coordinates", "mirror_frame")) {
            for (bad in listOf(JsonPrimitive(""), JsonPrimitive(0), JsonPrimitive(false))) {
                reject(editSessionJson { session ->
                    val conv = session.getValue("coordinate_conventions") as JsonObject
                    withObject(session, "coordinate_conventions", withObject(conv, key, bad))
                }, key)
            }
        }
    }

    @Test
    fun `元数据同样限制容器深度并给出超限位置`() {
        val original = readEntries(fixtureFile()).getValue("experiment.json").decodeToString()
        val extra = "{\"nested\":".repeat(64) + "null" + "}".repeat(64)
        val changed = original.replaceFirst("{", "{\"extra\":$extra,")
        rejects(mapOf("experiment.json" to changed.encodeToByteArray()), "experiment.json", "嵌套", "64")
    }

    @Test
    fun `旧清单可以省略配方编号，显式登记时必须为与正文相同的非空白字符串`() {
        fun changed(value: JsonPrimitive?): ByteArray = editSessionJson { session ->
            val ref = session.getValue("recipe") as JsonObject
            val recipe = if (value == null) JsonObject(ref - "recipe_id") else withObject(ref, "recipe_id", value)
            withObject(session, "recipe", recipe)
        }
        rewritten(mapOf("session.json" to changed(null)), fixManifest = false) { file ->
            assertEquals(18, SessionPackage.open(file).totalFrames)
        }
        for (bad in listOf(JsonPrimitive(" "), JsonPrimitive("unrelated"), JsonPrimitive(false))) {
            rewritten(mapOf("session.json" to changed(bad)), fixManifest = false) { file ->
                val error = assertThrows(ContractException::class.java) { SessionPackage.open(file) }
                assertTrue(error.message, error.message!!.contains("recipe_id"))
            }
        }
    }

    private val attemptDir = "patches/P0001/attempts/A001"
    private val attemptPath = "$attemptDir/attempt.json"

    private fun editIndex(
        sessionStatus: String = "complete",
        refs: (JsonObject) -> List<JsonObject>,
    ) = editSessionJson { session ->
        val patch = (session["patches"] as JsonArray).single() as JsonObject
        val ref = (patch["attempts"] as JsonArray).single() as JsonObject
        val changed = withObject(patch, "attempts", JsonArray(refs(ref)))
        val updated = withObject(session, "patches", JsonArray(listOf(changed)))
        withObject(updated, "capture_status", JsonPrimitive(sessionStatus))
    }

    private fun editFrames(change: (Int, JsonObject) -> JsonObject) = editJson(attemptPath) { attempt ->
        val frames = attempt["frames"] as JsonArray
        withObject(attempt, "frames", JsonArray(frames.mapIndexed { i, frame -> change(i, frame as JsonObject) }))
    }

    private fun rejects(changes: Map<String, ByteArray?>, vararg details: String) {
        rewritten(changes) { file ->
            val error = assertThrows(ContractException::class.java) { SessionPackage.open(file) }
            for (detail in details) assertTrue(error.message, error.message!!.contains(detail))
        }
    }

    private val calibrationIndex = Contracts.CALIBRATION_INDEX_PATH

    @Test
    fun `内嵌标定不能通过删除来源把 PC 诊断声称降级为旧式结构`() {
        val timing = "calibration/timing.json"
        val modified = editJson(timing) { withObject(it, "display_stable_during_exposure", JsonPrimitive(true)) }
        rejects(mapOf(timing to modified), "calibration/", "重新导出")
        val upgraded = editJson(calibrationIndex) {
            val conditions = it.getValue("applicable_conditions") as JsonObject
            withObject(it, "applicable_conditions", withObject(conditions, "quantitative_ready", JsonPrimitive(true)))
        }
        rejects(mapOf(calibrationIndex to upgraded), calibrationIndex, "quantitative_ready")
        val forged = editJson(timing) {
            withObject(it, "qualification", buildJsonObject { put("validated", true) })
        }
        rejects(mapOf(timing to forged), timing, "qualification.validated")
    }

    @Test
    fun `内嵌 PC 档不依赖文件名和后续会话号，找回与开包都要核对证据`() {
        val fixture = readEntries(fixtureFile())
        val index = Json.parseToJsonElement(fixture.getValue(calibrationIndex).decodeToString()) as JsonObject
        val old = index.getValue("applicable_conditions") as JsonObject
        val conditions = JsonObject(old + mapOf(
            "quantitative_ready" to JsonPrimitive(false),
            "missing_kinds" to JsonArray(listOf(JsonPrimitive("screen_extrinsics"))),
        ))
        val analyses = Json.parseToJsonElement(File("../testdata/pc-analysis.json").readText()) as JsonObject
        fun item(kind: String) = buildJsonObject {
            for (key in listOf("schema_version", "provenance", "calibration_id", "created_utc")) put(key, index.getValue(key))
            put("status", "synthetic")
            put("kind", kind)
            put("device_config_hash", old.getValue("device_config_hash"))
            put("operator", "测试")
            put("source", buildJsonObject {
                put("generator", "mirror_cli calibrate (PR-06)")
                put("session_id", "other-test-session")
            })
            put("qualification", buildJsonObject { put("validated", false) })
            (analyses.getValue(kind) as JsonObject).forEach { (key, value) -> put(key, value) }
        }
        val screen = "calibration/screen_mapping.json"
        val gray = "calibration/response.json"
        val timing = "calibration/timing.json"
        val docs = mapOf(
            calibrationIndex to withObject(index, "applicable_conditions", conditions),
            screen to item("screen_mapping"),
            gray to item("gray_response"),
            timing to item("display_exposure_timing"),
        )
        val valid = docs.mapValues { it.value.toString().encodeToByteArray() }
        rewritten(valid) { assertEquals(18, SessionPackage.open(it).totalFrames) }
        fun changed(path: String, key: String, value: JsonElement) =
            valid + (path to withObject(docs.getValue(path), key, value).toString().encodeToByteArray())
        val items = index.getValue("items") as JsonArray
        val absent = JsonArray(items.filter { (it as JsonObject)["kind"] != JsonPrimitive("gray_response") })
        val remaining = JsonArray(listOf(JsonPrimitive("screen_extrinsics"), JsonPrimitive("gray_response")))
        val abbreviated = JsonObject(index + mapOf(
            "items" to absent, "applicable_conditions" to withObject(conditions, "missing_kinds", remaining),
        ))
        rejects(valid + mapOf(gray to null, calibrationIndex to abbreviated.toString().encodeToByteArray()), "gray_response")
        val wrongMissing = withObject(conditions, "missing_kinds", JsonArray(emptyList()))
        rejects(changed(calibrationIndex, "applicable_conditions", wrongMissing), calibrationIndex, "missing_kinds")
        rejects(changed(gray, "source", JsonNull), gray, "source.generator")
        rejects(changed(screen, "m_per_px_x", JsonPrimitive(0.0009)), screen, "m_per_px_x")
        rejects(changed(gray, "distinct_levels", JsonPrimitive(100)), gray, "distinct_levels")
        rejects(changed(timing, "clock_domain_relation_verified", JsonPrimitive("false")), timing, "clock_domain_relation_verified")
        rejects(changed(timing, "callback_wait_meets_recipe_min_gap", JsonPrimitive(true)), timing, "callback_wait_meets_recipe_min_gap")
        val otherCount = withObject(conditions, "observed_camera", buildJsonObject {
            put("frames_checked", 18) // 后续会话有 18 帧，标定档内只有 3 帧。
            put("fields", buildJsonObject {})
        })
        rejects(changed(calibrationIndex, "applicable_conditions", otherCount), calibrationIndex, "frames_checked")
        val focus = "focus_distance_diopters"
        fun observation(value: JsonElement) = buildJsonObject {
            put("frames_checked", 3)
            put("fields", buildJsonObject { put(focus, buildJsonObject { put("status", "fixed"); put("value", value) }) })
            put("fixed", JsonArray(listOf(JsonPrimitive(focus))))
            put("diagnostic_review", JsonArray(emptyList()))
        }
        val fixed = observation(JsonPrimitive(2.0))
        for (invalid in listOf(
            observation(JsonNull), observation(JsonPrimitive("2.0")), observation(JsonPrimitive(-1)),
            withObject(fixed, "fixed", JsonArray(emptyList())),
            withObject(fixed, "status", JsonPrimitive("diagnostic_review")),
        )) {
            val bad = withObject(conditions, "observed_camera", invalid)
            rejects(changed(calibrationIndex, "applicable_conditions", bad), calibrationIndex, "observed_camera")
        }
        rewritten(changed(timing, "display_stable_during_exposure", JsonPrimitive(true))) { file ->
            val entries = readEntries(file)
            val manifest = SessionPackage.parseSessionManifest(entries.getValue("session.json"))
            val open = assertThrows(ContractException::class.java) { SessionPackage.open(file) }
            val local = assertThrows(ContractException::class.java) {
                SessionPackage.validateMetadata(manifest) { entries.getValue(it.path) }
            }
            assertEquals(open.message, local.message)
            assertTrue(open.message, open.message!!.contains("display_stable_during_exposure"))
        }
    }

    @Test
    fun `仅修改顶层来源不能把合成包变成设备记录，找回同样拒绝`() {
        val session = editSessionJson { withObject(it, "provenance", JsonPrimitive("device")) }
        rewritten(mapOf("session.json" to session)) { file ->
            val entries = readEntries(file)
            val manifest = SessionPackage.parseSessionManifest(entries.getValue("session.json"))
            val open = assertThrows(ContractException::class.java) { SessionPackage.open(file) }
            val recovery = assertThrows(ContractException::class.java) {
                SessionPackage.validateMetadata(manifest) { entries.getValue(it.path) }
            }
            assertEquals(open.message, recovery.message)
            for (detail in listOf("device.json", "provenance", "session.json", "重新导出", "整组重采")) {
                assertTrue(open.message, open.message!!.contains(detail))
            }
        }
    }

    @Test
    fun `设备引用与各文件来源不能串档`() {
        for (name in listOf("device.json", "recipe.json", "layout.json", calibrationIndex)) {
            val missing = editJson(name) { JsonObject(it - "provenance") }
            val changed = editJson(name) { withObject(it, "provenance", JsonPrimitive("device")) }
            for (bytes in listOf(missing, changed)) {
                rejects(mapOf(name to bytes), name, "provenance", "重新导出")
            }
        }
        for (key in listOf("device", "calibration")) {
            for (value in listOf(JsonNull, JsonPrimitive("different"))) {
                val session = editSessionJson {
                    withObject(it, key, withObject(it.getValue(key) as JsonObject, "${key}_id", value))
                }
                rejects(mapOf("session.json" to session), "session.json", "${key}_id", "重新导出")
            }
        }
    }

    @Test
    fun `相机与扁平流配置矛盾时不应继续核对帧`() {
        for ((key, value) in mapOf(
            "camera_id" to JsonPrimitive("other"), "width_px" to JsonPrimitive(63),
            "height_px" to JsonPrimitive(49), "format" to JsonPrimitive("raw8"),
        )) {
            val device = editJson("device.json") {
                val camera = it.getValue("camera") as JsonObject
                val stream = camera.getValue("stream") as JsonObject
                val changed = if (key == "camera_id") withObject(camera, key, value)
                    else withObject(camera, "stream", withObject(stream, key, value))
                withObject(it, "camera", changed)
            }
            rejects(mapOf("device.json" to device), "device.json", key, "device_config", "重新导出")
        }
    }

    @Test
    fun `校验帧与期望图案时不得将数字强转成字符串`() {
        val label = JsonPrimitive("1")
        val number = JsonPrimitive(1)
        fun first(array: JsonArray, value: JsonPrimitive): JsonArray {
            val item = withObject(array.first() as JsonObject, "pattern_id", value)
            return JsonArray(listOf(item) + array.drop(1))
        }
        val data = readEntries(fixtureFile()).getValue("recipe.json")
        val original = Json.parseToJsonElement(data.decodeToString()) as JsonObject
        val recipe = withObject(original, "patterns", first(original["patterns"] as JsonArray, label))
        val binding = JsonPrimitive(JsonUtil.canonicalSha256Excluding(recipe, "recipe_hash"))
        fun capture(expected: JsonPrimitive, actual: JsonPrimitive) = mapOf(
            "recipe.json" to withObject(recipe, "recipe_hash", binding).toString().encodeToByteArray(),
            "session.json" to editSessionJson {
                withObject(it, "recipe", withObject(it["recipe"] as JsonObject, "recipe_hash", binding))
            },
            attemptPath to editJson(attemptPath) {
                val frames = first(it["frames"] as JsonArray, actual)
                val ids = JsonArray(listOf(expected) + (it["expected_frames"] as JsonArray).drop(1))
                JsonObject(it + mapOf("recipe_hash" to binding, "frames" to frames, "expected_frames" to ids))
            },
        )
        rewritten(capture(label, label)) { assertEquals(18, SessionPackage.open(it).totalFrames) }
        rejects(capture(number, label), "expected_frames")
        rejects(capture(label, number), "frames[0]", "pattern_id")
    }

    // 修改配置或配方后，同步更新既有绑定，避免在待测字段之前就因配方或配置摘要过期失败。
    private fun rebound(changes: Map<String, ByteArray?>): Map<String, ByteArray?> {
        val entries = readEntries(fixtureFile()) + changes
        fun doc(path: String) = Json.parseToJsonElement(entries.getValue(path)!!.decodeToString()) as JsonObject
        val device = doc("device.json")
        val configHash = JsonPrimitive(JsonUtil.canonicalSha256(device.getValue("device_config")))
        val recipe = withObject(doc("recipe.json"), "applicable_device_config_hash", configHash)
        val recipeHash = JsonPrimitive(JsonUtil.canonicalSha256Excluding(recipe, "recipe_hash"))
        val session = doc("session.json")
        val updated = changes.toMutableMap()
        fun update(path: String, obj: JsonObject) { updated[path] = obj.toString().encodeToByteArray() }
        update("device.json", withObject(device, "device_config_hash", configHash))
        update("recipe.json", withObject(recipe, "recipe_hash", recipeHash))
        update("session.json", JsonObject(session + mapOf(
            "device" to withObject(session.getValue("device") as JsonObject, "config_hash", configHash),
            "recipe" to withObject(session.getValue("recipe") as JsonObject, "recipe_hash", recipeHash),
        )))
        update(attemptPath, JsonObject(doc(attemptPath) + mapOf("recipe_hash" to recipeHash, "device_config_hash" to configHash)))
        if (entries[calibrationIndex] != null) {
            val index = doc(calibrationIndex)
            val conditions = index.getValue("applicable_conditions") as JsonObject
            update(calibrationIndex, withObject(index, "applicable_conditions", withObject(conditions, "device_config_hash", configHash)))
        }
        return updated
    }

    @Test
    fun `嵌套流配置不能被相符的扁平字段掩盖，帧编码与目标帧率另计`() {
        fun nested(key: String, value: JsonElement) = rebound(mapOf("device.json" to editJson("device.json") {
            val stream = (it.getValue("camera") as JsonObject).getValue("stream") as JsonObject
            val config = JsonObject((it.getValue("device_config") as JsonObject) + mapOf(
                "stream" to withObject(stream, key, value), "format" to JsonPrimitive("raw8"),
            ))
            withObject(it, "device_config", config)
        }))
        rewritten(nested("target_fps", JsonPrimitive(60))) { assertEquals(18, SessionPackage.open(it).totalFrames) }
        for ((key, value) in mapOf(
            "width_px" to JsonPrimitive(64.0), "height_px" to JsonPrimitive("48"), "format" to JsonPrimitive("raw8"),
        )) {
            rejects(nested(key, value), "device.json", "device_config.stream.$key")
        }
    }

    @Test
    fun `未绑定时配方与尝试必须显式为 null 且不能保留标定引用或文件`() {
        val removed = readEntries(fixtureFile()).keys.filter { it.startsWith("calibration/") }.associateWith { null }
        val absent = buildJsonObject { put("present", false) }
        fun set(obj: JsonObject, key: String, value: JsonElement?) =
            if (value == null) JsonObject(obj - key) else withObject(obj, key, value)
        fun unbound(ref: JsonObject = absent, recipe: JsonElement? = JsonNull, attempt: JsonElement? = JsonNull) =
            rebound(removed + mapOf(
                "session.json" to editSessionJson { withObject(it, "calibration", ref) },
                "recipe.json" to editJson("recipe.json") { set(it, "applicable_calibration_id", recipe) },
                attemptPath to editJson(attemptPath) { set(it, "calibration_id", attempt) },
            ))
        for (ref in listOf(absent, withObject(absent, "calibration_id", JsonNull))) {
            rewritten(unbound(ref)) { assertEquals(18, SessionPackage.open(it).totalFrames) }
        }
        rejects(unbound(withObject(absent, "path", JsonNull)), "calibration.present", "path")
        rejects(unbound(withObject(absent, "calibration_id", JsonPrimitive("other"))), "calibration_id")
        rejects(unbound() + ("calibration/extra" to byteArrayOf(1)), "calibration/", "重新导出")
        for (bad in listOf(null, JsonPrimitive("other"), JsonObject(emptyMap()))) {
            rejects(unbound(recipe = bad), "recipe.json", "applicable_calibration_id", "重新导出")
            rejects(unbound(attempt = bad), attemptPath, "calibration_id", "重新导出")
        }
    }

    @Test
    fun `有标定时即使配方摘要一致也不接受其他标定或空绑定`() {
        for (bad in listOf(JsonNull, JsonPrimitive("other"))) {
            val changed = editJson("recipe.json") { withObject(it, "applicable_calibration_id", bad) }
            rejects(rebound(mapOf("recipe.json" to changed)), "recipe.json", "applicable_calibration_id")
        }
        val bad = editSessionJson {
            withObject(it, "calibration", buildJsonObject { put("present", 1) })
        }
        rejects(mapOf("session.json" to bad), "calibration.present", "布尔值")
    }

    @Test
    fun `标定文件完整且唯一，条目和正文的显式字段都要与索引一致`() {
        val body = "calibration/camera_intrinsics.json"
        fun items(change: (JsonObject, JsonObject) -> List<JsonObject>) = mapOf(
            calibrationIndex to editJson(calibrationIndex) {
                val items = it.getValue("items") as JsonArray
                withObject(it, "items", JsonArray(change(items[0] as JsonObject, items[1] as JsonObject)))
            },
        )
        rejects(items { _, _ -> emptyList() }, calibrationIndex, "items", "非空")
        rejects(items { first, _ -> listOf(first) }, calibrationIndex, "未登记")
        rejects(items { first, _ -> listOf(first, first) }, "items[1]", "kind", "重复")
        rejects(items { a, b -> listOf(a, withObject(b, "file", a.getValue("file"))) }, "items[1]", "file", "重复")
        rejects(items { a, _ -> listOf(withObject(a, "file", JsonPrimitive("index.json"))) }, "items[0]", "file")
        rejects(mapOf(body to null), "items[0]", body)
        for (key in listOf("kind", "status", "provenance", "device_config_hash", "schema_version", "calibration_id")) {
            val bad = JsonPrimitive(if (key == "status") "preliminary" else "other")
            rejects(mapOf(body to editJson(body) { withObject(it, key, bad) }), body, key, "重新导出")
            if (key != "kind") {
                rejects(items { a, _ -> listOf(withObject(a, key, bad)) }, "items[0]", key, "重新导出")
            }
        }
    }

    @Test
    fun `源设备缺少编号的旧档可读，有编号时核对共有记录并隐藏固件指纹`() {
        val android = buildJsonObject { put("version_release", "13"); put("sdk_int", 33) }
        val device = editJson("device.json") {
            JsonObject(it + mapOf("android" to android, "build_fingerprint" to JsonPrimitive("test-firmware-A")))
        }
        val recorded = Json.parseToJsonElement(device.decodeToString()) as JsonObject
        val same = JsonObject(recorded.filterKeys { it in setOf("device_id", "model", "android") })
        fun source(value: JsonElement) = mapOf(
            "device.json" to device,
            calibrationIndex to editJson(calibrationIndex) {
                val conditions = it.getValue("applicable_conditions") as JsonObject
                withObject(it, "applicable_conditions", withObject(conditions, "source_device", value))
            },
        )
        val legacy = buildJsonObject { put("model", "other") }
        for (old in listOf(JsonNull, legacy, withObject(legacy, "device_id", JsonNull),
            withObject(legacy, "device_id", JsonPrimitive(" ")), same)) {
            rewritten(source(old)) { assertEquals(18, SessionPackage.open(it).totalFrames) }
        }
        rejects(source(JsonArray(emptyList())), "source_device", "对象")
        for (bad in listOf(JsonPrimitive(0), JsonPrimitive("other"))) {
            rejects(source(withObject(same, "device_id", bad)), "source_device.device_id")
        }
        rejects(source(withObject(same, "model", JsonPrimitive("other"))), "source_device.model")
        // 明确登记的 JSON 整数超出 Int 时依然是冲突，不能按“无记录”跳过。
        val largeSdk = withObject(android, "sdk_int", JsonPrimitive(2_147_483_648L))
        rejects(source(withObject(same, "android", largeSdk)), "source_device.android.sdk_int")
        fun sdk(value: String) = source(withObject(same, "android", withObject(android, "sdk_int", JsonPrimitive(value))))
        for (conflict in listOf("34", "+034", "-34", "34e0", "340E-1", "0034e+00", " 34e0 ", "\t340e-1", "34\n")) {
            rejects(sdk(conflict), "source_device.android.sdk_int")
        }
        for (literal in listOf("34e0", "340E-1", "34.0", "3.4e1", "2147483648e0")) {
            val other = withObject(android, "sdk_int", Json.parseToJsonElement(literal))
            rejects(source(withObject(same, "android", other)), "source_device.android.sdk_int")
        }
        // 数字字符串兼容旧档。与本机相同，或无法作为十进制 Int 读取时，均无已知冲突。
        for (sameOrUnknown in listOf("+033", "33e0", "330E-1", " 33 ", "\r330e-1\n", "34.0", "３４", "2147483648")) {
            rewritten(sdk(sameOrUnknown)) { assertEquals(18, SessionPackage.open(it).totalFrames) }
        }
        for ((key, value) in mapOf(
            "version_release" to JsonPrimitive("14"), "sdk_int" to JsonPrimitive(34),
            "build_fingerprint" to JsonPrimitive("test-firmware-B"),
        )) {
            val different = withObject(same, "android", withObject(android, key, value))
            rewritten(source(different)) {
                val error = assertThrows(ContractException::class.java) { SessionPackage.open(it) }
                for (part in listOf(calibrationIndex, "source_device", key, "重新导出")) {
                    assertTrue(error.message, error.message!!.contains(part))
                }
                assertTrue(!error.message!!.contains("test-firmware-"))
            }
        }
    }

    @Test
    fun `原始帧字节数按准确宽高乘积核验`() {
        // 67,108,912 × 64 比实际样例多 2^32 字节，32 位相乘会误收。
        fun resize(obj: JsonObject) = JsonObject(obj + mapOf(
            "width_px" to JsonPrimitive(67_108_912), "height_px" to JsonPrimitive(64),
        ))
        val device = editJson("device.json") {
            val camera = it["camera"] as JsonObject
            val stream = resize(camera["stream"] as JsonObject)
            val config = JsonObject((it.getValue("device_config") as JsonObject) + mapOf(
                "stream_width_px" to stream.getValue("width_px"), "stream_height_px" to stream.getValue("height_px"),
            ))
            JsonObject(it + mapOf("camera" to withObject(camera, "stream", stream), "device_config" to config))
        }
        rejects(rebound(mapOf("device.json" to device, attemptPath to editFrames { _, f -> resize(f) })),
            "frames/0000.bin", "4294970368")
    }

    @Test
    fun `空会话仅允许未完成且无残留文件`() {
        val removed = readEntries(fixtureFile()).keys.filter { it.startsWith("patches/") }.associateWith { null }
        fun empty(status: String) = editSessionJson { session ->
            val updated = withObject(session, "capture_status", JsonPrimitive(status))
            withObject(updated, "patches", JsonArray(emptyList()))
        }
        rejects(removed + ("session.json" to empty("complete")), "session.json", "patches", "complete")
        rejects(mapOf("session.json" to empty("aborted")), "patches/P0001/", "未被")
        rewritten(removed + ("session.json" to empty("aborted"))) { file ->
            val session = SessionPackage.open(file)
            assertEquals("aborted", session.captureStatus)
            assertEquals(0, session.attemptCount)
            assertEquals(0, session.totalFrames)
        }
    }

    @Test
    fun `拒绝空尝试列表和重复登记`() {
        rejects(mapOf("session.json" to editIndex("collecting") { emptyList() }), "patches[0]", "attempts", "非空")
        rejects(mapOf("session.json" to editIndex { listOf(it, it) }), "attempts[1]", attemptPath, "重复")
    }

    @Test
    fun `索引与正文均须声明合法采集状态`() {
        val missing = editIndex { listOf(JsonObject(it - "capture_status")) }
        rejects(mapOf("session.json" to missing), "attempts[0]", "capture_status")
        for (invalid in listOf(JsonPrimitive("invalid"), JsonArray(emptyList()))) {
            val index = editIndex { listOf(withObject(it, "capture_status", invalid)) }
            rejects(mapOf("session.json" to index), "attempts[0]", "capture_status")
            val body = editJson(attemptPath) { withObject(it, "capture_status", invalid) }
            rejects(mapOf(attemptPath to body), attemptPath, "capture_status")
        }
    }

    @Test
    fun `状态冲突给出位置与恢复步骤，完整会话仍需完整尝试`() {
        val index = editIndex { listOf(withObject(it, "capture_status", JsonPrimitive("aborted"))) }
        rejects(
            mapOf("session.json" to index), "attempts[0]", attemptPath, "capture_status", "aborted", "complete",
            "保留原包", "重新导出", "整组重采", "拼帧",
        )
        val body = editJson(attemptPath) { withObject(it, "capture_status", JsonPrimitive("aborted")) }
        rejects(mapOf(attemptPath to body), attemptPath, "会话标记 complete", "aborted")
        rejects(mapOf("session.json" to index, attemptPath to body), attemptPath, "会话标记 complete", "aborted")
    }

    @Test
    fun `中断与采集中记录仍可读取`() {
        for (status in listOf("aborted", "collecting")) {
            val index = editIndex(status) { listOf(withObject(it, "capture_status", JsonPrimitive(status))) }
            val body = editJson(attemptPath) { withObject(it, "capture_status", JsonPrimitive(status)) }
            rewritten(mapOf("session.json" to index, attemptPath to body)) { file ->
                assertEquals(status, SessionPackage.open(file).captureStatus)
            }
        }
    }

    @Test
    fun `拒绝伪路径和清单内未引用的尝试文件`() {
        val alias = editIndex { listOf(withObject(it, "attempt_id", JsonPrimitive("../A001"))) }
        rejects(mapOf("session.json" to alias), "attempts[0]", "attempt_id")
        for (path in listOf("./patches/extra", "patches\\extra", "$attemptDir/frames/../extra")) {
            rejects(mapOf(path to byteArrayOf(0)), "session.json", "files", path)
        }
        val orphan = "$attemptDir/frames/extra.bin"
        rejects(mapOf(orphan to byteArrayOf(0)), orphan, "未被")
    }

    @Test
    fun `帧号须为整数且不同帧不得复用同一文件`() {
        val invalid = editFrames { i, frame -> if (i == 1) withObject(frame, "frame_index", JsonPrimitive(true)) else frame }
        rejects(mapOf(attemptPath to invalid), "frames[1]", "frame_index")
        val duplicate = editFrames { i, frame ->
            if (i == 1) withObject(frame, "file", JsonPrimitive("frames/0000.bin")) else frame
        }
        rejects(mapOf(attemptPath to duplicate), attemptPath, "frames[1]", "frames/0000.bin", "重复")
    }

    @Test
    fun `传感器时间戳不得相同或倒退`() {
        for (next in listOf("10", "9")) {
            val body = editFrames { i, frame ->
                if (i < 2) withObject(frame, "sensor_timestamp_ns", JsonPrimitive(if (i == 0) "10" else next)) else frame
            }
            rejects(mapOf(attemptPath to body), attemptPath, "frames[1]", "sensor_timestamp_ns", "严格递增")
        }
    }

    @Test
    fun `独立尝试允许时间重置，UNKNOWN 超长时间戳与相同字节的独立帧`() {
        val secondDir = "patches/P0001/attempts/A.002"
        val entries = readEntries(fixtureFile())
        val changes = entries.filterKeys { it.startsWith("$attemptDir/") }
            .mapKeys { (path, _) -> path.replace(attemptDir, secondDir) }.toMutableMap()
        changes["$secondDir/attempt.json"] = editJson(attemptPath) { withObject(it, "attempt_id", JsonPrimitive("A.002")) }
        changes["session.json"] = editIndex { first ->
            val second = withObject(first, "attempt_id", JsonPrimitive("A.002"))
            listOf(first, withObject(second, "path", JsonPrimitive("$secondDir/attempt.json")))
        }
        changes["$attemptDir/frames/0001.bin"] = entries.getValue("$attemptDir/frames/0000.bin")
        changes[attemptPath] = editFrames { i, frame ->
            val timestamp = if (i == 0) "9".repeat(5000) else "1" + (i - 1).toString().padStart(5000, '0')
            val updated = withObject(frame, "sensor_timestamp_ns", JsonPrimitive(timestamp))
            withObject(updated, "timestamp_source", JsonPrimitive("UNKNOWN"))
        }
        rewritten(changes) { file ->
            val session = SessionPackage.open(file)
            assertEquals(2, session.attemptCount)
            assertEquals(36, session.totalFrames)
        }
    }

    @Test
    fun `未知长度单位必须明确报错`() {
        val session = editSessionJson { obj ->
            withObject(obj, "units", JsonObject((obj["units"] as JsonObject).toMutableMap().apply { put("length", JsonPrimitive("cm")) }))
        }
        rewritten(mapOf("session.json" to session), fixManifest = false) { file ->
            try {
                SessionPackage.open(file)
                fail("应当抛出 ContractException")
            } catch (e: ContractException) {
                assertTrue(e.message!!.contains("未知长度单位"))
            }
        }
    }

    @Test
    fun `清单文件缺失必须明确报错`() {
        rewritten(mapOf("patches/P0001/attempts/A001/frames/0007.bin" to null), fixManifest = false) { file ->
            try {
                SessionPackage.open(file)
                fail("应当抛出 ContractException")
            } catch (e: ContractException) {
                assertTrue(e.message!!.contains("在包内不存在"))
            }
        }
    }

    @Test
    fun `变换维度错误必须明确报错`() {
        val obs = editJson("patches/P0001/attempts/A001/observations.json") { obj ->
            val pose = obj["preliminary_pose"] as JsonObject
            val transform = pose["T_L_C"] as JsonObject
            val broken = withObject(transform, "rotation", Json.parseToJsonElement("[[1.0,0.0],[0.0,1.0]]"))
            withObject(obj, "preliminary_pose", withObject(pose, "T_L_C", broken))
        }
        rewritten(mapOf("patches/P0001/attempts/A001/observations.json" to obs)) { file ->
            try {
                SessionPackage.open(file)
                fail("应当抛出 ContractException")
            } catch (e: ContractException) {
                assertTrue(e.message!!.contains("变换维度错误"))
            }
        }
    }

    @Test
    fun `标定文件名允许点或连字符开头但不能有子目录`() {
        val path = Contracts.CALIBRATION_INDEX_PATH
        val entries = readEntries(fixtureFile())
        val index = Json.parseToJsonElement(entries.getValue(path).decodeToString()) as JsonObject
        val items = index["items"] as JsonArray
        val item = items.first() as JsonObject
        val old = "calibration/" + item.requireString("file", path)
        fun renamed(name: String): Map<String, ByteArray?> {
            val files = JsonArray(listOf(withObject(item, "file", JsonPrimitive(name))) + items.drop(1))
            return mapOf(
                old to null, "calibration/$name" to entries.getValue(old),
                path to withObject(index, "items", files).toString().encodeToByteArray(),
            )
        }
        for (name in listOf("-camera.json", ".camera.json", "_camera.json")) {
            rewritten(renamed(name)) { assertEquals(18, SessionPackage.open(it).totalFrames) }
        }
        rejects(renamed("sub/camera.json"), "items[0]", "file")
    }

    @Test
    fun `标定不匹配必须明确报错`() {
        val attempt = editJson("patches/P0001/attempts/A001/attempt.json") { obj ->
            withObject(obj, "calibration_id", JsonPrimitive("cal-synthetic-0002"))
        }
        rewritten(mapOf("patches/P0001/attempts/A001/attempt.json" to attempt)) { file ->
            try {
                SessionPackage.open(file)
                fail("应当抛出 ContractException")
            } catch (e: ContractException) {
                assertTrue(e.message!!.contains("标定/配置不匹配"))
            }
        }
    }

    @Test
    fun `配方哈希不匹配必须明确报错`() {
        val recipe = editJson("recipe.json") { obj ->
            val patterns = obj["patterns"] as kotlinx.serialization.json.JsonArray
            val first = patterns[0] as JsonObject
            val changed = withObject(first, "frequency_cycles_per_pattern", JsonPrimitive(6))
            val newPatterns = kotlinx.serialization.json.JsonArray(patterns.toMutableList().apply { set(0, changed) })
            withObject(obj, "patterns", newPatterns)
        }
        rewritten(mapOf("recipe.json" to recipe)) { file ->
            try {
                SessionPackage.open(file)
                fail("应当抛出 ContractException")
            } catch (e: ContractException) {
                assertTrue(e.message!!.contains("recipe_hash 与配方内容不匹配"))
            }
        }
    }

    @Test
    fun `缺帧必须明确报错`() {
        val attemptPath = "patches/P0001/attempts/A001/attempt.json"
        val attempt = editJson(attemptPath) { obj ->
            val frames = obj["frames"] as kotlinx.serialization.json.JsonArray
            kotlinx.serialization.json.JsonArray(frames.toMutableList().apply { removeAt(7) })
                .let { withObject(obj, "frames", it) }
        }
        rewritten(
            mapOf(
                "patches/P0001/attempts/A001/frames/0007.bin" to null,
                attemptPath to attempt,
            ),
        ) { file ->
            try {
                SessionPackage.open(file)
                fail("应当抛出 ContractException")
            } catch (e: ContractException) {
                assertTrue(e.message!!.contains("帧序列与配方不一致"))
            }
        }
    }

    @Test
    fun `规范 JSON 与 Python 端字节一致`() {
        // 该用例依赖 fixture 内 device.json 的 device_config 与其哈希；
        // 若两端规范序列化不一致，open() 会在 device_config_hash 校验处失败。
        val pkg = SessionPackage.open(fixtureFile())
        assertEquals("1.0.0", pkg.schemaVersion)
    }
}
