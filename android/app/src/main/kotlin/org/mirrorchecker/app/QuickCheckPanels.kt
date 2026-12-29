package org.mirrorchecker.app

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import org.mirrorchecker.probe.QuickResult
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

@Composable
internal fun QuickGuide(onTools: () -> Unit) {
    Row(
        Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        CheckHeading("镜面快检")
        TextButton(onClick = onTools) { Text("诊断工具") }
    }
    DotPanel("检查局部变形", "用前摄比较镜中点阵的横向和纵向间距。", 1f)
    GuideStep("1", "竖握手机，屏幕正对镜子", "距镜约 25–40 厘米，手机与镜面平行。")
    GuideStep("2", "对准想检查的位置", "用前摄与屏幕中心连线的中点对准。小镜要照全点阵，大镜可分上中下测。")
    GuideStep("3", "握稳，等点阵亮起两次", "屏幕恢复后再移动，点按屏幕可取消。")
    CheckNote("只看这一小块的图案变化。角度和镜头都会影响结果，不能据此断定镜子显胖或显瘦。")
}

@Composable
private fun GuideStep(number: String, title: String, body: String) {
    Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        Text(number, color = MaterialTheme.colorScheme.primary, style = MaterialTheme.typography.titleMedium)
        Column(verticalArrangement = Arrangement.spacedBy(3.dp)) {
            Text(title, fontWeight = FontWeight.Bold)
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

@Composable
internal fun ReadingPanel(reading: QuickResult.Reading, demo: Boolean = false) {
    val title = when (reading.direction) {
        QuickResult.Direction.WIDER -> "横向偏宽"
        QuickResult.Direction.NARROWER -> "横向偏窄"
        QuickResult.Direction.SIMILAR -> "间距相近"
    }
    val difference = abs(reading.relativeChange) * 100
    val change = when {
        difference < 0.05 -> "横纵点距基本相同"
        reading.relativeChange > 0 -> "横向点距比纵向大约 ${oneDecimal(difference)}%"
        else -> "横向点距比纵向小约 ${oneDecimal(difference)}%"
    }
    DotPanel(if (demo) "模拟 · $title" else "图案$title", change, (1.0 + reading.relativeChange).toFloat())
    Text("横向 ${oneDecimal(reading.horizontalPx)} 像素   /   纵向 ${oneDecimal(reading.verticalPx)} 像素")
    CheckNote("空心圈是等距参考，亮点按本次比例绘制。横纵同倍缩放时，间距也会相近。")
    Text("局部图案未经标定，不能换算成人体宽高变化，也不能证明整面镜子平整。")
    CheckNote("手机角度、镜头和屏幕像素比例都可能影响结果。")
}

private fun oneDecimal(value: Double) = String.format(Locale.ROOT, "%.1f", value)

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
