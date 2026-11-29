package org.mirrorchecker.app

import android.app.Activity
import android.content.Context
import android.hardware.display.DisplayManager
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.ViewTreeObserver
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import org.mirrorchecker.probe.DisplaySnapshot
import org.mirrorchecker.probe.RectPx

/** 采集诊断窗口的显示尺寸、方向和已知遮挡。 */
object DisplayProbe {
    data class WindowState(val displayId: Int, val multiWindow: Boolean, val surface: DisplaySnapshot) {
        fun hasSameGeometry(other: WindowState): Boolean =
            displayId == other.displayId && multiWindow == other.multiWindow &&
                surface.surfaceFingerprintJson() == other.surface.surfaceFingerprintJson()
    }

    fun current(activity: Activity): WindowState? {
        val view = activity.window.decorView
        val display = view.display ?: return null
        val width = view.width
        val height = view.height
        if (width <= 0 || height <= 0) return null
        val rotationDeg = display.rotation * 90

        // 分屏窗口的宽高比不能用于推断屏幕自然方向。
        val mode = display.mode
        val naturalOrientation = if (mode.physicalWidth > mode.physicalHeight) "landscape" else "portrait"

        val insets = ViewCompat.getRootWindowInsets(view)
        val occlusions = buildList {
            insets?.displayCutout?.boundingRects?.forEach { add(RectPx(it.left, it.top, it.width(), it.height())) }
            insets?.getInsets(WindowInsetsCompat.Type.systemBars())?.let { bars ->
                if (bars.left > 0) add(RectPx(0, 0, bars.left, height))
                if (bars.top > 0) add(RectPx(0, 0, width, bars.top))
                if (bars.right > 0) add(RectPx(width - bars.right, 0, bars.right, height))
                if (bars.bottom > 0) add(RectPx(0, height - bars.bottom, width, bars.bottom))
            }
        }
        return WindowState(
            displayId = display.displayId,
            multiWindow = activity.isInMultiWindowMode,
            surface = DisplaySnapshot(
                surfaceWidthPx = width,
                surfaceHeightPx = height,
                rotationDeg = rotationDeg,
                naturalOrientation = naturalOrientation,
                refreshRateHz = display.refreshRate.toDouble(),
                occlusionsPx = occlusions,
            ),
        )
    }

    fun withBrightness(context: Context, surface: DisplaySnapshot): DisplaySnapshot {
        val brightnessMode = runCatching {
            when (Settings.System.getInt(context.contentResolver, Settings.System.SCREEN_BRIGHTNESS_MODE)) {
                Settings.System.SCREEN_BRIGHTNESS_MODE_AUTOMATIC -> "automatic"
                else -> "manual"
            }
        }.getOrNull()
        val brightnessValue = runCatching {
            val raw = Settings.System.getFloat(context.contentResolver, Settings.System.SCREEN_BRIGHTNESS)
            (raw / 255.0).coerceIn(0.0, 1.0)
        }.getOrNull()

        return surface.copy(brightnessMode = brightnessMode, brightnessValue = brightnessValue)
    }

    fun observe(activity: Activity, onChange: () -> Unit): () -> Unit {
        val view = activity.window.decorView
        val observer = view.viewTreeObserver
        val preDraw = ViewTreeObserver.OnPreDrawListener {
            onChange()
            true
        }
        observer.addOnPreDrawListener(preDraw)
        // 180° 旋转可能没有尺寸变化，也可能不触发布局。
        val manager = activity.getSystemService(DisplayManager::class.java)
        val displayListener = object : DisplayManager.DisplayListener {
            override fun onDisplayAdded(id: Int) = Unit
            override fun onDisplayRemoved(id: Int) = onChange()
            override fun onDisplayChanged(id: Int) {
                if (view.display?.displayId == id) onChange()
            }
        }
        manager?.registerDisplayListener(displayListener, Handler(Looper.getMainLooper()))
        return {
            manager?.unregisterDisplayListener(displayListener)
            val currentObserver = if (observer.isAlive) observer else view.viewTreeObserver
            currentObserver.removeOnPreDrawListener(preDraw)
        }
    }
}
