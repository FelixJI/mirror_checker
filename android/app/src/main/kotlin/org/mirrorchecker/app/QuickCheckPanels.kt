package org.mirrorchecker.app

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.LineBreak
import androidx.compose.ui.unit.dp
import org.mirrorchecker.probe.QuickMode
import org.mirrorchecker.probe.QuickResult
import org.mirrorchecker.probe.QuickTarget
import java.util.Locale
import kotlin.math.abs

@Composable
internal fun CheckHeading(text: String) {
    Text(text, style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
}

@Composable
internal fun CheckNote(text: String) {
    Text(text, color = MaterialTheme.colorScheme.onSurfaceVariant, style = MaterialTheme.typography.bodyMedium)
}

private val QuickMode.shortLabel: String
    get() = when (this) {
        QuickMode.STANDARD -> "标准"
        QuickMode.SMALL_MIRROR -> "小镜"
        QuickMode.FAR -> "远距"
    }

internal val QuickMode.label: String get() = "${shortLabel}点阵"

internal val QuickMode.distance: String
    get() = when (this) {
        QuickMode.STANDARD -> "距镜 25–40 厘米"
        QuickMode.SMALL_MIRROR -> "距镜约 20 厘米"
        QuickMode.FAR -> "距镜约 60 厘米"
    }

internal val QuickMode.aim: String
    get() = when (this) {
        QuickMode.STANDARD -> "用前摄与屏幕中心连线的中点对准。大镜子可分上、中、下几处测。"
        QuickMode.SMALL_MIRROR -> "点阵中心在屏幕上方约四分之一处。用它与前摄连线的中点对准小镜中央。"
        QuickMode.FAR -> "把手机拿远，用前摄与屏幕中心连线的中点对准大镜上同一处。"
    }

@Composable
internal fun QuickGuide(
    mode: QuickMode,
    onModeChange: (QuickMode) -> Unit,
    onTools: () -> Unit,
    onPrepare: () -> Unit,
) {
    Row(
        Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        CheckHeading("镜面快检")
        TextButton(onClick = onTools) { Text("诊断工具") }
    }
    ModePicker(mode, onModeChange)
    AimingPanel(mode, onPrepare)
    GuideStep("1", "竖握手机，屏幕朝向镜子", "前摄在上，机身与镜面平行。前摄偏左或偏右时，对准点往同侧偏一半。")
    GuideStep("2", "对准想检查的位置", mode.aim)
    GuideStep("3", "倒计时 4 秒后，点阵亮起两次", "握稳，等屏幕恢复再移动。拍摄时点按屏幕可取消。")
    CheckNote("只比较局部图案的横纵点距。角度和镜头都会影响结果，不能据此断定镜子显胖或显瘦。")
}

@Composable
private fun ModePicker(mode: QuickMode, onModeChange: (QuickMode) -> Unit) {
    Row(
        Modifier.fillMaxWidth().selectableGroup()
            .background(Color(0xFFE1EDE8), RoundedCornerShape(18.dp)).padding(4.dp),
    ) {
        for (choice in QuickMode.entries) {
            val active = choice == mode
            Row(
                Modifier.weight(1f).heightIn(min = 48.dp)
                    .background(if (active) Color.White else Color.Transparent, RoundedCornerShape(14.dp))
                    .selectable(active, role = Role.RadioButton, onClick = { onModeChange(choice) })
                    .padding(horizontal = 2.dp),
                horizontalArrangement = Arrangement.spacedBy(4.dp, Alignment.CenterHorizontally),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                RadioButton(selected = active, onClick = null)
                Text(
                    choice.shortLabel,
                    style = MaterialTheme.typography.labelLarge,
                    color = if (active) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurfaceVariant,
                    fontWeight = if (active) FontWeight.Bold else FontWeight.Medium,
                )
            }
        }
    }
}

// 顶部居中前摄的摆位示意。实际曝光只使用经 Surface 和遮挡校验的 QuickTarget。
@Composable
private fun AimingPanel(mode: QuickMode, onPrepare: () -> Unit) {
    val compact = mode == QuickMode.SMALL_MIRROR
    val gold = Color(0xFFFFD58C)
    Row(
        Modifier.fillMaxWidth().background(Color(0xFF103D3A), RoundedCornerShape(22.dp))
            .clickable(role = Role.Button, onClick = onPrepare)
            .padding(horizontal = 18.dp, vertical = 14.dp),
        horizontalArrangement = Arrangement.spacedBy(12.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(2f), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Text(
                mode.distance,
                color = Color.White,
                style = MaterialTheme.typography.titleLarge.copy(lineBreak = LineBreak.Heading),
            )
            Text(
                when (mode) {
                    QuickMode.STANDARD -> "照不全？试试小镜点阵"
                    QuickMode.SMALL_MIRROR -> "小镜点阵缩小上移"
                    QuickMode.FAR -> "放大点阵，适合大镜复测"
                },
                color = Color(0xFFC9EBE4),
                style = MaterialTheme.typography.bodyMedium.copy(lineBreak = LineBreak.Heading),
            )
            Text(
                "全屏试摆",
                color = gold,
                style = MaterialTheme.typography.labelLarge.copy(lineBreak = LineBreak.Heading),
            )
        }
        Canvas(Modifier.weight(1f).height(112.dp)) {
            val h = minOf(size.height * 0.96f, size.width * 1.48f)
            val w = h * 0.48f
            val top = center.y - h / 2
            val left = center.x - w / 2
            val lens = top + h * 0.04f
            val middle = top + h * (if (compact) 0.25f else 0.5f)
            val aim = (lens + middle) / 2
            val mint = Color(0xFF8FF2CB)
            drawRoundRect(
                Color(0xFF74AFA5), Offset(left, top), Size(w, h), CornerRadius(w * 0.14f),
                style = Stroke(width = 1.5.dp.toPx()),
            )
            drawCircle(Color.White, w * 0.042f, Offset(center.x, lens))
            val step = w * when (mode) {
                QuickMode.STANDARD -> 1f / 3f
                QuickMode.SMALL_MIRROR -> 0.2f
                QuickMode.FAR -> 3f / 7f
            }
            for (row in 0..3) for (col in -1..1) {
                drawCircle(mint, step * 0.14f, Offset(center.x + col * step, middle + (row - 1.5f) * step))
            }
            for (side in -1..1 step 2) {
                val start = Offset(center.x + side * w * 0.42f, aim)
                val end = Offset(center.x + side * w * 0.68f, aim)
                drawLine(gold, start, end, strokeWidth = 2.dp.toPx())
            }
        }
    }
}

@Composable
private fun GuideStep(number: String, title: String, body: String) {
    Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        Text(number, color = MaterialTheme.colorScheme.primary, style = MaterialTheme.typography.titleMedium)
        Column(verticalArrangement = Arrangement.spacedBy(3.dp)) {
            Text(
                title, fontWeight = FontWeight.Bold,
                style = MaterialTheme.typography.bodyLarge.copy(lineBreak = LineBreak.Heading),
            )
            CheckNote(body)
        }
    }
}

@Composable
internal fun QuickDemo() {
    var step by remember { mutableIntStateOf(54) }
    val result = remember(step) { QuickTarget.example(step) }
    CheckHeading("模拟示例")
    Text("没有使用相机。切换示例，看看同一组点横向拉开或收拢时读数怎样变化。")
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        for ((dx, label) in listOf(46 to "偏窄", 50 to "等距", 54 to "偏宽")) {
            FilterChip(selected = dx == step, onClick = { step = dx }, label = { Text(label) })
        }
    }
    when (result) {
        is QuickResult.Reading -> ReadingPanel(result, demo = true)
        is QuickResult.Retry -> Text("模拟图未识别。请返回首页。")
    }
}

internal val QuickResult.Direction.label: String
    get() = when (this) {
        QuickResult.Direction.WIDER -> "横向偏宽"
        QuickResult.Direction.NARROWER -> "横向偏窄"
        QuickResult.Direction.SIMILAR -> "间距相近"
    }

internal val QuickResult.Reading.spacing: String
    get() = "横向 ${oneDecimal(horizontalPx)} 像素   /   纵向 ${oneDecimal(verticalPx)} 像素"

@Composable
internal fun ReadingPanel(reading: QuickResult.Reading, demo: Boolean = false) {
    val title = reading.direction.label
    val difference = abs(reading.relativeChange) * 100
    val change = when {
        difference < 0.05 -> "横纵点距基本相同"
        reading.relativeChange > 0 -> "横向点距比纵向大约 ${oneDecimal(difference)}%"
        else -> "横向点距比纵向小约 ${oneDecimal(difference)}%"
    }
    DotPanel(if (demo) "模拟 · $title" else "图案$title", change, (1.0 + reading.relativeChange).toFloat())
    Text(reading.spacing)
    CheckNote("空心圈是等距参考，亮点按本次比例绘制。横纵同倍缩放时，间距也会相近。")
    Text("局部图案未经标定，不能换算成人体宽高变化，也不能证明整面镜子平整。")
    CheckNote("手机角度、镜头和屏幕像素比例都可能影响结果。")
}

internal fun oneDecimal(value: Double) = String.format(Locale.ROOT, "%.1f", value)

/** 空心圆标记等距位置，实点表示本次横纵间距之比；不放大偏差。 */
@Composable
private fun DotPanel(title: String, subtitle: String, ratio: Float) {
    Row(
        Modifier.fillMaxWidth().background(Color(0xFF103D3A), RoundedCornerShape(22.dp)).padding(18.dp),
        horizontalArrangement = Arrangement.spacedBy(12.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(2f), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(title, color = Color.White, style = MaterialTheme.typography.titleLarge)
            Text(subtitle, color = Color(0xFFC9EBE4), style = MaterialTheme.typography.bodyMedium)
        }
        Canvas(Modifier.weight(1f).height(112.dp)) {
            val dy = minOf(size.width / (2.7f * maxOf(ratio, 1f)), size.height / 3.6f)
            val dx = dy * ratio
            for (row in 0..3) for (col in -1..1) {
                val y = center.y + (row - 1.5f) * dy
                drawCircle(
                    Color(0xFF73A9A4), dy * 0.22f, Offset(center.x + col * dy, y),
                    style = Stroke(width = 1.dp.toPx()),
                )
                drawCircle(Color(0xFF8FF2CB), dy * 0.135f, Offset(center.x + col * dx, y))
            }
        }
    }
}
