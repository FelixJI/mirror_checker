package org.mirrorchecker.probe

import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.mirrorchecker.contracts.SessionPackage
import java.nio.ByteBuffer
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
    fun `中止与中断隔离重采，已提交组可在新进程重新读取`() {
        val root = directory.newFolder()
        val store = DiagnosticSessionStore(root)
        val first = begin(store)
        assertThrows(IllegalStateException::class.java) { first.prepare() }
        first.append(DiagnosticCaptureRecipe.patterns.first(), 1, 300_000_001, frame(900_000_000))
        first.discard()

        val complete = begin(store)
        for ((index, pattern) in DiagnosticCaptureRecipe.patterns.withIndex()) {
            val posted = 1L + index * 1_000_000_000L
            complete.append(pattern, posted, posted + 300_000_000L, frame(posted + 500_000_000L))
        }
        complete.prepare()
        assertEquals(emptyList<DiagnosticSessionStore.Completed>(), store.completed())
        val saved = complete.publish()
        begin(store).append(DiagnosticCaptureRecipe.patterns.first(), 1, 300_000_001, frame(999_000_000))

        val restarted = DiagnosticSessionStore(root)
        assertEquals(listOf(saved), restarted.completed())
        val archive = directory.newFile()
        archive.outputStream().use { restarted.writeZip(saved, it) }
        val parsed = SessionPackage.open(archive)
        assertEquals("diagnostic", parsed.supportStatus)
        assertEquals(1, parsed.attemptCount)
        assertEquals(DiagnosticCaptureRecipe.patterns.size, parsed.totalFrames)
        ZipFile(archive).use { zip ->
            val frame = zip.entries().asSequence().first { it.name.endsWith("/frames/0.bin") }
            assertArrayEquals(raw, zip.getInputStream(frame).readBytes())
        }
    }

    private fun begin(store: DiagnosticSessionStore): DiagnosticSessionStore.Attempt =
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
        )

    private val raw = byteArrayOf(1, 2, 3, -1)

    private fun frame(timestamp: Long) = DiagnosticFrame(
        CapturePixels(timestamp, 2, 2, raw),
        CaptureMetadata(timestamp, null, JsonObject(emptyMap())),
    )
}