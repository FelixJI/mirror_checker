package org.mirrorchecker.contracts

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import java.io.File
import java.util.zip.ZipInputStream

/**
 * 离线会话包（自包含 ZIP）的解析与契约校验，对应 python/mirror_core/session.py。
 *
 * 与 Python 端强制同一套规则：缺帧、未知单位、变换维度错误、标定/配置不匹配
 * 都必须抛出 [ContractException] 并给出可定位的消息（PR-01 验收项）。
 * 范例数据由两端共用同一份 ZIP（tests/fixtures/synthetic_session_v1.zip）。
 */
class SessionPackage private constructor(
    val path: File,
    private val session: JsonObject,
    val attemptCount: Int,
    val totalFrames: Int,
) {
    val schemaVersion: String = session.requireString("schema_version", Contracts.SESSION_MANIFEST_NAME)
    val sessionId: String = session.requireString("session_id", Contracts.SESSION_MANIFEST_NAME)
    val provenance: String = session.requireString("provenance", Contracts.SESSION_MANIFEST_NAME)
    val supportStatus: String? = (session["support_status"] as? JsonPrimitive)?.contentOrNull
    val captureStatus: String = session.requireString("capture_status", Contracts.SESSION_MANIFEST_NAME)
    val manifestFileCount: Int = session.requireArray("files", Contracts.SESSION_MANIFEST_NAME).size

    /** 由 session.json 中的 files 解析而来。ZIP 读包与本地分阶段读取使用同一份校验约定。 */
    class RegisteredFile internal constructor(val path: String, val size: Int, private val sha256: String) {
        fun verify(data: ByteArray) {
            if (data.size != size) {
                throw ContractException("$path: 文件大小与清单不一致（清单 $size 字节，实际 ${data.size} 字节）")
            }
            if (JsonUtil.sha256Hex(data) != sha256) {
                throw ContractException("$path: 文件 SHA-256 与清单不一致")
            }
        }
    }

    /** 元数据通过契约核对。原帧路径、登记大小已检查，原帧内容仍需在导出时逐个核对。 */
    class Metadata internal constructor(
        val files: Collection<RegisteredFile>,
        val experiment: JsonObject,
        val recipeId: String,
        val calibrationId: String?,
        val deviceConfigHash: String,
        val singleAttemptId: String?,
        val attemptCount: Int,
        val totalFrames: Int,
    )

    companion object {
        private const val RECOVERY = "请保留原包，重新导出同次记录。若源记录仍冲突，请新建尝试整组重采，不要拼帧。"
        private val pathSegment = Regex("[A-Za-z0-9._-]+")
        private val signedDecimal = Regex("[+-]?[0-9]+")
        // 1.0 清单的 patches/attempts 和正文的 frames 等结构只需数层。保留扩展余量，
        // 在建树前限制容器深度，以免解析、比较清单和导出时递归耗尽线程栈。
        private const val MAX_JSON_DEPTH = 64
        private const val TOKEN_BOUNDARIES = " \t\r\n{}[]:,\""
        private val jsonLiteral = Regex("""true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?""")

        private inline fun <T> withRecovery(validate: () -> T): T = try {
            validate()
        } catch (error: ContractException) {
            throw ContractException("${error.message}。$RECOVERY").apply { initCause(error) }
        }

        fun open(file: File): SessionPackage = withRecovery {
            val entries = readZipEntries(file)
            val sessionBytes = entries[Contracts.SESSION_MANIFEST_NAME]
                ?: throw ContractException("$file: 会话缺少 ${Contracts.SESSION_MANIFEST_NAME}")
            val session = parseSessionManifest(sessionBytes)
            validateHeader(session)
            val files = parseManifest(session)
            validateArchive(files, entries)
            val result = validate(session, Contents(files) { entries.getValue(it.path) })
            SessionPackage(file, session, result.attemptCount, result.totalFrames)
        }

        /**
         * 本地目录只按需读取有引用的元数据，原帧用清单中的路径和字节数比对。
         * [read] 按调用方的本地空间和大小限制提供内容，校验通过的字节可直接用于本次导出。
         */
        fun validateMetadata(session: JsonObject, read: (RegisteredFile) -> ByteArray): Metadata = withRecovery {
            validateHeader(session)
            validate(session, Contents(parseManifest(session)) { file -> read(file).also(file::verify) })
        }

        private class Contents(
            val files: Map<String, RegisteredFile>,
            private val read: (RegisteredFile) -> ByteArray,
        ) {
            private val metadata = mutableMapOf<String, JsonObject>()

            fun json(path: String): JsonObject = metadata.getOrPut(path) {
                val file = files[path] ?: throw ContractException("$path: 契约要求的文件不在包内")
                parseJson(read(file), path)
            }
        }

        private class ValidationResult(val attemptCount: Int, val totalFrames: Int, val singleAttemptId: String?)

        private fun readZipEntries(file: File): Map<String, ByteArray> {
            val entries = LinkedHashMap<String, ByteArray>()
            ZipInputStream(file.inputStream().buffered()).use { stream ->
                while (true) {
                    val entry = stream.nextEntry ?: break
                    if (entry.isDirectory) {
                        throw ContractException("$file: 不支持目录条目 ${entry.name}（清单只登记文件）")
                    }
                    if (entries.containsKey(entry.name)) {
                        throw ContractException("$file: ZIP 内存在重名条目 ${entry.name}")
                    }
                    entries[entry.name] = stream.readBytes()
                }
            }
            return entries
        }

        /** ZIP 与本地目录的 session.json 都走与关联元数据相同的严格 JSON 入口。 */
        fun parseSessionManifest(data: ByteArray): JsonObject = parseJson(data, Contracts.SESSION_MANIFEST_NAME)

        // kotlinx 的树解析会保留未加引号的任意字面值，并接受字符串中的原始控制符。
        // 扫描时仅统计字符串外的容器。结构和转义仍由原解析器处理，数字不转成浮点数。
        private fun checkJsonTokens(text: String) {
            var depth = 0
            var quoted = false
            var escaped = false
            var i = 0
            while (i < text.length) {
                val ch = text[i++]
                when {
                    quoted && ch < ' ' -> throw IllegalArgumentException("字符串中有未转义的控制符")
                    escaped -> escaped = false
                    quoted && ch == '\\' -> escaped = true
                    ch == '"' -> quoted = !quoted
                    !quoted && (ch == '{' || ch == '[') -> {
                        depth++
                        require(depth <= MAX_JSON_DEPTH) { "位置 ${i - 1} 的 JSON 嵌套超过 $MAX_JSON_DEPTH 层上限" }
                    }
                    !quoted && (ch == '}' || ch == ']') -> {
                        require(depth > 0) { "位置 ${i - 1} 的 JSON 容器结束符多余" }
                        depth--
                    }
                    !quoted && ch !in TOKEN_BOUNDARIES -> {
                        val start = i - 1
                        while (i < text.length && text[i] !in TOKEN_BOUNDARIES) i++
                        require(jsonLiteral.matches(text.substring(start, i))) { "位置 $start 的 JSON 字面值无效" }
                    }
                }
            }
        }

        private fun parseJson(data: ByteArray, where: String): JsonObject {
            val element = try {
                val text = data.decodeToString(throwOnInvalidSequence = true)
                checkJsonTokens(text)
                Json.parseToJsonElement(text)
            } catch (exc: Exception) {
                throw ContractException("$where: JSON 解析失败（${exc.message}）")
            }
            return element as? JsonObject
                ?: throw ContractException("$where: 根节点必须是对象")
        }

        private fun validate(session: JsonObject, entries: Contents): Metadata {
            val device = validateDevice(session, entries)
            val recipe = validateRecipe(session, entries, device)
            val calibrationId = validateCalibration(session, entries, device)
            checkCalibrationBinding(recipe, "applicable_calibration_id", Contracts.RECIPE_PATH, calibrationId)
            validateLayout(session, entries)
            val experiment = validateExperiment(entries)

            val stream = device.requireObject("camera", Contracts.DEVICE_PATH)
                .requireObject("stream", "device.json: camera")
            val streamW = stream.requirePositiveInt("width_px", "device.json: camera.stream")
            val streamH = stream.requirePositiveInt("height_px", "device.json: camera.stream")
            val result = validatePatches(session, entries, recipe, calibrationId, device, streamW, streamH)
            return Metadata(
                entries.files.values, experiment, recipe.requireString("recipe_id", Contracts.RECIPE_PATH),
                calibrationId, device.requireString("device_config_hash", Contracts.DEVICE_PATH),
                result.singleAttemptId, result.attemptCount, result.totalFrames,
            )
        }

        private fun captureStatus(obj: JsonObject, where: String): String =
            Contracts.checkEnum(obj.requireString("capture_status", where), Contracts.CAPTURE_STATUSES, "capture_status", where)

        private fun validateHeader(session: JsonObject) {
            val where = Contracts.SESSION_MANIFEST_NAME
            Contracts.checkSchemaVersion(session, where)
            if (session.requireString("package_kind", where) != Contracts.PACKAGE_KIND_CAPTURE_SESSION) {
                throw ContractException(
                    "$where: package_kind 不被支持（本契约只描述 ${Contracts.PACKAGE_KIND_CAPTURE_SESSION}）"
                )
            }
            session.requireString("session_id", where)
            session.requireString("created_utc", where)
            Contracts.checkEnum(session.requireString("provenance", where), Contracts.PROVENANCES, "provenance", where)
            captureStatus(session, where)
            Contracts.checkEnum(session.requireString("transfer_status", where), Contracts.TRANSFER_STATUSES, "transfer_status", where)

            if (session.containsKey("support_status")) {
                Contracts.checkEnum(
                    session.requireString("support_status", where),
                    setOf("diagnostic"), "support_status", where,
                )
            }
            val units = session.requireObject("units", where)
            if (units["length"] != JsonPrimitive(Contracts.UNIT_LENGTH)) {
                throw ContractException(
                    "$where: units.length: 未知长度单位 ${units["length"]}（契约只允许 '${Contracts.UNIT_LENGTH}'，米）"
                )
            }
            if (units["angle"] != JsonPrimitive(Contracts.UNIT_ANGLE)) {
                throw ContractException(
                    "$where: units.angle: 未知角度单位 ${units["angle"]}（契约只允许 '${Contracts.UNIT_ANGLE}'，弧度）"
                )
            }

            if (units["time"] != JsonPrimitive("s")) {
                throw ContractException("$where: units.time: 时间单位必须是 's'（秒）")
            }
            val conv = session.requireObject("coordinate_conventions", where)
            if (conv["transform"] != JsonPrimitive(Contracts.TRANSFORM_CONVENTION)) {
                throw ContractException(
                    "$where: coordinate_conventions.transform: 变换方向约定错误，必须声明为 '${Contracts.TRANSFORM_CONVENTION}'" +
                        "（from_frame 坐标变换到 to_frame）"
                )
            }
            for (key in listOf("image_coordinates", "screen_coordinates", "mirror_frame")) {
                conv.requireString(key, "$where: coordinate_conventions")
            }
        }

        private fun validSegment(value: String): Boolean =
            value != "." && value != ".." && pathSegment.matches(value)

        private fun requireSegment(obj: JsonObject, key: String, where: String): String {
            val value = obj.requireString(key, where)
            if (!validSegment(value)) {
                throw ContractException("$where: $key=$value 必须是合法的单个路径段")
            }
            return value
        }

        private fun parseManifest(session: JsonObject): Map<String, RegisteredFile> {
            val where = "${Contracts.SESSION_MANIFEST_NAME}: files"
            val files = session.requireArray("files", Contracts.SESSION_MANIFEST_NAME)
            val manifest = LinkedHashMap<String, RegisteredFile>()
            files.forEachIndexed { i, element ->
                val entryWhere = "$where[$i]"
                val entry = element as? JsonObject
                    ?: throw ContractException("$entryWhere: 必须是对象")
                val path = entry.requireString("path", entryWhere)
                if (path.first() == '.' || path.first() == '-' || !path.split('/').all(::validSegment)) {
                    throw ContractException("$entryWhere: path=$path 必须是规范的包内相对路径")
                }
                if (path == Contracts.SESSION_MANIFEST_NAME) {
                    throw ContractException("$entryWhere: 清单不得登记 ${Contracts.SESSION_MANIFEST_NAME} 自身")
                }
                if (manifest.containsKey(path)) {
                    throw ContractException("$entryWhere: 清单重复登记 $path")
                }
                val sha = entry.requireString("sha256", entryWhere)
                if (!Contracts.isSha256(sha)) {
                    throw ContractException("$entryWhere: sha256 必须是 64 位小写十六进制 SHA-256 字符串")
                }
                val size = entry.requireInt("size_bytes", entryWhere)
                if (size < 0) throw ContractException("$entryWhere: size_bytes 不能为负")
                manifest[path] = RegisteredFile(path, size, sha)
            }
            return manifest
        }

        private fun validateArchive(manifest: Map<String, RegisteredFile>, entries: Map<String, ByteArray>) {
            val where = "${Contracts.SESSION_MANIFEST_NAME}: files"
            val zipNames = entries.keys - Contracts.SESSION_MANIFEST_NAME
            val missing = (manifest.keys - zipNames).sorted()
            if (missing.isNotEmpty()) {
                throw ContractException("$where: 清单中的文件在包内不存在（缺文件/缺帧）: ${missing.take(3)}")
            }
            val extra = (zipNames - manifest.keys).sorted()
            if (extra.isNotEmpty()) {
                throw ContractException("$where: 包内存在未登记文件: ${extra.take(3)}")
            }

            for ((path, entry) in manifest) entry.verify(entries.getValue(path))
        }

        // 只回显预期的标量，不把结构错误的对象（可能含固件标识）整段写入提示。
        private fun shown(value: JsonElement?): String = when (value) {
            null -> "未声明"
            is JsonObject -> "对象"
            is JsonArray -> "数组"
            else -> value.toString()
        }

        private fun checkProvenance(session: JsonObject, document: JsonObject, where: String) {
            if (document["provenance"] != session["provenance"]) {
                throw ContractException("$where: provenance=${shown(document["provenance"])} 与 session.json 的 ${session["provenance"]} 不一致（来源冲突）")
            }
        }

        private fun JsonObject.requireNonBlank(key: String, where: String): String =
            requireString(key, where).also {
                if (it.isBlank()) throw ContractException("$where: $key 不能全为空白")
            }

        // 只比较相机流的同义字段。顶层 format 可能是帧编码 raw8，目标帧率也不代表实际回读。
        private fun checkCameraConfig(camera: JsonObject, stream: JsonObject, config: JsonObject) {
            camera.requireNonBlank("camera_id", "device.json: camera")
            stream.requireNonBlank("format", "device.json: camera.stream")
            if ("camera_id" in config && config["camera_id"] != camera["camera_id"]) {
                throw ContractException("device.json: camera.camera_id=${camera["camera_id"]} 与 device_config.camera_id=${shown(config["camera_id"])} 不一致（配置不匹配）")
            }
            val nested = if ("stream" in config) config.requireObject("stream", "device.json: device_config") else null
            for (key in listOf("width_px", "height_px", "format")) {
                fun check(obj: JsonObject, field: String, prefix: String) {
                    if (field in obj && obj[field] != stream[key]) {
                        throw ContractException(
                            "device.json: camera.stream.$key=${stream[key]} 与 device_config.$prefix$field=${shown(obj[field])} 不一致（配置不匹配）"
                        )
                    }
                }
                if (nested != null) check(nested, key, "stream.")
                check(config, "stream_$key", "")
            }
        }

        private fun validateDevice(session: JsonObject, entries: Contents): JsonObject {
            val ref = session.requireObject("device", Contracts.SESSION_MANIFEST_NAME)
            if (ref.requireString("path", "session.json: device") != Contracts.DEVICE_PATH) {
                throw ContractException("${Contracts.SESSION_MANIFEST_NAME}: device.path 必须是 '${Contracts.DEVICE_PATH}'")
            }
            val device = entries.json(Contracts.DEVICE_PATH)
            Contracts.checkSchemaVersion(device, Contracts.DEVICE_PATH)
            checkProvenance(session, device, Contracts.DEVICE_PATH)
            val deviceId = device.requireNonBlank("device_id", Contracts.DEVICE_PATH)
            if (ref["device_id"] != JsonPrimitive(deviceId)) {
                throw ContractException("session.json: device.device_id=${shown(ref["device_id"])} 与 device.json 的 $deviceId 不一致")
            }

            val config = device.requireObject("device_config", Contracts.DEVICE_PATH)
            val recomputed = JsonUtil.canonicalSha256(config)
            val registered = device.requireString("device_config_hash", Contracts.DEVICE_PATH)
            if (registered != recomputed) {
                throw ContractException(
                    "${Contracts.DEVICE_PATH}: device_config_hash 与 device_config 内容不匹配（配置不匹配；" +
                        "登记 $registered，实际 $recomputed）"
                )
            }
            if (ref.requireString("config_hash", "session.json: device") != registered) {
                throw ContractException(
                    "${Contracts.SESSION_MANIFEST_NAME}: device.config_hash 与 ${Contracts.DEVICE_PATH} 的 device_config_hash 不一致（配置不匹配）"
                )
            }

            val camera = device.requireObject("camera", Contracts.DEVICE_PATH)
            val stream = camera.requireObject("stream", "device.json: camera")
            stream.requirePositiveInt("width_px", "device.json: camera.stream")
            stream.requirePositiveInt("height_px", "device.json: camera.stream")
            checkCameraConfig(camera, stream, config)
            val streamWhere = "device.json: camera.stream"
            if (stream["fps"] == JsonNull) {
                if (session["support_status"] != JsonPrimitive("diagnostic")) {
                    throw ContractException("$streamWhere: 仅诊断会话可声明 fps=null")
                }
                val target = stream.requirePositiveInt("target_fps", streamWhere)
                val min = stream.requirePositiveInt("fps_range_min", streamWhere)
                val max = stream.requirePositiveInt("fps_range_max", streamWhere)
                if (target !in min..max) {
                    throw ContractException("$streamWhere: target_fps 不在请求范围内")
                }
            } else if (stream.requireNumber("fps", streamWhere) <= 0) {
                throw ContractException("$streamWhere: fps 必须为正数")
            }
            val luminous = device.requireObject("display", Contracts.DEVICE_PATH)
                .requireObject("effective_luminous", "device.json: display")
            if (luminous["present"] == JsonPrimitive(false)) {
                if (session["support_status"] != JsonPrimitive("diagnostic") || luminous.size != 1) {
                    throw ContractException("device.json: 仅诊断会话可声明 display.effective_luminous.present=false")
                }
            } else {
                if (luminous.containsKey("present") && luminous["present"] != JsonPrimitive(true)) {
                    throw ContractException("device.json: display.effective_luminous.present 必须是布尔值")
                }
                luminous.requireNumber("width_m", "device.json: display.effective_luminous")
                luminous.requireNumber("height_m", "device.json: display.effective_luminous")
            }
            return device
        }

        private fun validateRecipe(
            session: JsonObject,
            entries: Contents,
            device: JsonObject,
        ): JsonObject {
            val ref = session.requireObject("recipe", Contracts.SESSION_MANIFEST_NAME)
            if (ref.requireString("path", "session.json: recipe") != Contracts.RECIPE_PATH) {
                throw ContractException("${Contracts.SESSION_MANIFEST_NAME}: recipe.path 必须是 '${Contracts.RECIPE_PATH}'")
            }
            val recipe = entries.json(Contracts.RECIPE_PATH)
            Contracts.checkSchemaVersion(recipe, Contracts.RECIPE_PATH)
            checkProvenance(session, recipe, Contracts.RECIPE_PATH)
            val recipeId = recipe.requireNonBlank("recipe_id", Contracts.RECIPE_PATH)
            // 旧清单可能不含 recipe_id。只要键存在，就必须明确登记正文中的同一编号。
            if ("recipe_id" in ref && ref.requireString("recipe_id", "session.json: recipe") != recipeId) {
                throw ContractException("session.json: recipe.recipe_id 与 ${Contracts.RECIPE_PATH} 的 recipe_id 不一致")
            }

            val registered = recipe.requireString("recipe_hash", Contracts.RECIPE_PATH)
            if (!Contracts.isSha256(registered)) {
                throw ContractException("${Contracts.RECIPE_PATH}: recipe_hash 必须是 64 位小写十六进制字符串")
            }
            val recomputed = JsonUtil.canonicalSha256Excluding(recipe, "recipe_hash")
            if (registered != recomputed) {
                throw ContractException(
                    "${Contracts.RECIPE_PATH}: recipe_hash 与配方内容不匹配（配置不匹配；" +
                        "登记 $registered，按当前内容计算为 $recomputed）"
                )
            }
            if (ref.requireString("recipe_hash", "session.json: recipe") != registered) {
                throw ContractException(
                    "${Contracts.SESSION_MANIFEST_NAME}: recipe.recipe_hash 与 ${Contracts.RECIPE_PATH} 的 recipe_hash 不一致（配置不匹配）"
                )
            }

            val patterns = recipe.requireArray("patterns", Contracts.RECIPE_PATH)
            if (patterns.isEmpty()) {
                throw ContractException("${Contracts.RECIPE_PATH}: patterns 必须是非空数组")
            }
            val seenIds = HashSet<String>()
            val seenOrders = HashSet<Int>()
            for ((i, element) in patterns.withIndex()) {
                val patternWhere = "${Contracts.RECIPE_PATH}: patterns[$i]"
                val pattern = element as? JsonObject
                    ?: throw ContractException("$patternWhere: 必须是对象")
                val patternId = pattern.requireString("pattern_id", patternWhere)
                if (!Contracts.isPatternId(patternId)) {
                    throw ContractException("$patternWhere: pattern_id 不是合法图案 ID")
                }
                if (!seenIds.add(patternId)) {
                    throw ContractException("$patternWhere: pattern_id=$patternId 重复")
                }
                val kind = pattern.requireString("kind", patternWhere)
                if (kind !in setOf("fringe", "gray", "mask", "white", "black")) {
                    throw ContractException("$patternWhere: kind=$kind 不在允许集合内")
                }
                val order = pattern.requireInt("display_order", patternWhere)
                if (!seenOrders.add(order)) {
                    throw ContractException("$patternWhere: display_order=$order 重复")
                }
                when (kind) {
                    "fringe" -> {
                        pattern.requireInt("direction_deg", patternWhere)
                        pattern.requireNumber("frequency_cycles_per_pattern", patternWhere)
                        pattern.requireNumber("phase_shift_rad", patternWhere)
                    }
                    "gray" -> pattern.requirePositiveInt("level", patternWhere)
                }
            }
            val repeats = recipe.requireInt("repeats", Contracts.RECIPE_PATH)
            if (repeats < 1) {
                throw ContractException("${Contracts.RECIPE_PATH}: repeats 必须是 >=1 的整数")
            }
            Contracts.checkNsTimestamp(
                recipe.requireObject("wait_strategy", Contracts.RECIPE_PATH)["timeout_ns"],
                "wait_strategy.timeout_ns",
                Contracts.RECIPE_PATH,
            )
            val camera = recipe.requireObject("camera", Contracts.RECIPE_PATH)
            if (session["support_status"] != JsonPrimitive("diagnostic") || camera["exposure_time_ns"] != JsonNull) {
                Contracts.checkNsTimestamp(camera["exposure_time_ns"], "camera.exposure_time_ns", Contracts.RECIPE_PATH)
            }
            val applicableDev = recipe.requireString("applicable_device_config_hash", Contracts.RECIPE_PATH)
            if (applicableDev != device.requireString("device_config_hash", Contracts.DEVICE_PATH)) {
                throw ContractException(
                    "${Contracts.RECIPE_PATH}: applicable_device_config_hash 与本次 device_config_hash 不匹配（标定/配置不匹配）"
                )
            }
            return recipe
        }

        private fun patternCycle(recipe: JsonObject): List<String> {
            val patterns = recipe.requireArray("patterns", Contracts.RECIPE_PATH)
            val ordered = patterns
                .map { it as JsonObject }
                .sortedBy { it.requireInt("display_order", Contracts.RECIPE_PATH) }
            return ordered.map { it.requireString("pattern_id", Contracts.RECIPE_PATH) }
        }

        private fun validateCalibration(
            session: JsonObject,
            entries: Contents,
            device: JsonObject,
        ): String? {
            val ref = session["calibration"] as? JsonObject
                ?: throw ContractException(
                    "${Contracts.SESSION_MANIFEST_NAME}: calibration 必须是含 present 布尔值的对象；" +
                        "诊断采集可以显式 present=false，但必须声明"
                )
            val present = (ref["present"] as? JsonPrimitive)?.takeIf { !it.isString }
                ?.contentOrNull?.toBooleanStrictOrNull()
                ?: throw ContractException("session.json: calibration.present 必须是布尔值")
            if (!present) {
                if ((ref["calibration_id"] ?: JsonNull) != JsonNull || "path" in ref ||
                    entries.files.keys.any { it.startsWith("calibration/") }
                ) {
                    throw ContractException(
                        "session.json: calibration.present=false 时不得指定非空 calibration_id、path 或保留 calibration/ 文件"
                    )
                }
                return null
            }

            val where = Contracts.CALIBRATION_INDEX_PATH
            if (ref.requireString("path", "session.json: calibration") != where) {
                throw ContractException("session.json: calibration.path 必须是 '$where'")
            }
            val index = entries.json(where)
            Contracts.checkSchemaVersion(index, where)
            checkProvenance(session, index, where)
            val calibrationId = index.requireNonBlank("calibration_id", where)
            if (ref["calibration_id"] != JsonPrimitive(calibrationId)) {
                throw ContractException(
                    "session.json: calibration.calibration_id=${shown(ref["calibration_id"])} 与 $where 的 $calibrationId 不一致"
                )
            }
            val conditions = index.requireObject("applicable_conditions", where)
            val configHash = conditions.requireString("device_config_hash", "$where: applicable_conditions")
            if (configHash != device.requireString("device_config_hash", Contracts.DEVICE_PATH)) {
                throw ContractException(
                    "$where: applicable_conditions.device_config_hash=$configHash 与本次设备配置不匹配" +
                        "（标定/配置不匹配，device.json 登记 ${device["device_config_hash"]}）"
                )
            }
            checkSourceDevice(conditions["source_device"], device)
            validateCalibrationItems(index, configHash, entries)
            return calibrationId
        }

        private fun checkCalibrationBinding(obj: JsonObject, key: String, where: String, calibrationId: String?) {
            // JsonPrimitive(null) 是显式 JSON null，和缺字段、对象或字符串 "null" 都不同。
            val expected = JsonPrimitive(calibrationId)
            if (obj[key] != expected) {
                throw ContractException(
                    "$where: $key=${shown(obj[key])} 与会话标定 $expected 不一致（标定/配置不匹配，未绑定时须显式为 null）"
                )
            }
        }

        private fun validateCalibrationItems(index: JsonObject, configHash: String, entries: Contents) {
            val where = Contracts.CALIBRATION_INDEX_PATH
            val items = index.requireArray("items", where)
            if (items.isEmpty()) throw ContractException("$where: items 必须是非空数组")
            val kinds = mutableSetOf<String>()
            val listed = mutableSetOf(where)
            val provenance = index.requireString("provenance", where)
            val statuses = setOf("synthetic", "preliminary", "validated")
            for ((i, element) in items.withIndex()) {
                val itemWhere = "$where: items[$i]"
                val item = element as? JsonObject ?: throw ContractException("$itemWhere: 必须是对象")
                val kind = item.requireString("kind", itemWhere)
                if (!kinds.add(kind)) throw ContractException("$itemWhere: kind=$kind 重复")
                val status = Contracts.checkEnum(item.requireString("status", itemWhere), statuses, "status", itemWhere)
                if ((provenance == "synthetic") != (status == "synthetic")) {
                    throw ContractException("$itemWhere: status=$status 与 provenance=$provenance 不一致")
                }
                val file = requireSegment(item, "file", itemWhere)
                val itemPath = "calibration/$file"
                if (!listed.add(itemPath)) throw ContractException("$itemWhere: file=$file 重复或与 index.json 冲突")
                if (itemPath !in entries.files) {
                    throw ContractException("$itemWhere: 标定条目文件 $itemPath 不在包内")
                }
                val body = entries.json(itemPath)
                // 旧条目正文可以省略绑定字段。一旦显式登记，索引中的条目和正文都须与所属档案相符。
                val bindings = mapOf(
                    "kind" to JsonPrimitive(kind), "status" to JsonPrimitive(status),
                    "provenance" to JsonPrimitive(provenance), "device_config_hash" to JsonPrimitive(configHash),
                    "schema_version" to index.getValue("schema_version"), "calibration_id" to index.getValue("calibration_id"),
                )
                val records = listOf(item to itemWhere, body to itemPath)
                for ((key, expected) in bindings) {
                    for ((doc, path) in records) {
                        if (key in doc && doc[key] != expected) {
                            throw ContractException("$path: $key=${shown(doc[key])} 与索引登记的 $expected 不一致")
                        }
                    }
                }
            }
            val extra = entries.files.keys.firstOrNull { it.startsWith("calibration/") && it !in listed }
            if (extra != null) throw ContractException("$where: items 有未登记条目 $extra")
        }

        // 与 probe 的 SourceDevice.verify 一致。旧档没有可用编号时保留未知，不推定为同一台设备。
        private fun checkSourceDevice(value: JsonElement?, device: JsonObject) {
            if (value == null || value == JsonNull) return
            val where = "${Contracts.CALIBRATION_INDEX_PATH}: applicable_conditions.source_device"
            val source = value as? JsonObject ?: throw ContractException("$where 必须是对象")
            val id = source["device_id"]
            if (id == null || id == JsonNull) return
            if (id !is JsonPrimitive || !id.isString) throw ContractException("$where.device_id 必须是字符串")
            if (id.content.isBlank()) return

            fun text(obj: JsonObject?, key: String): String? =
                (obj?.get(key) as? JsonPrimitive)?.takeIf { it.isString }?.content?.takeUnless { it.isBlank() }
            fun sdk(android: JsonObject?): String? {
                val value = android?.get("sdk_int") as? JsonPrimitive ?: return null
                if (!signedDecimal.matches(value.content)) return null
                // 兼容旧档的十进制 Int 字符串。JSON 整数即使超出 Int 也不能当作缺失跳过。
                if (value.isString) return value.content.toIntOrNull()?.toString()
                return if (value.content == "-0") "0" else value.content
            }
            fun fingerprint(obj: JsonObject): String? =
                text(obj, "build_fingerprint") ?: text(obj.optObject("android"), "build_fingerprint")
            fun compare(key: String, expected: String?, actual: String?) {
                if (expected != null && actual != null && expected != actual) {
                    throw ContractException("$where.$key=$expected 与 device.json 的 $actual 不一致")
                }
            }
            compare("device_id", id.content, text(device, "device_id"))
            compare("model", text(source, "model"), text(device, "model"))
            val from = source.optObject("android")
            val current = device.optObject("android")
            compare("android.version_release", text(from, "version_release"), text(current, "version_release"))
            compare("android.sdk_int", sdk(from), sdk(current))
            val expected = fingerprint(source)
            val actual = fingerprint(device)
            if (expected != null && actual != null && expected != actual) {
                throw ContractException("$where.build_fingerprint 与 device.json 固件标识不一致")
            }
        }

        private fun validateLayout(session: JsonObject, entries: Contents) {
            val ref = session.requireObject("layout", Contracts.SESSION_MANIFEST_NAME)
            if (ref["present"] == JsonPrimitive(false)) {
                if (session["support_status"] != JsonPrimitive("diagnostic") || ref.size != 1 ||
                    Contracts.LAYOUT_PATH in entries.files
                ) {
                    throw ContractException("session.json: 仅诊断会话可声明 layout.present=false 并省略 layout.json")
                }
                return
            }
            val layout = entries.json(Contracts.LAYOUT_PATH)
            Contracts.checkSchemaVersion(layout, Contracts.LAYOUT_PATH)
            checkProvenance(session, layout, Contracts.LAYOUT_PATH)
            if ((ref.containsKey("present") && ref["present"] != JsonPrimitive(true)) ||
                ref["path"] != JsonPrimitive(Contracts.LAYOUT_PATH) ||
                ref["layout_id"] != JsonPrimitive(layout.requireString("layout_id", Contracts.LAYOUT_PATH))
            ) {
                throw ContractException("session.json: layout 引用与 layout.json 不一致")
            }
            val strips = layout.requireArray("strips", Contracts.LAYOUT_PATH)
            if (strips.isEmpty()) {
                throw ContractException("${Contracts.LAYOUT_PATH}: strips 必须是非空数组")
            }
            for ((s, element) in strips.withIndex()) {
                val stripWhere = "${Contracts.LAYOUT_PATH}: strips[$s]"
                val strip = element as? JsonObject
                    ?: throw ContractException("$stripWhere: 必须是对象")
                val markers = strip.requireArray("markers", stripWhere)
                for ((m, markerElement) in markers.withIndex()) {
                    val markerWhere = "$stripWhere: markers[$m]"
                    val marker = markerElement as? JsonObject
                        ?: throw ContractException("$markerWhere: 必须是对象")
                    marker.requireInt("tag_id", markerWhere)
                    val corners = marker.requireArray("corners_layout_m", markerWhere)
                    if (corners.size != 4) {
                        throw ContractException(
                            "$markerWhere: corners_layout_m 必须是 4 个三维角点（左上/右上/右下/左下，布局系，米）"
                        )
                    }
                    for ((c, corner) in corners.withIndex()) {
                        val vec = corner as? JsonArray
                            ?: throw ContractException("$markerWhere: corners_layout_m[$c]: 变换维度错误——必须是 3 个数值分量")
                        if (vec.size != 3) {
                            throw ContractException(
                                "$markerWhere: corners_layout_m[$c]: 变换维度错误——必须是 3 个数值分量，实际为 ${vec.size} 个"
                            )
                        }
                    }
                }
            }
            val mirrorRef = layout.requireObject("mirror_reference", Contracts.LAYOUT_PATH)
            Transform.fromMapping(mirrorRef["T_M_L"], "${Contracts.LAYOUT_PATH}: mirror_reference.T_M_L")
        }

        private fun validateExperiment(entries: Contents): JsonObject {
            val experiment = entries.json(Contracts.EXPERIMENT_PATH)
            Contracts.checkSchemaVersion(experiment, Contracts.EXPERIMENT_PATH)
            experiment.requireArray("entries", Contracts.EXPERIMENT_PATH)
            return experiment
        }

        private fun validatePatches(
            session: JsonObject,
            entries: Contents,
            recipe: JsonObject,
            calibrationId: String?,
            device: JsonObject,
            streamW: Int,
            streamH: Int,
        ): ValidationResult {
            val cycle = patternCycle(recipe)
            val repeats = recipe.requireInt("repeats", Contracts.RECIPE_PATH)
            val recipeHash = recipe.requireString("recipe_hash", Contracts.RECIPE_PATH)
            val deviceHash = device.requireString("device_config_hash", Contracts.DEVICE_PATH)
            val patches = session.requireArray("patches", Contracts.SESSION_MANIFEST_NAME)
            val complete = session["capture_status"] == JsonPrimitive("complete")
            if (complete && patches.isEmpty()) {
                throw ContractException("session.json: patches 为空，标记 complete 的会话至少需要一次尝试")
            }
            val referenced = HashSet<String>()
            var attemptCount = 0
            var singleAttemptId: String? = null
            var totalFrames = 0
            for ((p, element) in patches.withIndex()) {
                val patchWhere = "${Contracts.SESSION_MANIFEST_NAME}: patches[$p]"
                val patch = element as? JsonObject
                    ?: throw ContractException("$patchWhere: 必须是对象")
                val patchId = requireSegment(patch, "patch_id", patchWhere)
                val attRefs = patch.requireArray("attempts", patchWhere)
                if (attRefs.isEmpty()) {
                    throw ContractException("$patchWhere: attempts 必须是非空数组")
                }
                for ((a, attElement) in attRefs.withIndex()) {
                    val attWhere = "$patchWhere: attempts[$a]"
                    val attRef = attElement as? JsonObject
                        ?: throw ContractException("$attWhere: 必须是对象")
                    val attemptId = requireSegment(attRef, "attempt_id", attWhere)
                    val ajPath = "patches/$patchId/attempts/$attemptId/attempt.json"
                    if (attRef.requireString("path", attWhere) != ajPath) {
                        throw ContractException("$attWhere: path 必须是 '$ajPath'")
                    }
                    if (!referenced.add(ajPath)) {
                        throw ContractException("$attWhere: 重复登记尝试 $ajPath")
                    }
                    val indexedStatus = captureStatus(attRef, attWhere)
                    val attempt = entries.json(ajPath)
                    val status = captureStatus(attempt, ajPath)
                    if (complete && status != "complete") {
                        throw ContractException(
                            "$ajPath: 会话标记 complete，但该尝试状态为 $status；未完整落盘的组不得标为 complete"
                        )
                    }
                    if (indexedStatus != status) {
                        throw ContractException(
                            "$attWhere: capture_status=$indexedStatus 与 $ajPath 的 capture_status=$status 不一致"
                        )
                    }
                    totalFrames += validateAttempt(
                        attempt, ajPath, entries, referenced, patchId, attemptId,
                        recipeHash, calibrationId, deviceHash, cycle, repeats, streamW, streamH,
                        diagnostic = session["support_status"] == JsonPrimitive("diagnostic"),
                    )
                    singleAttemptId = if (attemptCount == 0) attemptId else null
                    attemptCount++
                }
            }
            val orphan = entries.files.keys.firstOrNull { it.startsWith("patches/") && it !in referenced }
            if (orphan != null) {
                throw ContractException("$orphan: patches/ 下的文件未被任何已登记尝试引用")
            }
            return ValidationResult(attemptCount, totalFrames, singleAttemptId)
        }

        private fun validateAttempt(
            attempt: JsonObject,
            ajPath: String,
            entries: Contents,
            referenced: MutableSet<String>,
            patchId: String,
            attemptId: String,
            recipeHash: String,
            calibrationId: String?,
            deviceHash: String,
            cycle: List<String>,
            repeats: Int,
            streamW: Int,
            streamH: Int,
            diagnostic: Boolean,
        ): Int {
            Contracts.checkSchemaVersion(attempt, ajPath)
            if (attempt.requireString("patch_id", ajPath) != patchId ||
                attempt.requireString("attempt_id", ajPath) != attemptId
            ) {
                throw ContractException("$ajPath: patch_id/attempt_id 与所在路径不一致")
            }
            if (attempt.requireString("recipe_hash", ajPath) != recipeHash) {
                throw ContractException("$ajPath: attempt 绑定的 recipe_hash 与会话配方不一致（标定/配置不匹配）")
            }
            checkCalibrationBinding(attempt, "calibration_id", ajPath, calibrationId)
            if (attempt.requireString("device_config_hash", ajPath) != deviceHash) {
                throw ContractException("$ajPath: attempt 绑定的 device_config_hash 与设备配置不一致（标定/配置不匹配）")
            }

            val expected = attempt.requireArray("expected_frames", ajPath).mapIndexed { i, id ->
                (id as? JsonPrimitive)?.takeIf { it.isString }?.content
                    ?: throw ContractException("$ajPath: expected_frames[$i] 必须是字符串")
            }
            // 仅按实际记录核对图案，不按外部声明的重复次数分配数组。
            if (expected.size.toLong() != cycle.size.toLong() * repeats ||
                expected.indices.any { expected[it] != cycle[it % cycle.size] }
            ) {
                throw ContractException("$ajPath: expected_frames 与配方图案序列不一致（配置不匹配）")
            }

            val frames = attempt.requireArray("frames", ajPath)
            if (frames.isEmpty()) {
                throw ContractException("$ajPath: frames 必须是非空数组")
            }
            val actual = frames.mapIndexed { i, element ->
                val frame = element as? JsonObject ?: throw ContractException("$ajPath: frames[$i] 必须是对象")
                frame.requireString("pattern_id", "$ajPath: frames[$i]")
            }
            if (actual != expected) {
                val counts = actual.groupingBy { it }.eachCount()
                val missing = cycle.filter { (counts[it] ?: 0) < repeats }
                val extra = counts.keys - cycle.toSet()
                val duplicates = cycle.filter { (counts[it] ?: 0) > repeats }
                val details = buildList {
                    if (missing.isNotEmpty()) add("缺少图案帧 ${missing.take(3)}")
                    if (extra.isNotEmpty()) add("多余图案帧 ${extra.take(3)}")
                    if (duplicates.isNotEmpty()) add("重复图案帧 ${duplicates.take(3)}")
                }
                throw ContractException(
                    "$ajPath: 帧序列与配方不一致（缺帧/乱序/重复）：${details.joinToString("；").ifEmpty { "顺序不匹配" }}；" +
                        "期望 ${expected.size} 帧，实际 ${frames.size} 帧"
                )
            }

            val baseDir = "patches/$patchId/attempts/$attemptId"
            var previousTimestamp: String? = null
            for ((i, element) in frames.withIndex()) {
                val frameWhere = "$ajPath: frames[$i]"
                val frame = element as? JsonObject
                    ?: throw ContractException("$frameWhere: 必须是对象")
                if (frame.requireInt("frame_index", frameWhere) != i) {
                    throw ContractException("$frameWhere: frame_index 与数组下标 $i 不一致（帧序号必须连续）")
                }
                val file = frame.requireString("file", frameWhere)
                if (!Regex("^frames/[A-Za-z0-9][A-Za-z0-9._-]*$").matches(file)) {
                    throw ContractException("$frameWhere: file=$file 必须形如 'frames/<名称>'（位于本 attempt 目录内）")
                }
                val format = frame.requireString("format", frameWhere)
                if (format !in Contracts.FRAME_FORMATS) {
                    throw ContractException("$frameWhere: 未知帧格式 $format")
                }
                val w = frame.requirePositiveInt("width_px", frameWhere)
                val h = frame.requirePositiveInt("height_px", frameWhere)
                if (w != streamW || h != streamH) {
                    throw ContractException("$frameWhere: 帧尺寸 ${w}x${h} 与设备流配置 ${streamW}x${streamH} 不一致（配置不匹配）")
                }
                val framePath = "$baseDir/$file"
                if (!referenced.add(framePath)) {
                    throw ContractException("$frameWhere: file=$file 重复引用同一原始帧文件")
                }
                val frameFile = entries.files[framePath]
                    ?: throw ContractException("$frameWhere: 帧文件 $framePath 不在包内（缺帧）")
                val pixels = w.toLong() * h
                if (format == "raw8" && frameFile.size.toLong() != pixels) {
                    throw ContractException("$framePath: raw8 帧数据字节数 ${frameFile.size} 与 ${w}x${h}=$pixels 不一致")
                }
                val timestamp = Contracts.checkNsTimestamp(frame["sensor_timestamp_ns"], "sensor_timestamp_ns", frameWhere)
                if (previousTimestamp != null && !isLater(timestamp, previousTimestamp)) {
                    throw ContractException("$frameWhere: sensor_timestamp_ns 必须在本次尝试内严格递增")
                }
                previousTimestamp = timestamp
                if (!diagnostic || frame["exposure_time_ns"] != JsonNull) {
                    Contracts.checkNsTimestamp(frame["exposure_time_ns"], "exposure_time_ns", frameWhere)
                }
                Contracts.checkEnum(
                    frame.requireString("timestamp_source", frameWhere),
                    Contracts.TIMESTAMP_SOURCES,
                    "timestamp_source",
                    frameWhere,
                )
            }

            val obsRef = attempt.requireObject("observations", ajPath)
            if (obsRef.requireString("path", "$ajPath: observations") != "observations.json") {
                throw ContractException("$ajPath: observations.path 必须是 'observations.json'（本 attempt 目录内）")
            }
            val obsPath = "$baseDir/observations.json"
            referenced.add(obsPath)
            validateObservations(entries.json(obsPath), obsPath)
            return frames.size
        }

        // checkNsTimestamp 已排除前导零。先比位数，再按字典序比较，不限制时间戳精度。
        private fun isLater(current: String, previous: String): Boolean =
            if (current.length == previous.length) current > previous else current.length > previous.length

        private fun validateObservations(observations: JsonObject, where: String) {
            Contracts.checkSchemaVersion(observations, where)
            val markers = observations.requireArray("markers", where)
            for ((i, element) in markers.withIndex()) {
                val markerWhere = "$where: markers[$i]"
                val marker = element as? JsonObject
                    ?: throw ContractException("$markerWhere: 必须是对象")
                val corners = marker.requireArray("corners_image_px", markerWhere)
                if (corners.size != 4) {
                    throw ContractException("$markerWhere: corners_image_px 必须是 4 个二维角点（图像系，像素）")
                }
                for ((c, corner) in corners.withIndex()) {
                    val vec = corner as? JsonArray
                        ?: throw ContractException("$markerWhere: corners_image_px[$c]: 必须是 [x, y] 两个数值")
                    if (vec.size != 2) {
                        throw ContractException("$markerWhere: corners_image_px[$c]: 必须是 [x, y] 两个数值，实际为 ${vec.size} 个")
                    }
                }
            }
            observations.optObject("imu")?.let { imu ->
                val segments = imu["segments"] as? JsonArray
                    ?: throw ContractException("$where: imu.segments 必须是数组")
                for ((i, element) in segments.withIndex()) {
                    val segWhere = "$where: imu.segments[$i]"
                    val seg = element as? JsonObject ?: throw ContractException("$segWhere: 必须是对象")
                    Contracts.checkNsTimestamp(seg["t_start_ns"], "t_start_ns", segWhere)
                    Contracts.checkNsTimestamp(seg["t_end_ns"], "t_end_ns", segWhere)
                }
            }
            observations.optObject("preliminary_pose")?.let { pose ->
                pose["T_L_C"]?.let { transform ->
                    val parsed = Transform.fromMapping(transform, "$where: preliminary_pose.T_L_C")
                    if (parsed.fromFrame != "L" || parsed.toFrame != "C") {
                        throw ContractException("$where: preliminary_pose.T_L_C 的 from_frame/to_frame 必须分别是 'L'/'C'")
                    }
                }
            }
        }
    }
}
