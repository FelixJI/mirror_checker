package org.mirrorchecker.app

import android.net.Uri
import android.provider.DocumentsContract
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Card
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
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
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.mirrorchecker.probe.CalibrationCaptureRecipe
import org.mirrorchecker.probe.CalibrationProfile
import org.mirrorchecker.probe.DiagnosticCaptureRecipe
import org.mirrorchecker.probe.DiagnosticSessionStore
import org.mirrorchecker.probe.DiagnosticSessionStore.Completed

/** 两个入口共用同一组离线记录。重读时整体替换，避免把旧的配置匹配结果套在新列表上。 */
internal class SessionHistory(
    val listing: DiagnosticSessionStore.Listing?,
    val configs: Map<String, String?>,
    val failed: Boolean,
    val busy: Boolean,
    val saved: Array<String?>?,
    val refresh: () -> Unit,
    val export: (Completed) -> Unit,
) {
    fun comparison(profile: CalibrationProfile): String {
        if (failed || !listing?.problems.isNullOrEmpty()) {
            return "本地记录不全，无法确定最近一次配置。开始采集时会重新核对。"
        }
        val records = listing?.completed ?: return "正在读取可对照的历史记录…"
        val recent = records.firstOrNull()
            ?: return "暂无可对照的记录。开始采集时会核对配置。"
        if (records.getOrNull(1)?.createdAt == recent.createdAt) {
            return "多组记录时间相同。请在下方按会话编号核对配置。"
        }
        val config = configs[recent.id] ?: return "最近一组的配置不可读。开始采集时会重新核对。"
        val note = if (profile.matches(config)) {
            "历史配置匹配 ${profile.shortHash()}"
        } else {
            "历史配置不匹配，档案 ${profile.shortHash()} ≠ 会话 ${config.take(12)}。请确认档案和采集设置"
        }
        return "对照历史会话 ${recent.id}（${recent.createdUtc}）\n$note。开始采集时再次核对。"
    }
}

// 系统选择器期间可以发生 Activity 重建。只保存复核所需的短字段，不保存档案或原始帧。
private fun Completed.selection() = arrayOf(id, createdUtc, recipeId, calibrationId, attemptId)

private fun exportSelected(activity: MainActivity, choice: Array<String?>, destination: Uri): Completed {
    val store = activity.diagnosticSessions
    val resolver = activity.contentResolver
    try {
        val session = store.selected(requireNotNull(choice.first()))
        check(choice.contentEquals(session.selection())) { "所选记录已变化，请重新核对会话和尝试编号" }
        val output = resolver.openOutputStream(destination, "wt") ?: error("无法打开保存位置")
        output.use { store.writeZip(session, it) }
        return session
    } catch (error: Exception) {
        // 仅尽力清理本次 CreateDocument 返回的未完成副本，不改动本地采集。
        runCatching { DocumentsContract.deleteDocument(resolver, destination) }
        throw error
    }
}

@Composable
internal fun rememberSessionHistory(activity: MainActivity, readConfigs: Boolean = false): SessionHistory {
    val store = activity.diagnosticSessions
    val scope = rememberCoroutineScope()
    var revision by remember { mutableStateOf(0) }
    var listing by remember(store, revision) { mutableStateOf<DiagnosticSessionStore.Listing?>(null) }
    var configs by remember(store, revision) { mutableStateOf<Map<String, String?>>(emptyMap()) }
    var failed by remember(store, revision) { mutableStateOf(false) }
    LaunchedEffect(store, revision) {
        try {
            val (records, hashes) = withContext(Dispatchers.IO) {
                val records = store.listing()
                val hashes = if (readConfigs) records.completed.associate { it.id to store.configHashOf(it) } else emptyMap()
                records to hashes
            }
            configs = hashes
            listing = records
        } catch (cancelled: CancellationException) {
            throw cancelled
        } catch (_: Exception) {
            failed = true
        }
    }

    var pending by rememberSaveable { mutableStateOf<Array<String?>?>(null) }
    var writing by remember { mutableStateOf(false) }
    var lastExport by rememberSaveable { mutableStateOf<Array<String?>?>(null) }
    var warning by rememberSaveable { mutableStateOf<String?>(null) }
    val create = rememberLauncherForActivityResult(ActivityResultContracts.CreateDocument("application/zip")) { uri ->
        val choice = pending
        pending = null
        if (uri != null && choice == null) {
            warning = "无法找回选择。请忽略本次 ZIP，重新选择要导出的记录。"
        } else if (uri != null && choice != null) {
            writing = true
            warning = "导出结果尚未确认。请核对 ZIP，若未写完请重新导出。"
            scope.launch {
                try {
                    val saved = withContext(Dispatchers.IO) { exportSelected(activity, choice, uri) }
                    lastExport = saved.selection()
                    warning = null
                } catch (cancelled: CancellationException) {
                    throw cancelled
                } catch (error: Exception) {
                    val reason = if (error is IllegalStateException) error.message else "无法完成文件写入"
                    warning = "会话 ${choice.first()} 导出失败。\n$reason\n" +
                        "忽略本次未写完的 ZIP，保留本地记录。请刷新核对编号、检查剩余空间，或换个位置重试。"
                    revision++
                } finally {
                    writing = false
                }
            }
        }
    }
    if (!writing) warning?.let { reason ->
        AlertDialog(
            onDismissRequest = { warning = null },
            title = { Text("请先核对导出结果") },
            text = { Text(reason) },
            confirmButton = { OutlinedButton(onClick = { warning = null }) { Text("返回记录") } },
        )
    }

    return SessionHistory(listing, configs, failed, writing || pending != null, lastExport, { revision++ }) { session ->
        if (!writing && pending == null) {
            pending = session.selection()
            lastExport = null
            try {
                create.launch(session.fileName)
            } catch (_: Exception) {
                pending = null
                warning = "无法打开系统文件选择器。请检查保存位置是否可用，再试一次。"
            }
        }
    }
}

internal fun LazyListScope.sessionHistory(history: SessionHistory, profiles: List<CalibrationProfile>? = null) {
    val records = history.listing
    item {
        Text("本地采集记录", style = MaterialTheme.typography.titleMedium)
        Text("按配方和会话编号选择。导出时核对文件，画面质量还需在电脑上检查。", style = MaterialTheme.typography.bodySmall)
        OutlinedButton(onClick = history.refresh, enabled = !history.busy) { Text("刷新记录") }
        when {
            history.failed -> Text("无法读取本地目录。保留应用数据，检查存储后刷新。", color = MaterialTheme.colorScheme.error)
            records == null -> Text("正在读取本地记录…")
            records.completed.isEmpty() && records.problems.isNotEmpty() -> Text(
                "有 ${records.problems.size} 条异常记录，暂时无法导出。请查看下方原因。", color = MaterialTheme.colorScheme.error,
            )
            records.problems.isNotEmpty() -> Text(
                "可查看 ${records.completed.size} 组，另有 ${records.problems.size} 条异常记录。请查看下方原因，其他组可单独导出。",
                color = MaterialTheme.colorScheme.error,
            )
            records.completed.isEmpty() -> Text("暂无完成的采集组。")
        }
        if (history.busy) Text("正在导出，请等到显示保存结果。")
    }
    if (records == null) return
    items(records.completed, key = { "session-${it.id}" }) { session ->
        Card(modifier = Modifier.fillMaxWidth()) {
            Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                val kind = when (session.recipeId) {
                    DiagnosticCaptureRecipe.recipeId -> "诊断采集"
                    CalibrationCaptureRecipe.recipeId -> "标定采集"
                    else -> "其他或未知配方"
                }
                Text(kind, style = MaterialTheme.typography.titleMedium)
                Text(session.createdUtc, style = MaterialTheme.typography.bodyMedium)
                Text("会话 ${session.id}", style = MaterialTheme.typography.bodySmall)
                session.attemptId?.let { Text("尝试 $it", style = MaterialTheme.typography.bodySmall) }
                Text(session.calibrationId?.let { "已绑定档案 $it" } ?: "未绑定档案", style = MaterialTheme.typography.bodySmall)
                if (profiles != null) {
                    val hash = history.configs[session.id]
                    val matches = profiles.filter { it.matches(hash) }
                    val note = when {
                        hash == null -> "配置不可读，无法比较档案"
                        matches.isEmpty() -> "配置 ${hash.take(12)} · 无匹配档案"
                        else -> "配置 ${hash.take(12)} · 匹配档案 ${matches.joinToString { it.calibrationId }}"
                    }
                    Text(note, style = MaterialTheme.typography.bodySmall)
                }
                session.bindingNote?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
                OutlinedButton(onClick = { history.export(session) }, enabled = !history.busy) { Text("导出 ZIP") }
                if (history.saved != null && session.selection().contentEquals(history.saved)) {
                    Text("会话 ZIP 已保存。请复制到电脑，运行 validate 并核对会话编号。", color = MaterialTheme.colorScheme.primary)
                }
            }
        }
    }
    if (records.problems.isNotEmpty()) {
        item {
            Text("暂时无法导出的记录", style = MaterialTheme.typography.titleMedium)
            Text("请保留本地数据，先检查已有的 ZIP 备份。确认没有完整副本后，再整组重采。")
        }
        items(records.problems) { issue ->
            Text("${issue.id}\n${issue.reason}", style = MaterialTheme.typography.bodySmall)
        }
    }
}
