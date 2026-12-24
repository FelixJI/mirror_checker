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
                    add("会话检查 · 不判断成像质量")
                    add("会话 " + source.label("session_id"))
                    if ("capture_review" in report) {
                        addAll(captureLines(source, inputs, report.requireObject("capture_review", "报告")))
                    } else {
                        add("此报告仅校验数据结构。需要原帧复核时，请在电脑上重新导入原包。")
                    }
                }
                "synthetic" -> {
                    require(source["kind"] == JsonPrimitive("simulation"))
                    require("capture_review" !in report) { "模拟报告不应含会话原帧复核" }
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
                    add("观察距离 ${params.positive("eye_distance_m")} m")
                    add("目标距离 ${params.positive("target_distance_m")} m")
                }
                else -> error("不支持的报告状态")
            }
            add("任务 " + report.label("job_id"))
            add("标定档 " + if (inputs["calibration_id"] == JsonNull) "无" else inputs.label("calibration_id"))
            add("计算版本 " + inputs.label("code_commit"))
            add("输入包 SHA-256  $digest")
        }
    }

    // 外部报告不含原帧。仅读取可核对的计数，不展示报告自带的任意操作指令。
    private fun captureLines(source: JsonObject, inputs: JsonObject, review: JsonObject): List<String> {
        if (review["version"] != JsonPrimitive("raw8-1")) {
            return listOf("不支持此复核版本。请回到生成报告的电脑核对原包。")
        }
        val recipe = inputs["recipe_hash"] as? JsonPrimitive
        require("calibration_id" in source && source["calibration_id"] == inputs["calibration_id"] &&
            recipe != null && recipe.isString && Contracts.isSha256(recipe.content) && recipe == source["recipe_hash"]) {
            "会话的标定档或配方与任务输入不一致"
        }
        val status = source.label("capture_status")
        val attempts = source.count("attempts")
        val frames = source.count("frames")
        val pairs = review.count("pairs")
        val unchanged = review.count("unchanged_pairs")
        val lowerWhite = review.count("lower_white_pairs")
        val conflicts = review.count("conflict_frames")
        require(attempts == review.count("attempts") && frames == review.count("frames") &&
            attempts <= frames && (attempts == 0) == (frames == 0) &&
            unchanged <= pairs && lowerWhite <= pairs - unchanged &&
            pairs <= frames / 2 && conflicts <= frames) { "原帧复核计数不一致" }
        review.checkEvidence(attempts, frames, pairs, unchanged, lowerWhite, conflicts)
        val transfer = source.label("transfer_status")
        require(transfer in setOf("local_only", "transferring", "verified")) { "未知传输状态" }
        val origin = when (source.label("provenance")) {
            "synthetic" -> "合成会话"
            "device" -> "设备来源记录"
            else -> error("未知会话来源")
        }
        val action = when (status) {
            "collecting" -> "wait"
            "aborted" -> "recover"
            "complete" -> {
                require(attempts > 0) { "完整会话缺少原帧" }
                when {
                    conflicts > 0 -> "check_export"
                    transfer == "transferring" -> "check_transfer"
                    unchanged > 0 -> "retake"
                    else -> "review"
                }
            }
            else -> error("未知采集状态")
        }
        require(review["action"] == JsonPrimitive(action)) { "复核建议与计数或状态不一致" }
        val hint = when (action) {
            "wait" -> "仍在采集，等待保存后导出完整组"
            "recover" -> "采集中止，先找回同次完整记录"
            "check_export" -> "先核对原组和导出副本"
            "check_transfer" -> "先确认本次传输已结束"
            "retake" -> "先核对黑白原帧、顺序、遮挡和曝光"
            else -> if (lowerWhite > 0) "核对图案顺序与曝光时序，不凭均值判定重采" else "逐帧核对亮暗、条带和图案顺序"
        }
        return listOf(
            "$origin · $attempts 次尝试 · $frames 帧 · raw8-1",
            "黑白配对 $pairs 对，其中逐像素相同 $unchanged 对，白帧均值低于黑帧 $lowerWhite 对。亮度登记冲突 $conflicts 帧。",
            "平板未核对原包。请在电脑工作台对照原帧。$hint。"
        )
    }

    // raw8-1 中所有尝试使用同一完整配方。有配对时每轮恰好一对，编号在每次尝试内从零开始。
    private fun JsonObject.checkEvidence(
        attempts: Int, frames: Int, pairs: Int, unchanged: Int, lower: Int, conflicts: Int
    ) {
        require(attempts == 0 || (frames % attempts == 0 && pairs % attempts == 0)) { "各次尝试帧数或配对数不一致" }
        require(pairs == 0 || frames % pairs == 0) { "每轮帧数不一致" }
        val perAttempt = if (attempts == 0) 0 else frames / attempts
        fun first(key: String, n: Int): JsonObject? {
            if (n == 0) {
                require(get(key) == JsonNull) { "$key 与计数不一致" }
                return null
            }
            val point = requireNotNull(get(key) as? JsonObject) { "$key 缺少首次定位" }
            require(point.count("attempt_index") < attempts) { "$key 的尝试越界" }
            return point
        }
        first("first_conflict", conflicts)?.let {
            val frame = it.count("frame_index")
            val index = it.count("attempt_index").toLong() * perAttempt + frame
            require(frame < perAttempt && index <= frames - conflicts) { "首处登记冲突与帧数不符" }
            val fields = it.requireObject("conflicts", "冲突")
            require(fields.isNotEmpty()) { "缺少冲突的亮度字段" }
            for (field in fields.keys) {
                val diff = fields.requireObject(field, "冲突")
                val actual = diff.count("actual")
                val range = when (field) {
                    "y_min", "y_max" -> 0..255
                    "y_zero_pixels", "y_full_scale_pixels" -> 0..Int.MAX_VALUE
                    else -> throw IllegalArgumentException("不支持的亮度字段")
                }
                require(actual in range) { "$field 的实际值越界" }
                val registered = requireNotNull(diff["registered"] as? JsonPrimitive) { "缺少原登记值" }
                val differs = if (registered.isString) {
                    registered.content.startsWith("invalid_")
                } else {
                    val value = registered.content.toLongOrNull()
                    value != null && value != actual.toLong()
                }
                require(differs) { "$field 的登记与实际值没有可核对的冲突" }
            }
        }
        val initial = first("first_pair", pairs)
        val same = first("first_unchanged_pair", unchanged)
        val darker = first("first_lower_white_pair", lower)
        if (initial == null) return
        val stride = frames / pairs
        require(initial.count("attempt_index") == 0 && initial.count("cycle_index") == 0) { "首对黑白位置不符" }
        fun order(point: JsonObject) = point.count("attempt_index") * (pairs / attempts) + point.count("cycle_index")
        if (same != null && darker != null) {
            // 两类互斥。自较早的首次定位起，也必须容得下两类的总数。
            require(order(same) != order(darker) && minOf(order(same), order(darker)) <= pairs - unchanged - lower) {
                "相同与反向配对的次数和首次定位冲突"
            }
        }
        for (p in listOfNotNull(initial, same, darker)) {
            val black = p.count("black_frame_index")
            val white = p.count("white_frame_index")
            val cycle = p.count("cycle_index")
            require(black < perAttempt && white < perAttempt && black != white &&
                black / stride == cycle && white / stride == cycle &&
                black % stride == initial.count("black_frame_index") &&
                white % stride == initial.count("white_frame_index")) { "黑白帧位置与配方轮次不符" }
            val rank = order(p)
            val count = when (p) {
                same -> unchanged
                darker -> lower
                else -> pairs - unchanged - lower
            }
            require((rank != 0 || p == initial) && count > 0 && rank <= pairs - count) { "首次定位与配对计数不符" }
            val blackY = p.requireNumber("black_mean_y", "黑帧均值")
            val whiteY = p.requireNumber("white_mean_y", "白帧均值")
            val identical = p["unchanged"] == JsonPrimitive(true)
            // 非端点可以同均值异图。两幅均值都是 0 或都是 255 时，每个字节都已确定。
            val fixed = blackY == whiteY && (blackY == 0.0 || blackY == 255.0)
            require(blackY in 0.0..255.0 && whiteY in 0.0..255.0 && (!fixed || identical) &&
                p["unchanged"] == JsonPrimitive(identical) && (!identical || blackY == whiteY) &&
                (p == same) == identical && (p == darker) == (whiteY < blackY)) { "黑白内容与首次定位不符" }
        }
    }

    private fun JsonObject.count(key: String): Int {
        val count = (get(key) as? JsonPrimitive)?.content?.toIntOrNull()
        require(count != null && count >= 0 && get(key) == JsonPrimitive(count)) { "原帧复核计数无效" }
        return count
    }

    private fun JsonObject.label(key: String): String = requireString(key, "报告").also { value ->
        require(value.isNotBlank() && value.length <= 160 &&
            value.none { it.isISOControl() || it.category == CharCategory.FORMAT })
    }

    private fun JsonObject.positive(key: String): Double = requireNumber(key, "报告").also {
        require(it > 0) { "$key 应为正数" }
    }
}
