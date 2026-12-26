"""核对 PC 诊断档三个分析条目的共同来源、尺度和本生成器不能授予的资格。

平铺档案与已绑定标定的另一组采集共用。几何工具可以引用独立会话；
旧版只有标量尺寸、条目名称或说明的 1.0 档案不具备同样的分析依据。
"""

from __future__ import annotations

import json
import math
import sys

from .calibration_readings import center_half_bounds, check_readings
from .contracts import ContractError, check_number, check_positive_int

KIND_CAMERA_INTRINSICS = "camera_intrinsics"
KIND_SCREEN_EXTRINSICS = "screen_extrinsics"
GEOMETRY_FILES = {KIND_CAMERA_INTRINSICS: "camera_intrinsics.json", KIND_SCREEN_EXTRINSICS: "screen_extrinsics.json"}
ANALYZED_FILES = {
    "screen_mapping": "screen_mapping.json",
    "gray_response": "gray_response.json",
    "display_exposure_timing": "display_exposure_timing.json",
}
ALL_KINDS = tuple(GEOMETRY_FILES) + tuple(ANALYZED_FILES)
OBSERVED_CAMERA_FIXED = "fixed"
OBSERVED_CAMERA_REVIEW = "diagnostic_review"
GENERATOR = "mirror_cli calibrate (PR-06)"
ROTATIONS = (0, 90, 180, 270)
_ANALYSIS_KEYS = {
    "m_per_px_x": "screen_mapping",
    "m_per_px_y": "screen_mapping",
    "uncertainty_m_per_px_x": "screen_mapping",
    "uncertainty_m_per_px_y": "screen_mapping",
    "usable_for_quantitative_phase": "gray_response",
    "display_stable_during_exposure": "display_exposure_timing",
}


def _text(value, field, where):
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{where}: {field} 必须是非空字符串")
    return value


def _screen_mapping(body, where):
    for axis, dim in (("x", "width"), ("y", "height")):
        pixels = f"surface_{dim}_px"
        count = check_positive_int(body.get(pixels), pixels, where)
        check_number(count, pixels, where)  # 后续参与浮点除法，过大的整数不可表示
        name = f"effective_luminous_{dim}_m"
        reading = body.get(name)
        if not isinstance(reading, dict):
            raise ContractError(f"{where}: {name} 必须是有效发光尺寸的测量记录")
        _text(reading.get("tool"), f"{name}.tool", where)
        if "resolution_m" in reading:
            check_number(reading["resolution_m"], f"{name}.resolution_m", where, minimum=0)
        for part, target in (("value", f"m_per_px_{axis}"), ("error_estimate_m", f"uncertainty_m_per_px_{axis}")):
            measured = check_number(reading.get(part), f"{name}.{part}", where, minimum=0)
            declared = check_number(body.get(target), target, where, minimum=0)
            expected = measured / count
            if not math.isclose(declared, expected, rel_tol=1e-12):
                raise ContractError(
                    f"{where}: {target}={declared:g} 与 {name}.{part} / {pixels}={expected:g} m/px 不符，"
                    "请核对有效发光尺寸、单位和屏幕像素数后重新生成"
                )
    capture = body.get("rotation_at_capture_deg")
    measured = body.get("rotation_at_measurement_deg")
    for key, value in (("rotation_at_capture_deg", capture), ("rotation_at_measurement_deg", measured)):
        if value is not None and (isinstance(value, bool) or value not in ROTATIONS):
            raise ContractError(f"{where}: {key} 必须为 0、90、180、270 度或未知")
    if capture is not None and measured is not None and capture != measured:
        raise ContractError(f"{where}: rotation_at_capture_deg 与 rotation_at_measurement_deg 不一致，请核对方向")


def _check_analysis_item(kind, doc, where, index):
    # 可选的旧版绑定字段已由 validate_items 核对。本生成器写入的字段不能单独缺失。
    for key in ("schema_version", "kind", "status", "calibration_id", "device_config_hash", "provenance"):
        if key not in doc:
            raise ContractError(f"{where}: 本版分析条目缺少 {key}，请从原会话重新生成")
    if _text(doc.get("created_utc"), "created_utc", where) != index.get("created_utc"):
        raise ContractError(f"{where}: created_utc 与标定索引不一致")
    source = doc.get("source")
    if not isinstance(source, dict) or source.get("generator") != GENERATOR:
        raise ContractError(f"{where}: source.generator 与本版标定分析不一致")
    session_id = _text(source.get("session_id"), "source.session_id", where)
    operator = _text(doc.get("operator"), "operator", where)
    qualification = doc.get("qualification")
    if not isinstance(qualification, dict) or qualification.get("validated") is not False:
        raise ContractError(f"{where}: 诊断条目的 qualification.validated 必须为 false")
    if kind == "screen_mapping":
        _screen_mapping(doc, where)
    if kind == "gray_response" and doc.get("usable_for_quantitative_phase") is not False:
        raise ContractError(f"{where}: usable_for_quantitative_phase 必须为 false，灰阶诊断不能证明定量相位可用")
    if kind == "display_exposure_timing" and doc.get("display_stable_during_exposure") != "unknown":
        raise ContractError(f"{where}: display_stable_during_exposure 必须为 unknown，回调时间不能证明屏幕稳定")
    return session_id, operator


def is_analysis_item(kind, status, body, where):
    """保留旧档兼容。分析专属字段和生成器互相约束，缺一个标签不能降为旧档。"""
    qualification = body.get("qualification")
    if (status != "validated" and isinstance(qualification, dict) and "validated" in qualification
            and qualification["validated"] is not False):
        raise ContractError(f"{where}: qualification.validated 与条目状态 {status} 冲突")
    source = body.get("source")
    generated = isinstance(source, dict) and source.get("generator") == GENERATOR
    for key, expected in _ANALYSIS_KEYS.items():
        if key in body:
            if kind != expected:
                raise ContractError(f"{where}: {key} 属于 {expected}，与 kind={kind} 不符")
            generated = True
    if generated and kind not in ANALYZED_FILES:
        raise ContractError(f"{where}: source.generator 与 kind={kind} 不符")
    return generated


def _check_geometry(geometry, mapping, gray_entry):
    gray_path, gray = gray_entry
    roi = gray["roi"]
    size = None
    for path, doc in geometry.values():
        if "image_size_px" not in doc:
            continue
        value = doc["image_size_px"]
        if (not isinstance(value, list) or len(value) != 2
                or any(type(x) is not int or not 0 < x <= 2147483647 for x in value)):
            raise ContractError(f"{path}: image_size_px 须给出图像宽高的正整数像素数")
        if size is not None and value != size:
            raise ContractError(f"{path}: image_size_px 与另一几何条目不符，请核对相机配置")
        if roi["x1"] > value[0] or roi["y1"] > value[1]:
            raise ContractError(f"{path}: 灰阶 roi 超出 image_size_px 边界，请核对图像和取样区域")
        size = value
    if size and roi["source"].strip().startswith("default_center_half"):
        if (roi["x0"], roi["x1"], roi["y0"], roi["y1"]) != center_half_bounds(*size):
            raise ContractError(f"{gray_path}: roi.source 声明默认中央取样，坐标与 image_size_px 不符")
    extrinsics = geometry.get(KIND_SCREEN_EXTRINSICS)
    if extrinsics is None:
        return
    path, doc = extrinsics
    for axis in ("width_m", "height_m"):
        if axis not in doc:
            continue  # 旧外参可能没有尺寸记录，不能据此补写实测值。
        value = check_number(doc[axis], axis, path, minimum=0)
        reading = mapping["effective_luminous_" + axis]
        expected, tolerance = float(reading["value"]), float(reading["error_estimate_m"])
        if abs(value - expected) > tolerance:
            raise ContractError(f"{path}: {axis}={value:g} m 与屏幕映射实测 {expected:g}±{tolerance:g} m 不符，"
                                "请核对外参所用的屏幕尺寸和单位")


def observed_key(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def observed_value_valid(name: str, value: object) -> bool:
    def camera_int(v):
        return type(v) is int and -(2**31) <= v < 2**31

    if name == "focus_distance_diopters":
        return (type(value) is int and 0 <= value <= sys.float_info.max
                or type(value) is float and math.isfinite(value) and value >= 0)
    if name == "distortion_correction_mode":
        return camera_int(value)
    if name == "crop_region_px":
        return (isinstance(value, dict) and all(camera_int(value.get(k)) for k in ("left", "top", "width", "height"))
                and value["width"] > 0 and value["height"] > 0)
    return value is not None


def _observation_counts(name, field, total, path):
    missing, distinct = field.get("missing_frames", 0), field.get("distinct_values")
    if type(missing) is not int or not 0 <= missing <= total:
        raise ContractError(f"{path}.missing_frames 与总帧数不符")
    available = total - missing
    if "distinct_values" in field and (type(distinct) is not int or not 0 <= distinct <= available):
        raise ContractError(f"{path}.distinct_values 超出可用帧数")
    fixed = field["status"] == OBSERVED_CAMERA_FIXED
    if fixed and (missing or distinct not in (None, 1)):
        raise ContractError(f"{path}: 固定条件要求所有帧有值且一致，请核对 missing_frames 和 distinct_values")
    if not fixed and "missing_frames" in field and distinct is not None:
        if bool(available) != bool(distinct) or (missing == 0 and distinct == 1):
            raise ContractError(f"{path}: diagnostic_review 与 missing_frames、distinct_values 不符")
    if "observed_distinct_values" in field:
        values = field["observed_distinct_values"]
        if (not isinstance(values, list) or len(values) > min(4, available) or not all(observed_value_valid(name, v) for v in values)
                or len({observed_key(v) for v in values}) != len(values)
                or (distinct is not None and len(values) != min(4, distinct))
                or (fixed and observed_key(values) != observed_key([field["value"]]))):
            raise ContractError(f"{path}.observed_distinct_values 与声明的相机条件不符")


def _check_camera(observed, where, total=None):
    if observed is None:
        return
    ow = f"{where}: applicable_conditions.observed_camera"
    if not isinstance(observed, dict) or not isinstance(observed.get("fields"), dict):
        raise ContractError(f"{ow}: 必须是含 fields 的对象")
    if total is not None and (type(observed.get("frames_checked")) is not int or observed["frames_checked"] != total):
        raise ContractError(f"{ow}.frames_checked 与时序记录的 {total} 帧不一致")
    fixed, review = [], []
    for name, field in observed["fields"].items():
        fw = f"{ow}.fields.{name}"
        if not isinstance(field, dict):
            raise ContractError(f"{fw}: 必须是对象")
        status = field.get("status")
        if status == OBSERVED_CAMERA_FIXED:
            if field.get("value") is None:
                raise ContractError(f"{fw}: status=fixed 的字段必须带固定值")
            if not observed_value_valid(name, field["value"]):
                raise ContractError(f"{fw}: 固定值与相机字段类型不符")
            fixed.append(name)
        elif status == OBSERVED_CAMERA_REVIEW:
            if field.get("value") is not None:
                raise ContractError(f"{fw}: diagnostic_review 的字段 value 必须为 null（待复核，不得当作已匹配）")
            review.append(name)
        else:
            raise ContractError(f"{fw}: status 必须是 fixed 或 diagnostic_review，实际 {status!r}")
        if total is not None:
            _observation_counts(name, field, total, fw)
    if observed.get("fixed") != fixed or observed.get("diagnostic_review") != review:
        raise ContractError(f"{ow}: fixed/diagnostic_review 列表与 fields 不一致（档案损坏）")
    status = OBSERVED_CAMERA_REVIEW if review else OBSERVED_CAMERA_FIXED
    if total is not None and "status" in observed and observed["status"] != status:
        raise ContractError(f"{ow}.status 与相机实际状态列表不一致")


def check_evidence(index, statuses, analysis, where, geometry):
    conditions = index["applicable_conditions"]
    if (any(status != "validated" for status in statuses.values())
            and conditions.get("quantitative_ready", False) is not False):
        raise ContractError(f"{where}: quantitative_ready 与合成或初步条目冲突，不能用于定量检测")
    if not analysis:
        _check_camera(conditions.get("observed_camera"), where)
        return
    if any(status == "validated" for status in statuses.values()):
        raise ContractError(f"{where}: 本版诊断档不能授予 validated 资格")
    # 1.0 基础索引可以只写配置与备注。仍核对所有实际分析条目，不补写未知条件。
    if conditions.keys() - {"device_config_hash", "notes"}:
        if conditions.get("quantitative_ready") is not False:
            raise ContractError(f"{where}: 本版诊断档的 quantitative_ready 必须为 false")
        missing = [kind for kind in ALL_KINDS if kind not in statuses]
        claimed = conditions.get("missing_kinds")
        if (not isinstance(claimed, list) or not all(isinstance(s, str) for s in claimed)
                or sorted(claimed) != sorted(missing)):
            raise ContractError(f"{where}: missing_kinds 与已登记条目不符，实际缺项 {missing}，请核对原档并重新生成")

    origins = {}
    for kind in ANALYZED_FILES:
        if kind not in analysis:
            raise ContractError(f"{where}: 缺少 {kind} 分析条目或 source.generator 与分析字段，不能混入其他档案")
        path, body = analysis[kind]
        origins[kind] = _check_analysis_item(kind, body, path, index)
    for i, field in enumerate(("source.session_id", "operator")):
        if len({pair[i] for pair in origins.values()}) != 1:
            raise ContractError(f"{where}: 屏幕映射、灰阶与时序的 {field} 不一致，请保留原件并用同一份记录重新生成")
    timing = analysis["display_exposure_timing"]
    check_readings(analysis["gray_response"], timing)
    _check_camera(conditions.get("observed_camera"), where, timing[1]["frames_total"])
    _check_geometry(geometry, analysis["screen_mapping"][1], analysis["gray_response"])
    session_id, operator = origins["screen_mapping"]
    return {"session_id": session_id, "operator": operator}
