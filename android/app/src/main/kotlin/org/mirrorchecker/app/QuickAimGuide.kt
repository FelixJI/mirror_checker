package org.mirrorchecker.app

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Slider
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.layout.positionInWindow
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import org.mirrorchecker.probe.DisplaySnapshot
import org.mirrorchecker.probe.QuickAim
import org.mirrorchecker.probe.QuickMode

/** 试摆和倒计时共用全屏窗口。这里只切换系统栏，不开相机、不改亮度或常亮策略。 */
@Composable
internal fun QuickAimGuide(
    activity: MainActivity,
    mode: QuickMode,
    lensX: Float,
    onMove: ((Float) -> Unit)?,
    content: @Composable (hasAim: Boolean) -> Unit,
) {
    var display by remember { mutableStateOf<DisplaySnapshot?>(null) }
    var viewport by remember { mutableStateOf<IntSize?>(null) }
    val window = activity.window
    DisposableEffect(window) {
        val bars = WindowCompat.getInsetsController(window, window.decorView)
        bars.hide(WindowInsetsCompat.Type.systemBars())
        val stop = DisplayProbe.observe(activity) {
            display = DisplayProbe.current(activity)?.takeUnless { it.multiWindow }?.surface
        }
        onDispose {
            stop()
            activity.restoreCaptureBars()
        }
    }

    // 窗口原点或尺寸不符时不把裁剪过的画布当作实际屏幕。曝光仍独立复核 Surface。
    val aim = remember(display, viewport, mode, lensX) {
        val frame = display
        if (frame == null || viewport != IntSize(frame.surfaceWidthPx, frame.surfaceHeightPx)) null
        else try {
            QuickAim.forDisplay(frame, mode, lensX)
        } catch (_: IllegalArgumentException) {
            null
        }
    }
    Column(
        modifier = Modifier.fillMaxSize().background(Color(0xFF103D3A)).onGloballyPositioned { coordinates ->
            viewport = coordinates.size.takeIf { coordinates.positionInWindow() == Offset.Zero }
        },
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        if (aim != null) AimMarks(mode, aim)
        val insets = WindowInsets.safeDrawing
        val edges = if (aim == null) insets else insets.only(WindowInsetsSides.Horizontal + WindowInsetsSides.Bottom)
        Column(
            Modifier.fillMaxWidth().weight(1f)
                .background(MaterialTheme.colorScheme.background, RoundedCornerShape(topStart = 24.dp, topEnd = 24.dp))
                .windowInsetsPadding(edges).padding(horizontal = 20.dp, vertical = 12.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            val width = Modifier.widthIn(max = 540.dp).fillMaxWidth()
            if (aim != null && onMove != null) {
                Slider(
                    value = lensX,
                    onValueChange = onMove,
                    modifier = width.semantics { contentDescription = "顶部前摄横向位置" },
                )
            }
            // 滑块始终紧邻示意图。进入倒计时后重新从数字和取消按钮开始显示。
            key(onMove == null) {
                Column(
                    width.verticalScroll(rememberScrollState()),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    if (aim == null) {
                        CheckNote(
                            if (display?.naturalOrientation == "landscape") {
                                "无法显示对准标记。请按实际前摄与点阵中心的中点手动对准。"
                            } else {
                                "无法显示对准标记。请转回正向竖屏，前摄在上，退出分屏并避开遮挡。"
                            },
                        )
                    }
                    content(aim != null)
                }
            }
        }
    }
}

@Composable
internal fun LensAdjustment(mode: QuickMode) {
    Text("${mode.label} · ${mode.distance}", fontWeight = FontWeight.Bold)
    Text("拖动滑块，让白线对齐顶部前摄。把金环对准" +
        if (mode == QuickMode.SMALL_MIRROR) "小镜中央。" else "想检查的位置。")
    CheckNote("前摄高度为估计值。滑块只调示意，点阵不动。")
}

@Composable
private fun AimMarks(mode: QuickMode, aim: QuickAim) {
    val gold = Color(0xFFFFD58C)
    val mint = Color(0xFF8FF2CB)
    val height = if (mode == QuickMode.STANDARD) 0.55f else 0.45f
    Canvas(Modifier.fillMaxWidth().fillMaxHeight(height)) {
        val lens = Offset(aim.lensXPx, aim.lensYPx)
        val target = Offset(aim.targetXPx, aim.targetYPx)
        val middle = Offset(aim.aimXPx, aim.aimYPx)
        val r = minOf(24.dp.toPx(), (middle.y - lens.y) * 0.46f)
        val thin = 1.5.dp.toPx()
        drawLine(Color(0xFF669A92), lens, target, thin)
        drawLine(Color.White, lens.copy(y = 0f), lens.copy(y = lens.y + 10.dp.toPx()), 4.dp.toPx())
        drawCircle(mint, 6.dp.toPx(), target, style = Stroke(thin))
        drawCircle(mint, 2.dp.toPx(), target)
        for (side in listOf(-1, 1)) {
            val edge = if (side < 0) 0f else size.width
            drawLine(gold, Offset(edge, middle.y), Offset(edge - side * 20.dp.toPx(), middle.y), 3.dp.toPx())
            drawLine(gold, middle.copy(x = middle.x + side * r), middle.copy(x = middle.x + side * r * 1.5f), thin)
        }
        drawCircle(Color(0xFF103D3A), r, middle)
        drawCircle(gold, r, middle, style = Stroke(3.dp.toPx()))
        drawCircle(gold, 4.dp.toPx(), middle)
    }
}
