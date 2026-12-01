package org.mirrorchecker.probe

import org.mirrorchecker.contracts.Contracts
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.nio.file.StandardCopyOption.ATOMIC_MOVE
import java.util.UUID

/**
 * 标定档案的本地持久化：filesDir/calibration-profiles/profile-<calibration_id>/index.json + 条目。
 *
 * - 目录名直接使用与 PC 档案一致的受限 calibration_id（1–41 位，字母数字/下划线/连字符）加固定前缀
 *   `profile-`，不另造任何哈希或映射；列表时目录名与 index.json 的 calibration_id 必须一致。
 * - 导入先完整校验，再写 `importing-<uuid>` 暂存目录，最后原子改名；中途失败只删暂存目录，已有档案不动。
 * - 同一 calibration_id 已有目录时一律保留：内容相同视为已导入（幂等），内容不同或无法读取则拒绝并报出两侧情况，
 *   绝不删除或覆盖旧档；需要更新时由 PC 换用新的 calibration_id。
 * - 导入与中断恢复在同一进程内互斥（多个 Activity 实例共用一把锁），恢复只清理非活跃的暂存目录。
 * - 列表逐目录受限读取；损坏或无关的条目作为问题报出，不影响其他档案。
 * - 档案可离线使用：采集时按 device_config_hash 绑定，不需要电脑在线。
 */
class CalibrationProfileStore(root: File) {
    private val root = root.absoluteFile.normalize()

    private companion object {
        /** 进程内互斥：导入、恢复共用；恢复不会删到进行中的暂存目录。 */
        val lock = Any()
        val activeTemp = mutableSetOf<File>()
        const val PREFIX = "profile-"
        val tempName = Regex("importing-[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}")
        val storedName = Regex("^$PREFIX([A-Za-z0-9][A-Za-z0-9_-]{0,40})\\z")
    }

    data class Listing(val profiles: List<CalibrationProfile>, val problems: List<String>)

    /** 目录名 = 固定前缀 + 受限 calibration_id（与 PC index.json 的 calibration_id 完全一致）。 */
    fun directoryName(calibrationId: String): String {
        require(Contracts.isIdentifier(calibrationId)) { "calibration_id 不是受限标识，不能用作目录名：$calibrationId" }
        return PREFIX + calibrationId
    }

    /** 清理被进程中断的导入暂存目录；进行中的暂存由同进程互斥保护。 */
    fun recoverInterrupted() {
        synchronized(lock) {
            root.listFiles().orEmpty().forEach { directory ->
                if (tempName.matches(directory.name) && directory !in activeTemp &&
                    Files.isDirectory(directory.toPath(), NOFOLLOW_LINKS)
                ) {
                    directory.deleteRecursively()
                }
            }
        }
    }

    fun list(): Listing {
        val profiles = ArrayList<CalibrationProfile>()
        val problems = ArrayList<String>()
        root.listFiles().orEmpty()
            .sortedBy { it.name }
            .forEach { entry ->
                val name = entry.name
                when {
                    tempName.matches(name) -> Unit // 暂存目录：进行中或待恢复，不是档案
                    storedName.matches(name) -> {
                        if (!Files.isDirectory(entry.toPath(), NOFOLLOW_LINKS)) {
                            problems.add("$name 不是目录，已忽略")
                            return@forEach
                        }
                        try {
                            val profile = CalibrationProfileArchive.readDirectory(entry, "档案目录 $name")
                            val expectedId = storedName.matchEntire(name)!!.groupValues[1]
                            if (profile.calibrationId != expectedId) {
                                problems.add("档案目录 $name 的 calibration_id=${profile.calibrationId} 与目录名不一致，已跳过")
                            } else {
                                profiles.add(profile)
                            }
                        } catch (error: Exception) {
                            problems.add("档案目录 $name 无法读取，已跳过：${error.message}")
                        }
                    }
                    else -> problems.add("无关条目 $name，已忽略")
                }
            }
        return Listing(profiles.sortedBy { it.calibrationId }, problems)
    }

    fun find(calibrationId: String): CalibrationProfile? =
        list().profiles.firstOrNull { it.calibrationId == calibrationId }

    /**
     * 全部校验通过后才落盘。已有同 ID 目录一律保留：内容相同视为已导入；否则拒绝并说明两侧情况，
     * 不删除、不覆盖旧档。与 [recoverInterrupted] 及其他导入在同一进程内互斥。
     */
    fun import(profile: CalibrationProfile) {
        synchronized(lock) {
            val target = File(root, directoryName(profile.calibrationId))
            if (Files.exists(target.toPath(), NOFOLLOW_LINKS)) {
                val existing = runCatching {
                    CalibrationProfileArchive.readDirectory(target, "档案目录 ${target.name}")
                }.getOrNull()
                if (existing != null && sameContent(existing, profile)) return
                if (existing == null) {
                    throw IllegalStateException(
                        "目标目录 ${target.name} 已存在但无法读取（损坏或非档案），未覆盖；请保留该目录交回软件侧检查"
                    )
                }
                throw IllegalStateException(
                    "已有同 ID 但内容不同的档案 ${profile.calibrationId}，未覆盖；" +
                        "如需更新请在电脑端换用新的 calibration_id 后再导入"
                )
            }
            check(root.isDirectory || root.mkdirs()) { "无法创建标定档案目录" }
            val temp = File(root, "importing-${UUID.randomUUID()}")
            check(temp.mkdir()) { "无法创建导入暂存目录" }
            activeTemp.add(temp)
            try {
                write(File(temp, CalibrationProfileArchive.INDEX_NAME), profile.indexBytes)
                profile.items.forEach { write(File(temp, it.file), it.bytes) }
                // 目标已存在（含空目录）即拒绝：rename 会替换空目录，这里不删除任何已有目录。
                if (Files.exists(target.toPath(), NOFOLLOW_LINKS)) {
                    throw IllegalStateException("目标目录 ${target.name} 已存在，未覆盖")
                }
                Files.move(temp.toPath(), target.toPath(), ATOMIC_MOVE)
            } finally {
                activeTemp.remove(temp)
                if (temp.exists()) temp.deleteRecursively()
            }
        }
    }

    private fun sameContent(a: CalibrationProfile, b: CalibrationProfile): Boolean =
        a.indexBytes.contentEquals(b.indexBytes) &&
            a.items.size == b.items.size &&
            a.items.zip(b.items).all { (x, y) -> x.kind == y.kind && x.status == y.status && x.file == y.file && x.bytes.contentEquals(y.bytes) }

    private fun write(target: File, bytes: ByteArray) {
        FileOutputStream(target).use {
            it.write(bytes)
            it.fd.sync()
        }
    }
}
