package org.mirrorchecker.probe

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonPrimitive
import org.mirrorchecker.contracts.ContractException
import org.mirrorchecker.contracts.Contracts
import org.mirrorchecker.contracts.JsonUtil
import org.mirrorchecker.contracts.requireArray
import org.mirrorchecker.contracts.requireObject
import org.mirrorchecker.contracts.requireString
import java.util.Locale

/**
 * 档案记录的相机实际状态（实施方案 §5.2：焦点、裁切、几何处理改变后须重新验证）。
 *
 * 结构与 PC `mirror_core.calibration.observed_camera_conditions()` 一致：
 * `applicable_conditions.observed_camera.fields.<name>.value`，`status=fixed` 表示源会话全部帧一致可读的固定条件，
 * `status=diagnostic_review` 表示待复核（value=null，附 reason）。字段名即 capture_result 的同名字段：
 * focus_distance_diopters（数值，屈光度）、distortion_correction_mode（整数）、crop_region_px（{left, top, width, height}）。
 *
 * 安卓绑定采集时只对 fixed 字段逐帧核对：不一致或本帧无法核对即不套用；diagnostic_review 字段不视为已匹配，明确提示待复核。
 * 核对直接比较原始取值（按传感器语义），不生成任何新哈希。
 */
class ObservedCamera(
    val fields: Map<String, Field>,
    val framesChecked: Int?,
) {
    data class Field(val name: String, val status: String, val value: JsonElement?, val reason: String?)

    enum class Verdict { MATCH, MISMATCH, UNVERIFIABLE }

    data class FieldCheck(val field: String, val verdict: Verdict, val detail: String) {
        val ok: Boolean get() = verdict == Verdict.MATCH
    }

    private val orderedFields = OBSERVED_CAMERA_FIELDS + (fields.keys - OBSERVED_CAMERA_FIELDS)

    /** 档案已建立固定条件的字段，包含本版本无法核对的新字段。 */
    val fixed: List<String> = orderedFields.filter { fields[it]?.status == STATUS_FIXED }
    /** 待复核字段。 */
    val review: List<String> = orderedFields.filter { fields[it]?.status == STATUS_REVIEW }

    /** 是否有可核对的固定条件。 */
    val hasFixed: Boolean get() = fixed.isNotEmpty()

    /** 人工可读的观测条件说明（档案卡片、绑定记录）。 */
    fun summary(): String {
        val parts = ArrayList<String>()
        fixed.forEach { name -> parts += "${label(name)} ${formatFixed(name, fields.getValue(name).value!!)}" }
        review.forEach { name ->
            val field = fields.getValue(name)
            parts += "${label(name)} 待复核（${field.reason ?: "未记录"}）"
        }
        return parts.joinToString("；")
    }

    /** 逐字段核对本帧 capture_result 与档案的固定条件；diagnostic_review 字段不核对。 */
    fun verify(captureResult: JsonObject?): List<FieldCheck> = fixed.map { name ->
        val expected = fields.getValue(name).value!!
        val actual: JsonElement? = captureResult?.get(name) ?: JsonNull
        when (name) {
            "focus_distance_diopters" -> {
                val a = actual.toFocus()
                val e = expected.toFocus()
                when {
                    a == null -> FieldCheck(name, Verdict.UNVERIFIABLE, "本帧未记录 focus_distance_diopters，无法核对（档案 ${fmt(e)} D）")
                    e == null -> FieldCheck(name, Verdict.UNVERIFIABLE, "档案固定值不是数值：$expected")
                    kotlin.math.abs(a - e) <= FOCUS_TOLERANCE_DIOPTERS ->
                        FieldCheck(name, Verdict.MATCH, "焦点 ${fmt(a)} D（档案 ${fmt(e)} D，容差 $FOCUS_TOLERANCE_DIOPTERS D）")
                    else -> FieldCheck(
                        name, Verdict.MISMATCH,
                        "焦点 ${fmt(a)} D 与档案 ${fmt(e)} D 相差 ${fmt(kotlin.math.abs(a - e))} D（容差 $FOCUS_TOLERANCE_DIOPTERS D）",
                    )
                }
            }
            "distortion_correction_mode" -> {
                val a = actual.toMode()
                val e = expected.toMode()
                when {
                    a == null -> FieldCheck(name, Verdict.UNVERIFIABLE, "本帧未记录 distortion_correction_mode，无法核对（档案 ${modeName(e)}）")
                    e == null -> FieldCheck(name, Verdict.UNVERIFIABLE, "档案固定值不是整数：$expected")
                    a == e -> FieldCheck(name, Verdict.MATCH, "畸变校正 ${modeName(a)}（档案 ${modeName(e)}）")
                    else -> FieldCheck(name, Verdict.MISMATCH, "畸变校正 ${modeName(a)} 与档案 ${modeName(e)} 不一致")
                }
            }
            "crop_region_px" -> {
                val a = (actual as? JsonObject)?.toCrop()
                val e = (expected as? JsonObject)?.toCrop()
                when {
                    a == null -> FieldCheck(name, Verdict.UNVERIFIABLE, "本帧未记录完整 crop_region_px，无法核对（档案 ${rectOf(expected)}）")
                    e == null -> FieldCheck(name, Verdict.UNVERIFIABLE, "档案固定值不是 {left, top, width, height}：$expected")
                    a == e -> FieldCheck(name, Verdict.MATCH, "裁切 ${rectOf(actual)}（档案 ${rectOf(expected)}）")
                    else -> FieldCheck(name, Verdict.MISMATCH, "裁切 ${rectOf(actual)} 与档案 ${rectOf(expected)} 不一致")
                }
            }
            else -> FieldCheck(name, Verdict.UNVERIFIABLE, "档案固定了安卓端不识别的条件 $name，无法核对")
        }
    }

    companion object {
        const val STATUS_FIXED = "fixed"
        const val STATUS_REVIEW = "diagnostic_review"
        val OBSERVED_CAMERA_FIELDS = listOf("focus_distance_diopters", "distortion_correction_mode", "crop_region_px")

        /**
         * 焦点核对容差（屈光度）：LENS_FOCUS_DISTANCE 以屈光度（1/米）报告，0.02 D 在 0.5 m 处约合 5 mm 物距，
         * 对几何影响可忽略；真正的焦点切换（如 2.0 → 1.0 D）远超此值。其余字段按整数精确比较。
         */
        const val FOCUS_TOLERANCE_DIOPTERS = 0.02
        private val MODE_NAMES = listOf("OFF", "FAST", "HIGH_QUALITY", "ZOOM")
        private val LABELS = mapOf(
            "focus_distance_diopters" to "焦点距离",
            "distortion_correction_mode" to "畸变校正模式",
            "crop_region_px" to "裁切区域",
        )

        fun label(name: String): String = LABELS[name] ?: name

        fun modeName(mode: Int?): String = if (mode == null) "?" else "$mode(${MODE_NAMES.getOrNull(mode) ?: "?"})"

        private fun fmt(value: Double?): String = if (value == null) "?" else String.format(Locale.ROOT, "%.3f", value)

        private data class Rect(val left: Int, val top: Int, val width: Int, val height: Int)

        private fun JsonElement?.toFocus(): Double? =
            (this as? JsonPrimitive)?.takeUnless { it.isString }?.doubleOrNull?.takeIf { it.isFinite() && it >= 0 }

        private fun JsonElement?.toMode(): Int? =
            (this as? JsonPrimitive)?.takeUnless { it.isString }?.intOrNull

        private fun JsonObject.toCrop(): Rect? {
            fun int(key: String): Int? = get(key).toMode()
            val left = int("left") ?: return null
            val top = int("top") ?: return null
            val width = int("width")?.takeIf { it > 0 } ?: return null
            val height = int("height")?.takeIf { it > 0 } ?: return null
            return Rect(left, top, width, height)
        }

        private fun rectOf(value: JsonElement?): String {
            val rect = (value as? JsonObject)?.toCrop() ?: return "$value"
            return "{left=${rect.left}, top=${rect.top}, width=${rect.width}, height=${rect.height}}"
        }

        private fun formatFixed(name: String, value: JsonElement): String = when (name) {
            "focus_distance_diopters" -> "${fmt(value.toFocus())} D"
            "distortion_correction_mode" -> modeName(value.toMode())
            "crop_region_px" -> rectOf(value)
            else -> value.toString()
        }

        /**
         * 解析 applicable_conditions.observed_camera（PC 形状）；[element] 为 null 时返回 null（旧 preliminary 档案）。
         * 校验与 Python `_validate_observed_camera` 一致：status 只能是 fixed（须带值）或 diagnostic_review（值须为 null），
         * fixed/diagnostic_review 列表若给出须与 fields 一致。
         */
        fun parse(element: JsonElement?, where: String): ObservedCamera? {
            if (element == null || element is JsonNull) return null
            val obj = element as? JsonObject
                ?: throw ContractException("$where: observed_camera 必须是含 fields 的对象，实际为 $element")
            val fieldsObj = obj["fields"] as? JsonObject
                ?: throw ContractException("$where: observed_camera 必须是含 fields 的对象，实际为 $element")
            val parsed = LinkedHashMap<String, Field>()
            val fixed = ArrayList<String>()
            val review = ArrayList<String>()
            fieldsObj.forEach { (name, raw) ->
                val fieldObj = raw as? JsonObject ?: throw ContractException("$where: observed_camera.fields.$name 必须是对象，实际为 $raw")
                val status = (fieldObj["status"] as? JsonPrimitive)?.takeIf { it.isString }?.contentOrNull
                val value = fieldObj["value"] ?: JsonNull
                val reason = (fieldObj["reason"] as? JsonPrimitive)?.takeIf { it.isString }?.contentOrNull
                when (status) {
                    STATUS_FIXED -> {
                        if (value is JsonNull) throw ContractException("$where: observed_camera.fields.$name status=fixed 的字段必须带固定值")
                        if (name == "focus_distance_diopters" && value.toFocus() == null) {
                            throw ContractException("$where: observed_camera.fields.$name 固定值必须是数值且有限、非负，实际为 $value")
                        }
                        if (name == "distortion_correction_mode" && value.toMode() == null) {
                            throw ContractException("$where: observed_camera.fields.$name 固定值必须是整数，实际为 $value")
                        }
                        if (name == "crop_region_px" && (value as? JsonObject)?.toCrop() == null) {
                            throw ContractException("$where: observed_camera.fields.$name 固定值必须是 {left, top, width, height} 整数，实际为 $value")
                        }
                        fixed += name
                    }
                    STATUS_REVIEW -> {
                        if (value !is JsonNull) {
                            throw ContractException("$where: observed_camera.fields.$name diagnostic_review 的字段 value 必须为 null（待复核，不得当作已匹配），实际为 $value")
                        }
                        review += name
                    }
                    else -> throw ContractException("$where: observed_camera.fields.$name status 必须是 fixed 或 diagnostic_review，实际为 $status")
                }
                parsed[name] = Field(name, status!!, value, reason)
            }
            fun checkList(key: String, expected: List<String>) {
                val raw = obj[key] ?: return
                val listed = (raw as? JsonArray)?.map { (it as? JsonPrimitive)?.takeIf { p -> p.isString }?.contentOrNull }
                if (listed != expected) {
                    throw ContractException("$where: observed_camera.$key 列表 $raw 与 fields 不一致（档案损坏）")
                }
            }
            checkList("fixed", fixed)
            checkList("diagnostic_review", review)
            val framesChecked = obj["frames_checked"].toMode()
            return ObservedCamera(parsed, framesChecked)
        }
    }
}

/**
 * 档案记录的源设备标识：PC 把生成档案的源会话 device.json 已有设备标识复制到
 * applicable_conditions.source_device。实际导出的设备元数据只有 device_id（由固件指纹 Build.FINGERPRINT 派生）、
 * model、android.version_release/sdk_int，没有逐台设备的序列号，也没有 build_fingerprint（若档案带有则一并核对）。
 *
 * 因此：device_id 随固件变化——系统更新或更换设备后与本机不一致即拒绝套用（实施方案 §5.2「厂商更新后重新验证」）；
 * 同型号同固件的多台设备标识相同，选用 preliminary 档案时必须由操作者实际确认「同一实物设备」，旧档缺证据须明确提示。
 * 核对直接比较取值，不生成任何新哈希。
 */
class SourceDevice(
    val deviceId: String?,
    val model: String?,
    val release: String?,
    val sdkInt: Int?,
    val buildFingerprint: String?,
    val operator: String?,
    val raw: JsonObject,
) {
    enum class Verdict { MATCH, MISMATCH }

    data class Check(val verdict: Verdict, val detail: String) {
        val ok: Boolean get() = verdict == Verdict.MATCH
    }

    /** 是否可用作核对证据（至少要有 device_id）。 */
    val usable: Boolean get() = !deviceId.isNullOrBlank()

    /** 与本机标识逐项比较（档案有记录的项才比较）；固件派生的 device_id 是硬条件。 */
    fun verify(
        currentDeviceId: String,
        currentModel: String?,
        currentFingerprint: String?,
        currentRelease: String?,
        currentSdkInt: Int?,
    ): Check {
        require(usable) { "源设备记录缺少 device_id，不能核对" }
        fun differs(label: String, expected: String?, actual: String?) =
            "源设备 $label=${expected} ≠ 本机 ${actual ?: "（未读取）"}"
        if (deviceId != currentDeviceId) {
            return Check(
                Verdict.MISMATCH,
                "源设备 device_id=$deviceId ≠ 本机 $currentDeviceId（device_id 由固件指纹派生：系统更新或更换设备后须重新采集并重新生成档案）",
            )
        }
        if (!model.isNullOrBlank() && !currentModel.isNullOrBlank() && model != currentModel) {
            return Check(Verdict.MISMATCH, differs("型号", model, currentModel))
        }
        if (!release.isNullOrBlank() && !currentRelease.isNullOrBlank() && release != currentRelease) {
            return Check(Verdict.MISMATCH, differs("Android 版本", release, currentRelease))
        }
        if (sdkInt != null && currentSdkInt != null && sdkInt != currentSdkInt) {
            return Check(Verdict.MISMATCH, differs("SDK", sdkInt.toString(), currentSdkInt.toString()))
        }
        if (!buildFingerprint.isNullOrBlank() && !currentFingerprint.isNullOrBlank() && buildFingerprint != currentFingerprint) {
            return Check(Verdict.MISMATCH, "源设备固件指纹与本机不同（系统更新后须重新生成档案）")
        }
        return Check(Verdict.MATCH, "源设备标识一致（device_id=$deviceId${model?.let { "，型号 $it" } ?: ""}）")
    }

    /** 档案卡片与确认对话框中的证据说明。 */
    fun summary(): String {
        val parts = ArrayList<String>()
        parts += if (deviceId.isNullOrBlank()) "device_id 缺失" else "device_id=$deviceId"
        model?.let { parts += "型号 $it" }
        if (release != null || sdkInt != null) parts += "Android ${release ?: "?"}（API ${sdkInt ?: "?"}）"
        buildFingerprint?.let { parts += "固件指纹已记录" }
        operator?.let { parts += "PC 负责人 $it"
        }
        return parts.joinToString("；")
    }

    companion object {
        /**
         * 解析 applicable_conditions.source_device；[element] 缺失或为 null 时返回 null（旧档案，PC 未写入）。
         * 只读取源会话 device.json 已有的字段名，不发明新字段；其它键保留在 [SourceDevice.raw] 供回显。
         */
        fun parse(element: JsonElement?, where: String): SourceDevice? {
            if (element == null || element is JsonNull) return null
            val obj = element as? JsonObject
                ?: throw ContractException("$where: source_device 必须是对象（源会话 device.json 的设备标识），实际为 $element")
            fun string(vararg keys: String): String? {
                keys.forEach { key ->
                    val value = (obj[key] as? JsonPrimitive)?.takeIf { it.isString }?.contentOrNull
                    if (!value.isNullOrBlank()) return value
                }
                return null
            }
            val deviceIdRaw = obj["device_id"]
            if (deviceIdRaw != null && deviceIdRaw !is JsonNull && (deviceIdRaw as? JsonPrimitive)?.isString != true) {
                throw ContractException("$where: source_device.device_id 必须是字符串，实际为 $deviceIdRaw")
            }
            val android = obj["android"] as? JsonObject
            val release = (android?.get("version_release") as? JsonPrimitive)?.takeIf { it.isString }?.contentOrNull
            val sdkInt = (android?.get("sdk_int") as? JsonPrimitive)?.intOrNull
            val fingerprint = string("build_fingerprint") ?: (android?.get("build_fingerprint") as? JsonPrimitive)?.takeIf { it.isString }?.contentOrNull
            return SourceDevice(
                deviceId = (deviceIdRaw as? JsonPrimitive)?.contentOrNull,
                model = string("model"),
                release = release,
                sdkInt = sdkInt,
                buildFingerprint = fingerprint,
                operator = string("operator", "confirmed_by", "owner"),
                raw = obj,
            )
        }
    }
}

/**
 * PC 解算后下发的标定档案（PR-06）：复用会话包的 calibration-index 1.0 契约
 * （schemas/session/calibration-index.schema.json），不另造格式或哈希。
 *
 * 规则（实施方案 §5.2、§10.3 PR-06）：
 * - 只接受 provenance=device 且条目 status=preliminary 的档案。合成档案不能套到真机；
 *   validated 也不由本应用版本授予——设备资格只能经 PR-12 的实测流程产生。
 * - 档案绑定 device_config_hash；与本次采集配置不一致时明确报告，不得静默套用。
 * - 条目体若自带 provenance/status/calibration_id/device_config_hash，必须与索引一致；缺失则容忍（兼容 1.0 旧包）。
 * - 档案的 observed_camera.fixed 条件在绑定采集时逐帧核对；不一致或无法核对即不套用（改为无档诊断采集并提示重新采集）。
 * - 档案的 source_device（源会话 device_id/model/Android 版本）在开始采集前与本机比较：系统更新或更换设备后不一致即拒绝；
 *   同型号同固件的多台设备标识相同，选用 preliminary 档案须由操作者实际确认「同一实物设备」，旧档缺证据明确提示。
 * - 原始字节原样保留：写入会话包时与 PC 产物逐字节一致，旧 1.0 会话读取端无需改变。
 * - 应用只保存与绑定档案，不在端上解算，也不把 preliminary 档案当作定量结果。
 */
class CalibrationProfile private constructor(
    val calibrationId: String,
    val createdAtUtc: String,
    val deviceConfigHash: String,
    val notes: String?,
    val items: List<Item>,
    val indexBytes: ByteArray,
    val observedCamera: ObservedCamera?,
    val sourceDevice: SourceDevice?,
) {
    data class Item(val kind: String, val status: String, val file: String, val bytes: ByteArray)

    /**
     * 绑定前的观测条件核对结果：
     * [checked]=false 表示档案没有可核对的固定条件（未记录 observed_camera 或全部待复核），允许绑定但提示未核验；
     * [problems] 非空表示某帧与固定条件不一致或无法核对，不得套用。
     */
    data class ObservationCheck(val checked: Boolean, val problems: List<String>, val reviewNote: String?) {
        val ok: Boolean get() = problems.isEmpty()
    }

    /** 写入会话包的文件：calibration/index.json 与条目文件，字节原样。 */
    fun sessionFiles(): List<Pair<String, ByteArray>> =
        listOf(Contracts.CALIBRATION_INDEX_PATH to indexBytes) +
            items.map { "calibration/${it.file}" to it.bytes }

    fun matches(currentConfigHash: String?): Boolean =
        currentConfigHash != null && currentConfigHash == deviceConfigHash

    /** 配置匹配报告：不匹配时给出两侧取值。 */
    fun matchMessage(currentConfigHash: String?): String = if (currentConfigHash == null) {
        "档案 ${shortHash()} · 当前配置未知（开始采集时核对）"
    } else if (matches(currentConfigHash)) {
        "配置匹配 ${shortHash()}"
    } else {
        "配置不匹配：档案 ${shortHash()} ≠ 当前 ${hashLabel(currentConfigHash)}（需用生成档案时的配置，或导入匹配档案）"
    }

    fun shortHash(): String = hashLabel(deviceConfigHash)

    private fun hashLabel(value: String) = value.take(12)

    fun summary(): String = items.joinToString("、") { "${it.kind}:${it.status}" }

    /** 档案卡片上的观测条件说明。 */
    fun observationNote(): String {
        val observed = observedCamera ?: return "未记录观测条件（旧 preliminary）：对焦/裁切/几何处理未核验，仅诊断"
        return if (!observed.hasFixed) "观测条件全部待复核：${observed.summary()}；未核验，仅诊断"
        else "固定条件：${observed.summary()}"
    }

    /** 档案卡片上的源设备证据说明（旧档缺证据时明确提示）。 */
    fun deviceNote(): String {
        val source = sourceDevice ?: return "未记录源设备标识（旧 preliminary）：无法核对是否同一实物设备，选用时须人工确认，仅诊断"
        return if (!source.usable) "源设备记录缺少 device_id，无法核对：${source.summary()}；选用时须人工确认，仅诊断"
        else "源设备：${source.summary()}（同型号同固件的多台设备标识相同，选用时须确认同一实物设备）"
    }

    /** 待复核字段的提示（无待复核字段时为 null）。 */
    fun reviewNote(): String? {
        val observed = observedCamera ?: return null
        return if (observed.review.isEmpty()) null else "待复核：" + observed.review.joinToString("；") { name ->
            "${ObservedCamera.label(name)}（${observed.fields.getValue(name).reason ?: "未记录"}）"
        }
    }

    /**
     * 逐帧核对本次采集的 capture_result 与档案的固定条件。
     * 档案没有固定条件时返回 checked=false 且无问题（允许绑定，但提示未核验）；有固定条件时任一帧不一致或无法核对即列为问题。
     */
    fun verifyObservedCamera(captureResults: List<JsonObject?>): ObservationCheck {
        val observed = observedCamera
        if (observed == null || !observed.hasFixed) return ObservationCheck(checked = false, problems = emptyList(), reviewNote = reviewNote())
        val problems = ArrayList<String>()
        captureResults.forEachIndexed { index, result ->
            observed.verify(result).filter { !it.ok }.forEach { check ->
                problems += "第 ${index + 1} 帧 ${check.field}：${check.detail}"
            }
        }
        return ObservationCheck(checked = true, problems = problems, reviewNote = reviewNote())
    }

    companion object {
        /**
         * 按 calibration-index 1.0 契约校验索引与条目，并构造档案。
         * [entries] 为包内全部文件（键为根目录文件名，必含 index.json）；任何违规都抛
         * [ContractException]，消息以 [where] 开头并指明字段与两侧取值。
         */
        fun fromIndex(entries: Map<String, ByteArray>, where: String): CalibrationProfile {
            val indexName = CalibrationProfileArchive.INDEX_NAME
            val index = entries[indexName]
                ?: throw ContractException("$where: 根目录缺少 $indexName")
            val element = try {
                Json.parseToJsonElement(index.decodeToString())
            } catch (exc: Exception) {
                throw ContractException("$where: $indexName JSON 解析失败（${exc.message}）")
            }
            val obj = element as? JsonObject
                ?: throw ContractException("$where: $indexName 根节点必须是对象")
            Contracts.checkSchemaVersion(obj, "$where: $indexName")

            val provenance = obj["provenance"]?.jsonPrimitive?.contentOrNull
            if (provenance != "device") {
                throw ContractException(
                    "$where: $indexName provenance=$provenance 不被接受；只有 provenance=device 的档案可以套用到本机，" +
                        "合成档案仅用于契约回归"
                )
            }
            val calibrationId = obj.requireString("calibration_id", "$where: $indexName")
            if (!Contracts.isIdentifier(calibrationId)) {
                throw ContractException(
                    "$where: $indexName calibration_id=$calibrationId 必须是受限标识（字母数字、下划线、连字符；首位字母数字；1–41 位），" +
                        "与 PC check_identifier 一致；安卓按该 ID 建目录保存档案"
                )
            }
            val createdUtc = obj.requireString("created_utc", "$where: $indexName")
            val items = obj.requireArray("items", "$where: $indexName")
            if (items.isEmpty()) throw ContractException("$where: $indexName items 必须是非空数组")

            val conditions = obj.requireObject("applicable_conditions", "$where: $indexName")
            val hash = conditions["device_config_hash"]?.jsonPrimitive?.contentOrNull
            if (!Contracts.isSha256(hash)) {
                throw ContractException(
                    "$where: applicable_conditions.device_config_hash 必须是 64 位小写十六进制 SHA-256 字符串，实际为 $hash"
                )
            }
            val observedCamera = ObservedCamera.parse(conditions["observed_camera"], "$where: $indexName applicable_conditions")
            val sourceDevice = SourceDevice.parse(conditions["source_device"], "$where: $indexName applicable_conditions.source_device")
            val notes = (obj["notes"] as? JsonPrimitive)?.takeIf { it.isString }?.contentOrNull
                ?: conditions["notes"]?.jsonPrimitive?.contentOrNull

            val parsed = ArrayList<Item>(items.size)
            val kinds = mutableSetOf<String>()
            val files = mutableSetOf(indexName)
            items.forEachIndexed { i, entry ->
                val itemWhere = "$where: $indexName items[$i]"
                val item = entry as? JsonObject ?: throw ContractException("$itemWhere: 必须是对象")
                val kind = item.requireString("kind", itemWhere)
                if (!kinds.add(kind)) throw ContractException("$itemWhere: kind=$kind 重复")
                val status = item["status"]?.jsonPrimitive?.contentOrNull
                when (status) {
                    "preliminary" -> Unit
                    "synthetic" -> throw ContractException("$itemWhere: status=synthetic 的条目不能套用到真机")
                    "validated" -> throw ContractException(
                        "$itemWhere: status=validated 的档案不由本应用版本接受；设备资格不能由导入自动授予（PR-12）"
                    )
                    else -> throw ContractException(
                        "$itemWhere: status=$status 不在允许集合 (synthetic/preliminary/validated) 内"
                    )
                }
                val file = item.requireString("file", itemWhere)
                if (!CalibrationProfileArchive.SAFE_FILE.matches(file)) {
                    throw ContractException("$itemWhere: file=$file 必须是根目录下的安全文件名（不含路径分隔或 ..）")
                }
                if (!files.add(file)) throw ContractException("$itemWhere: 条目文件名重复或与 $indexName 冲突：$file")
                val bytes = entries[file]
                    ?: throw ContractException("$itemWhere: 条目文件 $file 不在包内")
                // 完整性由既有会话清单负责；标定档不新增条目级或整包摘要（items[] 若带 sha256 仅忽略，不核对、不生成）。
                val body = try {
                    Json.parseToJsonElement(bytes.decodeToString())
                } catch (exc: Exception) {
                    throw ContractException("$where: $file JSON 解析失败（${exc.message}）")
                }
                val bodyObj = body as? JsonObject
                    ?: throw ContractException("$where: $file 根节点必须是对象")
                // 条目体自带的绑定/来源字段（存在时）必须与索引一致；缺失容忍以兼容 1.0 旧包（如 sample.py 合成条目）。
                if (bodyObj.containsKey("schema_version")) Contracts.checkSchemaVersion(bodyObj, "$where: $file")
                fun consistent(field: String, bodyValue: String?, indexValue: String?, label: String) {
                    if (bodyValue != null && bodyValue != indexValue) {
                        throw ContractException("$where: $file $field=$bodyValue 与索引登记的 $indexValue 不一致（$label）")
                    }
                }
                consistent("kind", bodyObj["kind"]?.jsonPrimitive?.contentOrNull, kind, "档案损坏")
                consistent("status", bodyObj["status"]?.jsonPrimitive?.contentOrNull, status, "档案损坏")
                consistent("provenance", bodyObj["provenance"]?.jsonPrimitive?.contentOrNull, provenance, "档案损坏")
                consistent("calibration_id", bodyObj["calibration_id"]?.jsonPrimitive?.contentOrNull, calibrationId, "绑定不一致")
                consistent("device_config_hash", bodyObj["device_config_hash"]?.jsonPrimitive?.contentOrNull, hash, "配置绑定不一致")
                parsed.add(Item(kind, status!!, file, bytes))
            }

            val extra = entries.keys - files
            if (extra.isNotEmpty()) {
                throw ContractException("$where: 包内存在未登记条目: ${extra.sorted().take(3)}")
            }
            return CalibrationProfile(calibrationId, createdUtc, hash!!, notes, parsed, index, observedCamera, sourceDevice)
        }
    }
}
