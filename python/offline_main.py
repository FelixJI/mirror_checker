import sys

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
