package org.mirrorchecker.app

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
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.mirrorchecker.probe.ReportArchive

@Composable
internal fun ReportScreen(onExit: () -> Unit) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var lines by remember { mutableStateOf(emptyList<String>()) }
    var loading by remember { mutableStateOf(false) }
    val picker = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        if (uri != null) {
            loading = true
            lines = emptyList()
            scope.launch {
                lines = withContext(Dispatchers.IO) {
                    try {
                        requireNotNull(context.contentResolver.openInputStream(uri)).use { ReportArchive.read(it) }
                    } catch (_: Exception) {
                        listOf("无法读取报告，请选择电脑导出的完整诊断报告 ZIP。")
                    }
                }
                loading = false
            }
        }
    }
    BackHandler(onBack = onExit)
    LazyColumn(Modifier.fillMaxSize().padding(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item { Text("离线诊断报告", style = MaterialTheme.typography.headlineSmall) }
        item { Text("外部报告来源未经验证，仅供诊断，不能用于设备定量资格认定。") }
        item {
            Button(
                onClick = { picker.launch(arrayOf("application/zip", "application/x-zip-compressed", "application/octet-stream")) },
                enabled = !loading,
            ) { Text(if (loading) "读取中…" else "选择报告 ZIP") }
        }
        item { OutlinedButton(onClick = onExit) { Text("返回") } }
        items(lines) { Text(it) }
    }
}
