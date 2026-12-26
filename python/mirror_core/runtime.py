"""为既有任务记录取得程序提交和运行依赖锁。离线包不从安装位置猜测版本。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import zipfile
import zlib
from zipimport import zipimporter

from .contracts import ContractError

_COMMIT = re.compile(r"[0-9a-f]{40}")
_LOCK = "python/requirements-lock.txt"
_RECOVER = "请保留原任务目录，改用完整的离线 .pyz 启动包，或在本项目的 Git 检出目录中运行。"


def provenance() -> tuple[str, bytes]:
    """两种入口复用同一份 job 契约。只给有来源的程序创建任务。"""
    loader = __spec__.loader
    if isinstance(loader, zipimporter):
        return _offline(Path(loader.archive))
    return _checkout(Path(__file__).resolve())


def _offline(path: Path) -> tuple[str, bytes]:
    marker, lock = "mirror_core/_offline.json", "mirror_core/requirements-lock.txt"
    try:
        with zipfile.ZipFile(path) as kit:
            names = kit.namelist()
            if names.count(marker) != 1 or names.count(lock) != 1:
                raise ValueError("版本记录或运行依赖锁缺失或重复")
            data = json.loads(kit.read(marker))
            if (not isinstance(data, dict) or len(set(names)) != len(names)
                    or data.get("members") != sorted(set(names) - {marker})):
                raise ValueError("离线程序文件清单不符")
            # 求解模块按需导入，须在认领已有任务之前确认各成员可解压。
            if damaged := kit.testzip():
                raise ValueError(f"离线程序文件损坏：{damaged}")
            content = kit.read(lock)
        if (data.get("format") != "mirror_checker.offline/1"
                or not isinstance(data.get("code_commit"), str) or not _COMMIT.fullmatch(data["code_commit"])
                or not content.strip()):
            raise ValueError("程序提交、格式或运行依赖锁无效")
        return data["code_commit"], content
    except (OSError, ValueError, EOFError, zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
        raise ContractError(f"离线程序无法核对版本（{exc}）。{_RECOVER}") from exc


def _checkout(module: Path) -> tuple[str, bytes]:
    source = module.parent.parent
    root = source.parent
    if source.name != "python" or not (root / ".git").exists():
        raise ContractError(f"当前程序没有可用的版本记录。{_RECOVER}")

    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(name, None)

    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], env=env,
                                       stderr=subprocess.PIPE, text=True, encoding="utf-8").splitlines()

    try:
        checkout, commit = git("rev-parse", "--show-toplevel", "--verify", "HEAD")
        if Path(checkout).resolve() != root or not _COMMIT.fullmatch(commit):
            raise ValueError("程序位置与仓库根目录或提交不符")
        # 例如把 python/ 复制到一个无关仓库的根目录，rev-parse 仍会返回合法的提交。
        required = {"python/mirror_core/jobs.py", _LOCK}
        if set(git("ls-tree", "--name-only", commit, "--", *sorted(required))) != required:
            raise ValueError("当前提交没有登记本项目的任务程序和依赖锁")
        content = (root / _LOCK).read_bytes()
        if not content.strip():
            raise ValueError("运行依赖锁为空")
        return commit, content
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise ContractError(f"无法从检出目录核对程序版本，请检查 Git 和 {_LOCK}。{_RECOVER}") from exc
