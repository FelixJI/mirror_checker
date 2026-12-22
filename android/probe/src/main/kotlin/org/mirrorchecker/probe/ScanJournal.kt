package org.mirrorchecker.probe

import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.nio.file.StandardCopyOption.ATOMIC_MOVE
import java.nio.file.StandardCopyOption.REPLACE_EXISTING

/** 应用私有目录内的模拟扫描快照。由调用者向已完成会话核实每个 station / attempt / 参考系。 */
class ScanJournal(
    private val file: File,
    private val isComplete: (ScanVisit) -> Boolean,
) {
    private companion object {
        val lock = Any()
    }

    internal fun read(
        reference: ScanReference, targets: List<Double>, footprint: Double, limits: ScanLimits,
    ): List<ScanVisit> = synchronized(lock) {
        if (Files.notExists(file.toPath(), NOFOLLOW_LINKS)) return@synchronized emptyList()
        require(Files.isRegularFile(file.toPath(), NOFOLLOW_LINKS))
        DataInputStream(file.inputStream().buffered()).use { input ->
            require(input.readUTF() == "synthetic-scan-v1")
            require(ScanReference(input.readUTF(), input.readUTF(), input.readUTF()) == reference)
            require(input.readDouble() == footprint && input.readInt() == targets.size)
            targets.forEach { require(input.readDouble() == it) }
            require(ScanLimits(input.readLong(), input.readLong(), input.readDouble(),
                input.readDouble(), input.readDouble(), input.readDouble()) == limits)
            val count = input.readInt()
            require(count in 1..targets.size)
            val visits = mutableListOf<ScanVisit>()
            val ids = mutableSetOf<String>()
            repeat(count) { index ->
                val id = input.readUTF()
                require(id.isNotBlank() && ids.add(id))
                val time = input.readLong()
                val corners = List(8) { ScanCorner(input.readDouble(), input.readDouble()) }
                val observation = ScanObservation(time, reference, corners.take(4), corners.drop(4),
                    input.readDouble(), input.readDouble(), input.readDouble(), uniquePose = true, stripsFixed = true)
                val visit = ScanVisit(index, id, observation, reference, visits.lastOrNull()?.attemptId)
                require(isComplete(visit)) { "归档站次与已完成 attempt 不匹配" }
                visits.add(visit)
            }
            require(input.read() == -1)
            visits
        }
    }

    internal fun append(
        reference: ScanReference, targets: List<Double>, footprint: Double, limits: ScanLimits,
        previous: List<ScanVisit>, next: ScanVisit,
    ) = synchronized(lock) {
        check(read(reference, targets, footprint, limits) == previous) { "另一个扫描实例已更新路径" }
        require(isComplete(next)) { "attempt 未完成或未绑定当前站次" }
        val parent = file.absoluteFile.parentFile!!
        check(parent.isDirectory || parent.mkdirs())
        val temp = File.createTempFile("scan-", ".tmp", parent)
        try {
            FileOutputStream(temp).use { stream ->
                val out = DataOutputStream(stream.buffered())
                out.writeUTF("synthetic-scan-v1")
                out.writeUTF(reference.installation)
                out.writeUTF(reference.layout)
                out.writeUTF(reference.world)
                out.writeDouble(footprint)
                out.writeInt(targets.size)
                targets.forEach(out::writeDouble)
                out.writeLong(limits.minStillMs)
                out.writeLong(limits.maxIntervalMs)
                out.writeDouble(limits.maxDriftPx)
                out.writeDouble(limits.maxGyroRadSec)
                out.writeDouble(limits.maxAccelerationMS2)
                out.writeDouble(limits.maxOffsetM)
                out.writeInt(previous.size + 1)
                for (visit in previous + next) {
                    out.writeUTF(visit.attemptId)
                    val frame = visit.observation
                    out.writeLong(frame.timeMs)
                    for (point in frame.left + frame.right) {
                        out.writeDouble(point.xPx)
                        out.writeDouble(point.yPx)
                    }
                    out.writeDouble(frame.centerYM)
                    out.writeDouble(frame.gyroRadSec)
                    out.writeDouble(frame.linearAccelerationMS2)
                }
                out.flush()
                stream.fd.sync()
            }
            Files.move(temp.toPath(), file.toPath(), ATOMIC_MOVE, REPLACE_EXISTING)
        } finally {
            temp.delete()
        }
    }
}
