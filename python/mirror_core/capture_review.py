"""从同一已校验会话的 raw8 字节提取复核证据。报告只保留计数和首次定位。"""

from collections.abc import Callable

from .contracts import ContractError
from .session import SessionPackage


def _brightness(frame: dict, data: bytes) -> dict:
    # DiagnosticSessionStore 只登记这四个整数。旧包可省略，均值由本次读取另算。
    stats = {
        "y_min": min(data),
        "y_max": max(data),
        "y_zero_pixels": data.count(0),
        "y_full_scale_pixels": data.count(255),
    }
    conflicts = {}
    for field, actual in stats.items():
        if field not in frame:
            continue
        registered = frame[field]
        # 这些扩展字段没有经过会话契约的类型检查。不要让 False 等同于 0，
        # 也不要把任意 JSON 树、非有限数或浏览器无法精确表示的大整数复制到报告。
        if type(registered) is not int or registered.bit_length() > 53:
            registered = f"invalid_{type(registered).__name__}"
        if registered != actual:
            conflicts[field] = {"registered": registered, "actual": actual}
    return {**stats, "mean_y": sum(data) / len(data), "conflicts": conflicts}


def _first(summary: dict, key: str, row: dict, **details) -> None:
    if summary[key] is None:
        summary[key] = {
            "attempt_index": row["attempt_index"], "frame_index": row["frame_index"], **details,
        }


def _count_frame(summary: dict, row: dict) -> None:
    if row["conflicts"]:
        summary["conflict_frames"] += 1
        _first(summary, "first_conflict", row, conflicts=row["conflicts"])
    if row["exposure_time_ns"] is None:
        summary["missing_exposure_frames"] += 1
        _first(summary, "first_missing_exposure", row)
    if row["timestamp_source"] == "UNKNOWN":
        summary["unknown_clock_frames"] += 1
        _first(summary, "first_unknown_clock", row, timestamp_source="UNKNOWN")
    for field, first in (("y_zero_pixels", "first_zero"), ("y_full_scale_pixels", "first_full_scale")):
        if row[field]:
            summary[field] += row[field]
            _first(summary, first, row, **{field: row[field]})


def _record_pair(summary: dict, black: dict, white: dict, unchanged: bool) -> None:
    pair = {
        "attempt_index": black["attempt_index"], "cycle_index": black["cycle_index"],
        "black_frame_index": black["frame_index"], "white_frame_index": white["frame_index"],
        "black_mean_y": black["mean_y"], "white_mean_y": white["mean_y"],
        "unchanged": unchanged,
    }
    black["pair"] = white["pair"] = pair
    summary["pairs"] += 1
    if summary["first_pair"] is None:
        summary["first_pair"] = pair
    if unchanged:
        summary["unchanged_pairs"] += 1
        if summary["first_unchanged_pair"] is None:
            summary["first_unchanged_pair"] = pair
    elif pair["white_mean_y"] < pair["black_mean_y"]:
        # 只定位观测事实。不能由亮度方向推断图案错误或重采。
        summary["lower_white_pairs"] += 1
        if summary["first_lower_white_pair"] is None:
            summary["first_lower_white_pair"] = pair


def _action(session: dict, summary: dict) -> str:
    status = session["capture_status"]
    if status == "collecting":
        return "wait"
    if status == "aborted":
        return "recover"
    if summary["conflict_frames"]:
        return "check_export"
    if session.get("transfer_status") == "transferring":
        return "check_transfer"
    if summary["unchanged_pairs"]:
        return "retake"
    return "review"


def inspect_capture(package: SessionPackage, read_frame: Callable[[str], bytes]) -> tuple[dict, list[dict]]:
    """按会话中的尝试、帧顺序读取原包，返回有界摘要和逐帧详情。所有下标从零开始。

    读包器已核对配方循环、尺寸、文件归属及完整会话中每次尝试的完成状态。
    只在每循环明确各有一帧黑、一帧白时配对。相同仅表示这两个原始数组没有变化。
    """
    summary = {
        "version": "raw8-1", "attempts": len(package.attempts), "frames": package.total_frames,
        "pairs": 0, "unchanged_pairs": 0, "first_pair": None, "first_unchanged_pair": None,
        "lower_white_pairs": 0, "first_lower_white_pair": None,
        "conflict_frames": 0, "first_conflict": None,
        "missing_exposure_frames": 0, "first_missing_exposure": None,
        "unknown_clock_frames": 0, "first_unknown_clock": None,
        "mixed_clock_attempts": 0, "first_mixed_clock": None,
        "y_zero_pixels": 0, "first_zero": None,
        "y_full_scale_pixels": 0, "first_full_scale": None,
    }
    kinds = {p["pattern_id"]: p["kind"] for p in package.recipe["patterns"]}
    roles = list(kinds.values())
    pairable = roles.count("black") == roles.count("white") == 1
    rows = []
    for attempt_index, attempt in enumerate(package.attempts):
        base = attempt["_path"].rsplit("/", 1)[0]
        initial_source = attempt["frames"][0]["timestamp_source"]
        mixed = False
        pending = None
        for frame in attempt["frames"]:
            path = f"{base}/{frame['file']}"
            data = read_frame(path)
            if len(data) != frame["width_px"] * frame["height_px"]:
                raise ContractError(f"{path}: 复核读取的 raw8 字节数与帧尺寸不符")
            kind = kinds[frame["pattern_id"]]
            row = {
                "attempt_index": attempt_index, "patch_id": attempt["patch_id"],
                "attempt_id": attempt["attempt_id"], "capture_status": attempt["capture_status"],
                "frame_index": frame["frame_index"], "cycle_index": frame["frame_index"] // len(kinds),
                "pattern_id": frame["pattern_id"], "kind": kind, "path": path,
                "width_px": frame["width_px"], "height_px": frame["height_px"],
                "sensor_timestamp_ns": frame["sensor_timestamp_ns"],
                "timestamp_source": frame["timestamp_source"], "exposure_time_ns": frame["exposure_time_ns"],
                "pair": None, **_brightness(frame, data),
            }
            rows.append(row)
            _count_frame(summary, row)
            if not mixed and row["timestamp_source"] != initial_source:
                mixed = True
                summary["mixed_clock_attempts"] += 1
                _first(summary, "first_mixed_clock", row, initial_source=initial_source,
                       timestamp_source=row["timestamp_source"])

            if pairable and kind in ("black", "white"):
                # 即使黑白之间隔着其他图案，也只暂存当前循环的第一张黑/白原帧。
                if pending is None or pending[0]["cycle_index"] != row["cycle_index"]:
                    pending = row, data
                else:
                    black, white = (row, pending[0]) if kind == "black" else (pending[0], row)
                    _record_pair(summary, black, white, data == pending[1])
                    pending = None
            del data  # 读取下一张前只让待配对的原帧保留引用。
    summary["action"] = _action(package.session, summary)
    return summary, rows
