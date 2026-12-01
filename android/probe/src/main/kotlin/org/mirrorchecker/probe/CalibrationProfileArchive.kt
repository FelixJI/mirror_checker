package org.mirrorchecker.probe

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import org.mirrorchecker.contracts.ContractException
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileInputStream
import java.io.InputStream
import java.io.OutputStream
import java.util.zip.ZipEntry
import java.util.zip.ZipInputStream
import java.util.zip.ZipOutputStream

/**
 * PC 生成的离线标定档案 ZIP：根目录为 index.json 与条目文件（实施方案 §2.2「档案下发」）。
 *
 * 解包与读取均受限：标定档只是小型 JSON，这里给出保守上限，拒绝目录条目、路径分隔、
 * `..`、重名与未登记文件，超限即中止。导入中断或损坏时由 [CalibrationProfileStore]
 * 保证已有档案不受影响。
 */
object CalibrationProfileArchive {
    const val INDEX_NAME = "index.json"
    const val MAX_ENTRIES = 32
    const val MAX_ENTRY_BYTES = 1L shl 20
    const val MAX_TOTAL_BYTES = 4L shl 20

    /** 根目录文件名：字母数字开头，不含路径分隔符，因此不可能越出根目录。 */
    val SAFE_FILE = Regex("^[A-Za-z0-9][A-Za-z0-9._-]*$")

    /** 受限解包并按 calibration-index 契约校验；任何违规抛 [ContractException]。 */
    fun read(input: InputStream, where: String = "标定档案 ZIP"): CalibrationProfile {
        val entries = LinkedHashMap<String, ByteArray>()
        var total = 0L
        ZipInputStream(input.buffered()).use { stream ->
            while (true) {
                val entry = stream.nextEntry ?: break
                val name = entry.name
                if (entry.isDirectory) throw ContractException("$where: 不支持目录条目 $name")
                if (!SAFE_FILE.matches(name)) {
                    throw ContractException("$where: 条目 $name 必须是根目录下的安全文件名（无路径分隔、无 ..）")
                }
                if (entries.containsKey(name)) throw ContractException("$where: ZIP 内存在重名条目 $name")
                if (entries.size >= MAX_ENTRIES) throw ContractException("$where: 条目数超过上限 $MAX_ENTRIES")
                val data = readBounded(stream, MAX_ENTRY_BYTES, "$where: $name")
                total += data.size
                if (total > MAX_TOTAL_BYTES) throw ContractException("$where: 解包总字节数超过上限 $MAX_TOTAL_BYTES")
                entries[name] = data
            }
        }
        return CalibrationProfile.fromIndex(entries, where)
    }

    /** 读取至多 [limit] 字节；超出即抛错，不信任 ZIP 头部声明的大小。 */
    fun readBounded(input: InputStream, limit: Long, where: String): ByteArray {
        val out = ByteArrayOutputStream()
        val buffer = ByteArray(8192)
        var total = 0L
        while (true) {
            val count = input.read(buffer)
            if (count < 0) break
            total += count
            if (total > limit) throw ContractException("$where: 条目超过 $limit 字节上限，已拒绝读取")
            out.write(buffer, 0, count)
        }
        return out.toByteArray()
    }

    /** 从已落盘的档案目录受限读取（index.json 及其登记的条目）。 */
    fun readDirectory(directory: File, where: String): CalibrationProfile {
        val indexPath = File(directory, INDEX_NAME)
        if (!indexPath.isFile) throw ContractException("$where: 缺少 $INDEX_NAME")
        val index = FileInputStream(indexPath).use { readBounded(it, MAX_ENTRY_BYTES, "$where: $INDEX_NAME") }
        val entries = LinkedHashMap<String, ByteArray>()
        entries[INDEX_NAME] = index
        var total = index.size.toLong()
        for (file in referencedFiles(index, where)) {
            val path = File(directory, file)
            if (!path.isFile) throw ContractException("$where: 条目文件 $file 不在档案目录内")
            val data = FileInputStream(path).use { readBounded(it, MAX_ENTRY_BYTES, "$where: $file") }
            total += data.size
            if (total > MAX_TOTAL_BYTES) throw ContractException("$where: 档案目录总字节数超过上限 $MAX_TOTAL_BYTES")
            entries[file] = data
        }
        return CalibrationProfile.fromIndex(entries, where)
    }

    private fun referencedFiles(index: ByteArray, where: String): Set<String> {
        val element = try {
            Json.parseToJsonElement(index.decodeToString())
        } catch (exc: Exception) {
            throw ContractException("$where: $INDEX_NAME JSON 解析失败（${exc.message}）")
        }
        val items = (element as? JsonObject)?.get("items") as? JsonArray
            ?: throw ContractException("$where: items 必须是数组")
        val files = mutableSetOf<String>()
        items.forEach { item ->
            val file = (item as? JsonObject)?.get("file")?.let { (it as? JsonPrimitive)?.content }
            if (file == null || !SAFE_FILE.matches(file)) {
                throw ContractException("$where: 条目 file=$file 必须是根目录下的安全文件名")
            }
            if (file == INDEX_NAME || !files.add(file)) {
                throw ContractException("$where: 条目文件名重复或与 $INDEX_NAME 冲突：$file")
            }
        }
        return files
    }

    /** 生成与 PC 产物同结构的离线档案 ZIP（供测试与回归构造样例）。 */
    fun write(indexBytes: ByteArray, entries: List<Pair<String, ByteArray>>, output: OutputStream) {
        ZipOutputStream(output.buffered()).use { zip ->
            zip.putNextEntry(ZipEntry(INDEX_NAME))
            zip.write(indexBytes)
            zip.closeEntry()
            entries.forEach { (name, bytes) ->
                zip.putNextEntry(ZipEntry(name))
                zip.write(bytes)
                zip.closeEntry()
            }
        }
    }
}
