"""从本仓已提交的 HEAD 构建可移动的 Mirror Checker 离线包。"""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parent
PACKAGES = ("python/mirror_cli/", "python/mirror_core/")
LOCK = "python/requirements-lock.txt"
ENTRY = """import sys

if sys.version_info < (3, 11):
    raise SystemExit("Mirror Checker requires Python 3.11+")

try:
    from importlib.util import find_spec

    # 不允许残缺的包从 PYTHONPATH 或其他安装借用程序和版本。
    for package in ("mirror_core", "mirror_cli"):
        spec = find_spec(package)
        if spec is None or getattr(spec.loader, "archive", None) != __spec__.loader.archive:
            raise ImportError(f"{package} 不在当前离线包中")
    from mirror_core.runtime import provenance

    # 工作台页面和表单可能在打开任务库之前读取，所有命令共用启动检查。
    provenance()
    from mirror_cli.__main__ import main
except Exception as exc:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(f"离线程序启动或版本检查失败（{exc}）。请保留原任务目录，改用完整的离线 .pyz 启动包。") from None

raise SystemExit(main(sys.argv[1:] or ["workbench"]))
""".encode("utf-8")


def _git(*args: str) -> bytes:
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(name, None)
    try:
        return subprocess.check_output(["git", *args], cwd=ROOT, stderr=subprocess.PIPE, env=env)
    except FileNotFoundError as exc:
        raise ValueError("构建需要 Git，请安装并确认 git 位于 PATH 中") from exc
    except subprocess.CalledProcessError as exc:
        raise ValueError("请在 mirror_checker 完整的本地 Git 检出中构建，确认 HEAD 和所需文件均可用") from exc


def _snapshot() -> tuple[str, dict[str, bytes]]:
    root, revision = _git("rev-parse", "--show-toplevel", "--verify", "HEAD^{commit}").splitlines()
    if Path(os.fsdecode(root)).resolve() != ROOT or not re.fullmatch(rb"[0-9a-f]{40}", revision):
        raise ValueError("请从 mirror_checker 的 Git 仓库根目录构建，不能借用上层仓库的版本")
    commit = revision.decode("ascii")
    # 用同一个提交导出程序与锁，保留 Git 检出时的文本换行规则。
    data = _git("archive", "--format=zip", commit, "--", "LICENSE", LOCK, *PACKAGES)
    files = {}
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        for info in source.infolist():
            path = info.filename
            if path == "LICENSE":
                name = path
            elif path == LOCK:
                name = "mirror_core/requirements-lock.txt"
            elif path.startswith(PACKAGES) and path.endswith((".py", ".html", ".js")):
                name = path.removeprefix("python/")
            else:
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"提交中的运行文件不能是符号链接：{path}")
            files[name] = source.read(info)
    required = {
        "LICENSE", "mirror_core/requirements-lock.txt", "mirror_core/__init__.py",
        "mirror_core/jobs.py", "mirror_core/runtime.py", "mirror_core/optics/__init__.py",
        "mirror_core/measurement_form.py", "mirror_core/measurement_form.html", "mirror_core/measurement_form.js",
        "mirror_cli/__init__.py", "mirror_cli/__main__.py", "mirror_cli/workbench.py", "mirror_cli/workbench.html",
    }
    missing = required - files.keys()
    if missing:
        raise ValueError(f"请改用支持离线运行的完整提交，当前提交缺少：{', '.join(sorted(missing))}")
    if not files["mirror_core/requirements-lock.txt"].strip():
        raise ValueError("提交中的运行依赖锁为空，请检查 python/requirements-lock.txt")
    files["__main__.py"] = ENTRY
    files["mirror_core/_offline.json"] = json.dumps({
        "format": "mirror_checker.offline/1", "code_commit": commit,
        "members": sorted(files),
    }).encode("utf-8")
    return commit, files


def build(output: Path) -> str:
    if output.suffix.lower() != ".pyz":
        raise ValueError("--output 必须指定 .pyz 文件")
    if os.path.lexists(output):
        raise FileExistsError(f"输出已存在，请换一个文件名：{output}")
    commit, files = _snapshot()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        temp = Path(staging) / "offline.tmp"
        with temp.open("wb") as stream:
            with zipfile.ZipFile(stream, "w") as app:
                for name, data in files.items():
                    app.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
            stream.flush()
            os.fsync(stream.fileno())
        # 即使构建期间别人创建了同名文件，也要让发布失败。
        if os.name == "nt":
            os.rename(temp, output)
        else:
            os.link(temp, output)
    return commit


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="新建的 .pyz 文件路径")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("构建需要 Python 3.11+")
    try:
        commit = build(args.output)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        parser.error(str(exc))
    print(f"离线包仅含已提交版本的程序和资源，未包含工作区改动。来源提交 {commit}")
    print(f'使用 Python 3.11+ 启动工作台：python "{args.output}"')
    print(f'查看命令：python "{args.output}" --help')
    return 0


if __name__ == "__main__":
    sys.exit(main())
