package org.mirrorchecker.app

import android.Manifest
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.mirrorchecker.probe.CalibrationCapturePurpose
import org.mirrorchecker.probe.CalibrationCaptureRecipe
import org.mirrorchecker.probe.CalibrationProfile
import org.mirrorchecker.probe.CalibrationProfileArchive
import org.mirrorchecker.probe.CalibrationProfileStore
import org.mirrorchecker.probe.CaptureNotes
import org.mirrorchecker.probe.ControlClassifier
import org.mirrorchecker.probe.DiagnosticSessionStore
import org.mirrorchecker.probe.MeasuredScreenSize
import org.mirrorchecker.probe.ProbeReport
import org.mirrorchecker.probe.calibrationCaptureNotes

private data class CalibrationCapture(
    val camera: CaptureSelection,
    val profile: CalibrationProfile?,
    val notes: CaptureNotes,
)

/**
 * PR-06 标定入口：PC 离线档案导入、配置匹配回显、档案绑定采集与 H05 几何采集的人工记录。
 *
 * 本屏只做采集与绑定：不在端上解算，也不把 preliminary 档案当定量结果；设备资格仍由 PR-12 流程决定。
 * 标定采集用 H05 的 17 帧标定配方（黑/白/9 级灰/4 帧编码点/横竖条纹）；常规离线诊断屏仍为 PR-04 五帧。
 * 诊断模式（不绑定档案）继续可用。
 */
@Composable
fun CalibrationScreen(activity: MainActivity, onExit: () -> Unit) {
    val scope = rememberCoroutineScope()
    val sessions = activity.diagnosticSessions
    val profiles = activity.calibrationProfiles
    var granted by remember {
        mutableStateOf(ContextCompat.checkSelfPermission(activity, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED)
    }
    var cameras by remember { mutableStateOf<List<CaptureSelection>>(emptyList()) }
    var listing by remember { mutableStateOf(CalibrationProfileStore.Listing(emptyList(), emptyList())) }
    var selected by remember { mutableStateOf<CalibrationProfile?>(null) }
    var completed by remember { mutableStateOf<List<DiagnosticSessionStore.Completed>>(emptyList()) }
    var sessionHashes by remember { mutableStateOf<Map<String, String?>>(emptyMap()) }
    var message by remember { mutableStateOf<String?>(null) }
    var exporting by remember { mutableStateOf(false) }
    var exportId by rememberSaveable { mutableStateOf<String?>(null) }
    var capture by remember { mutableStateOf<CalibrationCapture?>(null) }
    // 「确认同一实物设备」动作：选用 preliminary 档案后，点按开始采集先弹出证据核对，确认后才进入采集。
    var pendingCamera by remember { mutableStateOf<CaptureSelection?>(null) }

    // H05 几何采集的人工记录（写入 experiment.json）
    var operatorName by rememberSaveable { mutableStateOf("unknown") }
    var runLabel by rememberSaveable { mutableStateOf("") }
    var purpose by rememberSaveable { mutableStateOf<CalibrationCapturePurpose?>(null) }
    var poseLabel by rememberSaveable { mutableStateOf("") }
    var screenWmm by rememberSaveable { mutableStateOf("") }
    var screenHmm by rememberSaveable { mutableStateOf("") }
    val widthMm = screenWmm.trim().toDoubleOrNull()?.takeIf { it.isFinite() && it > 0 }
    val heightMm = screenHmm.trim().toDoubleOrNull()?.takeIf { it.isFinite() && it > 0 }
    val screenSize = if (widthMm != null && heightMm != null) MeasuredScreenSize(widthMm, heightMm) else null
    val screenSizeValid = screenSize != null || (screenWmm.isBlank() && screenHmm.isBlank())
    val readyToCapture = purpose != null && screenSizeValid

    fun beginCapture(camera: CaptureSelection, profile: CalibrationProfile?) {
        val capturePurpose = purpose ?: return
        if (!screenSizeValid) return
        capture = CalibrationCapture(
            camera,
            profile,
            calibrationCaptureNotes(operatorName, capturePurpose, runLabel, poseLabel, screenSize),
        )
    }

    fun refreshProfiles() {
        scope.launch {
            try {
                listing = withContext(Dispatchers.IO) { profiles.list() }
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (error: Exception) {
                message = "读取本地档案失败：${error.message}"
            }
        }
    }

    fun refreshSessions() {
        scope.launch {
            try {
                val loaded = withContext(Dispatchers.IO) {
                    val list = sessions.completed()
                    list.map { it.id to sessions.configHashOf(it) }.toMap() to list
                }
                sessionHashes = loaded.first
                completed = loaded.second
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (error: Exception) {
                message = "读取本地会话失败：${error.message}"
            }
        }
    }

    val permission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) {
        granted = it
        if (!it) message = "未授予相机权限：仍可导入与管理档案。"
    }
    val importLauncher = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) scope.launch { importProfile(activity, profiles, uri) { result -> message = result; refreshProfiles() } }
    }
    val export = rememberLauncherForActivityResult(ActivityResultContracts.CreateDocument("application/zip")) { uri ->
        val id = exportId
        exportId = null
        if (uri != null && id != null) {
            exporting = true
            scope.launch {
                try {
                    withContext(Dispatchers.IO) {
                        val session = sessions.completed().single { it.id == id }
                        exportSession(activity, sessions, session, uri)
                    }
                    message = "会话 ZIP 已保存。"
                } catch (cancelled: CancellationException) {
                    throw cancelled
                } catch (error: Exception) {
                    message = "导出失败：${error.message}。设备上的完整会话仍可用。"
                } finally {
                    exporting = false
                }
            }
        }
    }

    LaunchedEffect(Unit) {
        refreshProfiles()
        refreshSessions()
    }
    LaunchedEffect(granted) {
        if (granted) {
            try {
                cameras = withContext(Dispatchers.IO) { CaptureSelection.load(activity) }
                if (cameras.isEmpty()) message = "未找到可用于本配方的前置 YUV 相机。"
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (error: Exception) {
                message = "读取相机失败：${error.message}"
            }
        }
    }

    val active = capture
    if (active != null) {
        FullscreenCapture(
            activity, sessions, active.camera, active.profile, active.notes, recipe = CalibrationCaptureRecipe,
            sameDeviceConfirmed = active.profile != null,
        ) { result, status ->
            if (result != null) {
                completed = listOf(result) + completed.filterNot { it.id == result.id }
                refreshSessions()
                runLabel = ""
                purpose = null
                poseLabel = ""
            }
            message = status
            capture = null
        }
        return
    }

    // 源设备证据核对对话框（仅绑定了档案时）
    val confirming = pendingCamera
    val chosen = selected
    if (confirming != null && chosen != null) {
        val currentDeviceId = ProbeReport.deriveDeviceId(Build.FINGERPRINT)
        val source = chosen.sourceDevice
        val precheck = when {
            source == null -> "档案未记录源设备标识（旧 preliminary）：无法核对，仅凭本次确认，仅诊断。" to true
            !source.usable -> "档案源设备记录缺少 device_id：无法核对，仅凭本次确认，仅诊断。" to true
            else -> source.verify(currentDeviceId, Build.MODEL, Build.FINGERPRINT, Build.VERSION.RELEASE, Build.VERSION.SDK_INT).let {
                (if (it.ok) "源设备标识一致：${it.detail}" else "不能套用：${it.detail}") to it.ok
            }
        }
        AlertDialog(
            onDismissRequest = { pendingCamera = null },
            title = { Text("确认同一实物设备") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Text("将绑定档案 ${chosen.calibrationId}（${chosen.summary()}）。")
                    Text("档案证据：${chosen.deviceNote()}")
                    Text("本机：device_id=$currentDeviceId；型号 ${Build.MODEL}；Android ${Build.VERSION.RELEASE}（API ${Build.VERSION.SDK_INT}）")
                    Text(
                        precheck.first,
                        color = if (precheck.second) MaterialTheme.colorScheme.onSurface else MaterialTheme.colorScheme.error,
                    )
                    Text(
                        "device_id 由固件指纹派生：系统更新后标识改变，档案不能套用；同型号同固件的多台设备标识相同，软件无法区分，" +
                            "请确认本机就是生成该档案的那台实物设备。确认结果写入 experiment.json。",
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
            },
            confirmButton = {
                Button(
                    enabled = precheck.second && readyToCapture,
                    onClick = {
                        beginCapture(confirming, chosen)
                        pendingCamera = null
                    },
                ) { Text("确认同一实物设备并开始") }
            },
            dismissButton = {
                OutlinedButton(onClick = { pendingCamera = null }) { Text("取消") }
            },
        )
    }

    BackHandler(enabled = !exporting, onBack = onExit)
    LazyColumn(
        modifier = Modifier.fillMaxSize().padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            Text("标定采集与档案", style = MaterialTheme.typography.titleLarge)
            Text(
                "导入电脑端解算生成的标定档案（仅 device/preliminary），按设备配置匹配后可绑定采集；" +
                    "应用不在端上解算，绑定档案的会话仍为 diagnostic，不自动获得定量资格。",
                style = MaterialTheme.typography.bodySmall,
            )
            OutlinedButton(onClick = onExit, enabled = !exporting) { Text("返回探测") }
        }
        message?.let { item { Text(it) } }

        // ---------------- 档案导入与匹配回显
        item {
            Text("离线档案", style = MaterialTheme.typography.titleMedium)
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = { importLauncher.launch(arrayOf("application/zip", "application/octet-stream")) }) {
                    Text("导入档案 ZIP")
                }
                OutlinedButton(onClick = { refreshProfiles() }) { Text("刷新") }
            }
            if (listing.profiles.isEmpty()) {
                Text("暂无本地档案。电脑端按会话 device_config_hash 生成的档案导入后会显示在此。", style = MaterialTheme.typography.bodySmall)
            }
            listing.problems.forEach { Text("问题：$it", color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall) }
        }
        items(listing.profiles, key = { it.calibrationId }) { profile ->
            val latestHash = completed.firstOrNull()?.let { sessionHashes[it.id] }
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Text(profile.calibrationId, style = MaterialTheme.typography.titleMedium)
                    Text("条目：${profile.summary()} · 配置 ${profile.shortHash()}", style = MaterialTheme.typography.bodySmall)
                    Text(
                        if (latestHash == null) "尚无已完成会话可对照；配置在开始采集时核对。"
                        else profile.matchMessage(latestHash) + "（对照最近会话 ${completed.first().createdUtc}）",
                        style = MaterialTheme.typography.bodySmall,
                    )
                    Text(
                        profile.observationNote(),
                        style = MaterialTheme.typography.bodySmall,
                        color = if (profile.observedCamera?.hasFixed == true) MaterialTheme.colorScheme.onSurface
                        else MaterialTheme.colorScheme.tertiary,
                    )
                    Text(
                        profile.deviceNote(),
                        style = MaterialTheme.typography.bodySmall,
                        color = if (profile.sourceDevice?.usable == true) MaterialTheme.colorScheme.onSurface
                        else MaterialTheme.colorScheme.tertiary,
                    )
                    Button(onClick = { pendingCamera = null; selected = if (selected?.calibrationId == profile.calibrationId) null else profile }) {
                        Text(if (selected?.calibrationId == profile.calibrationId) "已选用（点按取消）" else "选用")
                    }
                }
            }
        }

        // ---------------- H05 几何采集引导（人工记录入口）
        item {
            Text("几何采集记录（写入 experiment.json）", style = MaterialTheme.typography.titleMedium)
            Text(
                "直接拍摄标定板时，记录标定板的位置和倾角。拍摄屏幕编码点的镜面反射时，记录参考镜的姿态。" +
                    "每组选择拟合集或留出集，留出组供电脑端评估误差。",
                style = MaterialTheme.typography.bodySmall,
            )
            OutlinedTextField(value = operatorName, onValueChange = { operatorName = it }, label = { Text("操作者") }, modifier = Modifier.fillMaxWidth(), singleLine = true)
            OutlinedTextField(value = runLabel, onValueChange = { runLabel = it }, label = { Text("轮次标签（如 cal-01）") }, modifier = Modifier.fillMaxWidth(), singleLine = true)
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                CalibrationCapturePurpose.entries.forEach { option ->
                    OutlinedButton(onClick = { purpose = option }, enabled = purpose != option) {
                        Text(option.label + if (purpose == option) "（选中）" else "")
                    }
                }
            }
            OutlinedTextField(value = poseLabel, onValueChange = { poseLabel = it }, label = { Text("姿态说明（如：正视居中 / 右上倾斜约 15°）") }, modifier = Modifier.fillMaxWidth(), singleLine = true)
        }
        item {
            Text("设备设置", style = MaterialTheme.typography.titleMedium)
            Text("按直尺或卡尺量取屏幕显示区。宽、高都留空时记录为 unknown，本设备的尺寸可沿用到下一组。", style = MaterialTheme.typography.bodySmall)
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                OutlinedTextField(value = screenWmm, onValueChange = { screenWmm = it }, label = { Text("屏幕显示区宽 mm") }, modifier = Modifier.weight(1f), singleLine = true)
                OutlinedTextField(value = screenHmm, onValueChange = { screenHmm = it }, label = { Text("高 mm") }, modifier = Modifier.weight(1f), singleLine = true)
            }
            if (!screenSizeValid) {
                Text("请同时填写有效的宽和高，或将两项清空。", color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall)
            }
        }

        // ---------------- 绑定档案采集
        item {
            val chosen = selected
            Text("采集", style = MaterialTheme.typography.titleMedium)
            if (purpose == null) {
                Text("请先选择本组的几何采集用途。", style = MaterialTheme.typography.bodySmall)
            }
            Text(
                if (chosen == null) "不绑定档案（诊断模式，配置指纹仍写入 device.json 供电脑端生成档案）。"
                else "将绑定档案 ${chosen.calibrationId} 采集：开始采集前核对设备配置与源设备标识（系统更新后标识改变即拒绝；同型号同固件的多台设备" +
                    "需你确认同一实物设备，旧档案无证据会明确提示）；采集后逐帧核对档案的固定观测条件（焦点/畸变校正/裁切），" +
                    "不一致或无法核对时本次按无档保存并提示重新采集。",
                style = MaterialTheme.typography.bodySmall,
            )
            Text(
                "标定配方 ${CalibrationCaptureRecipe.patterns.size} 帧：黑、白、9 级均匀灰、4 帧编码点（屏幕点↔相机像素唯一对应）、横竖 8 周期条纹。" +
                    "固定曝光能力因相机而异：灰阶响应只在逐帧曝光相同时有效，编码点与条纹不受影响。",
                style = MaterialTheme.typography.bodySmall,
            )
        }
        if (!granted) {
            item { Button(onClick = { permission.launch(Manifest.permission.CAMERA) }) { Text("授予相机权限") } }
        } else {
            items(cameras, key = { it.camera.cameraId }) { camera ->
                Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
                    Button(
                        onClick = { if (selected != null) pendingCamera = camera else beginCapture(camera, null) },
                        enabled = readyToCapture && !exporting && exportId == null,
                    ) {
                        val tag = selected?.let { " · 绑定 ${it.calibrationId}" } ?: " · 不绑定档案"
                        Text("前摄 ${camera.camera.cameraId} · ${camera.stream.size.widthPx} × ${camera.stream.size.heightPx}$tag · 开始采集")
                    }
                    Text(
                        CalibrationCaptureRecipe.exposureNote(ControlClassifier.trialRequest(camera.camera)),
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
            }
        }

        // ---------------- 已完成会话回显
        item { Text("已完成的本地采集", style = MaterialTheme.typography.titleMedium) }
        if (completed.isEmpty()) item { Text("暂无完成的采集组。") }
        items(completed, key = { it.id }) { session ->
            val hash = sessionHashes[session.id]
            val matches = listing.profiles.filter { it.matches(hash) }
            Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(session.createdUtc, style = MaterialTheme.typography.bodyMedium)
                Text(
                    "配置 ${hash?.take(12) ?: "不可读"} · 标定：${session.calibrationId ?: "无（诊断）"} · " +
                        (if (matches.isEmpty()) "无匹配档案" else "匹配档案 ${matches.joinToString { it.calibrationId }}"),
                    style = MaterialTheme.typography.bodySmall,
                )
                session.bindingNote?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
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
}

/** 受限解包并落盘；任何失败都不影响已有档案，已有同 ID 目录不会被覆盖。 */
private suspend fun importProfile(
    activity: ComponentActivity,
    store: CalibrationProfileStore,
    uri: Uri,
    report: (String) -> Unit,
) {
    try {
        val result = withContext(Dispatchers.IO) {
            val input = activity.contentResolver.openInputStream(uri) ?: error("无法读取所选文件")
            val profile = input.use { CalibrationProfileArchive.read(it, "所选档案 ZIP") }
            store.import(profile)
            "已导入档案 ${profile.calibrationId}（${profile.summary()}，配置 ${profile.shortHash()}）。${profile.observationNote()} ${profile.deviceNote()}"
        }
        report(result)
    } catch (cancelled: CancellationException) {
        throw cancelled
    } catch (error: Exception) {
        report("导入失败：${error.message}；已有档案保持不变。")
    }
}
