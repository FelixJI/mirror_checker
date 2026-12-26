"""离线会话包（自包含 ZIP）的解析与契约校验。

包结构遵循实施方案 §8.1：

    session.json                                   清单、状态与引用
    device.json                                    设备能力与配置快照
    calibration/index.json (+ 条目文件)            本次使用的标定内容
    layout.json                                    条带标记布局与镜面参考关系
    recipe.json                                    采集配方（不可变、带哈希）
    patches/<PID>/attempts/<AID>/attempt.json      一次尝试的绑定与逐帧元数据
    patches/<PID>/attempts/<AID>/frames/*.bin      无损帧数据
    patches/<PID>/attempts/<AID>/observations.json 标记角点、IMU 与初步位姿
    experiment.json                                人工操作记录

校验失败一律抛出 :class:`~mirror_core.contracts.ContractError`，
消息以包内路径开头。缺帧、未知单位、变换维度错误、标定/配置不匹配
都必须给出可定位的明确报错（PR-01 验收项）。
"""

from __future__ import annotations

from contextlib import contextmanager
import re
import zipfile
import zlib
from pathlib import Path
from typing import Any, Callable, Iterator

from .calibration_items import validate_items
from .canonical import sha256_hex, source_object_hash
from .contracts import (
    CAPTURE_STATUSES,
    CALIBRATION_INDEX_PATH,
    ContractError,
    DEVICE_PATH,
    EXPERIMENT_PATH,
    FRAME_FORMATS,
    LAYOUT_PATH,
    PACKAGE_KIND_CAPTURE_SESSION,
    PROVENANCES,
    RECIPE_PATH,
    SESSION_MANIFEST_NAME,
    TRANSFORM_CONVENTION,
    TRANSFER_STATUSES,
    UNIT_ANGLE,
    UNIT_LENGTH,
    UNIT_TIME,
    attempt_json_path,
    check_enum,
    check_ns_timestamp,
    check_number,
    check_positive_int,
    check_rel_path,
    check_schema_version,
    check_sha256,
    check_timestamp_source,
    is_pattern_id,
    json_object,
    observations_json_path,
)
from .transforms import Transform

_PATCHES_PREFIX = "patches/"
_FRAME_FILE_PATTERN = re.compile(r"^frames/[A-Za-z0-9][A-Za-z0-9._-]*$")
_RECOVERY = "请保留原包，重新导出同次记录。若源记录仍冲突，请新建尝试整组重采，不要拼帧。"
_PATTERN_KINDS = ("fringe", "gray", "mask", "white", "black")


class SessionPackage:
    """一个已通过契约校验的采集会话包。

    用 :meth:`open` 打开；任何契约违规都会在打开阶段抛出
    :class:`~mirror_core.contracts.ContractError`。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.session: dict[str, Any] = {}
        self.device: dict[str, Any] = {}
        self.recipe: dict[str, Any] = {}
        self.layout: dict[str, Any] = {}
        self.calibration_id: str | None = None
        self.experiment: dict[str, Any] = {}
        self.attempts: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # 摘要信息
    # ------------------------------------------------------------------

    @property
    def session_id(self) -> str:
        return self.session["session_id"]

    @property
    def provenance(self) -> str:
        return self.session["provenance"]

    @contextmanager
    def frame_reader(self) -> Iterator[Callable[[str], bytes]]:
        """按初验清单核对实际取用的帧，防止同一路径中途换包。"""
        manifest = {entry["path"]: entry for entry in self.session["files"]}
        recovery = "请确认原会话未被替换，找回同批原件后重试。"
        try:
            archive = zipfile.ZipFile(self.path)
        except (OSError, zipfile.BadZipFile) as exc:
            raise ContractError(f"{self.path}: 无法重开会话（{exc}）。{recovery}") from exc

        def read(path: str) -> bytes:
            try:
                entry = manifest[path]
                if archive.getinfo(path).file_size != entry["size_bytes"]:
                    raise ContractError("取样帧大小与初验清单不一致")
                data = archive.read(path)
                _check_manifest_entry(path, entry, data)
                return data
            except (OSError, KeyError, EOFError, RuntimeError, zipfile.BadZipFile, zlib.error, ContractError) as exc:
                raise ContractError(f"{path}: 取样失败（{exc}）。{recovery}") from exc

        with archive:
            yield read

    def check_provenance(self) -> None:
        """标定前再次核对已读对象，阻止只改会话来源就生成另一类档案。"""
        _check_source(self.session, self.device, DEVICE_PATH)
        _check_source(self.session, self.recipe, RECIPE_PATH)
        if self.layout:
            _check_source(self.session, self.layout, LAYOUT_PATH)

    @property
    def capture_status(self) -> str:
        return self.session["capture_status"]

    @property
    def manifest_file_count(self) -> int:
        return len(self.session["files"])

    @property
    def total_frames(self) -> int:
        return sum(len(a.get("frames", [])) for a in self.attempts)

    def summary(self) -> dict[str, Any]:
        """供 CLI/工作台展示的摘要。"""
        summary = {
            "schema_version": self.session["schema_version"],
            "session_id": self.session_id,
            "provenance": self.provenance,
            "capture_status": self.capture_status,
            "transfer_status": self.session["transfer_status"],
            "patches": len(self.session["patches"]),
            "attempts": len(self.attempts),
            "frames": self.total_frames,
            "manifest_files": self.manifest_file_count,
        }
        if "support_status" in self.session:
            summary["support_status"] = self.session["support_status"]
        return summary

    # ------------------------------------------------------------------
    # 打开与校验入口
    # ------------------------------------------------------------------

    @classmethod
    def open(cls, path: str | Path) -> "SessionPackage":
        """打开并完整校验一个会话 ZIP。"""
        path = Path(path)
        try:
            with zipfile.ZipFile(path) as zf:
                infos = zf.infolist()
                names = [info.filename for info in infos]
                entries = {info.filename: zf.read(info.filename) for info in infos}
        except zipfile.BadZipFile as exc:
            raise ContractError(f"{path}: 不是有效的 ZIP 会话包（{exc}）") from exc

        _check_zip_names(names, path)

        if SESSION_MANIFEST_NAME not in entries:
            raise ContractError(f"{path}: 会话缺少 {SESSION_MANIFEST_NAME}")

        package = cls(path)
        _validate(package, entries)
        return package


# ----------------------------------------------------------------------
# 内部校验实现
# ----------------------------------------------------------------------


def _require_entry(entries: dict[str, bytes], path: str) -> bytes:
    if path not in entries:
        raise ContractError(f"{path}: 契约要求的文件不在包内")
    return entries[path]


def _check_zip_names(names: list[str], path: Path) -> None:
    if len(set(names)) != len(names):
        duplicated = sorted({n for n in names if names.count(n) > 1})
        raise ContractError(f"{path}: ZIP 内存在重名条目 {duplicated}")
    for name in names:
        if name.endswith("/"):
            raise ContractError(f"{path}: 不支持目录条目 {name!r}（清单只登记文件）")


def _validate(package: SessionPackage, entries: dict[str, bytes]) -> None:
    try:
        session = json_object(entries[SESSION_MANIFEST_NAME], SESSION_MANIFEST_NAME)
        _validate_session_header(session)
        _validate_manifest(session, entries)
        device = _validate_device(session, entries)
        recipe = _validate_recipe(session, entries, device)
        calibration_id = _validate_calibration(session, entries, device)
        if "applicable_calibration_id" not in recipe or recipe["applicable_calibration_id"] != calibration_id:
            raise ContractError(
                f"{RECIPE_PATH}: applicable_calibration_id={recipe.get('applicable_calibration_id', '未声明')!r}"
                f" 与 {SESSION_MANIFEST_NAME} 的标定 {calibration_id!r} 不一致（未绑定时须显式为 null）"
            )
        layout = _validate_layout(session, entries)
        experiment = _validate_experiment(entries)
        attempts = _validate_patches(session, entries, recipe, calibration_id, device)
    except ContractError as exc:
        raise ContractError(f"{exc}。{_RECOVERY}") from exc

    package.session = session
    package.device = device
    package.recipe = recipe
    package.layout = layout
    package.calibration_id = calibration_id
    package.experiment = experiment
    package.attempts = attempts


def _validate_session_header(session: dict[str, Any]) -> None:
    where = SESSION_MANIFEST_NAME
    check_schema_version(session.get("schema_version"), where)

    if session.get("package_kind") != PACKAGE_KIND_CAPTURE_SESSION:
        raise ContractError(
            f"{where}: package_kind={session.get('package_kind')!r} 不被支持"
            f"（本契约只描述 {PACKAGE_KIND_CAPTURE_SESSION}）"
        )

    for key in ("session_id", "created_utc"):
        if not isinstance(session.get(key), str) or not session[key]:
            raise ContractError(f"{where}: {key} 必须是非空字符串")
    check_enum(session.get("provenance"), PROVENANCES, "provenance", where)
    check_enum(session.get("capture_status"), CAPTURE_STATUSES, "capture_status", where)
    check_enum(session.get("transfer_status"), TRANSFER_STATUSES, "transfer_status", where)

    if "support_status" in session:
        check_enum(session["support_status"], ("diagnostic",), "support_status", where)

    _validate_units(session)
    _validate_coordinate_conventions(session)


def _validate_units(session: dict[str, Any]) -> None:
    where = f"{SESSION_MANIFEST_NAME}: units"
    units = session.get("units")
    if not isinstance(units, dict):
        raise ContractError(f"{where}: 必须是对象")
    if units.get("length") != UNIT_LENGTH:
        raise ContractError(
            f"{where}.length: 未知长度单位 {units.get('length')!r}（契约只允许 {UNIT_LENGTH!r}，米）"
        )
    if units.get("angle") != UNIT_ANGLE:
        raise ContractError(
            f"{where}.angle: 未知角度单位 {units.get('angle')!r}（契约只允许 {UNIT_ANGLE!r}，弧度）"
        )
    if units.get("time") != UNIT_TIME:
        raise ContractError(f"{where}.time: 未知时间单位 {units.get('time')!r}（全局单位应为 {UNIT_TIME!r}，_ns 字段仍为纳秒）")


def _validate_coordinate_conventions(session: dict[str, Any]) -> None:
    where = f"{SESSION_MANIFEST_NAME}: coordinate_conventions"
    conv = session.get("coordinate_conventions")
    if not isinstance(conv, dict):
        raise ContractError(f"{where}: 必须是对象")
    if conv.get("transform") != TRANSFORM_CONVENTION:
        raise ContractError(
            f"{where}.transform: 变换方向约定错误，必须声明为 {TRANSFORM_CONVENTION!r}"
            "（from_frame 坐标变换到 to_frame）"
        )
    for key in ("image_coordinates", "screen_coordinates", "mirror_frame"):
        if not isinstance(conv.get(key), str) or not conv[key]:
            raise ContractError(f"{where}.{key}: 必须是非空字符串说明")


def _validate_manifest(session: dict[str, Any], entries: dict[str, bytes]) -> None:
    where = f"{SESSION_MANIFEST_NAME}: files"
    files = session.get("files")
    if not isinstance(files, list):
        raise ContractError(f"{where}: 必须是数组")

    manifest: dict[str, dict[str, Any]] = {}
    for i, entry in enumerate(files):
        entry_where = f"{where}[{i}]"
        if not isinstance(entry, dict):
            raise ContractError(f"{entry_where}: 必须是对象")
        path = check_rel_path(entry.get("path"), "path", entry_where)
        if path == SESSION_MANIFEST_NAME:
            raise ContractError(f"{entry_where}: 清单不得登记 {SESSION_MANIFEST_NAME} 自身")
        if path in manifest:
            raise ContractError(f"{entry_where}: 清单重复登记 {path}")
        check_sha256(entry.get("sha256"), "sha256", entry_where)
        size = entry.get("size_bytes")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ContractError(f"{entry_where}: size_bytes 必须是非负整数")
        manifest[path] = entry

    zip_names = set(entries) - {SESSION_MANIFEST_NAME}
    missing = sorted(set(manifest) - zip_names)
    if missing:
        raise ContractError(
            f"{where}: 清单中的文件在包内不存在（缺文件/缺帧）: {missing[:3]}"
            f"{' 等' if len(missing) > 3 else ''}"
        )
    extra = sorted(zip_names - set(manifest))
    if extra:
        raise ContractError(
            f"{where}: 包内存在未登记文件: {extra[:3]}{' 等' if len(extra) > 3 else ''}"
        )

    for path, entry in manifest.items():
        data = entries[path]
        _check_manifest_entry(path, entry, data)


def _check_manifest_entry(path: str, entry: dict[str, Any], data: bytes) -> None:
    """初验和再次取用文件时均以同一份会话清单为准。"""
    if len(data) != entry["size_bytes"]:
        raise ContractError(
            f"{path}: 文件大小与清单不一致（清单 {entry['size_bytes']} 字节，实际 {len(data)} 字节）"
        )
    actual = sha256_hex(data)
    if actual != entry["sha256"]:
        raise ContractError(
            f"{path}: 文件 SHA-256 与清单不一致（清单 {entry['sha256']}，实际 {actual}）"
        )


def _check_source(session: dict, document: dict, where: str) -> None:
    if document.get("provenance") != session["provenance"]:
        raise ContractError(
            f"{where}: provenance={document.get('provenance')!r} 与 {SESSION_MANIFEST_NAME} "
            f"的 {session['provenance']!r} 不一致（来源冲突）"
        )


def _check_camera_config(camera: dict, stream: dict, config: dict) -> None:
    """只比较同义字段。raw8 是帧存储格式，设备流格式另记，不把目标帧率当实测值。"""
    for name, value in (("camera_id", camera.get("camera_id")), ("stream.format", stream.get("format"))):
        if not isinstance(value, str) or not value.strip():
            raise ContractError(f"{DEVICE_PATH}: camera.{name} 必须是非空字符串")
    nested = config.get("stream", {})
    if not isinstance(nested, dict):
        raise ContractError(f"{DEVICE_PATH}: device_config.stream 必须是对象")
    if "camera_id" in config and camera["camera_id"] != config["camera_id"]:
        raise ContractError(
            f"{DEVICE_PATH}: camera.camera_id={camera['camera_id']!r} 与 device_config.camera_id={config['camera_id']!r} 不一致"
        )
    for key in ("width_px", "height_px", "format"):
        for obj, prefix, name in ((nested, "stream.", key), (config, "", f"stream_{key}")):
            if name in obj and (type(obj[name]) is not type(stream[key]) or obj[name] != stream[key]):
                raise ContractError(
                    f"{DEVICE_PATH}: camera.stream.{key}={stream[key]!r} 与 device_config.{prefix}{name}={obj[name]!r} 不一致"
                )


def _validate_device(session: dict[str, Any], entries: dict[str, bytes]) -> dict[str, Any]:
    ref = session.get("device")
    if not isinstance(ref, dict) or ref.get("path") != DEVICE_PATH:
        raise ContractError(f"{SESSION_MANIFEST_NAME}: device.path 必须是 {DEVICE_PATH!r}")
    device = json_object(_require_entry(entries, DEVICE_PATH), DEVICE_PATH)
    where = DEVICE_PATH
    check_schema_version(device.get("schema_version"), where)
    _check_source(session, device, where)
    if not isinstance(device.get("device_id"), str) or not device["device_id"].strip():
        raise ContractError(f"{where}: device_id 必须是非空字符串")

    if ref.get("device_id") != device["device_id"]:
        raise ContractError(f"{SESSION_MANIFEST_NAME}: device.device_id={ref.get('device_id')!r} 与 {where} 的 {device['device_id']!r} 不一致")
    config = device.get("device_config")
    if not isinstance(config, dict):
        raise ContractError(f"{where}: device_config 必须是对象（采集配置快照）")
    recomputed = source_object_hash(entries[DEVICE_PATH], field="device_config")
    if device.get("device_config_hash") != recomputed:
        raise ContractError(
            f"{where}: device_config_hash 与 device_config 内容不匹配（配置不匹配；"
            f"登记 {device.get('device_config_hash')!r}，实际 {recomputed!r}）"
        )
    if ref.get("config_hash") != device["device_config_hash"]:
        raise ContractError(
            f"{SESSION_MANIFEST_NAME}: device.config_hash 与 {where} 的 device_config_hash 不一致（配置不匹配）"
        )

    camera = device.get("camera")
    if not isinstance(camera, dict):
        raise ContractError(f"{where}: camera 必须是对象")
    stream = camera.get("stream")
    if not isinstance(stream, dict):
        raise ContractError(f"{where}: camera.stream 必须是对象")
    check_positive_int(stream.get("width_px"), "camera.stream.width_px", where)
    check_positive_int(stream.get("height_px"), "camera.stream.height_px", where)
    _check_camera_config(camera, stream, config)
    if "fps" in stream and stream["fps"] is None:
        if session.get("support_status") != "diagnostic":
            raise ContractError(f"{where}: 仅诊断会话可声明 camera.stream.fps=null")
        target = check_positive_int(stream.get("target_fps"), "camera.stream.target_fps", where)
        min_fps = check_positive_int(stream.get("fps_range_min"), "camera.stream.fps_range_min", where)
        max_fps = check_positive_int(stream.get("fps_range_max"), "camera.stream.fps_range_max", where)
        if not min_fps <= target <= max_fps:
            raise ContractError(f"{where}: camera.stream.target_fps 不在请求范围内")
    elif check_number(stream.get("fps"), "camera.stream.fps", where) <= 0:
        raise ContractError(f"{where}: camera.stream.fps 必须为正数")

    display = device.get("display")
    if not isinstance(display, dict):
        raise ContractError(f"{where}: display 必须是对象")
    luminous = display.get("effective_luminous")
    if not isinstance(luminous, dict):
        raise ContractError(f"{where}: display.effective_luminous 必须是对象")
    if luminous.get("present") is False:
        if session.get("support_status") != "diagnostic" or luminous != {"present": False}:
            raise ContractError(f"{where}: 仅诊断会话可声明 display.effective_luminous.present=false")
    else:
        if "present" in luminous and luminous["present"] is not True:
            raise ContractError(f"{where}: display.effective_luminous.present 必须是布尔值")
        check_number(luminous.get("width_m"), "display.effective_luminous.width_m", where, minimum=0)
        check_number(luminous.get("height_m"), "display.effective_luminous.height_m", where, minimum=0)
    return device


def _validate_recipe(
    session: dict[str, Any], entries: dict[str, bytes], device: dict[str, Any]
) -> dict[str, Any]:
    ref = session.get("recipe")
    if not isinstance(ref, dict) or ref.get("path") != RECIPE_PATH:
        raise ContractError(f"{SESSION_MANIFEST_NAME}: recipe.path 必须是 {RECIPE_PATH!r}")
    recipe = json_object(_require_entry(entries, RECIPE_PATH), RECIPE_PATH)
    where = RECIPE_PATH
    check_schema_version(recipe.get("schema_version"), where)
    _check_source(session, recipe, where)
    if not isinstance(recipe.get("recipe_id"), str) or not recipe["recipe_id"].strip():
        raise ContractError(f"{where}: recipe_id 必须是非空字符串")

    # 旧本地记录可能未登记配方编号，仍须核对下方完整配方内容及每个尝试的绑定。
    if "recipe_id" in ref and ref["recipe_id"] != recipe["recipe_id"]:
        raise ContractError(f"{SESSION_MANIFEST_NAME}: recipe.recipe_id={ref['recipe_id']!r} 与 {where} 的 {recipe['recipe_id']!r} 不一致")
    registered = recipe.get("recipe_hash")
    check_sha256(registered, "recipe_hash", where)
    recomputed = source_object_hash(entries[RECIPE_PATH], exclude="recipe_hash")
    if registered != recomputed:
        raise ContractError(
            f"{where}: recipe_hash 与配方内容不匹配（配置不匹配；"
            f"登记 {registered}，按当前内容计算为 {recomputed}）"
        )
    if ref.get("recipe_hash") != registered:
        raise ContractError(
            f"{SESSION_MANIFEST_NAME}: recipe.recipe_hash 与 {where} 的 recipe_hash 不一致（配置不匹配）"
        )

    patterns = recipe.get("patterns")
    if not isinstance(patterns, list) or not patterns:
        raise ContractError(f"{where}: patterns 必须是非空数组")
    seen_ids: set[str] = set()
    seen_orders: set[int] = set()
    for i, pattern in enumerate(patterns):
        pattern_where = f"{where}: patterns[{i}]"
        if not isinstance(pattern, dict):
            raise ContractError(f"{pattern_where}: 必须是对象")
        pattern_id = pattern.get("pattern_id")
        if not is_pattern_id(pattern_id):
            raise ContractError(f"{pattern_where}: pattern_id={pattern_id!r} 不是合法图案 ID")
        if pattern_id in seen_ids:
            raise ContractError(f"{pattern_where}: pattern_id={pattern_id!r} 重复")
        seen_ids.add(str(pattern_id))
        kind = check_enum(pattern.get("kind"), _PATTERN_KINDS, "kind", pattern_where)
        order = pattern.get("display_order")
        if isinstance(order, bool) or not isinstance(order, int):
            raise ContractError(f"{pattern_where}: display_order 必须是整数")
        if order in seen_orders:
            raise ContractError(f"{pattern_where}: display_order={order} 重复")
        seen_orders.add(order)
        if kind == "fringe":
            check_enum(pattern.get("direction_deg"), (0, 90), "direction_deg", pattern_where)
            check_number(
                pattern.get("frequency_cycles_per_pattern"),
                "frequency_cycles_per_pattern",
                pattern_where,
                minimum=0,
            )
            check_number(pattern.get("phase_shift_rad"), "phase_shift_rad", pattern_where)
        elif kind == "gray":
            check_positive_int(pattern.get("level"), "level", pattern_where)

    repeats = recipe.get("repeats")
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise ContractError(f"{where}: repeats 必须是 >=1 的整数")

    wait = recipe.get("wait_strategy")
    if not isinstance(wait, dict):
        raise ContractError(f"{where}: wait_strategy 必须是对象")
    check_ns_timestamp(wait.get("timeout_ns"), "wait_strategy.timeout_ns", where)

    applicable_cal = recipe.get("applicable_calibration_id")
    if applicable_cal is not None and not isinstance(applicable_cal, str):
        raise ContractError(f"{where}: applicable_calibration_id 必须是字符串或 null")
    camera = recipe.get("camera")
    if not isinstance(camera, dict):
        raise ContractError(f"{where}: camera 必须是对象")
    if not (
        session.get("support_status") == "diagnostic"
        and "exposure_time_ns" in camera
        and camera["exposure_time_ns"] is None
    ):
        check_ns_timestamp(camera.get("exposure_time_ns"), "camera.exposure_time_ns", where)

    applicable_dev = recipe.get("applicable_device_config_hash")
    check_sha256(applicable_dev, "applicable_device_config_hash", where)
    if applicable_dev != device["device_config_hash"]:
        raise ContractError(
            f"{where}: applicable_device_config_hash 与本次 device_config_hash 不匹配（标定/配置不匹配）"
        )
    return recipe


def _check_source_device(source: Any, device: dict, where: str) -> None:
    """与安卓绑定时的 SourceDevice.verify 一致。旧档未提供可用编号时仍需人工确认。"""
    if source is None:
        return
    if not isinstance(source, dict):
        raise ContractError(f"{where}: applicable_conditions.source_device 必须是对象")
    source_id = source.get("device_id")
    if source_id is not None and not isinstance(source_id, str):
        raise ContractError(f"{where}: source_device.device_id 必须是字符串")
    if not source_id or not source_id.strip():
        return

    def text(obj, name):
        value = obj.get(name)
        return value if isinstance(value, str) and value.strip() else None

    def sdk_number(value):
        if type(value) in (int, float):
            return value
        # 安卓旧档还接受可还原为 Int 的十进制和指数形式字符串，如 "033"、"330e-1"。
        if isinstance(value, str):
            value = value.strip(" \t\r\n")
            if not re.fullmatch(r"[+-]?[0-9]+(?:[eE][+-]?[0-9]+)?", value):
                return None
            number = float(value)
            if -(2**31) <= number < 2**31 and number.is_integer():
                return int(number)
        return None

    def recorded(obj):
        android = obj.get("android") if isinstance(obj.get("android"), dict) else {}
        return {
            "device_id": obj["device_id"],
            "model": text(obj, "model"),
            "android.version_release": text(android, "version_release"),
            "android.sdk_int": sdk_number(android.get("sdk_int")),
            "build_fingerprint": text(obj, "build_fingerprint") or text(android, "build_fingerprint"),
        }

    actual = recorded(device)
    for key, expected in recorded(source).items():
        if expected is not None and actual[key] is not None and expected != actual[key]:
            # 固件标识可能包含构建环境信息，仅报告冲突，不把整串值带入提示。
            if key == "build_fingerprint":
                raise ContractError(f"{where}: source_device.build_fingerprint 与 {DEVICE_PATH} 固件标识不一致")
            raise ContractError(f"{where}: source_device.{key}={expected!r} 与 {DEVICE_PATH} 的 {actual[key]!r} 不一致")


def _validate_calibration(
    session: dict[str, Any], entries: dict[str, bytes], device: dict[str, Any]
) -> str | None:
    ref = session.get("calibration")
    if not isinstance(ref, dict) or not isinstance(ref.get("present"), bool):
        raise ContractError(
            f"{SESSION_MANIFEST_NAME}: calibration 必须是含 present 布尔值的对象；"
            "诊断采集可以显式 present=false，但必须声明"
        )
    files = {path.removeprefix("calibration/"): data for path, data in entries.items() if path.startswith("calibration/")}
    if not ref["present"]:
        if ref.get("calibration_id") is not None or "path" in ref or files:
            raise ContractError(
                f"{SESSION_MANIFEST_NAME}: calibration.present=false 时不得指定 calibration_id、路径或保留 calibration/ 文件"
            )
        return None

    if ref.get("path") != CALIBRATION_INDEX_PATH:
        raise ContractError(f"{SESSION_MANIFEST_NAME}: calibration.path 必须是 {CALIBRATION_INDEX_PATH!r}")
    index = json_object(_require_entry(entries, CALIBRATION_INDEX_PATH), CALIBRATION_INDEX_PATH)
    where = CALIBRATION_INDEX_PATH
    check_schema_version(index.get("schema_version"), where)
    _check_source(session, index, where)
    calibration_id = index.get("calibration_id")
    if not isinstance(calibration_id, str) or not calibration_id.strip():
        raise ContractError(f"{where}: calibration_id 必须是非空字符串")
    if ref.get("calibration_id") != calibration_id:
        raise ContractError(
            f"{SESSION_MANIFEST_NAME}: calibration.calibration_id={ref.get('calibration_id')!r} 与 {where} 中的 {calibration_id!r} 不一致"
        )

    conditions = index.get("applicable_conditions")
    if not isinstance(conditions, dict):
        raise ContractError(f"{where}: applicable_conditions 必须是对象")
    if conditions.get("device_config_hash") != device["device_config_hash"]:
        raise ContractError(
            f"{where}: applicable_conditions.device_config_hash 与本次设备配置不匹配（标定/配置不匹配）"
        )
    _check_source_device(conditions.get("source_device"), device, where)
    validate_items(index, files, "calibration")
    return calibration_id


def _validate_layout(session: dict[str, Any], entries: dict[str, bytes]) -> dict[str, Any]:
    ref = session.get("layout")
    if isinstance(ref, dict) and ref.get("present") is False:
        if session.get("support_status") != "diagnostic" or ref != {"present": False} or LAYOUT_PATH in entries:
            raise ContractError(f"{SESSION_MANIFEST_NAME}: 仅诊断会话可声明 layout.present=false 并省略 {LAYOUT_PATH}")
        return {}
    layout = json_object(_require_entry(entries, LAYOUT_PATH), LAYOUT_PATH)
    check_schema_version(layout.get("schema_version"), LAYOUT_PATH)
    _check_source(session, layout, LAYOUT_PATH)
    if not isinstance(layout.get("layout_id"), str) or not layout["layout_id"]:
        raise ContractError(f"{LAYOUT_PATH}: layout_id 必须是非空字符串")
    # 会话清单对 layout 的引用必须与包内 layout.json 一致（独立登记文件没有这一层，由 validate_layout_document 单独校验）
    if (
        not isinstance(ref, dict)
        or ("present" in ref and ref["present"] is not True)
        or ref.get("path") != LAYOUT_PATH
        or ref.get("layout_id") != layout["layout_id"]
    ):
        raise ContractError(f"{SESSION_MANIFEST_NAME}: layout 引用与 {LAYOUT_PATH} 不一致")
    return validate_layout_document(layout, LAYOUT_PATH)


def validate_layout_document(layout: Any, where: str = LAYOUT_PATH) -> dict[str, Any]:
    """校验一份 layout.json 文档（会话包内或独立登记文件共用）。"""
    if not isinstance(layout, dict):
        raise ContractError(f"{where}: 根节点必须是对象")
    check_schema_version(layout.get("schema_version"), where)
    if not isinstance(layout.get("layout_id"), str) or not layout["layout_id"]:
        raise ContractError(f"{where}: layout_id 必须是非空字符串")

    strips = layout.get("strips")
    if not isinstance(strips, list) or not strips:
        raise ContractError(f"{where}: strips 必须是非空数组")
    seen_tags: set[int] = set()
    for s, strip in enumerate(strips):
        strip_where = f"{where}: strips[{s}]"
        if not isinstance(strip, dict):
            raise ContractError(f"{strip_where}: 必须是对象")
        markers = strip.get("markers")
        if not isinstance(markers, list) or not markers:
            raise ContractError(f"{strip_where}: markers 必须是非空数组")
        for m, marker in enumerate(markers):
            marker_where = f"{strip_where}: markers[{m}]"
            if not isinstance(marker, dict):
                raise ContractError(f"{marker_where}: 必须是对象")
            tag = marker.get("tag_id")
            if isinstance(tag, bool) or not isinstance(tag, int):
                raise ContractError(f"{marker_where}: tag_id 必须是整数")
            if tag in seen_tags:
                raise ContractError(f"{marker_where}: tag_id={tag} 在布局内重复")
            seen_tags.add(tag)
            corners = marker.get("corners_layout_m")
            if not isinstance(corners, list) or len(corners) != 4:
                raise ContractError(
                    f"{marker_where}: corners_layout_m 必须是 4 个三维角点（左上/右上/右下/左下，布局系，米）"
                )
            for c, corner in enumerate(corners):
                _check_vector3(corner, f"{marker_where}: corners_layout_m[{c}]")

    mirror_ref = layout.get("mirror_reference")
    if not isinstance(mirror_ref, dict):
        raise ContractError(f"{where}: mirror_reference 必须是对象")
    Transform.from_mapping(mirror_ref.get("T_M_L"), f"{where}: mirror_reference.T_M_L")
    return layout


def _validate_experiment(entries: dict[str, bytes]) -> dict[str, Any]:
    experiment = json_object(_require_entry(entries, EXPERIMENT_PATH), EXPERIMENT_PATH)
    where = EXPERIMENT_PATH
    check_schema_version(experiment.get("schema_version"), where)
    entries_list = experiment.get("entries")
    if not isinstance(entries_list, list):
        raise ContractError(f"{where}: entries 必须是数组")
    for i, entry in enumerate(entries_list):
        if not isinstance(entry, dict) or not isinstance(entry.get("note"), str):
            raise ContractError(f"{where}: entries[{i}] 必须是含 note 字符串的对象")
    return experiment


def _path_segment(obj: dict, key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", value) or value in (".", ".."):
        raise ContractError(f"{where}: {key} 必须是合法的单个路径段")
    return value


def _validate_patches(
    session: dict[str, Any],
    entries: dict[str, bytes],
    recipe: dict[str, Any],
    calibration_id: str | None,
    device: dict[str, Any],
) -> list[dict[str, Any]]:
    patches = session.get("patches")
    if not isinstance(patches, list):
        raise ContractError(f"{SESSION_MANIFEST_NAME}: patches 必须是数组")

    complete = session["capture_status"] == "complete"
    if complete and not patches:
        raise ContractError(f"{SESSION_MANIFEST_NAME}: patches 为空，标记 complete 的会话至少需要一次尝试")

    ordered = sorted(recipe["patterns"], key=lambda p: p["display_order"])
    cycle = [p["pattern_id"] for p in ordered]
    recipe_hash = recipe["recipe_hash"]
    device_hash = device["device_config_hash"]
    stream_w = device["camera"]["stream"]["width_px"]
    stream_h = device["camera"]["stream"]["height_px"]

    all_attempts: list[dict[str, Any]] = []
    referenced: set[str] = set()
    for p, patch in enumerate(patches):
        patch_where = f"{SESSION_MANIFEST_NAME}: patches[{p}]"
        if not isinstance(patch, dict):
            raise ContractError(f"{patch_where}: 必须是对象")
        patch_id = _path_segment(patch, "patch_id", patch_where)
        attempts = patch.get("attempts")
        if not isinstance(attempts, list) or not attempts:
            raise ContractError(f"{patch_where}: attempts 必须是非空数组")
        for a, att_ref in enumerate(attempts):
            att_where = f"{patch_where}: attempts[{a}]"
            if not isinstance(att_ref, dict):
                raise ContractError(f"{att_where}: 必须是对象")
            attempt_id = _path_segment(att_ref, "attempt_id", att_where)
            aj_path = attempt_json_path(patch_id, attempt_id)
            if att_ref.get("path") != aj_path:
                raise ContractError(f"{att_where}: path 必须是 {aj_path!r}")
            if aj_path in referenced:
                raise ContractError(f"{att_where}: 重复的 attempt 路径 {aj_path}")
            referenced.add(aj_path)

            indexed = check_enum(att_ref.get("capture_status"), CAPTURE_STATUSES, "capture_status", att_where)
            attempt = json_object(_require_entry(entries, aj_path), aj_path)
            status = check_enum(attempt.get("capture_status"), CAPTURE_STATUSES, "capture_status", aj_path)
            if complete and status != "complete":
                raise ContractError(f"{aj_path}: 会话标记 complete，但该尝试状态为 {status!r}，未完整落盘")
            if indexed != status:
                raise ContractError(f"{att_where}: capture_status={indexed} 与 {aj_path} 的 capture_status={status} 不一致")
            attempt["_patch_id"] = patch_id
            attempt["_path"] = aj_path
            _validate_attempt(
                attempt,
                entries,
                patch_id,
                attempt_id,
                recipe_hash,
                calibration_id,
                device_hash,
                cycle,
                recipe["repeats"],
                stream_w,
                stream_h,
                referenced=referenced,
                diagnostic=session.get("support_status") == "diagnostic",
            )
            all_attempts.append(attempt)

    for path in entries:
        if path.startswith(_PATCHES_PREFIX) and path not in referenced:
            raise ContractError(f"{path}: patches/ 下的文件未被任何已登记尝试引用")
    return all_attempts


def _validate_attempt(
    attempt: dict[str, Any],
    entries: dict[str, bytes],
    patch_id: str,
    attempt_id: str,
    recipe_hash: str,
    calibration_id: str | None,
    device_hash: str,
    cycle: list[str],
    repeats: int,
    stream_w: int,
    stream_h: int,
    *,
    referenced: set[str],
    diagnostic: bool,
) -> None:
    where = attempt["_path"]
    check_schema_version(attempt.get("schema_version"), where)
    if attempt.get("patch_id") != patch_id or attempt.get("attempt_id") != attempt_id:
        raise ContractError(f"{where}: patch_id/attempt_id 与所在路径不一致")

    # 绑定校验：recipe_hash / calibration_id / device_config_hash（标定与配置不匹配在此报错）
    if attempt.get("recipe_hash") != recipe_hash:
        raise ContractError(
            f"{where}: attempt 绑定的 recipe_hash 与会话配方不一致（标定/配置不匹配；"
            f"attempt={attempt.get('recipe_hash')!r}，配方={recipe_hash!r}）"
        )
    att_cal = attempt.get("calibration_id")
    if "calibration_id" not in attempt or att_cal != calibration_id:
        raise ContractError(
            f"{where}: attempt 未声明 calibration_id 或绑定值 {att_cal!r} 与会话标定 {calibration_id!r} 不一致"
            "（标定/配置不匹配）"
        )
    if attempt.get("device_config_hash") != device_hash:
        raise ContractError(
            f"{where}: attempt 绑定的 device_config_hash 与设备配置不一致（标定/配置不匹配）"
        )

    expected_sequence = attempt.get("expected_frames")
    if not isinstance(expected_sequence, list) or not expected_sequence:
        raise ContractError(f"{where}: expected_frames 必须是非空数组")
    # 先核对实际记录数，避免仅根据配方声明的次数成倍分配内存。
    if len(expected_sequence) != len(cycle) * repeats or any(
        pid != cycle[i % len(cycle)] for i, pid in enumerate(expected_sequence)
    ):
        raise ContractError(
            f"{where}: expected_frames 与配方图案序列不一致（配置不匹配）；"
            "expected_frames 必须按 display_order 排列并乘以 repeats"
        )

    frames = attempt.get("frames")
    if not isinstance(frames, list) or not frames:
        raise ContractError(f"{where}: frames 必须是非空数组")

    actual = []
    for i, frame in enumerate(frames):
        if not isinstance(frame, dict) or not is_pattern_id(frame.get("pattern_id")):
            raise ContractError(f"{where}: frames[{i}]: 缺少合法的 pattern_id")
        actual.append(frame["pattern_id"])
    if actual != expected_sequence:
        counts: dict[str, int] = {}
        for pid in actual:
            counts[pid] = counts.get(pid, 0) + 1
        missing = [pid for pid in cycle if counts.get(pid, 0) < repeats]
        extra = sorted(counts.keys() - set(cycle))
        duplicates = [pid for pid in cycle if counts.get(pid, 0) > repeats]
        details = []
        if missing:
            details.append(f"缺少图案帧 {missing[:3]}{' 等' if len(missing) > 3 else ''}")
        if extra:
            details.append(f"多余图案帧 {extra[:3]}")
        if duplicates:
            details.append(f"重复图案帧 {duplicates[:3]}")
        raise ContractError(
            f"{where}: 帧序列与配方不一致（缺帧/乱序/重复）：{'；'.join(details) or '顺序不匹配'}；"
            f"期望 {len(expected_sequence)} 帧，实际 {len(frames)} 帧"
        )

    base_dir = f"patches/{patch_id}/attempts/{attempt_id}"
    previous = ""
    for i, frame in enumerate(frames):
        frame_where = f"{where}: frames[{i}]"
        if type(frame.get("frame_index")) is not int or frame["frame_index"] != i:
            raise ContractError(
                f"{frame_where}: frame_index={frame.get('frame_index')!r} 与数组下标 {i} 不一致（帧序号必须连续）"
            )
        rel = frame.get("file")
        if not isinstance(rel, str) or not _FRAME_FILE_PATTERN.fullmatch(rel):
            raise ContractError(f"{frame_where}: file={rel!r} 必须形如 'frames/<名称>'（位于本 attempt 目录内）")
        fmt = check_enum(frame.get("format"), FRAME_FORMATS, "format", frame_where)
        w = check_positive_int(frame.get("width_px"), "width_px", frame_where)
        h = check_positive_int(frame.get("height_px"), "height_px", frame_where)
        if (w, h) != (stream_w, stream_h):
            raise ContractError(
                f"{frame_where}: 帧尺寸 {w}x{h} 与设备流配置 {stream_w}x{stream_h} 不一致（配置不匹配）"
            )
        frame_path = f"{base_dir}/{rel}"
        if frame_path in referenced:
            raise ContractError(f"{frame_where}: 重复引用原始文件 {rel!r}")
        referenced.add(frame_path)
        if frame_path not in entries:
            raise ContractError(f"{frame_where}: 帧文件 {frame_path} 不在包内（缺帧）")
        data = entries[frame_path]
        if fmt == "raw8" and len(data) != w * h:
            raise ContractError(
                f"{frame_path}: raw8 帧数据字节数 {len(data)} 与 {w}x{h}={w * h} 不一致"
            )
        timestamp = check_ns_timestamp(frame.get("sensor_timestamp_ns"), "sensor_timestamp_ns", frame_where)
        # 无前导零的十进制字符串可按位数、字典序精确比较，时钟只在本次尝试内比较。
        if (len(timestamp), timestamp) <= (len(previous), previous):
            raise ContractError(f"{frame_where}: sensor_timestamp_ns 必须严格递增（本次尝试内）")
        previous = timestamp
        if not (diagnostic and "exposure_time_ns" in frame and frame["exposure_time_ns"] is None):
            check_ns_timestamp(frame.get("exposure_time_ns"), "exposure_time_ns", frame_where)
        check_timestamp_source(frame.get("timestamp_source"), "timestamp_source", frame_where)

    obs_ref = attempt.get("observations")
    if not isinstance(obs_ref, dict) or obs_ref.get("path") != "observations.json":
        raise ContractError(f"{where}: observations.path 必须是 'observations.json'（本 attempt 目录内）")
    obs_path = observations_json_path(patch_id, attempt_id)
    referenced.add(obs_path)
    observations = json_object(_require_entry(entries, obs_path), obs_path)
    _validate_observations(observations, obs_path)


def _validate_observations(observations: dict[str, Any], where: str) -> None:
    check_schema_version(observations.get("schema_version"), where)

    markers = observations.get("markers")
    if not isinstance(markers, list):
        raise ContractError(f"{where}: markers 必须是数组")
    for i, marker in enumerate(markers):
        marker_where = f"{where}: markers[{i}]"
        if not isinstance(marker, dict):
            raise ContractError(f"{marker_where}: 必须是对象")
        corners = marker.get("corners_image_px")
        if not isinstance(corners, list) or len(corners) != 4:
            raise ContractError(
                f"{marker_where}: corners_image_px 必须是 4 个二维角点（左上/右上/右下/左下，图像系，像素）"
            )
        for c, corner in enumerate(corners):
            _check_vector2(corner, f"{marker_where}: corners_image_px[{c}]")

    imu = observations.get("imu")
    if imu is not None:
        if not isinstance(imu, dict):
            raise ContractError(f"{where}: imu 必须是对象")
        segments = imu.get("segments")
        if not isinstance(segments, list):
            raise ContractError(f"{where}: imu.segments 必须是数组")
        for i, seg in enumerate(segments):
            seg_where = f"{where}: imu.segments[{i}]"
            if not isinstance(seg, dict):
                raise ContractError(f"{seg_where}: 必须是对象")
            check_ns_timestamp(seg.get("t_start_ns"), "t_start_ns", seg_where)
            check_ns_timestamp(seg.get("t_end_ns"), "t_end_ns", seg_where)

    pose = observations.get("preliminary_pose")
    if pose is not None:
        if not isinstance(pose, dict):
            raise ContractError(f"{where}: preliminary_pose 必须是对象")
        transform = pose.get("T_L_C")
        if transform is not None:
            parsed = Transform.from_mapping(transform, f"{where}: preliminary_pose.T_L_C")
            if parsed.from_frame != "L" or parsed.to_frame != "C":
                raise ContractError(
                    f"{where}: preliminary_pose.T_L_C 的 from_frame/to_frame 必须分别是 'L'/'C'"
                )


def _check_vector3(value: object, where: str) -> None:
    if not isinstance(value, list) or len(value) != 3:
        raise ContractError(
            f"{where}: 变换维度错误——必须是 3 个数值分量，"
            f"实际为 {len(value) if isinstance(value, list) else '非数组'} 个"
        )
    for i, v in enumerate(value):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ContractError(f"{where}[{i}]: 分量必须是数值，实际为 {type(v).__name__}")


def _check_vector2(value: object, where: str) -> None:
    if not isinstance(value, list) or len(value) != 2:
        raise ContractError(f"{where}: 必须是 [x, y] 两个数值（图像坐标，像素）")
    for i, v in enumerate(value):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ContractError(f"{where}[{i}]: 分量必须是数值，实际为 {type(v).__name__}")
