"""平铺档案与会话内 calibration/ 共用的条目绑定校验。"""

from __future__ import annotations

from .calibration_evidence import GEOMETRY_FILES, check_evidence, is_analysis_item
from .contracts import ContractError, check_enum, json_object
from .geometry_evidence import check_geometry_evidence

INDEX_NAME = "index.json"
ITEM_STATUSES = ("synthetic", "preliminary", "validated")


def validate_items(index: dict, entries: dict[str, bytes], where: str) -> dict[str, str]:
    """会话入口仅需要各条目的校验结果，保留原方法的返回类型。"""
    return inspect_items(index, entries, where)[0]


def inspect_items(index: dict, entries: dict[str, bytes], where: str) -> tuple[dict[str, str], dict[str, str] | None]:
    """调用方已检查索引来源、配置和归档路径。entries 以档案目录为根，包含 index.json。"""
    iw = f"{where}/{INDEX_NAME}"
    provenance = index["provenance"]
    bound = index["applicable_conditions"]["device_config_hash"]
    items = index.get("items")
    if not isinstance(items, list) or not items:
        raise ContractError(f"{iw}: items 必须是非空数组")
    statuses: dict[str, str] = {}
    analysis = {}
    geometry = {}
    listed: set[str] = set()
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise ContractError(f"{iw}: items[{i}] 必须是对象")
        item_where = f"{iw}: items[{i}]"
        kind, status, file_name = item.get("kind"), item.get("status"), item.get("file")
        if not isinstance(kind, str) or not kind:
            raise ContractError(f"{item_where}: kind 必须是非空字符串")
        if kind in statuses:
            raise ContractError(f"{item_where}: kind={kind!r} 重复")
        check_enum(status, ITEM_STATUSES, "status", item_where)
        if (provenance == "synthetic") != (status == "synthetic"):
            raise ContractError(f"{item_where}: status={status!r} 与 provenance={provenance!r} 不一致")
        # 两个入口均已核对各自的安全路径。会话包允许以 .、_ 或 - 开头的文件名。
        if not isinstance(file_name, str) or not file_name or "/" in file_name:
            raise ContractError(f"{item_where}: file 必须是单个文件名")
        if file_name == INDEX_NAME or file_name in listed:
            raise ContractError(f"{item_where}: 条目文件名重复或与 {INDEX_NAME} 冲突：{file_name}")
        if file_name not in entries:
            raise ContractError(f"{item_where}: 条目文件 {file_name} 不在 ZIP 内")
        listed.add(file_name)
        statuses[kind] = status
        body = json_object(entries[file_name], f"{where}/{file_name}")
        bindings = {"kind": kind, "status": status, "provenance": provenance, "device_config_hash": bound,
                    "calibration_id": index["calibration_id"], "schema_version": index["schema_version"]}
        for key, expected in bindings.items():
            if key in item and item[key] != expected:
                raise ContractError(f"{item_where}: {key}={item[key]!r} 与索引登记的 {expected!r} 不一致")
            if key in body and body[key] != expected:
                raise ContractError(f"{where}/{file_name}: {key}={body[key]!r} 与索引登记的 {expected!r} 不一致（档案损坏）")
        path = f"{where}/{file_name}"
        if is_analysis_item(kind, status, body, path):
            analysis[kind] = path, body
        elif kind in GEOMETRY_FILES:
            try:
                check_geometry_evidence(kind, body, path)
            except ContractError as exc:
                raise ContractError(
                    f"{exc}。请保留原档，核对原始观测与独立测距，重新解算后另存。传输不全时请先重传原档。"
                ) from exc
            geometry[kind] = path, body
    extra = sorted(set(entries) - listed - {INDEX_NAME})
    if extra:
        raise ContractError(f"{iw}: ZIP 内存在未登记条目 {extra}（每个文件都必须列在 index.items 中）")
    return statuses, check_evidence(index, statuses, analysis, iw, geometry)
