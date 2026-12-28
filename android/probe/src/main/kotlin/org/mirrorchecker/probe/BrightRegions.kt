package org.mirrorchecker.probe

/**
 * 在一张亮度掩膜中遍历八连通区域。每次填满 mask 后扫描一次，扫描会清掉访问过的像素。
 * 像素队列在同一次快检内复用，不保留帧的引用。
 */
internal class BrightRegions(private val width: Int, height: Int, capacity: Int) {
    val mask = ByteArray(width * height)
    val pixels = IntArray(capacity)
    var left = 0
        private set
    var right = 0
        private set
    var top = 0
        private set
    var bottom = 0
        private set
    var area = 0
        private set

    /**
     * 测量点需要所有像素，过大时报告失败。排查副图时允许越过大块背景，
     * 用环形队列走完整个区域，避免漏下碎片。队列不足时返回 false，调用者拒读。
     */
    fun collect(start: Int, threshold: Int, allowLarge: Boolean): Boolean {
        left = start % width
        right = left
        top = start / width
        bottom = top
        area = 1
        var head = 0
        pixels[0] = start
        mask[start] = 0
        val lastRow = mask.size / width - 1
        while (head < area) {
            val i = pixels[head++ % pixels.size]
            val x = i % width
            val y = i / width
            left = minOf(left, x)
            right = maxOf(right, x)
            top = minOf(top, y)
            bottom = maxOf(bottom, y)
            for (ny in maxOf(0, y - 1)..minOf(lastRow, y + 1)) {
                for (nx in maxOf(0, x - 1)..minOf(width - 1, x + 1)) {
                    val next = ny * width + nx
                    if ((mask[next].toInt() and 255) < threshold) continue
                    if (area - head == pixels.size || !allowLarge && area == pixels.size) return false
                    mask[next] = 0
                    pixels[area++ % pixels.size] = next
                }
            }
        }
        return true
    }
}
