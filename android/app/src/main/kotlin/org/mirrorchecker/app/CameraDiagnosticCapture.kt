package org.mirrorchecker.app

import android.content.Context
import android.graphics.ImageFormat
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureFailure
import android.hardware.camera2.CaptureRequest
import android.hardware.camera2.CaptureResult
import android.hardware.camera2.TotalCaptureResult
import android.media.ImageReader
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.os.SystemClock
import android.view.Surface
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.mirrorchecker.probe.CaptureMetadata
import org.mirrorchecker.probe.CapturePairing
import org.mirrorchecker.probe.CapturePixels
import org.mirrorchecker.probe.DiagnosticCaptureRecipe
import org.mirrorchecker.probe.DiagnosticFrame
import org.mirrorchecker.probe.StreamCandidate
import org.mirrorchecker.probe.TrialRequest
import org.mirrorchecker.probe.copyLuminance
import java.util.concurrent.atomic.AtomicReference
import kotlin.coroutines.resume

/** 本组独占一个 YUV 流，每次只发一个有标签的请求。 */
class CameraDiagnosticCapture private constructor(
    private val handler: Handler,
    private val reader: ImageReader,
) {
    private sealed interface Event {
        data class Image(val pixels: CapturePixels) : Event
        data class Result(val tag: Any?, val metadata: CaptureMetadata) : Event
        data class Finished(val sequence: Int) : Event
    }

    data class Frame(val submittedNs: Long, val data: DiagnosticFrame)

    private val events = Channel<Event>(capacity = 4)
    private val failure = AtomicReference<IllegalStateException?>(null)
    private val pairing = CapturePairing()

    private fun fail(message: String, cause: Exception? = null) {
        val error = IllegalStateException(message, cause)
        if (failure.compareAndSet(null, error)) events.close(error)
    }

    private fun emit(event: Event) {
        if (events.trySend(event).isFailure) fail("相机缓冲队列过载")
    }

    private fun drainImages() {
        try {
            while (failure.get() == null) {
                val image = reader.acquireNextImage() ?: return
                image.use {
                    check(it.format == ImageFormat.YUV_420_888 && it.cropRect.let { crop ->
                        crop.left == 0 && crop.top == 0 && crop.right == it.width && crop.bottom == it.height
                    }) { "相机返回了未约定的图像格式或裁切区域" }
                    val y = it.planes[0]
                    val raw = copyLuminance(y.buffer, it.width, it.height, y.rowStride, y.pixelStride)
                    emit(Event.Image(CapturePixels(it.timestamp, it.width, it.height, raw)))
                }
            }
        } catch (error: Exception) {
            fail(error.message ?: "无法读取相机图像", error)
        }
    }

    private val callback = object : CameraCaptureSession.CaptureCallback() {
        override fun onCaptureCompleted(
            session: CameraCaptureSession,
            request: CaptureRequest,
            result: TotalCaptureResult,
        ) {
            val timestamp = result[CaptureResult.SENSOR_TIMESTAMP]
            if (timestamp == null) {
                fail("相机结果缺少 SENSOR_TIMESTAMP")
                return
            }
            val exposure = result[CaptureResult.SENSOR_EXPOSURE_TIME]?.takeIf { it > 0 }
            val metadata = buildJsonObject {
                put("frame_number", result.frameNumber.toString())
                result[CaptureResult.SENSOR_SENSITIVITY]?.let { put("sensitivity_iso", it) }
                result[CaptureResult.SENSOR_FRAME_DURATION]?.let { put("frame_duration_ns", it.toString()) }
                result[CaptureResult.SENSOR_ROLLING_SHUTTER_SKEW]?.let { put("rolling_shutter_skew_ns", it.toString()) }
                result[CaptureResult.CONTROL_AE_MODE]?.let { put("ae_mode", it) }
                result[CaptureResult.CONTROL_AE_LOCK]?.let { put("ae_locked", it) }
                result[CaptureResult.CONTROL_AE_STATE]?.let { put("ae_state", it) }
                result[CaptureResult.CONTROL_AF_MODE]?.let { put("af_mode", it) }
                result[CaptureResult.CONTROL_AF_STATE]?.let { put("af_state", it) }
                result[CaptureResult.CONTROL_AWB_MODE]?.let { put("awb_mode", it) }
                result[CaptureResult.LENS_FOCUS_DISTANCE]?.let { put("focus_distance_diopters", it) }
                result[CaptureResult.CONTROL_VIDEO_STABILIZATION_MODE]?.let { put("video_stabilization_mode", it) }
                result[CaptureResult.LENS_OPTICAL_STABILIZATION_MODE]?.let { put("optical_stabilization_mode", it) }
                if (Build.VERSION.SDK_INT >= 28) {
                    result[CaptureResult.DISTORTION_CORRECTION_MODE]?.let { put("distortion_correction_mode", it) }
                }
                result[CaptureResult.SCALER_CROP_REGION]?.let { rect ->
                    put("crop_region_px", buildJsonObject {
                        put("left", rect.left)
                        put("top", rect.top)
                        put("width", rect.width())
                        put("height", rect.height())
                    })
                }
            }
            emit(Event.Result(request.tag, CaptureMetadata(timestamp, exposure, metadata)))
        }

        override fun onCaptureSequenceCompleted(session: CameraCaptureSession, sequenceId: Int, frameNumber: Long) {
            emit(Event.Finished(sequenceId))
        }

        override fun onCaptureSequenceAborted(session: CameraCaptureSession, sequenceId: Int) {
            fail("相机中止了本次请求")
        }

        override fun onCaptureFailed(session: CameraCaptureSession, request: CaptureRequest, failure: CaptureFailure) {
            fail("相机拍摄失败（原因码 ${failure.reason}）")
        }

        override fun onCaptureBufferLost(
            session: CameraCaptureSession,
            request: CaptureRequest,
            target: Surface,
            frameNumber: Long,
        ) {
            fail("相机输出缓冲丢失")
        }
    }

    private suspend fun requireIdle() {
        // 同一个 Handler 处理图像、结果及此检查，检查时主动读取尚未分发的图像。
        val ready = withTimeoutOrNull(DiagnosticCaptureRecipe.TIMEOUT_MS) {
            suspendCancellableCoroutine<Boolean> { continuation ->
                val posted = handler.post {
                    if (continuation.isActive) {
                        drainImages()
                        continuation.resume(true)
                    }
                }
                if (!posted) continuation.resume(false)
            }
        }
        check(ready == true) { "相机回调队列不可用或超时" }
        failure.get()?.let { throw it }
        check(events.tryReceive().isFailure) { "收到额外或重复帧/结果" }
    }

    private suspend fun nextFrame(session: CameraCaptureSession, builder: CaptureRequest.Builder): Frame {
        requireIdle()
        val tag = Any()
        val request = builder.apply { setTag(tag) }.build()
        val submittedNs = SystemClock.elapsedRealtimeNanos()
        val sequence = session.capture(request, callback, handler)
        var sequenceFinished = false
        var frame: DiagnosticFrame? = null
        val matched = withTimeoutOrNull(DiagnosticCaptureRecipe.TIMEOUT_MS) {
            while (!sequenceFinished || frame == null) {
                when (val event = events.receive()) {
                    is Event.Image -> pairing.addImage(event.pixels)
                    is Event.Result -> {
                        check(event.tag === tag) { "相机结果不属于当前图案请求" }
                        pairing.addResult(event.metadata)
                    }
                    is Event.Finished -> {
                        check(event.sequence == sequence && !sequenceFinished) { "相机请求序列重复或不匹配" }
                        sequenceFinished = true
                    }
                }
                pairing.take()?.let {
                    check(frame == null) { "一次请求收到多组帧" }
                    frame = it
                }
            }
            frame
        } ?: error("相机采集超时：图像、结果或序列完成通知缺失")
        requireIdle()
        return Frame(submittedNs, matched)
    }

    companion object {
        suspend fun capture(
            context: Context,
            cameraId: String,
            stream: StreamCandidate,
            request: TrialRequest,
            block: suspend (nextFrame: suspend () -> Frame) -> Unit,
        ) {
            val thread = HandlerThread("diagnostic-capture").apply { start() }
            val callbackHandler = Handler(thread.looper)
            val mainHandler = Handler(Looper.getMainLooper())
            var reader: ImageReader? = null
            var device: CameraDevice? = null
            var session: CameraCaptureSession? = null
            try {
                val imageReader = ImageReader.newInstance(
                    stream.size.widthPx, stream.size.heightPx, ImageFormat.YUV_420_888, 2,
                )
                reader = imageReader
                val camera = CameraDiagnosticCapture(callbackHandler, imageReader)
                imageReader.setOnImageAvailableListener({ camera.drainImages() }, callbackHandler)

                val manager = checkNotNull(context.getSystemService(CameraManager::class.java))
                val opened = withTimeoutOrNull(DiagnosticCaptureRecipe.TIMEOUT_MS) {
                    manager.openCameraCompat(cameraId, mainHandler) { camera.fail(it) }
                } ?: error("打开相机超时")
                device = opened
                val configured = withTimeoutOrNull(DiagnosticCaptureRecipe.TIMEOUT_MS) {
                    opened.createSessionCompat(imageReader.surface, mainHandler) { camera.fail("相机会话意外关闭") }
                } ?: error("配置相机会话超时")
                session = configured
                val builder = opened.createYuvRequest(imageReader.surface, stream, request)
                block { camera.nextFrame(configured, builder) }
                camera.requireIdle()
            } finally {
                runCatching { reader?.setOnImageAvailableListener(null, null) }
                runCatching { session?.close() }
                runCatching { device?.close() }
                runCatching { reader?.close() }
                thread.quitSafely()
            }
        }
    }
}