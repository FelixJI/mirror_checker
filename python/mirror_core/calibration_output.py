"""在各自的目标目录暂存标定档与已核对内容的报告。"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

from . import calibration
from .contracts import ContractError


def _matches(path: Path, expected: bytes) -> bool:
    """缺失返回 False，只有字节一致的独立普通文件可原样复用。"""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise ContractError(f"{path} 是链接、目录或其他特殊文件，请改用新的输出路径")
    if entry.st_size == len(expected):
        with path.open("rb") as stream:
            if stream.read(len(expected) + 1) == expected:
                return True
    raise ContractError(f"{path} 已存在且内容不同或残缺，请保留原件并改用新的输出路径")


def _publish(source: Path, target: Path) -> None:
    # 已有目标必须由文件系统拒绝，不能用先判断存在再 replace 的方式发布。
    if os.name == "nt":
        os.rename(source, target)
    else:
        os.link(source, target)
        source.unlink()


def publish_pair(
    path: str | Path, report_path: str | Path, index: dict, files: dict[str, bytes],
    report_bytes: bytes, *, device_config_hash: str | None = None,
) -> tuple[Path, list[str]]:
    """先回读两个暂存文件，最后发布 ZIP。"""
    path, report_path = Path(path), Path(report_path)
    try:
        if os.name == "nt" and any(p.name.endswith((" ", ".")) or ":" in p.name for p in (path, report_path)):
            raise ContractError("Windows 输出文件名不能使用尾随空格、尾随句点或数据流")
        if not report_path.parent.is_dir():
            raise ContractError(f"报告父目录不存在或不是目录，请先创建 {report_path.parent}")
        archive = path.parent.resolve() / path.name
        report_file = report_path.parent.resolve() / report_path.name
        if archive == report_file or archive in report_file.parents or report_file in archive.parents:
            raise ContractError("标定 ZIP 和报告的输出路径冲突")
        path.parent.mkdir(parents=True, exist_ok=True)
        with (
            tempfile.TemporaryDirectory(dir=report_path.parent) as report_dir,
            tempfile.TemporaryDirectory(dir=path.parent) as profile_dir,
        ):
            profile, lines = calibration.write_profile_with_summary(
                Path(profile_dir) / "profile.zip", index, files, device_config_hash=device_config_hash
            )
            report = Path(report_dir) / "report.json"
            with report.open("xb") as stream:
                stream.write(report_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            if report.read_bytes() != report_bytes:
                raise ContractError(f"{report_path} 的暂存报告回读不一致")
            # 单 ZIP 写入器在移动到暂存路径前自检，这里核对移动后实际将交付的全部条目。
            entries = calibration.read_archive(profile)
            if entries.pop(calibration.INDEX_NAME, None) != calibration._json_bytes(index) or entries != files:
                raise ContractError(f"{path} 的暂存标定档与本次生成的内容不一致")
            profile_bytes = profile.read_bytes()
            profile_exists = _matches(path, profile_bytes)
            if not _matches(report_path, report_bytes):
                _publish(report, report_path)
                if not profile_exists and not _matches(report_path, report_bytes):
                    raise ContractError("刚写入的报告已缺失，已停止发布 ZIP")
            if not profile_exists:
                _publish(profile, path)
        if not _matches(path, profile_bytes) or not _matches(report_path, report_bytes):
            raise ContractError("发布后回读时文件已缺失")
    except (OSError, ContractError) as exc:
        # 两个目录没有共同的原子提交。按路径删除已发布的文件可能误删其他写入者的原件。
        raise ContractError(
            f"未确认成对输出（{exc}）。请保留并核对已有报告 {report_path} 和 ZIP {path}，"
            "使用相同输入、参数和生成时间重试。如内容不同，请改用两个新路径。"
        ) from exc
    return path, lines
