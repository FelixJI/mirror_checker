package org.mirrorchecker.app

import android.Manifest
import android.content.pm.PackageManager
import android.hardware.camera2.CameraManager
import android.net.Uri
import android.os.Build
import android.os.SystemClock
import android.provider.DocumentsContract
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
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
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
import kotlinx.coroutines.launch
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
    val scope = rememberCoroutineScope()
    val store = activity.diagnosticSessions
    var granted by remember {
        mutableStateOf(ContextCompat.checkSelfPermission(activity, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
    }
    var cameras by remember { mutableStateOf<List<CaptureSelection>>(emptyList()) }
    var completed by remember { mutableStateOf<List<DiagnosticSessionStore.Completed>>(emptyList()) }
    var selection by remember { mutableStateOf<CaptureSelection?>(null) }
    var message by remember { mutableStateOf<String?>(null) }
    var exportId by rememberSaveable { mutableStateOf<String?>(null) }
    var exporting by remember { mutableStateOf(false) }

    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) {
        granted = it
        if (!it) message = "未授予相机权限，已完成组仍可导出。"
    }
    val export = rememberLauncherForActivityResult(ActivityResultContracts.CreateDocument("application/zip")) { uri ->
        val id = exportId
        exportId = null
        if (uri != null && id != null) {
            exporting = true
            scope.launch {
                try {
                    withContext(Dispatchers.IO) {
                        val session = store.completed().single { it.id == id }
                        exportSession(activity, store, session, uri)
                    }
                    message = "会话 ZIP 已保存。"
                } catch (cancelled: CancellationException) {
                    throw cancelled
                } catch (error: Exception) {
                    message = "导出失败：${error.message}。可重试，设备上的完整会话仍可用。"
                } finally {
                    exporting = false
                }
            }
        }
    }

    LaunchedEffect(store) {
        try {
            completed = withContext(Dispatchers.IO) { store.completed() }
        } catch (error: CancellationException) {
            throw error
        } catch (error: Exception) {
            message = "读取本地会话失败：${error.message}"
        }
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
            if (result != null) completed = listOf(result) + completed.filterNot { it.id == result.id }
            message = status
            selection = null
        }
        return
    }

    BackHandler(enabled = !exporting, onBack = onExit)
    LazyColumn(
        modifier = Modifier.fillMaxSize().padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            Text("离线诊断采集", style = MaterialTheme.typography.titleLarge)
            Text("未标定 · 仅保存原始数据。固定设备后选择前摄开始。采集时按返回键或点按屏幕可取消。")
            OutlinedButton(onClick = onExit, enabled = !exporting) { Text("返回探测") }
        }
        message?.let { item { Text(it) } }
        if (!granted) {
            item { Button(onClick = { permission.launch(Manifest.permission.CAMERA) }) { Text("授予相机权限") } }
        } else {
            items(cameras, key = { it.camera.cameraId }) { camera ->
                Button(
                    onClick = { selection = camera },
                    enabled = !exporting && exportId == null,
                ) {
                    Text("前摄 ${camera.camera.cameraId} · ${camera.stream.size.widthPx} × ${camera.stream.size.heightPx} · 开始采集")
                }
            }
        }
        item { Text("已完成的本地采集", style = MaterialTheme.typography.titleMedium) }
        if (completed.isEmpty()) item { Text("暂无完成的采集组。") }
        items(completed, key = { it.id }) { session ->
            Text(session.createdUtc)
            OutlinedButton(
                onClick = {
                    exportId = session.id
                    export.launch(session.fileName)
                },
                enabled = !exporting && exportId == null,
            ) { Text("导出 ZIP") }
        }
    }
}

internal fun exportSession(
    activity: MainActivity,
    store: DiagnosticSessionStore,
    session: DiagnosticSessionStore.Completed,
    destination: Uri,
) {
    val resolver = activity.contentResolver
    try {
        val output = resolver.openOutputStream(destination, "wt") ?: error("系统文件提供方无法打开目标")
        output.use { store.writeZip(session, it) }
    } catch (error: Exception) {
        runCatching { DocumentsContract.deleteDocument(resolver, destination) }
        throw error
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
                contentDescription = "诊断采集中。点按取消。"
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
        var attempt: DiagnosticSessionStore.Attempt? = null
        var result: DiagnosticSessionStore.Completed? = null
        var status: String

        fun current(): DisplayProbe.WindowState? {
            val state = DisplayProbe.current(activity) ?: return null
            val insets = ViewCompat.getRootWindowInsets(window.decorView) ?: return null
            if (!activity.hasWindowFocus() || state.multiWindow || !surface.holder.surface.isValid ||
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
            val (deviceId, model) = deviceIdentity()
            withContext(Dispatchers.IO) {
                attempt = store.begin(
                    deviceId,
                    model,
                    camera,
                    selection.stream,
                    request,
                    ready.surface.copy(brightnessMode = "window_override", brightnessValue = DiagnosticCaptureRecipe.BRIGHTNESS.toDouble()),
                    platformJson(),
                    calibration,
                    notes,
                    recipe,
                    sameDeviceConfirmed,
                    Build.FINGERPRINT,
                )
            }
            val pending = checkNotNull(attempt)
            CameraDiagnosticCapture.capture(activity, camera.cameraId, selection.stream, request) { nextFrame ->
                for (pattern in recipe.patterns) {
                    verifySurface()
                    surface.pattern = pattern
                    val postedNs = surface.lastPostedElapsedRealtimeNs
                    check(postedNs > 0 && surface.lastRenderedPatternId == pattern.patternId) { "无法提交图案 ${pattern.patternId}" }
                    val deadlineNs = postedNs + DiagnosticCaptureRecipe.SETTLE_MS * 1_000_000
                    while (true) {
                        val remainingNs = deadlineNs - SystemClock.elapsedRealtimeNanos()
                        if (remainingNs <= 0) break
                        delay((remainingNs + 999_999) / 1_000_000)
                    }
                    verifySurface()
                    val captured = nextFrame()
                    verifySurface()
                    withContext(Dispatchers.IO) { pending.append(pattern, postedNs, captured.submittedNs, captured.data) }
                }
                withContext(Dispatchers.IO) { pending.prepare() }
            }
            verifySurface()
            val published = pending.publish()
            result = published
            val label = if (recipe === DiagnosticCaptureRecipe) "诊断数据" else "标定数据"
            status = "采集完成，已保存 ${recipe.patterns.size} 帧$label。" + (published.bindingNote?.let { " $it" } ?: "")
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
        if (result == null) {
            finishAbortedCapture(attempt) { onFinish(null, status) }
        } else {
            onFinish(result, status)
        }
    }
}
