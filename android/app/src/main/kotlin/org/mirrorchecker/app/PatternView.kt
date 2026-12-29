package org.mirrorchecker.app

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.os.SystemClock
import android.view.SurfaceHolder
import android.view.SurfaceView
import org.mirrorchecker.probe.DiagnosticPattern
import org.mirrorchecker.probe.DisplaySnapshot
import org.mirrorchecker.probe.PatternRenderer
import org.mirrorchecker.probe.QuickTarget

/**
 * 像素确定的全屏图案渲染（PR-03 验收：渲染坐标与参考图一致）。
 *
 * 渲染规则：Surface 尺寸变化时用 :probe 的 [PatternRenderer] 重新生成整幅亮度，
 * 逐字节转 ARGB 后 1:1 写入位图，drawBitmap 传 null Paint（无滤波）且不做缩放。
 * 不在此处做任何旋转/镜像——图案定义就是当前 Surface 像素坐标（§3.3）。
 */
class PatternView(context: Context) : SurfaceView(context), SurfaceHolder.Callback {

    var pattern: DiagnosticPattern = DiagnosticPattern.builtIn().first()
        set(value) {
            field = value
            renderIfReady()
        }

    /** 最近一次实际渲染的 Surface 尺寸与图案，用于核对渲染状态。 */
    var lastRenderedWidthPx: Int = 0
        private set
    var lastRenderedHeightPx: Int = 0
        private set
    var lastRenderedPatternId: String = ""
        private set

    var lastPostedElapsedRealtimeNs: Long = 0
        private set
    var surfaceGeneration: Int = 0
        private set
    var onSurfaceChanged: () -> Unit = {}

    init {
        holder.addCallback(this)
    }

    override fun surfaceCreated(holder: SurfaceHolder) = Unit

    override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {
        surfaceGeneration++
        onSurfaceChanged()
        render(width, height)
    }

    override fun surfaceDestroyed(holder: SurfaceHolder) {
        surfaceGeneration++
        lastRenderedWidthPx = 0
        lastRenderedHeightPx = 0
        lastPostedElapsedRealtimeNs = 0
        onSurfaceChanged()
    }

    private fun renderIfReady() {
        val (width, height) = holder.surfaceFrame.let { it.width() to it.height() }
        if (width > 0 && height > 0) render(width, height)
    }

    private fun render(width: Int, height: Int) {
        lastPostedElapsedRealtimeNs = 0
        if (!holder.surface.isValid) return
        val luminance = PatternRenderer.renderRowMajor(pattern, width, height)
        val pixels = IntArray(luminance.size) { index ->
            val v = luminance[index].toInt() and 0xFF
            Color.rgb(v, v, v)
        }
        val bitmap = Bitmap.createBitmap(pixels, width, height, Bitmap.Config.ARGB_8888).apply {
            density = Bitmap.DENSITY_NONE
        }
        post(width, height, pattern.patternId) { it.drawBitmap(bitmap, 0f, 0f, null) }
    }

    /** 两次亮屏交换中间与两侧的验证点，诊断与标定配方保持独立。 */
    internal fun showQuickTarget(display: DisplaySnapshot, grid: QuickTarget, id: String, index: Int) {
        val width = display.surfaceWidthPx
        val height = display.surfaceHeightPx
        check(holder.surfaceFrame.width() == width && holder.surfaceFrame.height() == height) {
            "屏幕尺寸变化，请重新开始。"
        }
        val white = Paint().apply { color = Color.WHITE }
        post(width, height, id) { canvas ->
            canvas.drawColor(Color.BLACK)
            if (index % 2 == 1) grid.forEachDot(centerOn = index == 3) { x, y ->
                canvas.drawCircle(x + 0.5f, y + 0.5f, grid.radiusPx.toFloat(), white)
            }
        }
    }

    private inline fun post(width: Int, height: Int, id: String, draw: (Canvas) -> Unit) {
        lastPostedElapsedRealtimeNs = 0
        val canvas = holder.lockCanvas() ?: return
        try {
            if (canvas.width != width || canvas.height != height) return
            draw(canvas)
        } finally {
            holder.unlockCanvasAndPost(canvas)
        }
        lastRenderedWidthPx = width
        lastRenderedHeightPx = height
        lastRenderedPatternId = id
        lastPostedElapsedRealtimeNs = SystemClock.elapsedRealtimeNanos()
    }
}
