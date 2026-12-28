package org.mirrorchecker.probe

import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * 弱反射的外圈会随底纹起伏。这里单独复核小亮心能否组成三列四行，
 * 避免让零散噪点参与普通光斑的位移统计。只决定是否重拍，不参与测量。
 */
internal class SmallGrid(private val width: Int, private val height: Int, private val scores: ByteArray) {
    // 半径约两个像素，按快检点距和半径比例留出取整余量。
    private companion object {
        const val MIN_STEP = 12
        const val MAX_STEP = 28
        // 十字的两个对端和其余六处，平均每处至多偏差 1 平方像素。
        const val MAX_SQUARED_ERROR = 8
    }

    private val candidates = IntArray(maxOf(256, width * height / 32))
    private val next = IntArray(candidates.size)
    private val columns = (width + MAX_STEP - 1) / MAX_STEP
    private val rows = (height + MAX_STEP - 1) / MAX_STEP
    private val heads = IntArray(columns * rows)
    private val lines = IntArray(512)
    private val far = IntArray(lines.size)
    private var count = 0

    val full get() = count > candidates.size

    fun reset() {
        count = 0
    }

    fun add(index: Int) {
        if (count < candidates.size) candidates[count] = index
        count++
    }

    // 各处光照可能不同。标记候选并去掉主图后，只核对相对位置。过密时拒读。
    fun matches(clearKnown: () -> Unit): Boolean {
        if (count < 11) return false
        if (full) return true
        for (i in 0 until count) scores[candidates[i]] = 1
        clearKnown()
        // 每格边长等于最大一步。只需检查相邻九格，避免反复扫描整幅图。
        heads.fill(-1)
        for (i in 0 until count) {
            val p = candidates[i]
            if (scores[p].toInt() == 0) continue
            val cell = p / width / MAX_STEP * columns + p % width / MAX_STEP
            next[i] = heads[cell]
            heads[cell] = i
        }
        for (i in 0 until count) {
            val p = candidates[i]
            if (scores[p].toInt() != 0 && crosses(p)) return true
        }
        return false
    }

    // 两条近似正交、各有三个圆点的线段在 p 相交。
    private fun crosses(p: Int): Boolean {
        val x = p % width
        val y = p / width
        val col = x / MAX_STEP
        val row = y / MAX_STEP
        var size = 0
        for (r in maxOf(0, row - 1)..minOf(rows - 1, row + 1)) {
            for (c in maxOf(0, col - 1)..minOf(columns - 1, col + 1)) {
                var j = heads[r * columns + c]
                while (j >= 0) {
                    val q = candidates[j]
                    j = next[j]
                    if (q >= p) continue
                    val ax = x - q % width
                    val ay = y - q / width
                    val a2 = ax * ax + ay * ay
                    if (a2 !in MIN_STEP * MIN_STEP..MAX_STEP * MAX_STEP) continue
                    val opposite = closest(x + ax, y + ay)
                    if (opposite < 0) continue
                    for (k in 0 until size) {
                        val bx = x - lines[k] % width
                        val by = y - lines[k] / width
                        val b2 = bx * bx + by * by
                        if (maxOf(a2, b2) > 2 * minOf(a2, b2) ||
                            4 * abs(ax * bx + ay * by) > maxOf(a2, b2)
                        ) continue
                        if (fits(p, q, opposite, lines[k], far[k])) return true
                    }
                    if (size == lines.size) return true
                    far[size] = opposite
                    lines[size++] = q
                }
            }
        }
        return false
    }

    // 两个像素左右的取整误差。优先使用最接近预测位置的实际候选。
    private fun closest(x: Int, y: Int): Int {
        var nearest = -1
        var cost = 6
        for (row in maxOf(0, y - 2)..minOf(height - 1, y + 2)) {
            for (col in maxOf(0, x - 2)..minOf(width - 1, x + 2)) {
                val i = row * width + col
                if (scores[i].toInt() == 0) continue
                val distance = (col - x) * (col - x) + (row - y) * (row - y)
                if (distance < cost) {
                    if (distance == 0) return i
                    nearest = i
                    cost = distance
                }
            }
        }
        return nearest
    }

    // 从两条线的端点估计中心和步长，再查四个角与任意一侧的第四排。
    // 已有十字形五个点，其余七个中至少再命中六个。
    private fun fits(center: Int, p: Int, q: Int, r: Int, s: Int): Boolean {
        val x = (p % width + q % width + r % width + s % width) / 4.0
        val y = (p / width + q / width + r / width + s / width) / 4.0
        val ax = (q % width - p % width) / 2.0
        val ay = (q / width - p / width) / 2.0
        val bx = (s % width - r % width) / 2.0
        val by = (s / width - r / width) / 2.0
        // 拟合偏差按像素距离的平方累加。七个外围点只忽略偏差最大的一处。
        fun error(i: Int, j: Int): Int {
            val col = (x + i * ax + j * bx).roundToInt()
            val row = (y + i * ay + j * by).roundToInt()
            val point = closest(col, row)
            if (point < 0) return MAX_SQUARED_ERROR + 1
            val dx = col - point % width
            val dy = row - point / width
            return dx * dx + dy * dy
        }

        // 十字两轴的对端也必须落在预测位置附近，防止先用偶合的散点拼出歪斜的十字。
        fun across(a: Int, b: Int): Int {
            val dx = a % width + b % width - 2 * (center % width)
            val dy = a / width + b / width - 2 * (center / width)
            return dx * dx + dy * dy
        }
        var baseCost = across(p, q) + across(r, s)
        if (baseCost > MAX_SQUARED_ERROR) return false
        var worst = 0
        for (i in -1..1 step 2) for (j in -1..1 step 2) {
            val e = error(i, j)
            baseCost += e
            worst = maxOf(worst, e)
            if (baseCost - worst > MAX_SQUARED_ERROR) return false
        }
        fun fourth(d: Int, vertical: Boolean): Boolean {
            var cost = baseCost
            var outlier = worst
            for (k in -1..1) {
                val e = if (vertical) error(d, k) else error(k, d)
                cost += e
                outlier = maxOf(outlier, e)
            }
            return cost - outlier <= MAX_SQUARED_ERROR
        }
        return fourth(-2, false) || fourth(2, false) || fourth(-2, true) || fourth(2, true)
    }
}
