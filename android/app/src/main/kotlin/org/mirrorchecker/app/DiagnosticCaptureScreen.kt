package org.mirrorchecker.app

import android.Manifest
import android.content.pm.PackageManager
import android.hardware.camera2.CameraManager
import android.os.Build
import android.os.SystemClock
import android.view.ViewTreeObserver
import android.view.WindowManager
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.job
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.mirrorchecker.probe.CameraSnapshot
import org.mirrorchecker.probe.CalibrationProfile
import org.mirrorchecker.probe.CaptureNotes
import org.mirrorchecker.probe.ControlClassifier
import org.mirrorchecker.probe.DiagnosticCaptureRecipe
import org.mirrorchecker.probe.DiagnosticSessionStore
import org.mirrorchecker.probe.DisplaySnapshot
import org.mirrorchecker.probe.ProbeReport
import org.mirrorchecker.probe.SessionRecipe
import org.mirrorchecker.probe.StreamCandidate
import org.mirrorchecker.probe.StreamPlanner
import org.mirrorchecker.probe.TrialRequest
import org.mirrorchecker.probe.finishAbortedCapture

/** 前置相机与本配方首选流的配对；诊断采集与标定采集共用同一选择口径。 */
internal data class CaptureSelection(val camera: CameraSnapshot, val stream: StreamCandidate) {
    companion object {
        /** 枚举前置 YUV 相机并按既有策略选择流；无相机权限或读取失败时抛出异常。 */
        fun load(activity: android.app.Activity): List<CaptureSelection> {
            val manager = checkNotNull(activity.getSystemService(CameraManager::class.java))
            return AndroidCameraMapper.enumerate(manager).mapNotNull { camera ->
                if (camera.facing != "front" || camera.fpsRanges.isEmpty()) return@mapNotNull null
                val options = StreamPlanner.candidates(camera.yuvSizes, camera.fpsRanges)
                val stream = options.firstOrNull { it.size.area <= 1920L * 1080 } ?: options.lastOrNull()
                stream?.let { CaptureSelection(camera, it) }
            }
        }
    }
}

internal fun deviceIdentity(): Pair<String, String> = ProbeReport.deriveDeviceId(Build.FINGERPRINT) to Build.MODEL

internal fun platformJson() = buildJsonObject {
    put("version_release", Build.VERSION.RELEASE)
    put("sdk_int", Build.VERSION.SDK_INT)
}

@Composable
fun DiagnosticCaptureScreen(activity: MainActivity, onExit: () -> Unit) {
    val store = activity.diagnosticSessions
    var granted by remember {
        mutableStateOf(ContextCompat.checkSelfPermission(activity, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
    }
    var cameras by remember { mutableStateOf<List<CaptureSelection>>(emptyList()) }
    val history = rememberSessionHistory(activity)
    var selection by remember { mutableStateOf<CaptureSelection?>(null) }
    var message by remember { mutableStateOf<String?>(null) }

    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) {
        granted = it
        if (!it) message = "未授予相机权限，已完成组仍可导出。"
    }
    LaunchedEffect(granted) {
        if (granted) {
            try {
                cameras = withContext(Dispatchers.IO) { CaptureSelection.load(activity) }
                if (cameras.isEmpty()) message = "未找到可用于本配方的前置 YUV 相机。"
            } catch (error: CancellationException) {
                throw error
            } catch (error: Exception) {
                message = "读取相机失败：${error.message}"
            }
        }
    }

    val active = selection
    if (active != null) {
        FullscreenCapture(activity, store, active) { result, status ->
            if (result != null) history.refresh()
            message = status
            selection = null
        }
        return
    }

    BackHandler { if (!history.busy) onExit() }
    LazyColumn(
        modifier = Modifier.fillMaxSize().padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            Text("离线诊断采集", style = MaterialTheme.typography.titleLarge)
            Text("未标定 · 仅保存原始数据。固定设备后选择前摄开始。采集时按返回键或点按屏幕可取消。")
            OutlinedButton(onClick = onExit, enabled = !history.busy) { Text("返回探测") }
        }
        message?.let { item { Text(it) } }
        if (!granted) {
            item { Button(onClick = { permission.launch(Manifest.permission.CAMERA) }) { Text("授予相机权限") } }
        } else {
            items(cameras, key = { it.camera.cameraId }) { camera ->
                Button(
                    onClick = { selection = camera },
                    enabled = !history.busy,
                ) {
                    Text("前摄 ${camera.camera.cameraId} · ${camera.stream.size.widthPx} × ${camera.stream.size.heightPx} · 开始采集")
                }
            }
        }
        sessionHistory(history)
    }
}

@Composable
internal fun FullscreenCapture(
    activity: MainActivity,
    store: DiagnosticSessionStore,
    selection: CaptureSelection,
    calibration: CalibrationProfile? = null,
    notes: CaptureNotes = CaptureNotes(),
    recipe: SessionRecipe = DiagnosticCaptureRecipe,
    sameDeviceConfirmed: Boolean = false,
    onFinish: (DiagnosticSessionStore.Completed?, String) -> Unit,
) {
    FullscreenAcquisition(activity, selection, "诊断采集中。点按取消。", capture = {
        var attempt: DiagnosticSessionStore.Attempt? = null
        try {
            val (deviceId, model) = deviceIdentity()
            withContext(Dispatchers.IO) {
                attempt = store.begin(
                    deviceId,
                    model,
                    selection.camera,
                    selection.stream,
                    request,
                    display,
                    platformJson(),
                    calibration,
                    notes,
                    recipe,
                    sameDeviceConfirmed,
                    Build.FINGERPRINT,
                )
            }
            val pending = checkNotNull(attempt)
            CameraDiagnosticCapture.capture(activity, selection.camera.cameraId, selection.stream, request) { nextFrame ->
                for (pattern in recipe.patterns) {
                    val (postedNs, captured) = expose(pattern.patternId, nextFrame) { it.pattern = pattern }
                    withContext(Dispatchers.IO) { pending.append(pattern, postedNs, captured.submittedNs, captured.data) }
                }
                withContext(Dispatchers.IO) { pending.prepare() }
            }
            verifySurface()
            pending.publish()
        } catch (error: Throwable) {
            // 包括 IO 切回主线程时收到的取消，必须先清理此次尝试，不能丢失原有组。
            finishAbortedCapture(attempt) {}
            throw error
        }
    }) { result, failure ->
        val label = if (recipe === DiagnosticCaptureRecipe) "诊断数据" else "标定数据"
        val status = failure ?: ("采集完成，已保存 ${recipe.patterns.size} 帧$label。" +
            (result?.bindingNote?.let { " $it" } ?: ""))
        onFinish(result, status)
    }
}

/** 每次只接受实际提交到同一 Surface 的图案；保留传感器原始方向和原始提交时间。 */
internal class CaptureDisplay(
    private val surface: PatternView,
    val display: DisplaySnapshot,
    val request: TrialRequest,
    val verifySurface: () -> Unit,
) {
    suspend fun expose(
        id: String,
        nextFrame: suspend () -> CameraDiagnosticCapture.Frame,
        draw: (PatternView) -> Unit,
    ): Pair<Long, CameraDiagnosticCapture.Frame> {
        verifySurface()
        draw(surface)
        val postedNs = surface.lastPostedElapsedRealtimeNs
        check(postedNs > 0 && surface.lastRenderedPatternId == id) { "无法提交图案 $id" }
        val deadlineNs = postedNs + DiagnosticCaptureRecipe.SETTLE_MS * 1_000_000
        while (true) {
            val remainingNs = deadlineNs - SystemClock.elapsedRealtimeNanos()
            if (remainingNs <= 0) break
            delay((remainingNs + 999_999) / 1_000_000)
        }
        fun verifyPattern() {
            verifySurface()
            check(postedNs == surface.lastPostedElapsedRealtimeNs && surface.lastRenderedPatternId == id) {
                "图案已变化，请重新采集。"
            }
        }
        verifyPattern()
        val captured = nextFrame()
        verifyPattern()
        return postedNs to captured
    }
}

/** 诊断、标定、手机快检共用前台与窗口保护。具体流程自行决定是否保存，不共享帧。 */
@Composable
internal fun <T : Any> FullscreenAcquisition(
    activity: MainActivity,
    selection: CaptureSelection,
    description: String,
    capture: suspend CaptureDisplay.() -> T,
    onFinish: (T?, String?) -> Unit,
) {
    var view by remember { mutableStateOf<PatternView?>(null) }
    var cancel by remember { mutableStateOf<(String) -> Unit>({ onFinish(null, it) }) }
    val window = activity.window

    DisposableEffect(window) {
        val wasKept = window.attributes.flags and WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON != 0
        val previousBrightness = window.attributes.screenBrightness
        val insets = WindowCompat.getInsetsController(window, window.decorView)
        val previousBehavior = insets.systemBarsBehavior
        insets.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_DEFAULT
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        window.attributes = window.attributes.apply { screenBrightness = DiagnosticCaptureRecipe.BRIGHTNESS }
        insets.hide(WindowInsetsCompat.Type.systemBars())
        onDispose {
            insets.show(WindowInsetsCompat.Type.systemBars())
            insets.systemBarsBehavior = previousBehavior
            window.attributes = window.attributes.apply { screenBrightness = previousBrightness }
            if (!wasKept) window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }

    BackHandler { cancel("已取消，本次采集未提交。") }
    AndroidView(
        modifier = Modifier.fillMaxSize(),
        factory = { context ->
            PatternView(context).apply {
                contentDescription = description
                setOnClickListener { cancel("已取消，本次采集未提交。") }
                view = this
            }
        },
    )
    val surface = view
    LaunchedEffect(surface) {
        if (surface == null) return@LaunchedEffect
        val job = currentCoroutineContext().job
        cancel = { job.cancel(CancellationException(it)) }
        var expected: DisplayProbe.WindowState? = null
        var surfaceGeneration = 0
        var result: T? = null
        var status: String? = null

        fun current(): DisplayProbe.WindowState? {
            val state = DisplayProbe.current(activity) ?: return null
            val insets = ViewCompat.getRootWindowInsets(window.decorView) ?: return null
            if (!activity.lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED) ||
                !activity.hasWindowFocus() || state.multiWindow || !surface.holder.surface.isValid ||
                insets.isVisible(WindowInsetsCompat.Type.statusBars()) ||
                insets.isVisible(WindowInsetsCompat.Type.navigationBars()) ||
                surface.lastRenderedWidthPx != state.surface.surfaceWidthPx ||
                surface.lastRenderedHeightPx != state.surface.surfaceHeightPx ||
                window.attributes.screenBrightness != DiagnosticCaptureRecipe.BRIGHTNESS
            ) return null
            return state
        }

        fun matches(): Boolean {
            val before = expected ?: return true
            val now = current() ?: return false
            return before.hasSameGeometry(now) && before.surface.refreshRateHz == now.surface.refreshRateHz &&
                surface.surfaceGeneration == surfaceGeneration
        }

        fun verifySurface() {
            job.ensureActive()
            check(matches()) { "显示方向、窗口或 Surface 已变化，请重新采集。" }
        }

        val onGeometryChanged = {
            if (!matches()) cancel("显示方向、窗口或 Surface 已变化，本次采集已中止。")
        }
        val stopObserving = DisplayProbe.observe(activity, onGeometryChanged)
        surface.onSurfaceChanged = onGeometryChanged
        val lifecycle = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_PAUSE) cancel("应用离开前台，本次采集已中止。")
        }
        activity.lifecycle.addObserver(lifecycle)
        val focusListener = ViewTreeObserver.OnWindowFocusChangeListener { focused ->
            if (!focused) cancel("采集窗口失去焦点，本次采集已中止。")
        }
        val tree = window.decorView.viewTreeObserver
        tree.addOnWindowFocusChangeListener(focusListener)

        try {
            check(!activity.isInMultiWindowMode) { "请退出分屏后开始全屏采集。" }
            val ready = withTimeoutOrNull(DiagnosticCaptureRecipe.TIMEOUT_MS) {
                var previous: DisplayProbe.WindowState? = null
                var previousGeneration = 0
                var unchangedSinceMs = SystemClock.elapsedRealtime()
                while (true) {
                    val now = current()
                    val before = previous
                    if (now == null || before == null || !before.hasSameGeometry(now) ||
                        before.surface.refreshRateHz != now.surface.refreshRateHz ||
                        previousGeneration != surface.surfaceGeneration
                    ) {
                        unchangedSinceMs = SystemClock.elapsedRealtime()
                    } else if (SystemClock.elapsedRealtime() - unchangedSinceMs >= DiagnosticCaptureRecipe.STATION_SETTLE_MS) {
                        return@withTimeoutOrNull now
                    }
                    previous = now
                    previousGeneration = surface.surfaceGeneration
                    delay(25)
                }
                @Suppress("UNREACHABLE_CODE")
                null
            } ?: error("全屏 Surface 未就绪，请关闭遮挡后重试。")
            expected = ready
            surfaceGeneration = surface.surfaceGeneration

            val camera = selection.camera
            val configured = ControlClassifier.trialRequest(camera)
            // 本地诊断只发单帧请求，不能将未观察收敛的自动曝光标记为已锁定。
            val request = if (configured.mode == "manual") configured else TrialRequest("auto", null, null)
            val display = ready.surface.copy(
                brightnessMode = "window_override",
                brightnessValue = DiagnosticCaptureRecipe.BRIGHTNESS.toDouble(),
            )
            result = CaptureDisplay(surface, display, request, ::verifySurface).capture()
        } catch (cancelled: CancellationException) {
            status = cancelled.message ?: "已取消，本次采集未提交。"
        } catch (error: Exception) {
            status = "采集已中止：${error.message}"
        } finally {
            stopObserving()
            activity.lifecycle.removeObserver(lifecycle)
            val currentTree = if (tree.isAlive) tree else window.decorView.viewTreeObserver
            currentTree.removeOnWindowFocusChangeListener(focusListener)
            surface.onSurfaceChanged = {}
        }
        onFinish(result, status)
    }
}
