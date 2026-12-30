package org.mirrorchecker.app

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.hardware.Sensor
import android.hardware.SensorManager
import android.hardware.camera2.CameraManager
import android.os.Build
import android.os.Bundle
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Slider
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.lifecycleScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.mirrorchecker.probe.CameraReport
import org.mirrorchecker.probe.CameraSnapshot
import org.mirrorchecker.probe.CalibrationProfileStore
import org.mirrorchecker.probe.ControlClassifier
import org.mirrorchecker.probe.DiagnosticPattern
import org.mirrorchecker.probe.DiagnosticSessionStore
import org.mirrorchecker.probe.DisplaySnapshot
import org.mirrorchecker.probe.PatternKind
import org.mirrorchecker.probe.PreviewMirroring
import org.mirrorchecker.probe.ProbeReport
import org.mirrorchecker.probe.QuickMode
import org.mirrorchecker.probe.SensorSummary
import org.mirrorchecker.probe.StreamPlanner
import org.mirrorchecker.probe.TrialResult
import java.io.File
import java.time.Instant

/**
 * 首页为本地镜面快检。诊断工具保留相机试开、图案、会话、标定与电脑报告。
 *
 * 诊断模式不等待几何标定即可采样；绑定 preliminary 档案的采集仍为 diagnostic，不输出定量镜面结论（§5.1）。
 */
class MainActivity : ComponentActivity() {
    internal val quickComparison by viewModels<QuickComparisonModel>()
    internal val diagnosticSessions by lazy { DiagnosticSessionStore(File(filesDir, "diagnostic-sessions")) }
    internal val calibrationProfiles by lazy { CalibrationProfileStore(File(filesDir, "calibration-profiles")) }

    private var previousBarsBehavior: Int? = null
    private var restoreBarsWhenFocused = false

    // 在试摆或倒计时就使用拍摄时的沉浸模式。旧系统首次触摸普通全屏会唤回系统栏。
    internal fun enterFullscreen(behavior: Int = WindowInsetsControllerCompat.BEHAVIOR_DEFAULT) {
        val bars = WindowCompat.getInsetsController(window, window.decorView)
        if (previousBarsBehavior == null) previousBarsBehavior = bars.systemBarsBehavior
        restoreBarsWhenFocused = false
        bars.systemBarsBehavior = behavior
        bars.hide(WindowInsetsCompat.Type.systemBars())
    }

    internal fun restoreCaptureBars() {
        val previous = previousBarsBehavior ?: return
        // 系统全屏教学接管焦点时，立刻恢复会关掉提示，下次拍摄时还会再次出现。
        restoreBarsWhenFocused = !hasWindowFocus()
        if (restoreBarsWhenFocused) return
        val bars = WindowCompat.getInsetsController(window, window.decorView)
        bars.show(WindowInsetsCompat.Type.systemBars())
        bars.systemBarsBehavior = previous
        previousBarsBehavior = null
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus && restoreBarsWhenFocused) restoreCaptureBars()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (Build.VERSION.SDK_INT >= 35) {
            WindowCompat.getInsetsController(window, window.decorView).isAppearanceLightStatusBars = true
        }
        lifecycleScope.launch(Dispatchers.IO) {
            diagnosticSessions.recoverInterrupted()
            calibrationProfiles.recoverInterrupted()
        }
        setContent {
            MaterialTheme {
                AppRoot(this)
            }
        }
    }
}

@Composable
fun AppRoot(activity: MainActivity) {
    var screen by rememberSaveable { mutableStateOf("home") }
    // 这里只恢复点阵选择。主动记下的数字由 ViewModel 暂存，不写入进程恢复数据。
    var quickMode by rememberSaveable { mutableStateOf(QuickMode.STANDARD) }
    when (screen) {
        "report" -> ReportScreen(onExit = { screen = "probe" })
        "pattern" -> PatternScreen(activity, onExit = { screen = "probe" })
        "capture" -> DiagnosticCaptureScreen(activity, onExit = { screen = "probe" })
        "calibration" -> CalibrationScreen(activity, onExit = { screen = "probe" })
        "probe" -> ProbeScreen(
            activity,
            onExit = { screen = "home" },
            onOpenPatterns = { screen = "pattern" },
            onOpenCapture = { screen = "capture" },
            onOpenReport = { screen = "report" },
            onOpenCalibration = { screen = "calibration" },
        )
        else -> QuickCheckScreen(
            activity, quickMode, onModeChange = { quickMode = it }, onTools = { screen = "probe" },
        )
    }
}

// ---------------------------------------------------------------------------
// 能力探测
// ---------------------------------------------------------------------------

@Composable
fun ProbeScreen(
    activity: MainActivity,
    onExit: () -> Unit,
    onOpenPatterns: () -> Unit,
    onOpenCapture: () -> Unit,
    onOpenCalibration: () -> Unit,
    onOpenReport: () -> Unit,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var cameraGranted by remember { mutableStateOf(false) }
    var snapshots by remember { mutableStateOf<List<CameraSnapshot>>(emptyList()) }
    var trials by remember { mutableStateOf<Map<String, TrialResult>>(emptyMap()) }
    var busy by remember { mutableStateOf<String?>(null) }
    var message by remember { mutableStateOf("授予相机权限后读取逐相机能力；再按需试开相机流。") }
    var trialJob by remember { mutableStateOf<Job?>(null) }
    var lastWindow by remember { mutableStateOf<DisplayProbe.WindowState?>(null) }
    var windowGeneration by remember { mutableStateOf(0) }

    fun refreshWindow(): DisplayProbe.WindowState? {
        val current = DisplayProbe.current(activity)
        val previous = lastWindow
        lastWindow = current
        if (previous != null && (current == null || !previous.hasSameGeometry(current))) {
            windowGeneration++
            if (trialJob != null || trials.isNotEmpty() || busy == "生成报告") {
                trialJob?.cancel()
                trials = emptyMap()
                message = "显示方向、窗口或遮挡已变化，旧试开结果已清除。请在当前窗口重新试开。"
            }
        }
        return current
    }

    DisposableEffect(activity) {
        val stopObserving = DisplayProbe.observe(activity) { refreshWindow() }
        onDispose { stopObserving() }
    }

    val permissionLauncher = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        cameraGranted = granted
        if (!granted) message = "没有相机权限：只能浏览已读取的能力，无法试开相机流。"
    }

    fun loadCameras() {
        busy = "读取相机能力"
        scope.launch {
            val result = withContext(Dispatchers.IO) {
                runCatching {
                    val manager = context.getSystemService(Context.CAMERA_SERVICE) as CameraManager
                    AndroidCameraMapper.enumerate(manager)
                }
            }
            result.onSuccess {
                snapshots = it
                trials = emptyMap()
                message = if (it.isEmpty()) "未发现任何相机。" else "读到 ${it.size} 个相机，逐相机列出；试开会打开 YUV 流记录实际参数。"
            }.onFailure {
                message = "读取失败：${it.message}"
            }
            busy = null
        }
    }

    LaunchedEffect(Unit) {
        cameraGranted = ContextCompat.checkSelfPermission(context, Manifest.permission.CAMERA) ==
            PackageManager.PERMISSION_GRANTED
    }

    BackHandler { if (busy == null) onExit() }
    LazyColumn(
        modifier = Modifier.fillMaxSize().safeDrawingPadding().padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            TextButton(onClick = onExit, enabled = busy == null) { Text("返回镜面快检") }
            Text("镜面检测 · 能力探测", style = MaterialTheme.typography.titleLarge)
            Text(
                "诊断模式：不依赖几何标定。试开只有采集流，无镜像预览；" +
                    "预览镜像与否不改变任何计算坐标（报告记录 preview_mirrored）。",
                style = MaterialTheme.typography.bodySmall,
            )
        }
        item {
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(
                    onClick = {
                        if (cameraGranted) loadCameras() else permissionLauncher.launch(Manifest.permission.CAMERA)
                    },
                    enabled = busy == null,
                ) { Text(if (cameraGranted) "读取相机能力" else "授予相机权限") }
                OutlinedButton(onClick = onOpenPatterns, enabled = busy == null) { Text("诊断图案") }
            }
            Button(onClick = onOpenCapture, enabled = busy == null) {
                Text("离线诊断采集")
            }
            OutlinedButton(onClick = onOpenCalibration, enabled = busy == null) {
                Text("标定档案与几何采集")
            }
            OutlinedButton(onClick = onOpenReport, enabled = busy == null) { Text("查看离线报告") }
        }
        item {
            Text(message, style = MaterialTheme.typography.bodyMedium)
            if (busy != null) Text("$busy…", style = MaterialTheme.typography.bodySmall)
        }

        items(snapshots, key = { it.cameraId }) { snapshot ->
            CameraCard(
                snapshot = snapshot,
                trial = trials[snapshot.cameraId],
                busy = busy,
                onTrial = trial@{
                    if (busy != null) return@trial
                    if (refreshWindow() == null) {
                        message = "显示窗口尚未就绪，请稍后试开。"
                        return@trial
                    }
                    val generation = windowGeneration
                    busy = "试开 ${snapshot.cameraId}"
                    trialJob = scope.launch(start = CoroutineStart.UNDISPATCHED) {
                        try {
                            val trial = withContext(Dispatchers.IO) { runTrial(context, snapshot) }
                            refreshWindow()
                            if (generation == windowGeneration) {
                                trials = trials + (snapshot.cameraId to trial)
                            }
                        } finally {
                            trialJob = null
                            busy = null
                        }
                    }
                },
            )
        }

        if (snapshots.isNotEmpty()) {
            item {
                Button(
                    onClick = report@{
                        if (busy != null) return@report
                        val window = refreshWindow()
                        if (window == null) {
                            message = "显示窗口尚未就绪，请稍后生成报告。"
                            return@report
                        }
                        val generation = windowGeneration
                        val reportTrials = trials
                        val reportSnapshots = snapshots
                        busy = "生成报告"
                        scope.launch {
                            try {
                                val report = withContext(Dispatchers.IO) {
                                    val display = DisplayProbe.withBrightness(context, window.surface)
                                    buildReport(context, reportSnapshots, reportTrials, display)
                                }
                                refreshWindow()
                                if (generation == windowGeneration) {
                                    runCatching {
                                        val file = ReportStore.save(context, report)
                                        ReportStore.share(context, file)
                                    }.onFailure { message = "分享失败：${it.message}" }
                                }
                            } finally {
                                busy = null
                            }
                        }
                    },
                    enabled = busy == null,
                ) { Text("生成并分享能力报告") }
                Text(
                    "报告含逐相机实测能力、试开实际参数、显示/Surface 状态与其指纹，作为 H03 证据提交。",
                    style = MaterialTheme.typography.bodySmall,
                )
            }
        }
    }
}

@Composable
private fun CameraCard(
    snapshot: CameraSnapshot,
    trial: TrialResult?,
    busy: String?,
    onTrial: () -> Unit,
) {
    Card(modifier = Modifier.fillMaxWidth()) {
        Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text(
                "相机 ${snapshot.cameraId} · " + when (snapshot.facing) {
                    "front" -> "前摄"
                    "back" -> "后摄"
                    else -> "外接"
                } + " · ${snapshot.hardwareLevel}",
                style = MaterialTheme.typography.titleMedium,
            )
            val tier = ControlClassifier.hardwareTier(snapshot)
            Text("硬件能力档：$tier（仅本相机实测，不由其他相机推断）", style = MaterialTheme.typography.bodySmall)
            Text("YUV 尺寸 ${snapshot.yuvSizes.size} 种；时间戳源 ${snapshot.timestampSource}", style = MaterialTheme.typography.bodySmall)
            Button(onClick = onTrial, enabled = busy == null) { Text("试开相机流") }
            when {
                trial == null -> Text("未试开。", style = MaterialTheme.typography.bodySmall)
                trial.error != null -> Text("试开失败：${trial.error}", style = MaterialTheme.typography.bodySmall)
                else -> {
                    val observed = ControlClassifier.observedClass(snapshot, trial)
                    Text(
                        "实测档位：${observed?.controlClass ?: "未定"}（帧 ${trial.frames.size}，" +
                            "${trial.widthPx}x${trial.heightPx}@${trial.targetFps}fps，模式 ${trial.request.mode}）",
                        style = MaterialTheme.typography.bodySmall,
                    )
                    observed?.reasons?.forEach {
                        Text("· $it", style = MaterialTheme.typography.bodySmall)
                    }
                }
            }
        }
    }
}

/** 根据相机能力选择试开模式并夹紧请求参数。 */
private suspend fun runTrial(context: Context, snapshot: CameraSnapshot): TrialResult {
    val candidate = StreamPlanner.candidates(snapshot.yuvSizes, snapshot.fpsRanges).firstOrNull()
        ?: return TrialResult(
            cameraId = snapshot.cameraId,
            widthPx = 0,
            heightPx = 0,
            targetFps = 0,
            request = org.mirrorchecker.probe.TrialRequest("auto", null, null),
            frames = emptyList(),
            error = "没有可用的常规宽高比 YUV 输出尺寸",
        )
    val request = ControlClassifier.trialRequest(snapshot)
    return CameraTrialRunner(context).run(snapshot.cameraId, candidate, request)
}

private fun buildReport(
    context: Context,
    snapshots: List<CameraSnapshot>,
    trials: Map<String, TrialResult>,
    display: DisplaySnapshot,
): ProbeReport {
    val sensorManager = context.getSystemService(Context.SENSOR_SERVICE) as SensorManager
    val versionName = runCatching {
        context.packageManager.getPackageInfo(context.packageName, 0).versionName
    }.getOrNull() ?: "unknown"
    return ProbeReport(
        deviceId = ProbeReport.deriveDeviceId(Build.FINGERPRINT),
        manufacturer = Build.MANUFACTURER,
        model = Build.MODEL,
        androidRelease = Build.VERSION.RELEASE,
        androidSdkInt = Build.VERSION.SDK_INT,
        cameras = snapshots.map { snapshot ->
            CameraReport(
                snapshot = snapshot,
                streamCandidates = StreamPlanner.candidates(snapshot.yuvSizes, snapshot.fpsRanges),
                trial = trials[snapshot.cameraId],
            )
        },
        display = display,
        previewMirroring = PreviewMirroring(previewMirrored = true),
        sensors = SensorSummary(
            gyroscope = sensorManager.getDefaultSensor(Sensor.TYPE_GYROSCOPE) != null,
            accelerometer = sensorManager.getDefaultSensor(Sensor.TYPE_ACCELEROMETER) != null,
        ),
        generatedAtUtcIso = Instant.now().toString(),
        appVersion = versionName,
    )
}

// ---------------------------------------------------------------------------
// 诊断图案
// ---------------------------------------------------------------------------

@Composable
fun PatternScreen(activity: MainActivity, onExit: () -> Unit) {
    var fullscreen by remember { mutableStateOf(false) }
    var patternIndex by remember { mutableStateOf(0) }
    var cycles by remember { mutableStateOf(8f) }
    val patterns = remember { DiagnosticPattern.builtIn() }

    if (fullscreen) {
        FullscreenPattern(
            activity = activity,
            pattern = customFringe(patterns, patternIndex, cycles),
            onExitFullscreen = { fullscreen = false },
        )
        return
    }

    LazyColumn(
        modifier = Modifier.fillMaxSize().padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            Text("诊断图案", style = MaterialTheme.typography.titleLarge)
            Text(
                "图案按当前 Surface 像素 1:1 渲染（无缩放/滤波）；全屏显示时隐藏系统栏。" +
                    "旋转或分屏后返回会按新尺寸重新渲染并生成新的 Surface 指纹。",
                style = MaterialTheme.typography.bodySmall,
            )
            OutlinedButton(onClick = onExit) { Text("返回探测") }
        }
        items(patterns.size) { index ->
            val name = patterns[index].patternId
            Button(
                onClick = { patternIndex = index },
                modifier = Modifier.fillMaxWidth(),
            ) { Text(if (index == patternIndex) "▶ $name（选中）" else name) }
        }
        item {
            Text("条纹周期数：${cycles.toInt()}", style = MaterialTheme.typography.bodyMedium)
            Slider(
                value = cycles,
                onValueChange = { cycles = it },
                valueRange = 1f..16f,
                steps = 14,
            )
            Button(onClick = { fullscreen = true }, modifier = Modifier.fillMaxWidth()) {
                Text("全屏显示（点按屏幕退出）")
            }
            Text(
                "低频条纹用于观察摩尔纹、混帧与离焦；灰阶用于响应粗查。" +
                    "这些是诊断工具，不构成定量测量（§5.1）。",
                style = MaterialTheme.typography.bodySmall,
            )
        }
    }
}

/** 条纹图案实时替换周期数；黑白/灰阶保持内置定义。 */
private fun customFringe(patterns: List<DiagnosticPattern>, index: Int, cycles: Float): DiagnosticPattern {
    val base = patterns[index]
    return if (base.kind == PatternKind.FRINGE) {
        base.copy(cycles = cycles.toInt().coerceAtLeast(1))
    } else {
        base
    }
}

@Composable
private fun FullscreenPattern(
    activity: MainActivity,
    pattern: DiagnosticPattern,
    onExitFullscreen: () -> Unit,
) {
    DisposableEffect(Unit) {
        val window = activity.window
        val wasKept = window.attributes.flags and WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON != 0
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        activity.enterFullscreen(WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE)
        onDispose {
            activity.restoreCaptureBars()
            if (!wasKept) window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }
    androidx.compose.foundation.layout.Box(
        modifier = Modifier
            .fillMaxSize()
            .pointerInput(Unit) {
                detectTapGestures { onExitFullscreen() }
            },
    ) {
        AndroidView(
            factory = { context -> PatternView(context) },
            update = { view -> view.pattern = pattern },
        )
    }
}
