package org.mirrorchecker.probe

import java.nio.ByteBuffer

/** 图像和结果均到齐后才取走一帧；不同时间戳、重复回调和旧帧均使当前组失败。 */
class CapturePairing {
    private var lastTimestampNs = 0L
    private var result: CaptureMetadata? = null
    private var image: CapturePixels? = null

    fun addResult(value: CaptureMetadata) {
        check(result == null && value.timestampNs > lastTimestampNs) { "收到重复或过期的相机结果" }
        result = value
    }

    fun addImage(value: CapturePixels) {
        check(image == null && value.timestampNs > lastTimestampNs) { "收到重复或过期的相机图像" }
        image = value
    }

    fun take(): DiagnosticFrame? {
        val metadata = result ?: return null
        val pixels = image ?: return null
        check(metadata.timestampNs == pixels.timestampNs) { "相机图像与结果时间戳不匹配" }
        lastTimestampNs = metadata.timestampNs
        result = null
        image = null
        return DiagnosticFrame(pixels, metadata)
    }
}

data class CapturePixels(val timestampNs: Long, val width: Int, val height: Int, val raw8: ByteArray)

data class CaptureMetadata(
    val timestampNs: Long,
    val exposureNs: Long?,
    val result: kotlinx.serialization.json.JsonObject,
)

data class DiagnosticFrame(val pixels: CapturePixels, val metadata: CaptureMetadata)

/** 只拷贝 Y 平面的实际像素；保留原始方向，跳过平台的行和像素填充。 */
fun copyLuminance(buffer: ByteBuffer, width: Int, height: Int, rowStride: Int, pixelStride: Int): ByteArray {
    require(width > 0 && height > 0 && rowStride > 0 && pixelStride > 0)
    val rowBytes = (width - 1L) * pixelStride + 1
    require(rowStride >= rowBytes && (height - 1L) * rowStride + rowBytes <= buffer.remaining()) {
        "Y 平面尺寸或步长无效"
    }
    val source = buffer.duplicate()
    val start = source.position()
    val data = ByteArray(Math.multiplyExact(width, height))
    for (y in 0 until height) {
        val rowStart = start + y * rowStride
        if (pixelStride == 1) {
            source.position(rowStart)
            source.get(data, y * width, width)
        } else {
            for (x in 0 until width) data[y * width + x] = source.get(rowStart + x * pixelStride)
        }
    }
    return data
}