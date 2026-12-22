package org.mirrorchecker.probe

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import org.mirrorchecker.contracts.Contracts
import org.mirrorchecker.contracts.requireNumber
import org.mirrorchecker.contracts.requireObject
import org.mirrorchecker.contracts.requireString
import java.io.InputStream
import java.util.zip.ZipInputStream

/** 仅提取诊断报告的显示字段。HTML 不落盘、不渲染，档案和采集状态均不受影响。 */
object ReportArchive {
    fun read(input: InputStream): List<String> {
        val remaining = mutableSetOf("report.json", "report.html")
        var data: ByteArray? = null
        ZipInputStream(input.buffered()).use { zip ->
            while (true) {
                val entry = zip.nextEntry ?: break
                require(remaining.remove(entry.name)) { "报告包有重复或未知文件" }
                val bytes = CalibrationProfileArchive.readBounded(zip, 1L shl 20, "报告文件")
                if (entry.name == "report.json") data = bytes
            }
        }
        require(remaining.isEmpty()) { "报告包缺少 ${remaining.joinToString()}" }
        val json = requireNotNull(data).decodeToString(throwOnInvalidSequence = true)
        val report = try {
            Json.parseToJsonElement(json) as? JsonObject
        } catch (_: StackOverflowError) {
            throw IllegalArgumentException("报告结构过深")
        }
        require(report != null && report["quantitative"] == JsonPrimitive(false) &&
            report["support_status"] == JsonPrimitive("diagnostic")) { "仅支持诊断报告" }
        val source = report.requireObject("source", "报告")
        val params = report.requireObject("parameters", "报告")
        val inputs = report.requireObject("input", "报告")
        val digest = inputs.requireString("session_sha256", "输入")
        require(Contracts.isSha256(digest)) { "输入摘要格式错误" }

        return buildList {
            when (report.requireString("status", "报告")) {
                "inspection_only" -> {
                    require(source["kind"] == JsonPrimitive("session") && "observation" !in report)
                    add("会话检查 · 仅校验数据结构")
                    add("会话 " + source.label("session_id"))
                }
                "synthetic" -> {
                    require(source["kind"] == JsonPrimitive("simulation"))
                    add("模拟单站 " + source.label("station_id"))
                    val observation = report.requireObject("observation", "报告")
                    require(observation["quantitative"] == JsonPrimitive(false) &&
                        observation["provenance"] == JsonPrimitive("synthetic"))
                    when (observation.requireString("status", "观察")) {
                        "unavailable" -> {
                            require(observation["metrics"] == JsonNull)
                            add("当前观察场景无法判断")
                        }
                        "model_inference" -> {
                            val metrics = observation.requireObject("metrics", "观察")
                            add("模型推断")
                            add("水平倍率 Mx  " + metrics.positive("Mx"))
                            add("竖直倍率 My  " + metrics.positive("My"))
                            add("宽高比变化倍数 Mx/My  " + metrics.positive("ratio"))
                        }
                        else -> error("不支持的观察状态")
                    }
                }
                else -> error("不支持的报告状态")
            }
            add("观察距离 ${params.positive("eye_distance_m")} m")
            add("目标距离 ${params.positive("target_distance_m")} m")
            add("任务 " + report.label("job_id"))
            add("标定档 " + if (inputs["calibration_id"] == JsonNull) "无" else inputs.label("calibration_id"))
            add("计算版本 " + inputs.label("code_commit"))
            add("输入包 SHA-256  $digest")
        }
    }

    private fun JsonObject.label(key: String): String = requireString(key, "报告").also { value ->
        require(value.isNotBlank() && value.length <= 160 &&
            value.none { it.isISOControl() || it.category == CharCategory.FORMAT })
    }

    private fun JsonObject.positive(key: String): Double = requireNumber(key, "报告").also {
        require(it > 0) { "$key 应为正数" }
    }
}
