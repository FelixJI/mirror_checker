package org.mirrorchecker.probe

import kotlin.math.abs

/**
 * 在原始亮度和逐级缩小的画面上复核弱反射。每层只找大小与其点距相符的三列四行。
 * 缩小图只用于拒绝歧义，测量点、点距和方向始终取自原图。各层串行复用同一张掩码。
 */
internal class WeakSpots(
    private val width: Int,
    private val height: Int,
    private val scores: ByteArray,
    private val scale: Int = 1,
) {
    // 尖亮心、相邻亮点和整片抬升的光斑分别拟合，避免混合噪点凑出一套点阵。
    private val sharp = if (scale == 1) SmallGrid(width, height, scores) else null
    private val pairs = SmallGrid(width, height, scores)
    private val broad = SmallGrid(width, height, scores)
    private val grids = listOfNotNull(sharp, pairs, broad)

    // SmallGrid 的一步为 12–28 像素。原图、二分之一、四分之一和八分之一可覆盖快检点距范围。
    private val smaller: WeakSpots? = if (scale < 8 && minOf(width, height) >= 64) {
        WeakSpots((width + 1) / 2, (height + 1) / 2, scores, scale * 2)
    } else null
    private val reduced = smaller?.let { ByteArray(it.width * it.height) }

    fun detect(frame: ByteArray, clearKnown: (Int) -> Unit): Boolean {
        for (grid in grids) grid.reset()
        val size = width * height
        // 先扣除主图再计数。主图在较小的画面里可能单独占满候选上限。
        scores.fill(1, 0, size)
        clearKnown(scale)
        scan(frame)
        for (grid in grids) {
            scores.fill(0, 0, size)
            if (grid.matches()) return true
        }
        if (smaller == null || reduced == null) return false
        // 每个像素取相邻 2×2 的均值。奇数尺寸只重复末行或末列，不丢边缘。
        for (y in 0 until smaller.height) {
            val dy = if (2 * y + 1 < height) width else 0
            for (x in 0 until smaller.width) {
                val i = 2 * (y * width + x)
                val dx = if (2 * x + 1 < width) 1 else 0
                val sum = (frame[i].toInt() and 255) + (frame[i + dx].toInt() and 255) +
                    (frame[i + dy].toInt() and 255) + (frame[i + dy + dx].toInt() and 255)
                reduced[y * smaller.width + x] = ((sum + 2) / 4).toByte()
            }
        }
        return smaller.detect(reduced, clearKnown)
    }

    // 小圆可能只有两个像素的半径。按圆心的位置枚举亮心和紧贴它的八个外圈像素。
    // 亮心占十字、相邻的两三个像素，或像素间的 2×2。偏移量只在每次快检时算一次。
    private class Profile(val core: IntArray, val edge: IntArray)
    private val profiles = ArrayList<Profile>().apply {
        for (dy in -1..1) for (dx in -1..1) {
            val core = ArrayList<Int>()
            val edge = arrayListOf(-width - 1, -width + 1, width - 1, width + 1)
            for (d in intArrayOf(-width, -1, 1, width)) {
                if ((dx == 0 && dy == 0) || d == dx || d == dy * width) {
                    core.add(d)
                    edge.add(2 * d)
                } else edge.add(d)
            }
            add(Profile(core.toIntArray(), edge.toIntArray()))
        }
        add(Profile(
            intArrayOf(1, width, width + 1),
            intArrayOf(-width, -width + 1, -1, width - 1, 2, width + 2, 2 * width, 2 * width + 1),
        ))
    }

    // 普通光斑要求亮心内部、外圈内部各自亮度相近。复核原图小点阵时，
    // 同一圆点也可能明暗不均，按亮心最暗的像素估计对比，避免单个高光抬高读数。
    // 取符合条件的各个亮心中对比最强的一个，随后还要核对整套点阵。
    fun roundPeak(i: Int, frame: ByteArray, before: ByteArray? = null, background: Int = -1): Int {
        fun signal(j: Int): Int {
            val v = frame[j].toInt() and 255
            return if (before == null) v else (v - (before[j].toInt() and 255)).coerceAtLeast(0)
        }
        val strict = background < 0
        val value = signal(i)
        var best = 0
        next@ for (profile in profiles) {
            var low = value
            var high = value
            for (d in profile.core) {
                val v = signal(i + d)
                low = minOf(low, v)
                high = maxOf(high, v)
                if (strict && high - low > 3) continue@next
                if (!strict && low < background + 8) continue@next
            }
            // 正差里的零值可能来自截断，不能作为外圈亮度一致的证据。
            var total = 0
            var brighter = 0
            var least = 255
            var most = 0
            for (d in profile.edge) {
                val v = signal(i + d)
                if (!strict) {
                    if (v < background - 8) continue@next
                    // 明暗分界可能穿过圆点，允许一处外缘比亮心更亮。
                    if (v > low + 2 && ++brighter > 1) continue@next
                    total += v
                    continue
                }
                if (v == 0 || v >= low) continue@next
                least = minOf(least, v)
                most = maxOf(most, v)
                if (most - least > 4) continue@next
            }
            if (strict) return low
            // 八个外圈像素平均至少低两级，按中心一份、外圈三份加权仍高出背景四级。
            val darker = total <= 8 * (low - 2)
            if (darker && 3 * total + 8 * low >= 32 * (background + 4)) {
                if (low == value) return low
                best = maxOf(best, low)
            }
        }
        return best
    }

    // 圆点外缘有阴影时，亮心两像素也能参与成组复核。用背景颗粒的强度调节门槛。
    // 在 15×15 外圈抽取至多 16 个 3×3 小块，比较上边和下边的水平亮度差。
    // 横竖条纹和交错底纹在这两行的差值相等，随机颗粒则会拉大差异。
    private fun aboveNoise(frame: ByteArray, px: Int, py: Int, budget: Int): Boolean {
        fun value(i: Int) = frame[i].toInt() and 255
        var checks = 0
        var total = 0
        for (dy in -6..6 step 3) {
            val y = py + dy
            if (y !in 1 until height - 1) continue
            for (dx in -6..6 step 3) {
                if (abs(dx) != 6 && abs(dy) != 6) continue
                val x = px + dx
                if (x !in 1 until width - 1) continue
                val i = y * width + x
                val top = value(i - width + 1) - value(i - width - 1)
                val bottom = value(i + width + 1) - value(i + width - 1)
                checks++
                // 验证点可能碰到其中一两个小块，单块最多计入噪声上限的两倍。
                total += minOf(12, abs(top - bottom))
                if (3 * total > 16 * budget) return false
            }
        }
        return checks >= 4 && 3 * total <= checks * budget
    }

    private val slopes = IntArray(4 * 15)

    // 规则底纹在相隔两行时可能恰好反相。沿窗口的边取样，看垂直于边的亮度差能否按
    // 同一个周期重复。每条边取 15 个样本。画角只用可见的边，沿边移动取样段直到完全在画内。
    private fun periodic(frame: ByteArray, px: Int, py: Int, budget: Int): Boolean {
        if (width < 15 || height < 15) return false
        fun sample(side: Int, start: Int, step: Int, across: Int) {
            for (a in 0..14) {
                val i = start + a * step
                slopes[15 * side + a] = (frame[i + across].toInt() and 255) - (frame[i - across].toInt() and 255)
            }
        }
        var sides = 0
        val x0 = (px - 7).coerceIn(0, width - 15)
        val y0 = (py - 7).coerceIn(0, height - 15)
        if (px >= 7) sample(sides++, y0 * width + px - 6, width, 1)
        if (px + 7 < width) sample(sides++, y0 * width + px + 6, width, 1)
        if (py >= 7) sample(sides++, (py - 6) * width + x0, 1, width)
        if (py + 7 < height) sample(sides++, (py + 6) * width + x0, 1, width)
        // 每条边至少比较三处，沿用对比与噪声的相对门槛。
        next@ for (length in 3..12) {
            val limit = (15 - length) * sides * budget
            var error = 0
            for (side in 0 until sides) {
                val start = 15 * side
                for (i in start + length until start + 15) {
                    error += minOf(12, abs(slopes[i] - slopes[i - length]))
                    if (3 * error > limit) continue@next
                }
            }
            return true
        }
        return false
    }

    // 分块中值可能被远处的亮带抬高。小圆点只与自身周围 15×15 去掉 7×7 的背景比较。
    // 两个窗口各保留一行横向前缀和，换行时加进底行、减去顶行。画角只计算画内面积。
    private fun scan(frame: ByteArray) {
        fun signal(i: Int) = frame[i].toInt() and 255
        fun patchSum(i: Int): Int {
            var sum = 0
            for (dy in -1..1) for (dx in -1..1) sum += signal(i + dy * width + dx)
            return sum
        }

        fun inspectSpot(i: Int, surround: Int, count: Int) {
            val local = (surround + count - 1) / count
            val contrast = signal(i) - local
            // 缩小后的像素已经取过均值，不能再把颗粒间的单点亮度差当作尖亮心。
            val peak = if (sharp != null && contrast >= 7) roundPeak(i, frame, background = local) else 0
            // 交错纹可能使一半外缘比部分亮心更亮。另查整片亮度，不依赖单像素的次序。
            val core = patchSum(i)
            val raised = contrast >= 7 && (core - 9 * 8) * count >= 9 * surround
            // 至少两个相邻像素突出，取其中较暗者。缩小后，要求有更大的对比，
            // 降低带噪亮纹在缩小图里被误认成一排圆点的概率。
            val adjacent = maxOf(
                maxOf(signal(i - 1), signal(i + 1)), maxOf(signal(i - width), signal(i + width)),
            )
            val paired = minOf(contrast, adjacent - local)
            val px = i % width
            val py = i / width
            val pairMargin = if (scale == 1) 4 else 8
            // 对比至少是外围差异均值的 1.5 倍。差异均值超过六级就不用这一类证据。
            val budget = minOf(18, 2 * paired)
            val distinctPair = paired >= pairMargin &&
                (aboveNoise(frame, px, py, budget) || periodic(frame, px, py, budget))
            if (!distinctPair && !raised && peak == 0) return

            fun visible(x: Int, y: Int) = x in 1 until width - 1 && y in 1 until height - 1
            // 与沿不同方向平移后的 3×3 片区比较，排除延续的亮纹。
            // 阶梯斜纹可能在不同侧延续。若两侧整片都明显不同，即使单个像素
            // 恰好与一侧接近也保留。画面边缘只用看得见的一侧。
            fun isolated(pair: Boolean): Boolean {
                // 只靠相邻两个像素作为亮心时，片区差异要更明显。
                val nearestLimit = if (pair) 36 else 18
                val sideLimit = if (pair) 54 else 45
                fun continues(dx: Int, dy: Int): Boolean {
                    val left = visible(px - dx, py - dy)
                    val right = visible(px + dx, py + dy)
                    val d = dx + dy * width
                    var minus = 0
                    var plus = 0
                    var nearest = 0
                    for (v in -1..1) for (u in -1..1) {
                        val j = i + v * width + u
                        val a = signal(j)
                        val b = if (left) abs(a - signal(j - d)) else 255
                        val c = if (right) abs(a - signal(j + d)) else 255
                        minus += b
                        plus += c
                        nearest += minOf(b, c)
                        if (nearest > nearestLimit || minOf(minus, plus) > sideLimit) return false
                    }
                    return true
                }
                for (d in 3..6) {
                    if (continues(d, 0) || continues(0, d) || continues(d, d) || continues(d, -d)) return false
                }
                for (d in 2..3) {
                    if (continues(2 * d, d) || continues(2 * d, -d) ||
                        continues(d, 2 * d) || continues(d, -2 * d)
                    ) return false
                }
                // 缓斜纹可能隔好几列才上下错开一个像素。
                if (pair && (continues(8, 1) || continues(8, -1) || continues(1, 8) || continues(1, -8))) return false
                return true
            }
            if (distinctPair && isolated(pair = true)) pairs.add(i)
            if ((!raised && peak == 0) || !isolated(pair = false)) return
            // 颗粒噪声常把深色像素夹在高光中间。允许一个边角落在暗底纹上。
            var dim = 0
            for (dy in -1..1) for (dx in -1..1) {
                val sample = signal(i + dy * width + dx)
                if (sample < local - 8 && ++dim > 1) return
            }

            // 点状反射在四条轴线上都应比相邻两片的均值高。缩小后扩大取样间隔，
            // 要求高出六级，以免连续亮纹上的颗粒在这一层排成规则亮点。
            fun aboveSides(dx: Int, dy: Int): Boolean {
                val left = visible(px - dx, py - dy)
                val right = visible(px + dx, py + dy)
                if (!left && !right) return false
                val offset = dy * width + dx
                val a = if (left) patchSum(i - offset) else 0
                val b = if (right) patchSum(i + offset) else 0
                val sides = if (left && right) 2 else 1
                val margin = if (scale == 1) 3 else 6
                return a + b <= sides * (core - 9 * margin)
            }
            val step = if (scale == 1) 3 else 5
            if (raised &&
                aboveSides(step, 0) && aboveSides(0, step) && aboveSides(step, step) && aboveSides(step, -step)
            ) broad.add(i)
            // 若亮心本身明显突出，仍允许边缘更暗。
            if (sharp != null && peak > 0 && surround <= count * (peak - 7)) {
                val margin = if (surround <= count * (peak - 13)) 3 else 5
                if ((core - 9 * margin) * count >= 9 * surround) sharp.add(i)
            }
        }

        val outer = IntArray(width + 1)
        val inner = IntArray(width + 1)
        fun row(prefix: IntArray, y: Int, sign: Int) {
            if (y !in 0 until height) return
            var sum = 0
            for (x in 0 until width) {
                sum += frame[y * width + x].toInt() and 255
                prefix[x + 1] += sign * sum
            }
        }
        for (y in -7 until height - 2) {
            row(outer, y + 7, 1)
            row(outer, y - 8, -1)
            row(inner, y + 3, 1)
            row(inner, y - 4, -1)
            if (y < 2) continue
            val rows = minOf(y + 8, height) - maxOf(y - 7, 0)
            val centerRows = minOf(y + 4, height) - maxOf(y - 3, 0)
            for (x in 2 until width - 2) {
                val i = y * width + x
                if (scores[i].toInt() == 0) continue
                val left = maxOf(x - 7, 0)
                val right = minOf(x + 8, width)
                val start = maxOf(x - 3, 0)
                val end = minOf(x + 4, width)
                val sum = outer[right] - outer[left] - (inner[end] - inner[start])
                val count = rows * (right - left) - centerRows * (end - start)
                if (count > 0 && (signal(i) - 4) * count >= sum) inspectSpot(i, sum, count)
                if (sharp?.full == true || broad.full || pairs.full) return
            }
        }
    }
}
