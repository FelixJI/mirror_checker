package org.mirrorchecker.app

import android.Manifest
import android.content.pm.PackageManager
import android.view.ViewTreeObserver
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import org.mirrorchecker.probe.CapturePixels
import org.mirrorchecker.probe.QuickCheck
import org.mirrorchecker.probe.QuickMode
import org.mirrorchecker.probe.QuickResult
import org.mirrorchecker.probe.QuickTarget

private sealed interface CheckPage {
    class Home : CheckPage
    class Prepare(val note: String) : CheckPage
    sealed interface Measuring : CheckPage { val rotation: Int }
    class Countdown(override val rotation: Int) : Measuring
    class Capture(val selection: CaptureSelection, override val rotation: Int) : Measuring
    class Result(val reading: QuickResult.Reading) : CheckPage
    class ChoosePlace(val result: Result) : CheckPage
    class Comparison(val pending: Result? = null) : CheckPage
    class Retry(val advice: String) : CheckPage
    data object Demo : CheckPage
}

private val CheckColors = lightColorScheme(
    primary = Color(0xFF006B5D),
    secondaryContainer = Color(0xFFC1F1DF),
    onSecondaryContainer = Color(0xFF004F42),
    background = Color(0xFFF5F8F5),
    onBackground = Color(0xFF112D2B),
    onSurfaceVariant = Color(0xFF465E5A),
    outline = Color(0xFF91ABA5),
)

@Composable
internal fun QuickCheckScreen(
    activity: MainActivity,
    mode: QuickMode,
    onModeChange: (QuickMode) -> Unit,
    onTools: () -> Unit,
) {
    val comparison = activity.quickComparison
    val round = comparison.round
    // 只在本次界面保留未确认的测量和选择，重建后回到首页。
    var page by remember { mutableStateOf<CheckPage>(CheckPage.Home()) }
    var lensX by remember { mutableStateOf(0.5f) }
    var prompt by remember { mutableStateOf<String?>(null) }
    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (page is CheckPage.Home) {
            if (granted) {
                page = CheckPage.Prepare("已授权。如有全屏提示，请先确认。")
            } else {
                prompt = "未获相机权限。可先试模拟示例，或在系统设置中允许使用相机。"
            }
        }
    }
    fun home() {
        prompt = null
        page = CheckPage.Home()
    }
    fun authorized() = ContextCompat.checkSelfPermission(activity, Manifest.permission.CAMERA) ==
        PackageManager.PERMISSION_GRANTED

    val current = page
    fun start() {
        // 旧页面的点击不能在失焦、取消或返回相同入口后重新启动倒计时。
        if (page !== current || !activity.hasWindowFocus() ||
            !activity.lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)
        ) return
        prompt = null
        if (authorized()) {
            val rotation = activity.window.decorView.display?.rotation ?: return
            page = CheckPage.Countdown(rotation)
        } else {
            if (current !is CheckPage.Home) home()
            permission.launch(Manifest.permission.CAMERA)
        }
    }

    // 从点击开始到完成始终由同一个观察器守住交接窗口，包括 Surface 还未就绪的那一帧。
    DisposableEffect(activity) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_PAUSE) {
                when (page) {
                    is CheckPage.Measuring ->
                        page = CheckPage.Retry("应用离开前台，本次快检已中止。请重新开始。")
                    is CheckPage.Result, is CheckPage.ChoosePlace, is CheckPage.Comparison -> home()
                    else -> Unit
                }
            }
        }
        activity.lifecycle.addObserver(observer)
        // 首次全屏的系统教学可能只短暂接管焦点，不能靠倒计时每秒一次的检查。
        val decor = activity.window.decorView
        val tree = decor.viewTreeObserver
        val focus = ViewTreeObserver.OnWindowFocusChangeListener { focused ->
            if (!focused) {
                when (page) {
                    is CheckPage.Countdown ->
                        page = CheckPage.Prepare("倒计时已停止。请先处理屏幕提示，准备好后重新开始。")
                    is CheckPage.Capture ->
                        page = CheckPage.Retry("快检已中止。如有系统提示，请先确认，再手动重试。")
                    else -> Unit
                }
            }
        }
        tree.addOnWindowFocusChangeListener(focus)
        onDispose {
            activity.lifecycle.removeObserver(observer)
            val active = if (tree.isAlive) tree else decor.viewTreeObserver
            active.removeOnWindowFocusChangeListener(focus)
        }
    }

    // 180° 转屏可能既不改变宽高也不失焦。倒计时和拍摄共用观察器，转回原方向也不续拍。
    if (current is CheckPage.Measuring) {
        DisposableEffect(activity) {
            val decor = activity.window.decorView
            val stop = DisplayProbe.observe(activity) {
                val active = page
                if (active is CheckPage.Measuring && decor.display?.rotation != active.rotation) {
                    page = CheckPage.Retry("屏幕方向发生变化，快检已中止。请把前摄转回上方后重新对准。")
                }
            }
            onDispose { stop() }
        }
    }
    if (current is CheckPage.Capture) {
        FullscreenAcquisition(activity, current.selection, "正在快检，点按屏幕取消。", capture = {
            check(page === current) { "本次快检已中止。" }
            measureReflection(activity, current.selection, mode)
        }) { result, error ->
            if (page !== current) return@FullscreenAcquisition
            page = when (result) {
                is QuickResult.Reading -> CheckPage.Result(result)
                is QuickResult.Retry -> CheckPage.Retry(result.advice)
                null -> CheckPage.Retry(error ?: "本次没有完成，请重新摆好手机。")
            }
        }
        return
    }

    fun back() {
        // 系统返回回调可跨重组保留，处理时读取实际页面，不捕获注册时的快照。
        when (val shown = page) {
            is CheckPage.ChoosePlace -> page = shown.result
            is CheckPage.Comparison -> page = shown.pending ?: CheckPage.Home()
            is CheckPage.Capture, is CheckPage.Home -> Unit
            else -> home()
        }
    }
    BackHandler(enabled = current !is CheckPage.Home, onBack = ::back)
    MaterialTheme(colorScheme = CheckColors) {
        if (current is CheckPage.Prepare || current is CheckPage.Countdown) {
            val move: ((Float) -> Unit)? = if (current is CheckPage.Prepare) {
                { if (page === current) lensX = it }
            } else null
            QuickAimGuide(activity, mode, lensX, move) { hasAim ->
                if (current is CheckPage.Prepare) {
                    Row(
                        Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        CheckHeading("全屏试摆")
                        TextButton(onClick = ::home) { Text("返回") }
                    }
                    CheckNote(current.note)
                    Text("${mode.label} · ${mode.distance}", fontWeight = FontWeight.Bold)
                    if (hasAim) LensAdjustment(mode)
                    CheckButton(if (authorized()) "开始快检" else "申请相机权限", ::start)
                } else if (current is CheckPage.Countdown) {
                    Countdown(activity, mode, current.rotation, onCancel = ::home) { if (page === current) page = it }
                }
            }
            return@MaterialTheme
        }
        Box(
            Modifier.fillMaxSize().background(CheckColors.background).safeDrawingPadding(),
            contentAlignment = Alignment.TopCenter,
        ) {
            key(current) {
                Column(
                    Modifier.widthIn(max = 540.dp).fillMaxWidth().verticalScroll(rememberScrollState())
                        .padding(horizontal = 22.dp, vertical = 16.dp),
                    verticalArrangement = Arrangement.spacedBy(14.dp),
                ) {
                    when (current) {
                        is CheckPage.Home -> {
                            QuickGuide(mode, { if (page === current) onModeChange(it) }, onTools) {
                                if (page === current) page = CheckPage.Prepare("试摆不使用相机。如有全屏提示，请先确认。")
                            }
                            prompt?.let { Text(it, color = CheckColors.primary, fontWeight = FontWeight.Bold) }
                            CheckButton("开始快检", ::start)
                            OutlinedButton(
                                onClick = { page = CheckPage.Comparison() },
                                modifier = Modifier.fillMaxWidth(),
                            ) { Text("本轮对照 · ${round.entries(mode).size} 条") }
                            OutlinedButton(
                                onClick = { page = CheckPage.Demo },
                                modifier = Modifier.fillMaxWidth(),
                            ) { Text("试试模拟示例") }
                            CheckNote("全程离线，快检照片只在内存中处理。无需拍人，模拟示例也无需相机。")
                        }
                        is CheckPage.Result -> {
                            CheckHeading("本次快检 · ${mode.label}")
                            ReadingPanel(current.reading)
                            if (mode == QuickMode.STANDARD && current.reading.direction == QuickResult.Direction.SIMILAR) {
                                CheckNote("近处相近，远处可能不同。大镜可先记下读数，再回首页选「远距」，距镜约 60 厘米复测同一处。")
                            } else {
                                CheckNote("对照前先记下这次读数。复测时对准同一位置，保持角度和距离。")
                            }
                            CheckButton("再测一次", ::start)
                            val full = round.isFull(mode)
                            OutlinedButton(
                                onClick = {
                                    if (page === current) {
                                        page = if (full) CheckPage.Comparison(current) else CheckPage.ChoosePlace(current)
                                    }
                                },
                                modifier = Modifier.fillMaxWidth(),
                            ) { Text(if (full) "本轮已满 · 管理记录" else "记录这次读数") }
                        }
                        is CheckPage.ChoosePlace -> {
                            PlacePicker(mode, current.result.reading, onCancel = ::back) { place ->
                                // 同一张结果页只消费一次。连点和已退出页面的回调不能重复添加。
                                if (page !== current) return@PlacePicker
                                val next = comparison.round.add(mode, place, current.result.reading)
                                if (next == null) {
                                    page = CheckPage.Comparison(current.result)
                                } else {
                                    comparison.round = next
                                    page = CheckPage.Comparison()
                                }
                            }
                        }
                        is CheckPage.Comparison -> {
                            ComparisonPanel(
                                mode, round, pending = current.pending != null,
                                onContinue = if (current.pending == null) ::start else ::back,
                                onChange = { if (page === current && comparison.round === round) comparison.round = it },
                            )
                            TextButton(onClick = ::home, modifier = Modifier.fillMaxWidth()) { Text("返回首页") }
                        }
                        is CheckPage.Retry -> {
                            CheckHeading("这次没有读数")
                            Text(current.advice, style = MaterialTheme.typography.titleMedium)
                            CheckNote("${mode.label} · ${mode.distance}")
                            Text(mode.aim)
                            CheckNote(
                                when (mode) {
                                    QuickMode.STANDARD -> "保持手机与镜面平行。照不全时，返回首页换小镜点阵。"
                                    QuickMode.SMALL_MIRROR -> "先摆正，再平移对准。若已照全但点太小，在能对焦的范围内稍微靠近。"
                                    QuickMode.FAR -> "保持手机与镜面平行。照不全或仍看不清时，回首页换标准点阵，距镜 25–40 厘米再试。"
                                },
                            )
                            CheckButton("重新快检", ::start)
                        }
                        CheckPage.Demo -> QuickDemo()
                        is CheckPage.Prepare, is CheckPage.Measuring -> Unit
                    }
                    if (current is CheckPage.Result || current is CheckPage.Retry || current == CheckPage.Demo) {
                        TextButton(onClick = ::home, modifier = Modifier.fillMaxWidth()) { Text("返回首页") }
                    }
                }
            }
        }
    }
}

@Composable
internal fun CheckButton(label: String, onClick: () -> Unit) {
    Button(onClick, modifier = Modifier.fillMaxWidth().heightIn(min = 54.dp)) {
        Text(label, style = MaterialTheme.typography.titleMedium)
    }
}

@Composable
private fun Countdown(
    activity: MainActivity,
    mode: QuickMode,
    rotation: Int,
    onCancel: () -> Unit,
    advance: (CheckPage) -> Unit,
) {
    var seconds by remember { mutableIntStateOf(4) }
    fun cancel() {
        advance(CheckPage.Retry("倒计时已中止。请回到应用后重新开始。"))
    }
    LaunchedEffect(activity) {
        try {
            val selection = withContext(Dispatchers.IO) {
                CaptureSelection.load(activity).firstOrNull { it.stream.size.area <= 1920L * 1080 }
            }
            if (selection == null) {
                advance(CheckPage.Retry("未找到可用的前置相机。请检查系统相机权限，或换一部支持前摄的手机。"))
                return@LaunchedEffect
            }
            repeat(4) {
                if (activity.isInMultiWindowMode) {
                    advance(CheckPage.Retry("请退出分屏，用全屏打开快检。"))
                    return@LaunchedEffect
                }
                if (!activity.hasWindowFocus() ||
                    !activity.lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)
                ) {
                    cancel()
                    return@LaunchedEffect
                }
                delay(1000)
                seconds--
            }
            if (activity.hasWindowFocus() && activity.lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)) {
                advance(CheckPage.Capture(selection, rotation))
            } else {
                cancel()
            }
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            advance(CheckPage.Retry("无法读取前摄。请关闭其他相机应用，检查权限后重试。"))
        }
    }
    Row(
        Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(seconds.toString(), style = MaterialTheme.typography.displayLarge, color = CheckColors.primary)
        OutlinedButton(onClick = onCancel) { Text("取消") }
    }
    CheckHeading("把屏幕转向镜子")
    Text("${mode.label} · ${mode.distance}", fontWeight = FontWeight.Bold)
    Text(mode.aim)
    Text("保持手机与镜面平行，握稳。点阵会亮起两次，等画面恢复再移动。")
    CheckNote("拍摄时点按屏幕或按返回键可取消。")
}

private suspend fun CaptureDisplay.measureReflection(
    activity: MainActivity,
    selection: CaptureSelection,
    mode: QuickMode,
): QuickResult {
    // 拍摄前核对竖屏和遮挡。四帧共用同一份布局，每次曝光前后仍校验实际窗口。
    val grid = QuickTarget.forDisplay(display, mode)
    val frames = ArrayList<CapturePixels>(4)
    CameraDiagnosticCapture.capture(activity, selection.camera.cameraId, selection.stream, request) { next ->
        repeat(4) { index ->
            val id = "quick_$index"
            val (_, captured) = expose(id, next) { it.showQuickTarget(display, grid, id, index) }
            val pixels = captured.data.pixels
            // 只有 REALTIME 与提交时使用同一时钟。图像与元数据已在 CameraDiagnosticCapture 配对。
            if (selection.camera.timestampSource == "REALTIME") {
                check(pixels.timestampNs >= captured.submittedNs) { "曝光时间早于本次请求，请重新快检。" }
            }
            check(pixels.width == selection.stream.size.widthPx && pixels.height == selection.stream.size.heightPx) {
                "前摄画幅发生变化，请关闭其他相机应用后重试。"
            }
            frames.add(pixels)
        }
    }
    verifySurface()
    val result = withContext(Dispatchers.Default) {
        QuickCheck.analyze(frames[0], frames[1], frames[2], frames[3])
    }
    verifySurface()
    return result
}
