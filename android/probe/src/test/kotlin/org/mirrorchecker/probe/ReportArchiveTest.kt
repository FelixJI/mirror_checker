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
        assertTrue(read(inspection).any { "会话检查" in it })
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
