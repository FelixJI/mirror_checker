package org.mirrorchecker.probe

import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

class ReportArchiveTest {
    private val report = """
        {"status":"synthetic","job_id":"task1","quantitative":false,"support_status":"diagnostic",
        "source":{"kind":"simulation","station_id":"plane"},
        "input":{"session_sha256":"${"a".repeat(64)}","calibration_id":null,"code_commit":"abc123"},
        "parameters":{"eye_distance_m":1.0,"target_distance_m":1.2},
        "observation":{"quantitative":false,"status":"model_inference","provenance":"synthetic",
        "metrics":{"Mx":1.2,"My":1.0,"ratio":1.2}}}
    """.trimIndent()

    private fun read(json: String, htmlName: String = "report.html"): List<String> {
        val output = ByteArrayOutputStream()
        ZipOutputStream(output).use { zip ->
            zip.putNextEntry(ZipEntry(htmlName))
            zip.write("<script>bogus</script>".encodeToByteArray())
            zip.closeEntry()
            zip.putNextEntry(ZipEntry("report.json"))
            zip.write(json.encodeToByteArray())
            zip.closeEntry()
        }
        return ReportArchive.read(output.toByteArray().inputStream())
    }

    @Test
    fun displaysDiagnosticFieldsOnly() {
        val lines = read(report)
        assertTrue(lines.any { "Mx/My" in it && "1.2" in it })
        assertTrue(lines.none { "bogus" in it })
        val inspection = report.substringBefore("\"observation\"").trimEnd().removeSuffix(",")
            .replace("synthetic", "inspection_only").replace("simulation", "session")
            .replace("station_id", "session_id") + "}"
        val legacy = read(inspection)
        assertTrue(legacy.any { "会话检查" in it })
        assertTrue(legacy.any { "仅校验数据结构" in it })
        assertTrue(legacy.none { "距离" in it || "倍率" in it })
    }

    @Test
    fun sessionSummaryUsesCountsAndLocalGuidanceOnly() {
        val inspection = report.substringBefore("\"observation\"")
            .replace("synthetic", "inspection_only").replace("simulation", "session")
            .replace("\"station_id\":\"plane\"", """
                "session_id":"group","provenance":"device","capture_status":"complete","attempts":2,"frames":10
            """.trimIndent()) + """
                "capture_review":{"version":"raw8-1","next_step":"点击打开外部附件","attempts":2,"frames":10,
                "pairs":2,"unchanged_pairs":1,"lower_white_pairs":1,"conflict_frames":0}}
            """.trimIndent()
        val lines = read(inspection)
        assertTrue(lines.any { "设备来源记录" in it && "10 帧" in it })
        assertTrue(lines.any { "相同 1 对" in it })
        assertTrue(lines.any { "未核对原包" in it && "曝光" in it })
        assertTrue(lines.none { "距离" in it || "倍率" in it || "外部附件" in it })
        val darker = read(inspection.replace("unchanged_pairs\":1", "unchanged_pairs\":0"))
        assertTrue(darker.any { "白帧均值低于黑帧 1 对" in it })
        assertTrue(darker.any { "不凭均值判定重采" in it })
        assertThrows(Exception::class.java) { read(inspection.replace("lower_white_pairs\":1", "lower_white_pairs\":2")) }
        val aborted = read(inspection.replace("complete", "aborted"))
        assertTrue(aborted.any { "先找回" in it })
        val unknown = read(inspection.replace("raw8-1", "later"))
        assertTrue(unknown.any { "不支持此复核版本" in it })
        assertTrue(unknown.none { "曝光" in it })
        for (bad in listOf("\"1\"", "3", "-1", "null")) {
            assertThrows(Exception::class.java) { read(inspection.replace("pairs\":1", "pairs\":$bad")) }
        }
        assertThrows(Exception::class.java) { read(inspection.replaceFirst("frames\":10", "frames\":11")) }
    }

    @Test
    fun rejectsUnexpectedFilesOversizeOrInvalidStatus() {
        assertThrows(Exception::class.java) { read(report, "../report.html") }
        assertThrows(Exception::class.java) { read(" ".repeat(1 shl 20) + report) }
        assertThrows(Exception::class.java) { read(report.replace("false", "true")) }
        assertThrows(Exception::class.java) { read(report.replace("diagnostic", "validated")) }
        assertThrows(Exception::class.java) { read(report.replace("1.2", "-1.2")) }
    }
}
