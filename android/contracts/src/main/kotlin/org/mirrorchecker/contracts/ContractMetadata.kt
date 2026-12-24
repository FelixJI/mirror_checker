package org.mirrorchecker.contracts

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import java.nio.charset.CharacterCodingException

/** 会话读取、标定档导入与重开共用的元数据检查。 */
object ContractMetadata {
    private val legacySdk = Regex("[+-]?[0-9]+(?:[eE][+-]?[0-9]+)?")
    // 1.0 清单的 patches/attempts 和正文的 frames 等结构只需数层。保留扩展余量，
    // 在建树前限制容器深度，以免解析、比较清单和导出时递归耗尽线程栈。
    private const val MAX_JSON_DEPTH = 64
    private const val TOKEN_BOUNDARIES = " \t\r\n{}[]:,\""
    private val jsonLiteral = Regex("""true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?""")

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

    fun parseObject(data: ByteArray, where: String): JsonObject {
        val text = try {
            data.decodeToString(throwOnInvalidSequence = true).also(::checkJsonTokens)
        } catch (_: CharacterCodingException) {
            throw ContractException("$where: JSON 解析失败（无效 UTF-8）")
        } catch (exc: IllegalArgumentException) {
            throw ContractException("$where: JSON 解析失败（${exc.message}）")
        }
        val element = try {
            Json.parseToJsonElement(text)
        } catch (_: Exception) {
            // 解析器会回显出错处的原文片段，可能包含源设备固件指纹。
            throw ContractException("$where: JSON 解析失败（语法无效）")
        }
        return element as? JsonObject ?: throw ContractException("$where: 根节点必须是对象")
    }

    /**
     * 与 PC 端保留相同的 JSON 数字含义。旧档既可能写 "033"，也可能写 "330e-1"。
     * 不把非整数截断为版本号，也不把超出 Int 的 JSON 数字当成没有登记。
     */
    fun recordedSdk(android: JsonObject?): String? {
        val value = android?.get("sdk_int") as? JsonPrimitive ?: return null
        // 旧档可在数值文本两端带 JSON 空白。只接受完整值，不截取前缀。
        val text = value.content.trim(' ', '\t', '\r', '\n')
        if (value.isString && !legacySdk.matches(text)) return null
        val number = text.toDoubleOrNull() ?: return null
        val sdk = number.toInt()
        if (sdk.toDouble() == number) return sdk.toString()
        return if (value.isString) null else value.content
    }

    /** 调用方先校验索引必需字段和允许的条目状态。旧档可省略扩展绑定，已声明的值必须一致。 */
    fun checkCalibrationItem(
        index: JsonObject, item: JsonObject, itemWhere: String, body: JsonObject, bodyWhere: String,
    ) {
        val conditions = index.requireObject("applicable_conditions", itemWhere)
        val bindings = mapOf(
            "kind" to item.getValue("kind"), "status" to item.getValue("status"),
            "provenance" to index.getValue("provenance"), "device_config_hash" to conditions.getValue("device_config_hash"),
            "schema_version" to index.getValue("schema_version"), "calibration_id" to index.getValue("calibration_id"),
        )
        val records = listOf(item to itemWhere, body to bodyWhere)
        for ((key, expected) in bindings) {
            for ((doc, path) in records) {
                val actual = doc[key] ?: continue
                if (actual == expected) continue
                if (key == "schema_version") Contracts.checkSchemaVersion(doc, path)
                val value = when (actual) {
                    is JsonPrimitive -> actual.content
                    is JsonObject -> "对象"
                    is JsonArray -> "数组"
                }
                throw ContractException("$path: $key=$value 与索引登记的 $expected 不一致")
            }
        }
    }
}
