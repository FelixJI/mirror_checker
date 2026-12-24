package org.mirrorchecker.probe

import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.mirrorchecker.contracts.SessionPackage
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.IOException
import java.io.OutputStream
import java.nio.ByteBuffer
import java.util.UUID
import java.util.zip.ZipFile

class DiagnosticCaptureTest {
    @get:Rule val directory = TemporaryFolder()

    @Test
    fun `两种回调顺序均按传感器时间戳配对`() {
        val pairing = CapturePairing()
        val first = frame(1)
        pairing.addImage(first.pixels)
        assertNull(pairing.take())
        pairing.addResult(first.metadata)
        assertEquals(first, pairing.take())

        val second = frame(2)
        pairing.addResult(second.metadata)
        assertNull(pairing.take())
        pairing.addImage(second.pixels)
        assertEquals(second, pairing.take())
        assertThrows(IllegalStateException::class.java) { pairing.addImage(first.pixels) }
    }

    @Test
    fun `未匹配、重复及错误时间戳不能作为有效帧`() {
        val pairing = CapturePairing()
        val first = frame(1)
        pairing.addResult(first.metadata)
        assertNull(pairing.take())
        assertThrows(IllegalStateException::class.java) { pairing.addResult(first.metadata) }
        pairing.addImage(frame(2).pixels)
        assertThrows(IllegalStateException::class.java) { pairing.take() }
    }

    @Test
    fun `Y 平面拷贝保留原样像素并去掉填充`() {
        val buffer = ByteBuffer.wrap(byteArrayOf(99, 1, 99, 2, 99, 99, 3, 99, -1)).apply { position(1) }
        assertArrayEquals(byteArrayOf(1, 2, 3, -1), copyLuminance(buffer, 2, 2, 5, 2))
        assertEquals(1, buffer.position())
        assertThrows(IllegalArgumentException::class.java) { copyLuminance(buffer, 2, 2, 6, 2) }
    }

    @Test
    fun `取消协程仍会先清理暂存再回到原线程结束采集`() = runBlocking {
        val root = directory.newFolder()
        val attempt = begin(DiagnosticSessionStore(root))
        val caller = Thread.currentThread()
        var returned = false
        val job = launch(start = CoroutineStart.UNDISPATCHED) {
            try {
                awaitCancellation()
            } finally {
                finishAbortedCapture(attempt) {
                    assertSame(caller, Thread.currentThread())
                    assertTrue(root.listFiles().orEmpty().isEmpty())
                    returned = true
                }
            }
        }
        job.cancelAndJoin()
        assertTrue(returned)
    }

    @Test
    fun `中止与中断隔离重采，已提交组可在新进程重新读取`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val first = begin(store)
        assertThrows(IllegalStateException::class.java) { first.prepare() }
        first.append(DiagnosticCaptureRecipe.patterns.first(), 1, 300_000_001, frame(900_000_000))
        first.discard()

        val complete = prepared(store)
        assertEquals(emptyList<DiagnosticSessionStore.Completed>(), store.completed())
        val saved = complete.publish()
        val active = begin(store)
        active.append(DiagnosticCaptureRecipe.patterns.first(), 1, 300_000_001, frame(999_000_000))
        val liveDirectory = root.listFiles().orEmpty().single { it.name.startsWith("collecting-") }
        val orphan = root.resolve("collecting-${UUID.randomUUID()}").apply {
            check(mkdir())
            resolve("unfinished.bin").writeBytes(raw)
        }
        val unrelated = root.resolve("collecting-unrelated").apply { check(mkdir()) }

        val restarted = DiagnosticSessionStore(root)
        restarted.recoverInterrupted()
        assertTrue(liveDirectory.isDirectory)
        assertTrue(unrelated.isDirectory)
        assertFalse(orphan.exists())
        assertEquals(listOf(saved), restarted.completed())
        active.discard()
        val archive = directory.newFile()
        archive.outputStream().use { restarted.writeZip(saved, it) }
        val parsed = SessionPackage.open(archive)
        assertEquals("diagnostic", parsed.supportStatus)
        assertEquals(1, parsed.attemptCount)
        assertEquals(DiagnosticCaptureRecipe.patterns.size, parsed.totalFrames)
        ZipFile(archive).use { zip ->
            val device = zip.getInputStream(zip.getEntry("device.json"))
                .bufferedReader().use { Json.parseToJsonElement(it.readText()).jsonObject }
            val stream = device.getValue("camera").jsonObject.getValue("stream").jsonObject
            assertEquals(JsonNull, stream["fps"])
            assertEquals(JsonPrimitive(30), stream["target_fps"])
            val frame = zip.entries().asSequence().first { it.name.endsWith("/frames/0.bin") }
            assertArrayEquals(raw, zip.getInputStream(frame).readBytes())
        }
    }

    @Test
    fun `相邻清单缺失、非法、未完成及编号不符时仍可找回完好组`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val saved = prepared(store).publish()
        val source = root.resolve("session-${saved.id}")
        val missing = root.newSessionDirectory()
        val malformed = root.newSessionDirectory()
        malformed.resolve("session.json").writeText("{")
        val collecting = root.newSessionDirectory()
        collecting.resolve("session.json").writeText(
            source.resolve("session.json").readText()
                .replace(saved.id, collecting.name.removePrefix("session-"))
                .replace("\"complete\"", "\"collecting\""),
        )
        val mismatch = root.newSessionDirectory()
        source.copyRecursively(mismatch)

        val oversized = root.newSessionDirectory()
        oversized.resolve("session.json").writeText(
            " ".repeat(1024 * 1024) + source.resolve("session.json").readText()
                .replace(saved.id, oversized.name.removePrefix("session-")),
        )
        val unrelated = root.resolve("notes").apply { check(mkdir()) }
        val pending = root.resolve("collecting-${UUID.randomUUID()}").apply { check(mkdir()) }
        val affected = listOf(missing, malformed, collecting, mismatch, oversized)

        val reopened = DiagnosticSessionStore(root)
        val listing = reopened.listing()
        assertEquals(listOf(saved), listing.completed)
        assertEquals(listing.completed, reopened.completed())
        assertEquals(affected.map { it.name.removePrefix("session-") }.sorted(), listing.problems.map { it.id }.sorted())
        assertTrue(listing.problems.all { it.reason.isNotBlank() && !it.reason.contains(root.absolutePath) })
        assertTrue((affected + unrelated + pending).all { it.isDirectory })
        assertEquals("{", malformed.resolve("session.json").readText())
        checkExport(reopened, saved, DiagnosticCaptureRecipe)
    }

    @Test
    fun `选择另一编号下的完整副本不能导出原组`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val saved = prepared(store).publish()
        val mismatch = root.newSessionDirectory()
        root.resolve("session-${saved.id}").copyRecursively(mismatch)
        val output = ByteArrayOutputStream()
        assertThrows(IllegalStateException::class.java) {
            store.writeZip(saved.copy(id = mismatch.name.removePrefix("session-")), output)
        }
        assertEquals(0, output.size())
    }

    @Test
    fun `空库、全是问题记录、整库不可读三者可区分`() {
        val root = directory.newFolder()
        val empty = DiagnosticSessionStore.Listing(emptyList(), emptyList())
        assertEquals(empty, DiagnosticSessionStore(root.resolve("new")).listing())
        assertEquals(empty, DiagnosticSessionStore(root).listing())
        val invalid = root.newSessionDirectory()
        val allBad = DiagnosticSessionStore(root).listing()
        assertTrue(allBad.completed.isEmpty())
        assertEquals(invalid.name.removePrefix("session-"), allBad.problems.single().id)
        val occupied = directory.newFile()
        val failure = assertThrows(IllegalStateException::class.java) { DiagnosticSessionStore(occupied).listing() }
        assertFalse(failure.message.orEmpty().contains(occupied.absolutePath))
    }

    @Test
    fun `同时刻两种无绑定采集重开后按编号反向导出仍保留配方、尝试和原帧`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val diagnostic = prepared(store).publish()
        val calibration = prepared(store, CalibrationCaptureRecipe).publish()
        assertEquals(DiagnosticCaptureRecipe.recipeId, diagnostic.recipeId)
        assertEquals(CalibrationCaptureRecipe.recipeId, calibration.recipeId)
        for (saved in listOf(diagnostic, calibration)) {
            assertNull(saved.calibrationId)
            assertTrue(!saved.attemptId.isNullOrBlank())
            assertEquals(saved, store.selected(saved.id))
        }
        fun withTime(saved: DiagnosticSessionStore.Completed, time: String): DiagnosticSessionStore.Completed {
            val manifest = root.resolve("session-${saved.id}/session.json")
            manifest.writeText(manifest.readText().replace(saved.createdUtc, time))
            return store.selected(saved.id).also { assertEquals(time, it.createdUtc) }
        }
        val expected = listOf(
            withTime(diagnostic, "2026-12-24T00:00:00Z"),
            withTime(calibration, "2026-12-24T00:00:00.000Z"),
        ).sortedBy { it.id }
        assertEquals(expected.first().createdAt, expected.last().createdAt)
        val reopened = DiagnosticSessionStore(root)
        assertEquals(expected, reopened.listing().completed)
        for (saved in expected.reversed()) {
            val recipe = if (saved.id == calibration.id) CalibrationCaptureRecipe else DiagnosticCaptureRecipe
            checkExport(reopened, saved, recipe)
        }
    }

    @Test
    fun `不猜测旧记录和未知配方，多次尝试不取第一条`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val future = object : SessionRecipe("future-recipe", 1) {
            override val patterns = DiagnosticCaptureRecipe.patterns
        }
        val saved = prepared(store, future).publish()
        val manifest = root.resolve("session-${saved.id}/session.json")
        val original = Json.parseToJsonElement(manifest.readText()).jsonObject
        val recipe = original.getValue("recipe").jsonObject
        manifest.writeText(JsonObject(original + ("recipe" to JsonObject(recipe - "recipe_id"))).toString())
        assertNull(store.selected(saved.id).recipeId)
        val other = prepared(store, future).publish()
        val otherDirectory = root.resolve("session-${other.id}")
        val second = Json.parseToJsonElement(otherDirectory.resolve("session.json").readText()).jsonObject
        fun patch(session: JsonObject) = session.getValue("patches").jsonArray.single().jsonObject
        val attempts = patch(original).getValue("attempts").jsonArray + patch(second).getValue("attempts").jsonArray
        val multiple = JsonObject(patch(original) + ("attempts" to JsonArray(attempts)))
        val base = "patches/P0001/attempts/${other.attemptId}"
        otherDirectory.resolve(base).copyRecursively(root.resolve("session-${saved.id}/$base"))
        val files = original.getValue("files").jsonArray + second.getValue("files").jsonArray.filter {
            it.jsonObject.getValue("path").jsonPrimitive.content.startsWith("$base/")
        }
        manifest.writeText(JsonObject(original + mapOf(
            "patches" to JsonArray(listOf(multiple)),
            "files" to JsonArray(files),
        )).toString())
        val selected = store.selected(saved.id)
        assertEquals(future.recipeId, selected.recipeId)
        assertNull(selected.attemptId)
        val archive = directory.newFile()
        archive.outputStream().use { store.writeZip(selected, it) }
        val parsed = SessionPackage.open(archive)
        assertEquals(2, parsed.attemptCount)
        assertEquals(future.patterns.size * 2, parsed.totalFrames)
    }

    @Test
    fun `根清单标为完成仍要有已完成且登记的尝试以及一致的标定声明`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val saved = prepared(store).publish()
        val manifest = root.resolve("session-${saved.id}/session.json")
        val original = Json.parseToJsonElement(manifest.readText()).jsonObject
        val patch = original.getValue("patches").jsonArray.single().jsonObject
        val attempt = patch.getValue("attempts").jsonArray.single().jsonObject
        fun withAttempts(vararg refs: JsonObject): JsonArray =
            JsonArray(listOf(JsonObject(patch + ("attempts" to JsonArray(refs.toList())))))
        val absent = JsonObject(mapOf("present" to JsonPrimitive(false)))
        val unregisteredId = UUID.randomUUID().toString()
        val unregistered = JsonObject(attempt + mapOf(
            "attempt_id" to JsonPrimitive(unregisteredId),
            "path" to JsonPrimitive("patches/P0001/attempts/$unregisteredId/attempt.json"),
        ))
        for (change in listOf(
            "patches" to JsonArray(emptyList()),
            "patches" to withAttempts(),
            "patches" to withAttempts(attempt, attempt),
            "patches" to withAttempts(JsonObject(attempt + ("capture_status" to JsonPrimitive("aborted")))),
            "patches" to withAttempts(unregistered),
            "calibration" to JsonObject(absent + ("calibration_id" to JsonPrimitive("wrong"))),
            "calibration" to JsonObject(mapOf("present" to JsonPrimitive(true))),
        )) {
            manifest.writeText(JsonObject(original + change).toString())
            val listing = store.listing()
            assertTrue(listing.completed.isEmpty())
            assertEquals(saved.id, listing.problems.single().id)
            assertThrows(IllegalStateException::class.java) { store.writeZip(saved, ByteArrayOutputStream()) }
        }
        manifest.writeText(JsonObject(original + ("calibration" to absent)).toString())
        val legacy = store.selected(saved.id)
        assertNull(legacy.calibrationId)
        checkExport(store, legacy, DiagnosticCaptureRecipe)
    }

    @Test
    fun `路径同步改写也不能用多段编号，清单配方须与配方文件一致`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val saved = prepared(store, CalibrationCaptureRecipe).publish()
        val manifest = root.resolve("session-${saved.id}/session.json")
        val original = manifest.readText()
        val id = checkNotNull(saved.attemptId)
        val recipe = Json.parseToJsonElement(original).jsonObject.getValue("recipe").jsonObject
        val registered = recipe.getValue("recipe_hash").jsonPrimitive.content
        for (changed in listOf(
            original.replace("P0001", "P0001/sub"),
            original.replace(id, "$id/sub"),
            original.replace(CalibrationCaptureRecipe.recipeId, DiagnosticCaptureRecipe.recipeId),
            original.replace(registered, "d".repeat(64)),
        )) {
            manifest.writeText(changed)
            val listing = store.listing()
            assertTrue(listing.completed.isEmpty())
            assertEquals(saved.id, listing.problems.single().id)
            assertThrows(IllegalStateException::class.java) { store.selected(saved.id) }
            assertThrows(IllegalStateException::class.java) { store.writeZip(saved, ByteArrayOutputStream()) }
        }
        manifest.writeText(original)
        val recipeFile = manifest.resolveSibling("recipe.json")
        recipeFile.writeText(" ".repeat(1024 * 1024) + recipeFile.readText())
        assertEquals(saved.id, store.listing().problems.single().id)
    }

    @Test
    fun `设备记录与本组清单的配置不一致时不给出匹配依据`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val saved = prepared(store).publish()
        val device = root.resolve("session-${saved.id}/device.json")
        val original = device.readText()
        val expected = checkNotNull(store.configHashOf(saved))
        device.writeText(original.replace(expected, "a".repeat(64)))
        assertNull(store.configHashOf(saved))
        assertEquals(saved.id, store.listing().problems.single().id)
        assertThrows(IllegalStateException::class.java) { store.selected(saved.id) }
        device.writeText(original)
        assertEquals(expected, store.configHashOf(store.selected(saved.id)))
        val manifest = device.resolveSibling("session.json")
        manifest.writeText(manifest.readText().replace(expected, "b".repeat(64)))
        assertNull(store.configHashOf(saved))
        assertEquals(saved.id, store.listing().problems.single().id)
        assertThrows(IllegalStateException::class.java) { store.selected(saved.id) }
    }

    @Test
    fun `选中后清单被替换、失效或移走时拒绝旧选择，不改导其他组`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val saved = prepared(store).publish()
        val other = prepared(store).publish()
        val manifest = root.resolve("session-${saved.id}/session.json")
        val original = manifest.readText()
        for (changed in listOf(
            original.replace(saved.createdUtc, "2020-01-01T00:00:00Z"),
            original.replace(DiagnosticCaptureRecipe.recipeId, CalibrationCaptureRecipe.recipeId),
            original.replace(checkNotNull(saved.attemptId), UUID.randomUUID().toString()),
            original.replace("\"calibration_id\":null", "\"calibration_id\":\"another\""),
            original.replace(saved.id, other.id),
            original.replace("\"complete\"", "\"collecting\""),
            "{",
        )) {
            manifest.writeText(changed)
            val output = ByteArrayOutputStream()
            assertThrows(IllegalStateException::class.java) { store.writeZip(saved, output) }
            assertEquals(0, output.size())
        }
        check(manifest.renameTo(manifest.resolveSibling("unavailable")))
        assertThrows(IllegalStateException::class.java) { store.selected(saved.id) }
        assertThrows(IllegalStateException::class.java) { store.writeZip(saved, ByteArrayOutputStream()) }
        checkExport(store, other, DiagnosticCaptureRecipe)
    }

    @Test
    fun `列表不依赖原帧，导出拒绝缺帧和同长度损坏，输出中断可重试`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val saved = prepared(store).publish()
        val frame = root.resolve("session-${saved.id}").walkTopDown().single { it.name == "0.bin" }
        val backup = frame.resolveSibling("backup")
        check(frame.renameTo(backup))
        assertEquals(listOf(saved), store.listing().completed)
        assertThrows(IllegalStateException::class.java) { store.writeZip(saved, ByteArrayOutputStream()) }
        frame.writeBytes(raw.reversedArray())
        assertThrows(IllegalStateException::class.java) { store.writeZip(saved, ByteArrayOutputStream()) }
        frame.writeBytes(backup.readBytes())

        val partial = object : OutputStream() {
            var written = 0
            override fun write(b: Int) {
                if (written == 128) throw IOException("模拟输出中断")
                written++
            }
        }
        assertThrows(IOException::class.java) { store.writeZip(saved, partial) }
        assertEquals(128, partial.written)
        assertArrayEquals(raw, frame.readBytes())
        checkExport(DiagnosticSessionStore(root), saved, DiagnosticCaptureRecipe)
    }

    @Test
    fun `同编号同时间同尝试的另一份有效帧登记不能替换已选清单`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val saved = prepared(store, distinctSecondFrame = true).publish()
        val selected = store.selected(saved.id)
        assertEquals(saved, selected)
        val source = root.resolve("session-${saved.id}")
        val manifest = source.resolve("session.json")
        val original = Json.parseToJsonElement(manifest.readText()).jsonObject
        val files = original.getValue("files").jsonArray
        val first = "patches/P0001/attempts/${saved.attemptId}/frames/0.bin"
        val second = first.replace("0.bin", "1.bin")
        val swapped = files.map { item ->
            val entry = item.jsonObject
            val path = entry.getValue("path").jsonPrimitive.content
            when (path) {
                first -> JsonObject(entry + ("path" to JsonPrimitive(second)))
                second -> JsonObject(entry + ("path" to JsonPrimitive(first)))
                else -> item
            }
        }
        source.resolve(first).writeBytes(raw.reversedArray())
        source.resolve(second).writeBytes(raw)
        manifest.writeText(JsonObject(original + ("files" to JsonArray(swapped))).toString())

        val replacement = store.selected(saved.id)
        for (previous in listOf(saved, selected)) {
            val output = ByteArrayOutputStream()
            assertThrows(IllegalStateException::class.java) { store.writeZip(previous, output) }
            assertEquals(0, output.size())
        }
        val archive = directory.newFile()
        archive.outputStream().use { store.writeZip(replacement, it) }
        assertEquals(saved.id, SessionPackage.open(archive).sessionId)
        ZipFile(archive).use { zip -> assertArrayEquals(raw.reversedArray(), zip.getInputStream(zip.getEntry(first)).readBytes()) }
    }

    @Test
    fun `合成会话的引用缺失、单位或标定冲突、设备配置被改写均在列表隔离`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val neighbor = prepared(store).publish()
        val source = unpackSyntheticSession(root)
        val manifest = source.resolve("session.json")
        val original = Json.parseToJsonElement(manifest.readText()).jsonObject
        val saved = store.selected(source.name.removePrefix("session-"))
        assertTrue(store.configHashOf(saved) != null && saved.calibrationId != null)
        fun assertIsolated() {
            val listing = store.listing()
            assertEquals(listOf(neighbor), listing.completed)
            assertEquals(saved.id, listing.problems.single().id)
            assertThrows(IllegalStateException::class.java) { store.selected(saved.id) }
            val output = ByteArrayOutputStream()
            assertThrows(IllegalStateException::class.java) { store.writeZip(saved, output) }
            assertEquals(0, output.size())
        }
        fun without(suffix: String): JsonObject {
            val files = original.getValue("files").jsonArray
            val remaining = files.filterNot { it.jsonObject.getValue("path").jsonPrimitive.content.endsWith(suffix) }
            assertEquals(files.size - 1, remaining.size)
            return JsonObject(original + ("files" to JsonArray(remaining)))
        }
        val units = original.getValue("units").jsonObject
        val calibration = original.getValue("calibration").jsonObject
        for (changed in listOf(
            without("/frames/0000.bin"), without("/observations.json"), without("layout.json"),
            JsonObject(original - "device"), JsonObject(original - "provenance"),
            JsonObject(original + ("units" to JsonObject(units + ("length" to JsonPrimitive("cm"))))),
            JsonObject(original + ("calibration" to JsonObject(calibration + ("calibration_id" to JsonPrimitive("other"))))),
        )) {
            manifest.writeText(changed.toString())
            assertIsolated()
        }
        manifest.writeText(original.toString())
        val device = source.resolve("device.json")
        val data = device.readText()
        val modified = data.replace(Regex("(\"sensor_sensitivity_iso\"\\s*:\\s*)100")) { it.groupValues[1] + "200" }
        assertTrue(data != modified)
        device.writeText(modified)
        assertIsolated()
        device.writeText(data)
        val archive = directory.newFile()
        archive.outputStream().use { store.writeZip(saved, it) }
        assertEquals(18, SessionPackage.open(archive).totalFrames)
    }

    @Test
    fun `本地目录隔离非法 JSON 和坐标说明，合法扩展字段按原数字精度导出`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val neighbor = prepared(store).publish()
        val source = unpackSyntheticSession(root)
        val manifest = source.resolve("session.json")
        val original = Json.parseToJsonElement(manifest.readText()).jsonObject
        val text = original.toString()
        val saved = store.selected(source.name.removePrefix("session-"))
        val coords = original.getValue("coordinate_conventions").jsonObject
        for (changed in listOf(
            text.replace("\"provenance\":\"synthetic\"", "\"provenance\":synthetic"),
            text.replaceFirst("\"size_bytes\":", "\"size_bytes\":0"),
            text.replaceFirst("{", "{\"x\":UNKNOWN,"),
            text.replaceFirst("{", "{\"x\":\"a\tb\","),
            JsonObject(original + ("coordinate_conventions" to JsonObject(coords + ("mirror_frame" to JsonPrimitive(0))))).toString(),
        )) {
            manifest.writeText(changed)
            val listing = store.listing()
            assertEquals(listOf(neighbor), listing.completed)
            assertEquals(saved.id, listing.problems.single().id)
            assertThrows(IllegalStateException::class.java) { store.selected(saved.id) }
            assertNull(store.configHashOf(saved))
            assertThrows(IllegalStateException::class.java) { store.writeZip(saved, ByteArrayOutputStream()) }
        }
        checkExport(store, neighbor, DiagnosticCaptureRecipe)

        val numbers = "null,false,true,-0,1.2e+2,-3E-2,12345678901234567890123456789"
        val escaped = """["a\"b","c\\d","\u0009","\t","\n","UNKNOWN"]"""
        manifest.writeText(text.replaceFirst("{", "{\r\n\t\"x\" : [$numbers,$escaped], "))
        val archive = directory.newFile()
        archive.outputStream().use { store.writeZip(store.selected(saved.id), it) }
        assertEquals(18, SessionPackage.open(archive).totalFrames)
        ZipFile(archive).use { zip ->
            val exported = zip.getInputStream(zip.getEntry("session.json")).bufferedReader().use { it.readText() }
            assertTrue(exported.contains(numbers))
            val values = Json.parseToJsonElement(exported).jsonObject.getValue("x").jsonArray.last().jsonArray
            assertEquals(listOf("a\"b", "c\\d", "\t", "\t", "\n", "UNKNOWN"), values.map { it.jsonPrimitive.content })
        }
    }

    @Test
    fun `过深的截断或完整扩展均不影响相邻会话，边界内可重新选择并导出`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val neighbor = prepared(store).publish()
        val truncated = root.newSessionDirectory()
        truncated.resolve("session.json").writeText("{\"x\":" + "[".repeat(8000))
        val saved = prepared(store).publish()
        val manifest = root.resolve("session-${saved.id}/session.json")
        val original = manifest.readText()
        fun nested(count: Int, value: String) =
            original.replaceFirst("{", "{\"x\":" + "[".repeat(count) + value + "]".repeat(count) + ",")

        manifest.writeText(nested(5000, "0"))
        val listing = store.listing()
        assertEquals(listOf(neighbor), listing.completed)
        assertEquals(setOf(truncated.name.removePrefix("session-"), saved.id), listing.problems.map { it.id }.toSet())
        assertThrows(IllegalStateException::class.java) { store.selected(saved.id) }
        val output = ByteArrayOutputStream()
        assertThrows(IllegalStateException::class.java) { store.writeZip(saved, output) }
        assertEquals(0, output.size())
        checkExport(store, neighbor, DiagnosticCaptureRecipe)

        // 根对象加 63 层数组。字符串中有转义的反斜杠、双引号和任意多的括号。
        val text = JsonPrimitive("\\\"" + "[{".repeat(100) + "}]".repeat(100))
        manifest.writeText(nested(63, text.toString()))
        checkExport(store, store.selected(saved.id), DiagnosticCaptureRecipe)
    }

    @Test
    fun `显式无效的配方编号不能回退为旧清单或作为最新配置`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val neighbor = prepared(store).publish()
        val saved = prepared(store).publish()
        val manifest = root.resolve("session-${saved.id}/session.json")
        val original = Json.parseToJsonElement(manifest.readText()).jsonObject
        val ref = original.getValue("recipe").jsonObject
        for (value in listOf(
            JsonNull, JsonObject(emptyMap()), JsonArray(emptyList()), JsonPrimitive(false), JsonPrimitive(0),
            JsonPrimitive(""), JsonPrimitive(" \t"), JsonPrimitive("other"),
        )) {
            val changed = JsonObject(ref + ("recipe_id" to value))
            manifest.writeText(JsonObject(original + ("recipe" to changed)).toString())
            val listing = store.listing()
            assertEquals(listOf(neighbor), listing.completed)
            assertEquals(saved.id, listing.problems.single().id)
            assertNull(store.configHashOf(saved))
            assertThrows(IllegalStateException::class.java) { store.selected(saved.id) }
            assertThrows(IllegalStateException::class.java) { store.writeZip(saved, ByteArrayOutputStream()) }
        }
        checkExport(store, neighbor, DiagnosticCaptureRecipe)
    }

    private fun unpackSyntheticSession(root: File): File =
        ZipFile(File("../../tests/fixtures/synthetic_session_v1.zip")).use { zip ->
            val text = zip.getInputStream(zip.getEntry("session.json")).bufferedReader().use { it.readText() }
            val id = Json.parseToJsonElement(text).jsonObject.getValue("session_id").jsonPrimitive.content
            val destination = root.resolve("session-${UUID.fromString(id)}")
            for (entry in zip.entries().asSequence()) {
                val file = destination.resolve(entry.name).normalize()
                check(file.startsWith(destination))
                file.parentFile.mkdirs()
                zip.getInputStream(entry).use { input -> file.outputStream().use { input.copyTo(it) } }
            }
            destination
        }

    private fun checkExport(
        store: DiagnosticSessionStore,
        saved: DiagnosticSessionStore.Completed,
        recipe: SessionRecipe,
    ) {
        val selected = store.selected(saved.id)
        assertEquals(saved, selected)
        val archive = directory.newFile()
        archive.outputStream().use { store.writeZip(selected, it) }
        val parsed = SessionPackage.open(archive)
        assertEquals(saved.id, parsed.sessionId)
        assertEquals(recipe.patterns.size, parsed.totalFrames)
        ZipFile(archive).use { zip ->
            recipe.patterns.indices.forEach { index ->
                val path = "patches/P0001/attempts/${saved.attemptId}/frames/$index.bin"
                assertArrayEquals(raw, zip.getInputStream(zip.getEntry(path)).readBytes())
            }
            val recipeJson = zip.getInputStream(zip.getEntry("recipe.json")).bufferedReader().use { it.readText() }
            assertEquals(JsonPrimitive(recipe.recipeId), Json.parseToJsonElement(recipeJson).jsonObject["recipe_id"])
        }
    }

    private fun File.newSessionDirectory() = resolve("session-${UUID.randomUUID()}").apply { check(mkdir()) }

    private fun prepared(
        store: DiagnosticSessionStore,
        recipe: SessionRecipe = DiagnosticCaptureRecipe,
        distinctSecondFrame: Boolean = false,
    ): DiagnosticSessionStore.Attempt {
        val attempt = begin(store, recipe)
        for ((index, pattern) in recipe.patterns.withIndex()) {
            val posted = 1L + index * 1_000_000_000L
            val pixels = if (distinctSecondFrame && index == 1) raw.reversedArray() else raw
            attempt.append(pattern, posted, posted + 300_000_000L, frame(posted + 500_000_000L, pixels))
        }
        attempt.prepare()
        return attempt
    }

    private fun begin(
        store: DiagnosticSessionStore,
        recipe: SessionRecipe = DiagnosticCaptureRecipe,
    ): DiagnosticSessionStore.Attempt =
        store.begin(
            "test-device",
            "test-model",
            CameraSnapshot(
                cameraId = "0",
                facing = "front",
                hardwareLevel = "limited",
                capabilities = listOf("backward_compatible"),
                sensorOrientationDeg = 90,
                timestampSource = "REALTIME",
                physicalIds = emptyList(),
                activeArrayWidthPx = null,
                activeArrayHeightPx = null,
                preCorrectionArrayWidthPx = null,
                preCorrectionArrayHeightPx = null,
                pixelArrayWidthPx = null,
                pixelArrayHeightPx = null,
                physicalWidthMm = null,
                physicalHeightMm = null,
                exposureTimeRangeNs = null,
                sensitivityRangeIso = null,
                maxFrameDurationNs = null,
                aeModes = listOf("on"),
                afModes = listOf("off"),
                minFocusDistanceDiopters = 0.0,
                yuvSizes = listOf(YuvSize(2, 2)),
                fpsRanges = listOf(FpsRange(30, 30)),
                distortionCorrectionAvailable = false,
                videoStabilizationAvailable = false,
                requestKeys = emptyList(),
                resultKeys = emptyList(),
                maxDigitalZoom = null,
            ),
            StreamCandidate(YuvSize(2, 2), 30, FpsRange(30, 30)),
            TrialRequest("auto", null, null),
            DisplaySnapshot(100, 200, 0, "portrait", 60.0),
            buildJsonObject {},
            recipe = recipe,
        )

    private val raw = byteArrayOf(1, 2, 3, -1)

    private fun frame(timestamp: Long, pixels: ByteArray = raw) = DiagnosticFrame(
        CapturePixels(timestamp, 2, 2, pixels),
        CaptureMetadata(timestamp, null, JsonObject(emptyMap())),
    )
}