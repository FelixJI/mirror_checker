package org.mirrorchecker.probe

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonArray
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.put
import org.mirrorchecker.contracts.ContractException
import org.mirrorchecker.contracts.Contracts
import org.mirrorchecker.contracts.JsonUtil
import org.mirrorchecker.contracts.requireArray
import org.mirrorchecker.contracts.requireInt
import org.mirrorchecker.contracts.requireObject
import org.mirrorchecker.contracts.requireString
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.io.OutputStream
import java.nio.charset.CharacterCodingException
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.nio.file.StandardCopyOption.ATOMIC_MOVE
import java.time.Instant
import java.time.format.DateTimeParseException
import java.util.UUID
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

/** 人工操作记录（experiment.json）：标定引导用它记录姿态用途、留出集与实测尺寸等。 */
data class CaptureNotes(
    val operator: String = "unknown",
    val entries: List<JsonObject> = emptyList(),
)

/** 档案绑定决策（写入 experiment.json，导出包内可见，不静默）。 */
data class BindingDecision(
    val profile: CalibrationProfile,
    val bound: Boolean,
    val checked: Boolean,
    val note: String,
    val problems: List<String> = emptyList(),
    /** 源设备证据：matched=与本机标识一致且操作者已确认；absent=旧档无记录，仅凭操作者确认；unusable=记录缺 device_id。 */
    val deviceEvidence: String = "none",
    val sourceDeviceId: String? = null,
    val sameDeviceConfirmed: Boolean = false,
)

/** 开始采集前的源设备核对结果（[evidence] 取 matched/absent/unusable）。 */
internal data class DeviceEvidence(val evidence: String, val sourceDeviceId: String?, val note: String)

class DiagnosticSessionStore(root: File) {
    private val root = root.absoluteFile.normalize()

    // Android 的 Activity 重建与目录回收可能和采集并行，活跃暂存在进程内共享。
    companion object {
        private val pendingLock = Any()
        private val activePending = mutableSetOf<File>()
        private val uuid = Regex("[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}")
        private val pendingName = Regex("collecting-${uuid.pattern}")

        /**
         * 唯一的设备配置计算：诊断采集、标定采集与绑定档案的采集都用同一函数，
         * device_config_hash 因此可在采集前预览，并与 PC 生成档案时的取值比较。
         */
        fun deviceConfig(
            camera: CameraSnapshot,
            request: TrialRequest,
            stream: StreamCandidate,
            display: DisplaySnapshot,
        ): Pair<JsonObject, String> {
            val displayJson = JsonObject(display.toJson() + mapOf(
                "rotation_at_capture" to JsonPrimitive(display.rotationDeg),
                "effective_luminous" to absent(),
            ))
            val streamJson = JsonObject(stream.toJson() + mapOf(
                "format" to JsonPrimitive("YUV_420_888"),
                "fps" to JsonNull,
            ))
            val config = buildJsonObject {
                put("camera_id", camera.cameraId)
                put("camera_request", request.toJson())
                put("stream", streamJson)
                put("display", displayJson)
                put("raw_mirrored", false)
                put("raw_rotation_deg", 0)
                put("format", "raw8")
            }
            return config to JsonUtil.canonicalSha256(config)
        }

        fun absent() = buildJsonObject { put("present", false) }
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

    data class Completed(
        val id: String,
        val createdUtc: String,
        val calibrationId: String? = null,
        /** 档案绑定说明（experiment.json 的 calibration_binding 条目）；无档案时为 null。 */
        val bindingNote: String? = null,
        val recipeId: String? = null,
        /** 仅在清单唯一登记一条尝试时提供。 */
        val attemptId: String? = null,
        /** 保存清单中登记的配置，供读取 device.json 时对照。 */
        internal val configHash: String? = null,
    ) {
        val createdAt: Instant = Instant.parse(createdUtc)
        val fileName: String get() = "mirror-diagnostic-$id.zip"
    }

    data class Problem(val id: String, val reason: String)
    data class Listing(val completed: List<Completed>, val problems: List<Problem>)

    /** 新安装没有目录时为空；已有根目录列举失败时不能假装没有采集。 */
    fun listing(): Listing {
        val directories = try {
            if (Files.notExists(root.toPath(), NOFOLLOW_LINKS)) return Listing(emptyList(), emptyList())
            if (Files.isDirectory(root.toPath(), NOFOLLOW_LINKS)) root.listFiles() else null
        } catch (_: SecurityException) {
            null
        }
        checkNotNull(directories) { "无法读取本地会话目录" }
        val completed = mutableListOf<Completed>()
        val problems = mutableListOf<Problem>()
        for (entry in directories) {
            if (!entry.name.startsWith("session-")) continue
            val id = entry.name.removePrefix("session-")
            try {
                completed.add(selected(id))
            } catch (error: IllegalStateException) {
                problems.add(Problem(id, error.message ?: "无法读取会话"))
            }
        }
        return Listing(
            completed.sortedWith(compareByDescending<Completed> { it.createdAt }.thenBy { it.id }),
            problems.sortedBy { it.id },
        )
    }

    fun completed(): List<Completed> = listing().completed

    /** 只重新读取所选目录，不重扫其他组；列举与选择均不打开原帧。 */
    fun selected(id: String): Completed = readSession(id).completed

    private data class RegisteredFile(val path: String, val size: Int, val sha256: String)
    private data class Session(
        val directory: File,
        val manifest: JsonObject,
        val completed: Completed,
        val files: Collection<RegisteredFile>,
    )

    private fun sessionDirectory(id: String): File {
        check(uuid.matches(id)) { "会话目录编号无效" }
        val directory = File(root, "session-$id")
        check(Files.isDirectory(root.toPath(), NOFOLLOW_LINKS) && Files.isDirectory(directory.toPath(), NOFOLLOW_LINKS)) {
            "会话目录缺失或不可读"
        }
        return directory
    }

    private fun readSession(id: String): Session = try {
        val directory = sessionDirectory(id)
        val manifest = readMetadata(directory, Contracts.SESSION_MANIFEST_NAME)
        check(manifest["session_id"] == JsonPrimitive(id)) { "清单编号与目录编号不符" }
        check(manifest["capture_status"] == JsonPrimitive("complete")) { "会话未完整提交" }
        Contracts.checkSchemaVersion(manifest, Contracts.SESSION_MANIFEST_NAME)
        check(manifest["package_kind"] == JsonPrimitive(Contracts.PACKAGE_KIND_CAPTURE_SESSION)) { "会话包类型无效" }
        val files = registeredFiles(manifest)
        val completed = Completed(
            id = id,
            createdUtc = manifest.requireString("created_utc", Contracts.SESSION_MANIFEST_NAME),
            calibrationId = calibrationIdOf(manifest, files.keys),
            bindingNote = bindingNoteOf(directory),
            recipeId = recipeIdOf(directory, manifest),
            attemptId = singleAttemptId(manifest, files.keys),
            configHash = (manifest["device"] as? JsonObject)?.stringId("config_hash"),
        )
        Session(directory, manifest, completed, files.values)
    } catch (_: ContractException) {
        error("会话清单字段缺失或无效")
    } catch (_: DateTimeParseException) {
        error("会话创建时间无效")
    } catch (_: SecurityException) {
        error("会话目录不可读")
    }

    private fun JsonObject.stringId(key: String): String? =
        (get(key) as? JsonPrimitive)?.takeIf { it.isString && it.content.isNotBlank() }?.content

    /** 两侧明确登记的配方必须一致。旧清单未写编号时保留未知，不按绑定档案或帧数推测。 */
    private fun recipeIdOf(directory: File, manifest: JsonObject): String? {
        val ref = manifest.requireObject("recipe", Contracts.SESSION_MANIFEST_NAME)
        check(ref["path"] == JsonPrimitive(Contracts.RECIPE_PATH)) { "清单配方路径无效" }
        val recipe = readMetadata(directory, Contracts.RECIPE_PATH)
        val registered = ref.stringId("recipe_hash")
        check(Contracts.isSha256(registered) && registered == recipe.stringId("recipe_hash")) {
            "清单与配方文件的校验值不一致或无效"
        }
        val id = ref.stringId("recipe_id") ?: return null
        val actual = recipe.stringId("recipe_id") ?: return null
        check(id == actual) { "清单与配方文件的配方编号不一致" }
        return id
    }

    private fun calibrationIdOf(manifest: JsonObject, paths: Set<String>): String? {
        val calibration = manifest.requireObject("calibration", Contracts.SESSION_MANIFEST_NAME)
        return when (calibration["present"]) {
            JsonPrimitive(false) -> {
                check(calibration["calibration_id"] == null || calibration["calibration_id"] == JsonNull) {
                    "无标定声明与档案编号冲突"
                }
                null
            }
            JsonPrimitive(true) -> {
                check(calibration["path"] == JsonPrimitive(Contracts.CALIBRATION_INDEX_PATH) &&
                    Contracts.CALIBRATION_INDEX_PATH in paths
                ) { "清单未正确登记标定档案" }
                checkNotNull(calibration.stringId("calibration_id")) { "清单缺少标定档案编号" }
            }
            else -> error("清单标定声明无效")
        }
    }

    private fun singleAttemptId(manifest: JsonObject, paths: Set<String>): String? {
        val where = Contracts.SESSION_MANIFEST_NAME
        val referenced = mutableSetOf<String>()
        val attempts = manifest.requireArray("patches", where).flatMap { item ->
            val patch = item as? JsonObject ?: error("清单采集区域无效")
            val patchId = patch.requireString("patch_id", where)
            check(Contracts.isPatternId(patchId)) { "采集区域编号无效" }
            val refs = patch.requireArray("attempts", where)
            check(refs.isNotEmpty()) { "采集区域未登记尝试" }
            refs.map { ref ->
                val attempt = ref as? JsonObject ?: error("清单尝试无效")
                check(attempt["capture_status"] == JsonPrimitive("complete")) { "尝试未完整提交" }
                val id = attempt.requireString("attempt_id", where)
                check(Contracts.isPatternId(id)) { "尝试编号无效" }
                val path = attempt.requireString("path", where)
                check(path == "patches/$patchId/attempts/$id/attempt.json" && path in paths) { "尝试路径与文件清单不符" }
                check(referenced.add(path)) { "会话重复登记同一次尝试" }
                id
            }
        }
        check(attempts.isNotEmpty()) { "会话未登记尝试" }
        return attempts.singleOrNull()
    }

    /** 只检查清单登记，不逐个访问原文件。具体字节与既有校验值仅在导出时比对。 */
    private fun registeredFiles(manifest: JsonObject): Map<String, RegisteredFile> {
        val where = Contracts.SESSION_MANIFEST_NAME
        val files = linkedMapOf<String, RegisteredFile>()
        manifest.requireArray("files", where).forEach { item ->
            val entry = item as? JsonObject ?: error("文件清单条目无效")
            val path = entry.requireString("path", where)
            check(path != where && path.split('/').all { Contracts.isPatternId(it) } && path !in files) {
                "文件清单路径无效或重复"
            }
            val size = entry.requireInt("size_bytes", where)
            val sha256 = entry.requireString("sha256", where)
            check(size >= 0 && Contracts.isSha256(sha256)) { "文件清单大小或校验值无效" }
            files[path] = RegisteredFile(path, size, sha256)
        }
        check(Contracts.DEVICE_PATH in files && Contracts.RECIPE_PATH in files && Contracts.EXPERIMENT_PATH in files) {
            "文件清单缺少必要记录"
        }
        return files
    }

    /** 只返回可展示的相对文件名与原因，不转述含本机路径或内容的底层异常。 */
    private fun readMetadata(directory: File, name: String): JsonObject {
        val file = File(directory, name)
        check(Files.isRegularFile(file.toPath(), NOFOLLOW_LINKS)) { "$name 缺失或不可读" }
        val bytes = try {
            FileInputStream(file).use {
                CalibrationProfileArchive.readBounded(it, CalibrationProfileArchive.MAX_ENTRY_BYTES, name)
            }
        } catch (_: ContractException) {
            error("$name 超出读取上限")
        } catch (_: IOException) {
            error("$name 无法读取")
        }
        return try {
            Json.parseToJsonElement(bytes.decodeToString(throwOnInvalidSequence = true)) as? JsonObject
                ?: error("$name 格式无效")
        } catch (_: IllegalArgumentException) {
            error("$name 格式无效")
        } catch (_: CharacterCodingException) {
            error("$name 编码无效")
        }
    }

    private fun bindingNoteOf(directory: File): String? = runCatching {
        val entries = readMetadata(directory, Contracts.EXPERIMENT_PATH)["entries"] as? JsonArray
        val binding = entries?.lastOrNull { (it as? JsonObject)?.get("kind") == JsonPrimitive("calibration_binding") }
        (binding as? JsonObject)?.requireString("note", Contracts.EXPERIMENT_PATH)
    }.getOrNull()

    /** 已完成会话的 device_config_hash（受限读取 device.json），供档案匹配回显；不可读时为 null。 */
    fun configHashOf(completed: Completed): String? = runCatching {
        readMetadata(sessionDirectory(completed.id), Contracts.DEVICE_PATH)
            .requireString("device_config_hash", Contracts.DEVICE_PATH)
            .takeIf { it == completed.configHash && Contracts.isSha256(it) }
    }.getOrNull()

    fun begin(
        deviceId: String,
        model: String,
        camera: CameraSnapshot,
        stream: StreamCandidate,
        request: TrialRequest,
        display: DisplaySnapshot,
        platform: JsonObject,
        calibration: CalibrationProfile? = null,
        notes: CaptureNotes = CaptureNotes(),
        recipe: SessionRecipe = DiagnosticCaptureRecipe,
        sameDeviceConfirmed: Boolean = false,
        buildFingerprint: String? = null,
    ): Attempt {
        val created = Instant.now().toString()
        val id = UUID.randomUUID().toString()
        val attemptId = UUID.randomUUID().toString()
        val pending = synchronized(pendingLock) {
            check(root.isDirectory || root.mkdirs()) { "无法创建本地会话目录" }
            val estimatedBytes = stream.size.area * recipe.patterns.size + 1024 * 1024
            check(root.usableSpace >= estimatedBytes) { "本地空间不足，本组至少需要 $estimatedBytes 字节" }
            File(root, "collecting-$id").also {
                check(it.mkdir()) { "无法创建尝试目录" }
                activePending.add(it)
            }
        }
        try {
            val (config, configHash) = deviceConfig(camera, request, stream, display)
            // 档案绑定前先核对配置：对不上就明确报告并中止，不静默套用，也不写入任何帧。
            var evidence: DeviceEvidence? = null
            if (calibration != null) {
                check(calibration.deviceConfigHash == configHash) {
                    "标定档案 ${calibration.calibrationId} 的设备配置 ${calibration.deviceConfigHash} 与本次采集配置 $configHash 不一致" +
                        "（标定/配置不匹配）；请使用生成该档案时的相机、流与显示配置，或导入匹配的档案"
                }
                evidence = verifySourceDevice(calibration, deviceId, model, buildFingerprint, platform, sameDeviceConfirmed)
            }
            return Attempt(
                root, pending, id, attemptId, created, deviceId, model, camera, stream, request, display, platform,
                config, configHash, calibration, notes, recipe, evidence,
            )
        } catch (error: Exception) {
            synchronized(pendingLock) {
                pending.deleteRecursively()
                activePending.remove(pending)
            }
            throw error
        }
    }

    /**
     * 源设备核对（实施方案 §5.2 厂商更新后重新验证）：
     * - 档案记录了 source_device.device_id：与本机（固件指纹派生）不一致即拒绝——系统更新或更换设备都不能静默绑定；
     *   一致时仍须 [sameDeviceConfirmed]（同型号同固件的多台设备标识相同，由操作者实际确认「同一实物设备」）。
     * - 旧档无记录或缺 device_id：只能凭操作者确认绑定，并明确标注未经核验、仅诊断。
     * 直接比较取值，不生成任何新哈希。
     */
    private fun verifySourceDevice(
        profile: CalibrationProfile,
        deviceId: String,
        model: String,
        buildFingerprint: String?,
        platform: JsonObject,
        sameDeviceConfirmed: Boolean,
    ): DeviceEvidence {
        val source = profile.sourceDevice
        if (source == null || !source.usable) {
            check(sameDeviceConfirmed) {
                "标定档案 ${profile.calibrationId} ${if (source == null) "未记录源设备标识（旧 preliminary）" else "的源设备记录缺少 device_id"}，" +
                    "无法核对是否同一实物设备；请在标定页确认「同一实物设备」后再采集（仅诊断）"
            }
            return if (source == null) {
                DeviceEvidence("absent", null, "档案未记录源设备标识（旧 preliminary），操作者确认同一实物设备，未经核验，仅诊断")
            } else {
                DeviceEvidence("unusable", null, "档案源设备记录缺少 device_id，操作者确认同一实物设备，未经核验，仅诊断")
            }
        }
        val check = source.verify(
            deviceId, model, buildFingerprint,
            platform["version_release"]?.let { (it as? JsonPrimitive)?.contentOrNull },
            platform["sdk_int"]?.let { (it as? JsonPrimitive)?.intOrNull },
        )
        check(check.ok) {
            "标定档案 ${profile.calibrationId} 不能套用：${check.detail}；请在当前设备上重新采集并重新生成档案"
        }
        check(sameDeviceConfirmed) {
            "标定档案 ${profile.calibrationId} 的源设备标识与本机一致，但同型号同固件的多台设备标识相同；" +
                "请在标定页确认「同一实物设备」后再采集"
        }
        return DeviceEvidence("matched", source.deviceId, "${check.detail}；操作者已确认同一实物设备")
    }

    fun writeZip(completed: Completed, output: OutputStream) {
        val session = readSession(completed.id)
        check(session.completed == completed) { "所选会话已变化，请刷新后重新核对" }
        ZipOutputStream(output.buffered()).use { zip ->
            zip.putNextEntry(ZipEntry(Contracts.SESSION_MANIFEST_NAME))
            zip.write(JsonUtil.canonicalJson(session.manifest).encodeToByteArray())
            zip.closeEntry()
            for (entry in session.files) {
                val data = readRegisteredFile(session.directory, entry)
                zip.putNextEntry(ZipEntry(entry.path))
                zip.write(data)
                zip.closeEntry()
            }
        }
    }

    private fun readRegisteredFile(directory: File, entry: RegisteredFile): ByteArray {
        val file = entry.path.split('/').fold(directory) { parent, name ->
            check(Files.isDirectory(parent.toPath(), NOFOLLOW_LINKS)) { "会话内目录缺失或无效" }
            File(parent, name)
        }
        check(Files.isRegularFile(file.toPath(), NOFOLLOW_LINKS) && file.length() == entry.size.toLong()) {
            "本地会话文件缺失或大小不符：${entry.path}"
        }
        val data = try {
            file.readBytes()
        } catch (_: IOException) {
            error("本地会话文件不可读：${entry.path}")
        }
        check(data.size == entry.size && JsonUtil.sha256Hex(data) == entry.sha256) {
            "本地会话文件已损坏：${entry.path}"
        }
        return data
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
        private val request: TrialRequest,
        private val display: DisplaySnapshot,
        platform: JsonObject,
        private val config: JsonObject,
        private val configHash: String,
        private val calibration: CalibrationProfile?,
        private val notes: CaptureNotes,
        private val recipe: SessionRecipe,
        private val deviceEvidence: DeviceEvidence?,
    ) {
        private val base = "patches/P0001/attempts/$attemptId"
        private val files = mutableListOf<JsonObject>()
        private val frames = mutableListOf<JsonObject>()
        private var lastTimestampNs = 0L
        private var prepared = false
        private var decision: BindingDecision? = null

        private val device = buildJsonObject {
            put("schema_version", Contracts.SCHEMA_VERSION)
            put("provenance", "device")
            put("device_id", deviceId)
            put("model", model)
            put("android", platform)
            put("camera", JsonObject(camera.toJson() + ("stream" to config.getValue("stream"))))
            put("display", config.getValue("display"))
            put("device_config", config)
            put("device_config_hash", configHash)
        }

        /** 本组实际套用的档案：绑定决策在 prepare() 时根据逐帧观测条件确定。 */
        val boundProfile: CalibrationProfile? get() = decision?.takeIf { it.bound }?.profile
        val bindingDecision: BindingDecision? get() = decision

        fun append(pattern: DiagnosticPattern, postedNs: Long, submittedNs: Long, frame: DiagnosticFrame) {
            val index = frames.size
            check(!prepared && recipe.patterns.getOrNull(index) == pattern) { "图案序列不匹配" }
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

        /** 档案绑定决策：逐帧核对 capture_result 的对焦/畸变校正/裁切与档案 observed_camera 的固定条件。 */
        private fun decideBinding(): BindingDecision? {
            val profile = calibration ?: return null
            val check = profile.verifyObservedCamera(frames.map { it["capture_result"] as? JsonObject })
            val reviewSuffix = check.reviewNote?.let { "；$it（未核验，仅诊断）" } ?: ""
            val evidence = deviceEvidence ?: DeviceEvidence("none", null, "")
            fun devicePrefix(): String = if (evidence.note.isEmpty()) "" else "${evidence.note}；"
            return when {
                !check.checked && profile.observedCamera == null -> BindingDecision(
                    profile, bound = true, checked = false,
                    note = "已绑定档案 ${profile.calibrationId}：${devicePrefix()}档案未记录观测条件（旧 preliminary），" +
                        "对焦/裁切/几何处理未核验，仅诊断",
                    deviceEvidence = evidence.evidence, sourceDeviceId = evidence.sourceDeviceId, sameDeviceConfirmed = true,
                )
                !check.checked -> BindingDecision(
                    profile, bound = true, checked = false,
                    note = "已绑定档案 ${profile.calibrationId}：${devicePrefix()}${profile.observedCamera!!.summary()}；" +
                        "未建立固定条件，对焦/裁切/几何处理未核验，仅诊断",
                    deviceEvidence = evidence.evidence, sourceDeviceId = evidence.sourceDeviceId, sameDeviceConfirmed = true,
                )
                check.ok -> BindingDecision(
                    profile, bound = true, checked = true,
                    note = "已绑定档案 ${profile.calibrationId}：${devicePrefix()}${frames.size} 帧的焦点/畸变校正/裁切与档案固定条件一致" +
                        "（${profile.observedCamera!!.summary()}）$reviewSuffix",
                    deviceEvidence = evidence.evidence, sourceDeviceId = evidence.sourceDeviceId, sameDeviceConfirmed = true,
                )
                else -> BindingDecision(
                    profile, bound = false, checked = true,
                    note = "档案 ${profile.calibrationId} 未套用：本次采集的观测条件与档案固定条件不一致或无法核对" +
                        "（${check.problems.size} 处，如 ${check.problems.first()}）；本次按无档诊断采集保存，请在相同条件下重新采集$reviewSuffix",
                    problems = check.problems,
                    deviceEvidence = evidence.evidence, sourceDeviceId = evidence.sourceDeviceId, sameDeviceConfirmed = true,
                )
            }
        }

        fun prepare() {
            check(!prepared && frames.size == recipe.patterns.size) { "还有未写入的图案帧" }
            val binding = decideBinding()
            decision = binding
            val bound = binding?.takeIf { it.bound }?.profile
            // recipe_hash 含 applicable_calibration_id：绑定决策确定后再生成。
            val recipeJson = recipe.toJson(configHash, request, bound?.calibrationId)
            val recipeHash = recipeJson.requireString("recipe_hash", Contracts.RECIPE_PATH)
            // 绑定档案：index.json 与条目按原字节写入，供电脑端与旧 1.0 读取端按同一契约校验。
            bound?.sessionFiles()?.forEach { (path, bytes) -> write(path, bytes) }
            writeJson(Contracts.DEVICE_PATH, device)
            writeJson(Contracts.RECIPE_PATH, recipeJson)
            writeJson(Contracts.EXPERIMENT_PATH, buildJsonObject {
                put("schema_version", Contracts.SCHEMA_VERSION)
                put("operator", notes.operator)
                put("entries", buildJsonArray {
                    notes.entries.forEach { add(it) }
                    binding?.let { add(bindingEntry(it)) }
                })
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
                put("calibration_id", bound?.calibrationId?.let { JsonPrimitive(it) } ?: JsonNull)
                put("device_config_hash", configHash)
                put("started_utc", created)
                put("expected_frames", buildJsonArray {
                    recipe.patterns.forEach { add(JsonPrimitive(it.patternId)) }
                })
                put("frames", buildJsonArray { frames.forEach { add(it) } })
                put("observations", buildJsonObject { put("path", "observations.json") })
                recipe.attemptExtras(display)?.let { extras -> put("displayed_screen_points", extras) }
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
                put("calibration", bound?.let { profile ->
                    // 仅 preliminary 档案可绑定：会话仍为 diagnostic，不自动获得定量资格。
                    buildJsonObject {
                        put("present", true)
                        put("calibration_id", profile.calibrationId)
                        put("path", Contracts.CALIBRATION_INDEX_PATH)
                    }
                } ?: buildJsonObject {
                    put("present", false)
                    put("calibration_id", JsonNull)
                })
                put("layout", absent())
                put("recipe", buildJsonObject {
                    put("recipe_id", recipeJson.requireString("recipe_id", Contracts.RECIPE_PATH))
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

        private fun bindingEntry(binding: BindingDecision): JsonObject = buildJsonObject {
            put("time_utc", Instant.now().toString())
            put("kind", "calibration_binding")
            put("calibration_id", binding.profile.calibrationId)
            put("bound", binding.bound)
            put("observed_camera_checked", binding.checked)
            put("note", binding.note)
            if (binding.deviceEvidence != "none") {
                put("same_device_confirmed", binding.sameDeviceConfirmed)
                put("device_evidence", binding.deviceEvidence)
                binding.sourceDeviceId?.let { put("source_device_id", it) }
            }
            if (binding.problems.isNotEmpty()) put("problems", buildJsonArray { binding.problems.forEach { add(JsonPrimitive(it)) } })
        }

        /** 仅在最后一次检查显示与相机状态后发布；临时目录始终不能导出。 */
        fun publish(): Completed {
            check(prepared) { "只有完整预写入的组才能提交" }
            synchronized(pendingLock) {
                Files.move(directory.toPath(), File(root, "session-$sessionId").toPath(), ATOMIC_MOVE)
                activePending.remove(directory)
            }
            val binding = decision
            return Completed(
                sessionId, created, binding?.takeIf { it.bound }?.profile?.calibrationId, binding?.note,
                recipe.recipeId, attemptId, configHash,
            )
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
    }
}
