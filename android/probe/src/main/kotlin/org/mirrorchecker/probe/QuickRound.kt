package org.mirrorchecker.probe

enum class QuickPlace { SPOT, UPPER, MIDDLE, LOWER }

enum class RepeatStatus { EMPTY, ONE, SAME_DIRECTION, MIXED }

data class QuickEntry(
    val number: Long,
    val place: QuickPlace,
    val reading: QuickResult.Reading,
)

/** 本轮快检的内存快照。两套点阵共用递增编号，分别限量、分别比较。 */
class QuickRound private constructor(
    private val byMode: Map<QuickMode, List<QuickEntry>>,
    private val nextNumber: Long,
) {
    constructor() : this(emptyMap(), 1L)

    companion object {
        const val LIMIT = 12
    }

    private fun records(mode: QuickMode) = byMode[mode].orEmpty()

    fun entries(mode: QuickMode): List<QuickEntry> = records(mode).toList()

    fun isFull(mode: QuickMode): Boolean = records(mode).size >= LIMIT

    fun add(mode: QuickMode, place: QuickPlace, reading: QuickResult.Reading): QuickRound? {
        if (isFull(mode)) return null
        val updated = records(mode) + QuickEntry(nextNumber, place, reading)
        return QuickRound(byMode + (mode to updated), nextNumber + 1)
    }

    fun remove(mode: QuickMode, number: Long): QuickRound {
        val current = records(mode)
        val remaining = current.filterNot { it.number == number }
        if (remaining.size == current.size) return this
        return QuickRound(byMode + (mode to remaining), nextNumber)
    }

    fun clear(mode: QuickMode): QuickRound = QuickRound(byMode - mode, nextNumber)

    fun status(mode: QuickMode, place: QuickPlace): RepeatStatus {
        val here = records(mode).filter { it.place == place }
        if (here.isEmpty()) return RepeatStatus.EMPTY
        if (here.size == 1) return RepeatStatus.ONE
        val direction = here.first().reading.direction
        return if (here.all { it.reading.direction == direction }) RepeatStatus.SAME_DIRECTION else RepeatStatus.MIXED
    }
}
