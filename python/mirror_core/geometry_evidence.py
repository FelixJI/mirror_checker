"""生成、重开和嵌入标定档时共用的外部几何条目校验。"""

from __future__ import annotations

import math
from typing import Any

from .calibration_geometry import MIN_OBSERVABILITY_RATIO, read_parameter_uncertainty
from .contracts import ContractError, check_number
from .transforms import Transform

KIND_CAMERA_INTRINSICS = "camera_intrinsics"
KIND_SCREEN_EXTRINSICS = "screen_extrinsics"
_PIXEL_ORIGIN = "top_left_pixel_corner"
_SPLITS = ("fit", "holdout")
_ORTHONORMAL_TOL = 1e-6
_EVIDENCE_FIELDS = {
    "views", "max_pose_rms_px", "camera_matrix_px", "observability_ratio",
    "T_C_D", "independent_center_distance", "center_distance_error_m",
}


def check_geometry_evidence(
    kind: str, doc: dict, where: str, *, measurement: dict | None = None, required: bool = False
) -> bool:
    """核对单条解算记录。生成时要求完整记录，重开时旧式 K、畸变、尺寸和标量返回 False。

    调用方负责与会话或索引比对绑定。外部工具不必提供 calibration_id。
    仅生成时有独立的实测输入可与外参宽高比对。
    """
    if kind not in (KIND_CAMERA_INTRINSICS, KIND_SCREEN_EXTRINSICS):
        return False
    if not isinstance(doc, dict):
        raise ContractError(f"{where}: 根节点必须是对象")
    if not required and _EVIDENCE_FIELDS.isdisjoint(doc):
        return False
    if doc.get("kind") != kind:
        raise ContractError(f"{where}: kind 必须为 {kind}")
    for key in ("schema_version", "status", "provenance", "device_config_hash"):
        _text(doc.get(key), where, key)
    size = doc.get("image_size_px")
    if not isinstance(size, list) or len(size) != 2:
        raise ContractError(f"{where}: image_size_px 必须包含宽和高")
    for i, value in enumerate(size):
        if type(value) is not int or not 0 < value < 2**31:
            raise ContractError(f"{where}: image_size_px[{i}] 必须为正的 32 位整数")
    limit = _number(doc.get("max_pose_rms_px"), where, "max_pose_rms_px", positive=True)
    if kind == KIND_CAMERA_INTRINSICS:
        _validate_camera_intrinsics(doc, where, size, limit)
    else:
        _validate_screen_extrinsics(doc, where, limit, measurement)
    _geometry_uncertainty(doc, where)
    return True


def _text(value: Any, where: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{where}: {name} 必须是非空字符串，实际为 {value!r}")
    return value


def _number(value: Any, where: str, name: str, *, positive: bool = False) -> float:
    return check_number(value, name, where, minimum=0 if positive else None)


def _vector3(value: Any, where: str, name: str) -> list[float]:
    if not isinstance(value, list) or len(value) != 3:
        raise ContractError(f"{where}: {name} 必须是 3 个数值的数组，实际为 {value!r}")
    return [_number(v, where, f"{name}[{i}]") for i, v in enumerate(value)]


def _split_views(views: Any, limit: float, where: str, *, plane_required: bool) -> dict[str, list[dict]]:
    """核对逐姿态视图：pose_id/source/split/rms_px 齐全，rms 不超上限，fit 与 holdout 都存在。"""
    if not isinstance(views, list) or not views:
        raise ContractError(f"{where}: views 必须是非空数组（逐姿态 pose_id/source/split/rms_px），实际为 {views!r}")
    splits: dict[str, list[dict]] = {s: [] for s in _SPLITS}
    poses, sources = set(), set()
    planes = []
    for i, view in enumerate(views):
        vw = f"{where}: views[{i}]"
        if not isinstance(view, dict):
            raise ContractError(f"{vw}: 必须是对象")
        pose_id, source = _text(view.get("pose_id"), vw, "pose_id"), _text(view.get("source"), vw, "source")
        split = view.get("split")
        if split not in _SPLITS:
            raise ContractError(f"{vw}: split={split!r} 必须是 fit 或 holdout")
        rms = _number(view.get("rms_px"), vw, "rms_px")
        if rms < 0 or rms > limit:
            raise ContractError(f"{vw}: rms_px={rms} 必须在 0 至 max_pose_rms_px={limit} 之间")
        if pose_id in poses or source in sources:
            raise ContractError(f"{vw}: pose_id/source {pose_id!r}/{source!r} 重复（一个姿态或来源不能跨集合复用）")
        poses.add(pose_id)
        sources.add(source)
        if plane_required:
            plane = view.get("reference_plane")
            if not isinstance(plane, dict):
                raise ContractError(f"{vw}: 镜面视图必须含 reference_plane{{source, unit_normal_C, offset_m}}")
            pw = f"{vw}: reference_plane"
            _text(plane.get("source"), pw, "source")
            normal = _vector3(plane.get("unit_normal_C"), pw, "unit_normal_C")
            if abs(math.sqrt(sum(n * n for n in normal)) - 1.0) > _ORTHONORMAL_TOL:
                raise ContractError(f"{pw}: unit_normal_C 不是单位向量，实际 {normal}")
            offset = _number(plane.get("offset_m"), pw, "offset_m", positive=True)
            if any(math.dist(normal, n) < 1e-3 and abs(offset - d) < 1e-4 for n, d in planes):
                raise ContractError(f"{pw}: 参考平面姿态重合，不能作为独立姿态")
            planes.append((normal, offset))
        splits[split].append(view)
    missing = [s for s in _SPLITS if not splits[s]]
    if missing:
        raise ContractError(f"{where}: views 缺少 split={missing} 的姿态（fit 与 holdout 两类都必须存在，留出检查不可缺）")
    if len(splits["fit"]) < 3:
        raise ContractError(f"{where}: views 至少需要 3 个独立拟合姿态（fit）")
    return splits


def _validate_camera_intrinsics(doc: dict, where: str, size: list[int], limit: float) -> None:
    raw = doc.get("camera_matrix_px")
    if not isinstance(raw, list) or len(raw) != 3 or any(not isinstance(row, list) or len(row) != 3 for row in raw):
        raise ContractError(f"{where}: camera_matrix_px 必须是 3x3 数值矩阵，实际为 {raw!r}")
    k = [[_number(v, where, f"camera_matrix_px[{i}][{j}]") for j, v in enumerate(row)] for i, row in enumerate(raw)]
    fx, cx, fy, cy = k[0][0], k[0][2], k[1][1], k[1][2]
    if fx <= 0 or fy <= 0:
        raise ContractError(f"{where}: camera_matrix_px 的 fx={fx}、fy={fy} 必须为正")
    if k[0][1] != 0 or k[1][0] != 0 or k[2] != [0.0, 0.0, 1.0]:
        raise ContractError(f"{where}: camera_matrix_px 必须形如 [[fx,0,cx],[0,fy,cy],[0,0,1]]，实际 {k}")
    if not (0 <= cx <= size[0] and 0 <= cy <= size[1]):
        raise ContractError(f"{where}: camera_matrix_px 主点 ({cx}, {cy}) 不在图像 {size[0]}x{size[1]} 内")
    if doc.get("pixel_origin") != _PIXEL_ORIGIN:
        raise ContractError(f"{where}: pixel_origin={doc.get('pixel_origin')!r} 不被支持（契约只接受 {_PIXEL_ORIGIN}）")
    if doc.get("distortion_model") != "brown_conrady":
        raise ContractError(f"{where}: distortion_model={doc.get('distortion_model')!r} 不被支持（只接受 brown_conrady）")
    order = doc.get("distortion_order")
    if order != ["k1", "k2", "p1", "p2", "k3"]:
        raise ContractError(f"{where}: distortion_order 应为 k1, k2, p1, p2, k3，实际为 {order!r}")
    raw = doc.get("distortion_coefficients")
    if not isinstance(raw, list) or len(raw) != len(order):
        raise ContractError(f"{where}: distortion_coefficients 必须与 distortion_order 一一对应（{len(order)} 项），实际为 {raw!r}")
    coefficients = [_number(c, where, f"distortion_coefficients[{i}]") for i, c in enumerate(raw)]
    fixed = doc.get("fixed_zero")
    if fixed not in (["k3", "skew"], ["skew", "k3"]):
        raise ContractError(f"{where}: fixed_zero 必须声明 k3 和 skew，实际为 {fixed!r}")
    by_name = dict(zip(order, coefficients))
    for name in fixed:
        if name in by_name and by_name[name] != 0:
            raise ContractError(f"{where}: fixed_zero 声明 {name}=0，但系数为 {by_name[name]}")
    _text(doc.get("board_source"), where, "board_source")
    ratio = _number(doc.get("observability_ratio"), where, "observability_ratio")
    if not MIN_OBSERVABILITY_RATIO <= ratio <= 1:
        raise ContractError(f"{where}: observability_ratio={ratio} 必须在 {MIN_OBSERVABILITY_RATIO} 至 1 之间")
    _split_views(doc.get("views"), limit, where, plane_required=False)


def _validate_screen_extrinsics(doc: dict, where: str, limit: float, measurement: dict | None) -> None:
    try:
        transform = Transform.from_mapping(doc.get("T_C_D"), f"{where}: T_C_D")
    except OverflowError as exc:
        raise ContractError(f"{where}: T_C_D 旋转或平移分量数值越界") from exc
    if (transform.from_frame, transform.to_frame) != ("D", "C"):
        raise ContractError(
            f"{where}: T_C_D 必须 from_frame=D、to_frame=C（P_C = R·P_D + t），实际 {transform.from_frame}->{transform.to_frame}"
        )
    r = transform.rotation
    for i in range(3):
        for j in range(3):
            if abs(sum(r[k][i] * r[k][j] for k in range(3)) - (1.0 if i == j else 0.0)) > _ORTHONORMAL_TOL:
                raise ContractError(f"{where}: T_C_D.rotation 不是正交矩阵（R^T·R ≠ I）")
    det = (
        r[0][0] * (r[1][1] * r[2][2] - r[1][2] * r[2][1])
        - r[0][1] * (r[1][0] * r[2][2] - r[1][2] * r[2][0])
        + r[0][2] * (r[1][0] * r[2][1] - r[1][1] * r[2][0])
    )
    if abs(det - 1.0) > _ORTHONORMAL_TOL:
        raise ContractError(f"{where}: T_C_D.rotation 行列式 {det:.6f} ≠ +1（不是右手旋转）")
    if doc.get("screen_axes") != "center; x right, y up, z toward viewer":
        raise ContractError(f"{where}: screen_axes 必须以屏幕中心为原点，x 向右、y 向上、z 朝观察者")
    for axis in ("width_m", "height_m"):
        value = _number(doc.get(axis), where, axis, positive=True)
        if measurement is None:
            continue
        measured = measurement["screen"]["effective_luminous"][axis]
        expected, tolerance = float(measured["value"]), float(measured["error_estimate_m"])
        if abs(value - expected) > tolerance:
            raise ContractError(
                f"{where}: {axis}={value} m 与实测输入 {expected}±{tolerance} m 不一致（几何解算所用屏幕尺寸与本档实测记录不同）"
            )
    _text(doc.get("display_measurement_source"), where, "display_measurement_source")
    _split_views(doc.get("views"), limit, where, plane_required=True)
    baseline = doc.get("independent_center_distance")
    if not isinstance(baseline, dict):
        raise ContractError(f"{where}: independent_center_distance 必须是对象 {{source, distance_m, tolerance_m}}")
    bw = f"{where}: independent_center_distance"
    _text(baseline.get("source"), bw, "source")
    distance = _number(baseline.get("distance_m"), bw, "distance_m", positive=True)
    tolerance = _number(baseline.get("tolerance_m"), bw, "tolerance_m", positive=True)
    error = _number(doc.get("center_distance_error_m"), where, "center_distance_error_m")
    if error < 0:
        raise ContractError(f"{where}: center_distance_error_m 必须非负")
    if error > tolerance:
        raise ContractError(f"{where}: center_distance_error_m={error} 超过容差 {tolerance} m（独立距离核对未通过）")
    actual = abs(math.hypot(*transform.translation_m) - distance)
    if actual > tolerance or not math.isclose(actual, error, abs_tol=1e-12, rel_tol=1e-8):
        raise ContractError(
            f"{where}: T_C_D.translation_m 平移模与独立 distance_m 的偏差 {actual} m，"
            f"申报 center_distance_error_m={error} m，容差 tolerance_m={tolerance} m"
        )


def _geometry_uncertainty(doc: dict, where: str) -> dict | None:
    """旧几何条目可缺少整项；新版逐参数记录复用解算器的单位与证据契约。"""
    try:
        return read_parameter_uncertainty(doc)
    except ValueError as exc:
        raise ContractError(f"{where}: parameter_uncertainty 无效（{exc}）") from exc
