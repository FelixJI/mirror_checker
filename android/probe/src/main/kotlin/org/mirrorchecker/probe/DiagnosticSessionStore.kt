package org.mirrorchecker.probe

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.mirrorchecker.contracts.Contracts
import org.mirrorchecker.contracts.JsonUtil
import org.mirrorchecker.contracts.requireArray
import org.mirrorchecker.contracts.requireInt
import org.mirrorchecker.contracts.requireString
import java.io.File
import java.io.FileOutputStream
import java.io.OutputStream
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.nio.file.StandardCopyOption.ATOMIC_MOVE
import java.time.Instant
import java.util.UUID
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

class DiagnosticSessionStore(root: File) {
    private val root = root.absoluteFile.normalize()

    // Android 的 Activity 重建与目录回收可能和采集并行，活跃暂存在进程内共享。
    private companion object {
        val pendingLock = Any()
        val activePending = mutableSetOf<File>()
        val pendingName = Regex("collecting-[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}")
    }

    fun recoverInterrupted() {
        synchronized(pendingLock) {
            root.listFiles().orEmpty().forEach { directory ->
                if (pendingName.matches(directory.name) && directory !in activePending &&
                    Files.isDirectory(directory.toPath(), NOFOLLOW_LINKS)
                ) {
                    directory.deleteRecursively()
                }
            }
        }
    }

    data class Completed(val id: String, val createdUtc: String) {
        val fileName: String get() = "mirror-diagnostic-$id.zip"
    }

    fun completed(): List<Completed> = root.listFiles().orEmpty()
        .filter { it.isDirectory && it.name.startsWith("session-") }
        .map { directory ->
            val manifest = readManifest(directory)
            Completed(directory.name.removePrefix("session-"), manifest.requireString("created_utc", "session.json"))
        }
        .sortedByDescending { it.createdUtc }

    fun begin(
        deviceId: String,
        model: String,
        camera: CameraSnapshot,
        stream: StreamCandidate,
        request: TrialRequest,
        display: DisplaySnapshot,
        platform: JsonObject,
    ): Attempt {
        val created = Instant.now().toString()
        val id = UUID.randomUUID().toString()
        val attemptId = UUID.randomUUID().toString()
        val pending = synchronized(pendingLock) {
            check(root.isDirectory || root.mkdirs()) { "无法创建本地会话目录" }
            val estimatedBytes = stream.size.area * DiagnosticCaptureRecipe.patterns.size + 1024 * 1024
            check(root.usableSpace >= estimatedBytes) { "本地空间不足，本组至少需要 $estimatedBytes 字节" }
            File(root, "collecting-$id").also {
                check(it.mkdir()) { "无法创建尝试目录" }
                activePending.add(it)
            }
        }
        try {
            return Attempt(root, pending, id, attemptId, created, deviceId, model, camera, stream, request, display, platform)
        } catch (error: Exception) {
            synchronized(pendingLock) {
                pending.deleteRecursively()
                activePending.remove(pending)
            }
            throw error
        }
    }

    fun writeZip(completed: Completed, output: OutputStream) {
        val directory = File(root, "session-" + UUID.fromString(completed.id))
        val manifest = readManifest(directory)
        ZipOutputStream(output.buffered()).use { zip ->
            zip.putNextEntry(ZipEntry(Contracts.SESSION_MANIFEST_NAME))
            zip.write(JsonUtil.canonicalJson(manifest).encodeToByteArray())
            zip.closeEntry()
            manifest.requireArray("files", Contracts.SESSION_MANIFEST_NAME).forEach { entry ->
                val metadata = entry as JsonObject
                val path = metadata.requireString("path", Contracts.SESSION_MANIFEST_NAME)
                check(path.split('/').all { it.matches(Regex("[A-Za-z0-9][A-Za-z0-9._-]*")) }) { "无效的归档路径" }
                val data = File(directory, path).readBytes()
                check(data.size == metadata.requireInt("size_bytes", path) &&
                    JsonUtil.sha256Hex(data) == metadata.requireString("sha256", path)
                ) { "本地会话文件已损坏：$path" }
                zip.putNextEntry(ZipEntry(path))
                zip.write(data)
                zip.closeEntry()
            }
        }
    }

    private fun readManifest(directory: File): JsonObject {
        val path = Contracts.SESSION_MANIFEST_NAME
        val parsed = Json.parseToJsonElement(File(directory, path).readText()) as JsonObject
        check(parsed["capture_status"] == JsonPrimitive("complete")) { "尝试未完整提交" }
        return parsed
    }

    class Attempt internal constructor(
        private val root: File,
        private val directory: File,
        private val sessionId: String,
        private val attemptId: String,
        private val created: String,
        deviceId: String,
        model: String,
        private val camera: CameraSnapshot,
        private val stream: StreamCandidate,
        request: TrialRequest,
        display: DisplaySnapshot,
        platform: JsonObject,
    ) {
        private val base = "patches/P0001/attempts/$attemptId"
        private val files = mutableListOf<JsonObject>()
        private val frames = mutableListOf<JsonObject>()
        private var lastTimestampNs = 0L
        private var prepared = false

        private val displayJson = JsonObject(display.toJson() + mapOf(
            "rotation_at_capture" to JsonPrimitive(display.rotationDeg),
            "effective_luminous" to absent(),
        ))
        private val streamJson = JsonObject(stream.toJson() + mapOf(
            "format" to JsonPrimitive("YUV_420_888"),
            "fps" to JsonNull,
        ))
        private val config = buildJsonObject {
            put("camera_id", camera.cameraId)
            put("camera_request", request.toJson())
            put("stream", streamJson)
            put("display", displayJson)
            put("raw_mirrored", false)
            put("raw_rotation_deg", 0)
            put("format", "raw8")
        }
        private val configHash = JsonUtil.canonicalSha256(config)
        private val recipe = DiagnosticCaptureRecipe.toJson(configHash, request)
        private val recipeHash = recipe.requireString("recipe_hash", Contracts.RECIPE_PATH)
        private val device = buildJsonObject {
            put("schema_version", Contracts.SCHEMA_VERSION)
            put("provenance", "device")
            put("device_id", deviceId)
            put("model", model)
            put("android", platform)
            put("camera", JsonObject(camera.toJson() + ("stream" to streamJson)))
            put("display", displayJson)
            put("device_config", config)
            put("device_config_hash", configHash)
        }

        fun append(pattern: DiagnosticPattern, postedNs: Long, submittedNs: Long, frame: DiagnosticFrame) {
            val index = frames.size
            check(!prepared && DiagnosticCaptureRecipe.patterns.getOrNull(index) == pattern) { "图案序列不匹配" }
            val metadata = frame.metadata
            val pixels = frame.pixels
            check(pixels.timestampNs == metadata.timestampNs && metadata.timestampNs > lastTimestampNs) {
                "收到重复或不匹配的帧时间戳"
            }
            val (width, height) = stream.size
            check(pixels.width == width && pixels.height == height && pixels.raw8.size.toLong() == stream.size.area) {
                "无损帧尺寸与本组配置不一致"
            }
            val waitNs = DiagnosticCaptureRecipe.SETTLE_MS * 1_000_000
            check(submittedNs - postedNs >= waitNs) { "图案提交后的等待时间不足" }
            if (camera.timestampSource == "REALTIME") {
                check(metadata.timestampNs >= submittedNs) { "曝光时间戳早于请求，当前组已中止" }
            }

            val path = "frames/$index.bin"
            write("$base/$path", pixels.raw8)
            var yMin = 255
            var yMax = 0
            var y0 = 0
            var y255 = 0
            for (byte in pixels.raw8) {
                val value = byte.toInt() and 0xff
                yMin = minOf(yMin, value)
                yMax = maxOf(yMax, value)
                if (value == 0) y0++
                if (value == 255) y255++
            }
            frames.add(buildJsonObject {
                put("frame_index", index)
                put("pattern_id", pattern.patternId)
                put("file", path)
                put("format", "raw8")
                put("width_px", width)
                put("height_px", height)
                put("bit_depth", 8)
                put("sensor_timestamp_ns", metadata.timestampNs.toString())
                val exposure = metadata.exposureNs
                if (exposure == null) put("exposure_time_ns", JsonNull) else put("exposure_time_ns", exposure.toString())
                put("timestamp_source", camera.timestampSource)
                put("surface_buffer_post_elapsed_realtime_ns", postedNs.toString())
                put("request_submit_elapsed_realtime_ns", submittedNs.toString())
                put("capture_result", metadata.result)
                put("y_min", yMin)
                put("y_max", yMax)
                put("y_zero_pixels", y0)
                put("y_full_scale_pixels", y255)
            })
            lastTimestampNs = metadata.timestampNs
        }

        fun prepare() {
            check(!prepared && frames.size == DiagnosticCaptureRecipe.patterns.size) { "还有未写入的图案帧" }
            writeJson(Contracts.DEVICE_PATH, device)
            writeJson(Contracts.RECIPE_PATH, recipe)
            writeJson(Contracts.EXPERIMENT_PATH, buildJsonObject {
                put("schema_version", Contracts.SCHEMA_VERSION)
                put("operator", "unknown")
                put("entries", buildJsonArray {})
            })
            writeJson("$base/observations.json", buildJsonObject {
                put("schema_version", Contracts.SCHEMA_VERSION)
                put("markers", buildJsonArray {})
                put("stationarity", buildJsonObject { put("status", "unknown") })
            })
            writeJson("$base/attempt.json", buildJsonObject {
                put("schema_version", Contracts.SCHEMA_VERSION)
                put("patch_id", "P0001")
                put("attempt_id", attemptId)
                put("capture_status", "complete")
                put("recipe_hash", recipeHash)
                put("calibration_id", JsonNull)
                put("device_config_hash", configHash)
                put("started_utc", created)
                put("expected_frames", buildJsonArray {
                    DiagnosticCaptureRecipe.patterns.forEach { add(JsonPrimitive(it.patternId)) }
                })
                put("frames", buildJsonArray { frames.forEach { add(it) } })
                put("observations", buildJsonObject { put("path", "observations.json") })
            })
            val manifest = buildJsonObject {
                put("schema_version", Contracts.SCHEMA_VERSION)
                put("package_kind", Contracts.PACKAGE_KIND_CAPTURE_SESSION)
                put("session_id", sessionId)
                put("created_utc", created)
                put("provenance", "device")
                put("device", buildJsonObject {
                    put("device_id", device.requireString("device_id", Contracts.DEVICE_PATH))
                    put("config_hash", configHash)
                    put("path", Contracts.DEVICE_PATH)
                })
                put("support_status", "diagnostic")
                put("calibration", buildJsonObject {
                    put("present", false)
                    put("calibration_id", JsonNull)
                })
                put("layout", absent())
                put("recipe", buildJsonObject {
                    put("recipe_id", recipe.requireString("recipe_id", Contracts.RECIPE_PATH))
                    put("recipe_hash", recipeHash)
                    put("path", Contracts.RECIPE_PATH)
                })
                put("capture_status", "complete")
                put("transfer_status", "local_only")
                put("units", buildJsonObject {
                    put("length", Contracts.UNIT_LENGTH)
                    put("angle", Contracts.UNIT_ANGLE)
                    put("time", "s")
                })
                put("coordinate_conventions", buildJsonObject {
                    put("transform", Contracts.TRANSFORM_CONVENTION)
                    put("image_coordinates", "raw unmirrored camera image, top-left origin, x right, y down")
                    put("screen_coordinates", "normalized Surface pixels, top-left origin, u right, v down")
                    put("mirror_frame", "undefined for uncalibrated diagnostic capture")
                })
                put("patches", buildJsonArray {
                    add(buildJsonObject {
                        put("patch_id", "P0001")
                        put("attempts", buildJsonArray {
                            add(buildJsonObject {
                                put("attempt_id", attemptId)
                                put("path", "$base/attempt.json")
                                put("capture_status", "complete")
                            })
                        })
                    })
                })
                put("files", buildJsonArray { files.forEach { add(it) } })
            }
            writeJson(Contracts.SESSION_MANIFEST_NAME, manifest)
            prepared = true
        }

        /** 仅在最后一次检查显示与相机状态后发布；临时目录始终不能导出。 */
        fun publish(): Completed {
            check(prepared) { "只有完整预写入的组才能提交" }
            synchronized(pendingLock) {
                Files.move(directory.toPath(), File(root, "session-$sessionId").toPath(), ATOMIC_MOVE)
                activePending.remove(directory)
            }
            return Completed(sessionId, created)
        }

        fun discard() {
            synchronized(pendingLock) {
                directory.deleteRecursively()
                activePending.remove(directory)
            }
        }

        private fun writeJson(path: String, data: JsonObject) = write(path, JsonUtil.canonicalJson(data).encodeToByteArray())

        private fun write(path: String, bytes: ByteArray) {
            val target = File(directory, path)
            val parent = checkNotNull(target.parentFile)
            check(parent.isDirectory || parent.mkdirs()) { "无法创建本地数据目录" }
            FileOutputStream(target).use {
                it.write(bytes)
                it.fd.sync()
            }
            if (path != Contracts.SESSION_MANIFEST_NAME) files.add(buildJsonObject {
                put("path", path)
                put("size_bytes", bytes.size)
                put("sha256", JsonUtil.sha256Hex(bytes))
            })
        }

        private fun absent() = buildJsonObject { put("present", false) }
    }
}
