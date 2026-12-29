package org.mirrorchecker.app

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import org.mirrorchecker.probe.QuickEntry
import org.mirrorchecker.probe.QuickMode
import org.mirrorchecker.probe.QuickPlace
import org.mirrorchecker.probe.QuickResult
import org.mirrorchecker.probe.QuickRound
import org.mirrorchecker.probe.RepeatStatus
import kotlin.math.abs

/** 只跨配置变化保留主动记下的数值，不持有 Activity、相机、图像或待确认的操作。 */
internal class QuickComparisonModel : ViewModel() {
    var round by mutableStateOf(QuickRound())
}

private val QuickPlace.label: String
    get() = when (this) {
        QuickPlace.SPOT -> "自选点"
        QuickPlace.UPPER -> "上部"
        QuickPlace.MIDDLE -> "中部"
        QuickPlace.LOWER -> "下部"
    }

private val QuickResult.Reading.percent: String
    get() {
        val value = relativeChange * 100
        if (abs(value) < 0.05) return "0.0%"
        val sign = if (value > 0) "+" else "−"
        return "$sign${oneDecimal(abs(value))}%"
    }

@Composable
internal fun PlacePicker(
    mode: QuickMode,
    reading: QuickResult.Reading,
    onCancel: () -> Unit,
    onChoose: (QuickPlace) -> Unit,
) {
    CheckHeading("这次测的是哪里？")
    Text("${mode.label} · ${reading.direction.label}  ${reading.percent}", fontWeight = FontWeight.Bold)
    CheckNote(reading.spacing)
    Text("点选位置记入本轮。小镜或只测一处可选「自选点」。每个位置固定在同一个点复测。")
    for (place in QuickPlace.entries) {
        OutlinedButton(
            onClick = { onChoose(place) },
            modifier = Modifier.fillMaxWidth().heightIn(min = 48.dp),
        ) { Text(place.label) }
    }
    CheckNote("位置需要手动对准。换镜前请先清空记录。本轮只在内存中保留数字和位置。")
    TextButton(onClick = onCancel, modifier = Modifier.fillMaxWidth()) { Text("暂不记录") }
}

private sealed interface Removal {
    data object All : Removal
    data class One(val entry: QuickEntry) : Removal
}

@Composable
internal fun ComparisonPanel(
    mode: QuickMode,
    round: QuickRound,
    pending: Boolean,
    onContinue: () -> Unit,
    onChange: (QuickRound) -> Unit,
) {
    var removal by remember(mode, round) { mutableStateOf<Removal?>(null) }
    val entries = round.entries(mode)
    val mixed = QuickPlace.entries.filter { round.status(mode, it) == RepeatStatus.MIXED }
    CheckHeading("本轮对照 · ${mode.label}")
    Column(
        Modifier.fillMaxWidth().background(Color(0xFF103D3A), RoundedCornerShape(22.dp)).padding(18.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        Text(
            "已记 ${entries.size} / ${QuickRound.LIMIT} 条",
            color = Color.White,
            style = MaterialTheme.typography.titleLarge,
        )
        if (mixed.isNotEmpty()) {
            Text(
                "${mixed.joinToString("、") { it.label }}有不一致的读数。核对位置、角度和距离后再测。",
                color = Color(0xFFFFD58C),
            )
        }
        val latest = entries.lastOrNull()
        Text(
            when {
                round.isFull(mode) -> "本轮已满。先删除一条或清空本点阵，再记新读数。"
                latest == null -> "拍摄成功后，点「记录这次读数」并选择位置。"
                else -> "最近记录 · ${latest.place.label} · ${latest.reading.direction.label}  ${latest.reading.percent}"
            },
            color = Color(0xFFC9EBE4),
        )
    }
    if (pending) CheckNote("本次结果尚未记录。腾出位置后，返回本次结果再点记录。")
    CheckButton(
        when {
            pending -> "返回本次结果"
            entries.isEmpty() -> "开始快检"
            else -> "再测一次"
        },
        onContinue,
    )
    CheckNote("按手选位置对照，不能判断整镜平整或人体比例。仅本次使用时保留，换镜前分别清空用过的点阵。")
    if (entries.isNotEmpty()) {
        CheckNote("横向点距相对纵向的差值。中线为 0，左端 −20%，右端 +20%。")
    }
    for (place in QuickPlace.entries) {
        val group = entries.filter { it.place == place }
        val status = round.status(mode, place)
        if (status == RepeatStatus.EMPTY) {
            CheckNote("${place.label} · 尚未记录")
        } else {
            PlaceRecords(place, group, status, onRemove = { removal = Removal.One(it) })
        }
    }
    if (entries.isNotEmpty()) {
        OutlinedButton(
            onClick = { removal = Removal.All },
            modifier = Modifier.fillMaxWidth(),
        ) { Text("清空${mode.label}记录") }
    }
    val request = removal ?: return
    val one = (request as? Removal.One)?.entry
    AlertDialog(
        onDismissRequest = { removal = null },
        title = { Text(if (one == null) "清空${mode.label}的 ${entries.size} 条记录？" else "删除记录 ${one.number}？") },
        text = {
            Text(
                if (one == null) "其他点阵的记录会保留。清空后无法恢复。"
                else "${mode.label} · ${one.place.label} · ${one.reading.direction.label}  ${one.reading.percent}",
            )
        },
        confirmButton = {
            TextButton(onClick = {
                if (removal == request) {
                    removal = null
                    onChange(if (one == null) round.clear(mode) else round.remove(mode, one.number))
                }
            }) { Text(if (one == null) "确认清空" else "确认删除") }
        },
        dismissButton = { TextButton(onClick = { removal = null }) { Text("取消") } },
    )
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun PlaceRecords(
    place: QuickPlace,
    records: List<QuickEntry>,
    status: RepeatStatus,
    onRemove: (QuickEntry) -> Unit,
) {
    val assessment = when (status) {
        RepeatStatus.ONE -> "可在同一点复测"
        RepeatStatus.SAME_DIRECTION -> "判读方向相同"
        RepeatStatus.MIXED -> "方向不一致"
        RepeatStatus.EMPTY -> return
    }
    Column(
        Modifier.fillMaxWidth().background(Color.White, RoundedCornerShape(16.dp)).padding(14.dp),
        verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        Text(
            "${place.label} · ${records.size} 条 · $assessment",
            fontWeight = FontWeight.Bold,
            color = if (status == RepeatStatus.MIXED) Color(0xFF87470A) else MaterialTheme.colorScheme.primary,
        )
        for (entry in records) {
            val reading = entry.reading
            FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text(
                    "${reading.direction.label}  ${reading.percent}",
                    modifier = Modifier.align(Alignment.CenterVertically),
                    fontWeight = FontWeight.Bold,
                )
                TextButton(onClick = { onRemove(entry) }) { Text("删除记录 ${entry.number}") }
            }
            DifferenceBar(reading.relativeChange)
            CheckNote(reading.spacing)
        }
    }
}

@Composable
private fun DifferenceBar(change: Double) {
    val ink = MaterialTheme.colorScheme.primary
    Canvas(Modifier.fillMaxWidth().height(16.dp)) {
        val span = center.x - 5.dp.toPx()
        val edge = Offset(center.x + span * (change / 0.20).coerceIn(-1.0, 1.0).toFloat(), center.y)
        drawLine(Color(0xFFD5E6E1), Offset(center.x - span, center.y), Offset(center.x + span, center.y), 3.dp.toPx())
        drawLine(ink, center, edge, 4.dp.toPx())
        drawLine(Color(0xFF54756F), Offset(center.x, 0f), Offset(center.x, size.height), 1.dp.toPx())
        drawCircle(ink, 4.dp.toPx(), edge)
    }
}
