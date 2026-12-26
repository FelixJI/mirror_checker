"""从直接拍板和独立参考平面反射观测求解 H05 几何条目。"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import tempfile

from .transforms import Transform


MIN_OBSERVABILITY_RATIO = 1e-6
_CAMERA_PARAMETER_UNITS = {
    "fx": "px", "fy": "px", "cx": "px", "cy": "px", "skew": "px",
    "k1": "1", "k2": "1", "p1": "1", "p2": "1", "k3": "1",
}
_SCREEN_PARAMETER_UNITS = {"rx": "rad", "ry": "rad", "rz": "rad", "tx": "m", "ty": "m", "tz": "m"}
_ROTATION_UNCERTAINTY_CONVENTION = "R_true = Exp([delta_r_C]x) @ R_C_D"


def _text(record, key):
    value = record[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 缺少来源或标识")
    return value


def _positive(record, key):
    value = record[key]
    if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{key} 必须是正的有限数")
    return value


def _parameter_uncertainty(record, units, section):
    """保留现场误差预算的口径。省略的参数保留未知状态及依据。"""
    supplied = record.get("parameter_uncertainty", {})
    if not isinstance(supplied, dict) or supplied.keys() - units.keys():
        raise ValueError(f"{section}.parameter_uncertainty 必须按已声明的参数名登记")
    result = {}
    for name, unit in units.items():
        where = f"{section}.parameter_uncertainty.{name}"
        if name not in supplied:
            result[name] = {"status": "unknown", "unit": unit, "source": f"input:{where}",
                            "reason": "原始几何观测未提供此参数的不确定度记录"}
            continue
        entry = supplied[name]
        if not isinstance(entry, dict) or entry.get("unit") != unit:
            raise ValueError(f"{where} 不确定度单位必须为 {unit}")
        _text(entry, "source")
        fields = {"status", "unit", "source"}
        if entry.get("status") == "reported":
            _positive(entry, "value")
            if entry.get("basis") not in ("standard_uncertainty", "absolute_bound"):
                raise ValueError(f"{where} 须声明标准不确定度或绝对误差界")
            fields.update(("basis", "value"))
        elif entry.get("status") == "unknown":
            _text(entry, "reason")
            fields.add("reason")
        else:
            raise ValueError(f"{where} 不确定度状态必须为 reported 或 unknown")
        if entry.keys() != fields:
            raise ValueError(f"{where} 字段与不确定度状态不符")
        result[name] = dict(entry)
    return result


def read_parameter_uncertainty(item: dict) -> dict | None:
    """读取几何条目的完整逐分量记录。旧条目缺该字段返回 None；无效记录抛 ValueError。"""
    if "parameter_uncertainty" not in item:
        return None
    kind = item.get("kind")
    if kind == "camera_intrinsics":
        units = _CAMERA_PARAMETER_UNITS
    elif kind == "screen_extrinsics":
        units = _SCREEN_PARAMETER_UNITS
        if item.get("rotation_uncertainty_convention") != _ROTATION_UNCERTAINTY_CONVENTION:
            raise ValueError(f"{kind}.rotation_uncertainty_convention 必须为 {_ROTATION_UNCERTAINTY_CONVENTION}")
    else:
        raise ValueError(f"不支持的几何条目 kind={kind!r}")
    supplied = item["parameter_uncertainty"]
    if not isinstance(supplied, dict) or supplied.keys() != units.keys():
        raise ValueError(f"{kind}.parameter_uncertainty 必须覆盖全部参数 {', '.join(units)}，缺测参数应记录 unknown")
    try:
        return _parameter_uncertainty(item, units, kind)
    except (KeyError, OverflowError) as exc:
        raise ValueError(f"{kind}.parameter_uncertainty 含缺失字段或数值越界（{exc}）") from exc


def _array(value, shape, name):
    import numpy as np

    data = np.asarray(value)
    if data.dtype.kind not in "ifu" or data.ndim != len(shape) or any(
        want is not None and got != want for got, want in zip(data.shape, shape)
    ) or not np.isfinite(data).all():
        raise ValueError(f"{name} 维度或有限数值无效")
    return data.astype(np.float64)


def _points(value, name):
    import numpy as np

    points = _array(value, (None, 2), name)
    if len(points) < 6 or len(np.unique(points, axis=0)) != len(points):
        raise ValueError(f"{name} 需要至少 6 个不同的二维点")
    s = np.linalg.svd(points - points.mean(axis=0), compute_uv=False)
    if s[1] <= 1e-3 * s[0]:
        raise ValueError(f"{name} 点集近共线")
    return points


def _views(rows, count, image_size, binding, seen):
    """一个姿态/来源不能跨集合复用。所有对应点沿同一靶标点序。"""
    import numpy as np

    result = {"fit": [], "holdout": []}
    for row in rows:
        pose, source = _text(row, "pose_id"), _text(row, "source")
        if pose in seen[0] or source in seen[1]:
            raise ValueError(f"{pose} 重复使用姿态或原始帧")
        seen[0].add(pose)
        seen[1].add(source)
        if row["device_config_hash"] != binding:
            raise ValueError(f"{pose} 与固定采集配置不匹配")
        split = row["split"]
        if split not in result:
            raise ValueError(f"{pose} 的 split 须为 fit 或 holdout")
        px = _points(row["image_points_px"], "image_points_px")
        if len(px) != count or np.any(px < 0) or np.any(px >= image_size):
            raise ValueError(f"{pose} 像点数量或图像边界错误")
        result[split].append((row, px))
    if len(result["fit"]) < 3 or not result["holdout"]:
        raise ValueError("须有至少三个拟合姿态和一个留出姿态")
    for row, px in result["holdout"]:
        if any(np.array_equal(px, fit_px) for _, fit_px in result["fit"]):
            raise ValueError(f"{row['pose_id']} 留出集重复使用拟合像点观测")
    return result


def _report(row, predicted, actual, limit):
    import numpy as np

    rms = float(np.sqrt(np.mean(np.sum((predicted - actual) ** 2, axis=1))))
    if not math.isfinite(rms) or rms > limit:
        raise ValueError(f"{row['pose_id']} 重投影 RMS {rms:.5g} px 超过上限 {limit}")
    return {**{key: row[key] for key in ("pose_id", "source", "split")}, "rms_px": rms}


def _camera(board, views, size, limit):
    import cv2
    import numpy as np

    xyz = np.column_stack((board, np.zeros(len(board))))
    fit = views["fit"]
    _, K, distortion, rotations, translations = cv2.calibrateCamera(
        [xyz.astype("float32")] * len(fit), [px.astype("float32") for _, px in fit],
        tuple(size), None, None,
        flags=cv2.CALIB_FIX_K3, criteria=(cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 80, 1e-12),
    )
    if not np.isfinite(K).all() or not np.isfinite(distortion).all() or min(K[0, 0], K[1, 1]) <= 0:
        raise ValueError("内参求解未收敛")
    # Remove per-pose nuisance parameters from the projection Jacobian. Check
    # observability in comparable units (relative focal length / image size).
    columns = []
    fit_poses = []
    reports = []
    for split, frames in views.items():
        for i, (row, px) in enumerate(frames):
            if split == "fit":
                rv, tv = rotations[i], translations[i]
            else:
                ok, rv, tv = cv2.solvePnP(xyz, px, K, distortion)
                if not ok:
                    raise ValueError("留出标定板姿态不可解")
            rotation = cv2.Rodrigues(rv)[0]
            if np.any((xyz @ rotation.T + tv.ravel())[:, 2] <= 0):
                raise ValueError("标定板几何位于相机后方")
            pred, jac = cv2.projectPoints(xyz, rv, tv, K, distortion)
            if any(np.linalg.norm(rotation - r) < 1e-3 and np.linalg.norm(tv - t) < 1e-4
                   for r, t in fit_poses):
                raise ValueError("标定板姿态与拟合姿态重合")
            if split == "fit":
                nuisance, intrinsic = jac[:, :6], jac[:, 6:14].copy()
                intrinsic[:, :4] *= [K[0, 0], K[1, 1], *size]
                columns.append(intrinsic - nuisance @ np.linalg.lstsq(nuisance, intrinsic, rcond=None)[0])
                fit_poses.append((rotation, tv))
            reports.append(_report(row, pred.reshape(-1, 2), px, limit))
    normals = np.array([r[:, 2] for r, _ in fit_poses])
    if np.max(np.linalg.norm(normals - normals[0], axis=1)) < 0.05:
        raise ValueError("拟合标定板姿态缺少相互倾斜的视角")
    singular = np.linalg.svd(np.vstack(columns), compute_uv=False)
    ratio = float(singular[-1] / singular[0]) if singular[0] > 0 else 0
    if ratio < MIN_OBSERVABILITY_RATIO:
        raise ValueError("标定板视角或覆盖退化，内参与畸变不可辨识")
    return K, distortion, reports, ratio


def _mirror_plane(row):
    import numpy as np

    plane = row["reference_plane"]
    _text(plane, "source")
    n = _array(plane["unit_normal_C"], (3,), "unit_normal_C")
    if abs(np.linalg.norm(n) - 1) > 1e-6:
        raise ValueError("参考平面法线须为单位向量")
    return n / np.linalg.norm(n), _positive(plane, "offset_m")


def _screen(model, points, views, K, distortion, limit):
    import cv2
    import numpy as np

    width, height = (_positive(model, axis) for axis in ("width_m", "height_m"))
    xy = (points - 0.5) * [width, -height]
    display_points = np.column_stack((xy, np.zeros(len(points))))
    # A camera ray reflected in n·X=d originates at the virtual camera 2dn.
    # Each projector I-rrᵀ constrains a physical screen point to its sightline.
    planes = {row["pose_id"]: _mirror_plane(row) for rows in views.values() for row, _ in rows}
    matrices = np.zeros((len(points), 3, 3))
    rhs = np.zeros((len(points), 3))
    fitted_planes = []
    for row, px in views["fit"]:
        n, d = planes[row["pose_id"]]
        if any(np.linalg.norm(n - other) < 1e-3 and abs(d - off) < 1e-4
               for other, off in fitted_planes):
            raise ValueError("拟合参考平面姿态重合")
        fitted_planes.append((n, d))
        criteria = (cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 100, 1e-12)
        pixels = px.reshape(-1, 1, 2)
        if hasattr(cv2, "undistortPointsIter"):
            normalized = cv2.undistortPointsIter(pixels, K, distortion, None, None, criteria)
        else:
            # OpenCV 5 exposes the same iteration controls on undistortPoints.
            normalized = cv2.undistortPoints(pixels, K, distortion, criteria=criteria)
        uv = normalized.reshape(-1, 2)
        rays = np.column_stack((uv, np.ones(len(points))))
        projected, _ = cv2.projectPoints(rays, np.zeros(3), np.zeros(3), K, distortion)
        inversion_error = np.linalg.norm(projected.reshape(-1, 2) - px, axis=1)
        if not np.isfinite(inversion_error).all() or inversion_error.max() > min(1e-6, limit * .01):
            raise ValueError(f"{row['pose_id']} 畸变反投影未收敛到像素精度")
        rays -= 2 * np.outer(rays @ n, n)
        rays /= np.linalg.norm(rays, axis=1)[:, None]
        projectors = np.eye(3) - rays[:, :, None] * rays[:, None, :]
        matrices += projectors
        rhs += projectors @ (2 * d * n)
    values = np.linalg.eigvalsh(matrices)
    if np.any(values[:, 0] < 1e-4 * values[:, -1]):
        raise ValueError("参考镜姿态缺少视差，屏幕深度退化")
    triangulated = np.linalg.solve(matrices, rhs[..., None])[..., 0]
    centered = triangulated - triangulated.mean(axis=0)
    u, _, vt = np.linalg.svd((display_points - display_points.mean(axis=0)).T @ centered)
    sign = np.linalg.det(vt.T @ u.T)
    rotation = vt.T @ np.diag([1, 1, sign]) @ u.T
    translation = triangulated.mean(axis=0) - rotation @ display_points.mean(axis=0)
    metric = model["independent_center_distance"]
    _text(metric, "source")
    distance = _positive(metric, "distance_m")
    tolerance = _positive(metric, "tolerance_m")
    error = abs(float(np.linalg.norm(translation)) - distance)
    if error > tolerance:
        raise ValueError(f"独立相机光心到屏幕中心距离偏差 {error:.5g} m 超限")
    screen_C = display_points @ rotation.T + translation
    reports = []
    for split, frames in views.items():
        for row, px in frames:
            n, d = planes[row["pose_id"]]
            if split == "holdout" and any(np.linalg.norm(n - other) < 1e-3 and abs(d - off) < 1e-4
                                           for other, off in fitted_planes):
                raise ValueError("留出参考平面与拟合姿态重合")
            depth = d - screen_C @ n
            virtual = screen_C + 2 * np.outer(depth, n)
            if np.any(depth <= 0) or np.any(virtual[:, 2] <= 0):
                raise ValueError("屏幕或其虚像位于参考镜或相机错误一侧")
            hits = virtual * (d / (virtual @ n))[:, None]
            if np.any((hits - screen_C) @ rotation[:, 2] <= 0):
                raise ValueError("反射光路从屏幕背面出射")
            pred, _ = cv2.projectPoints(virtual, np.zeros(3), np.zeros(3), K, distortion)
            report = _report(row, pred.reshape(-1, 2), px, limit)
            reports.append({**report, "reference_plane": row["reference_plane"]})
    transform = Transform.from_pose("D", "C", rotation.tolist(), translation.tolist())
    return transform.to_mapping(), reports, error


def solve_geometry(data: dict) -> dict:
    """返回以 kind 为键的两项归档内容。每个输入像点采用契约的像素边界原点。"""
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise ValueError("几何求解需要可选依赖 NumPy 和 OpenCV") from exc
    try:
        binding = _text(data, "device_config_hash")
        if not re.fullmatch("[0-9a-f]{64}", binding):
            raise ValueError("无效的 device_config_hash")
        provenance = data["provenance"]
        if data["schema_version"] != "1.0.0" or provenance not in ("device", "synthetic"):
            raise ValueError("不支持的输入版本或 provenance")
        size = data["image_size_px"]
        if not isinstance(size, list) or len(size) != 2 or any(type(x) != int or x < 1 for x in size):
            raise ValueError("image_size_px 须为正整数宽、高")
        limit = _positive(data, "max_pose_rms_px")
        board, screen = data["board"], data["screen"]
        board_source, display_source = _text(board, "source"), _text(screen, "source")
        camera_uncertainty = _parameter_uncertainty(board, _CAMERA_PARAMETER_UNITS, "board")
        screen_uncertainty = _parameter_uncertainty(screen, _SCREEN_PARAMETER_UNITS, "screen")
        board_points = _points(board["points_m"], "board.points_m")
        screen_uv = _points(screen["points_uv"], "screen.points_uv")
        if np.any(screen_uv < 0) or np.any(screen_uv > 1):
            raise ValueError("屏幕坐标超出有效矩形")
        seen = set(), set()
        board_views = _views(board["views"], len(board_points), size, binding, seen)
        mirror_views = _views(screen["views"], len(screen_uv), size, binding, seen)
        K, distortion, reproj, ratio = _camera(board_points, board_views, size, limit)
        transform, checks, distance_error = _screen(screen, screen_uv, mirror_views, K, distortion, limit)
    except (KeyError, TypeError, OverflowError, cv2.error, np.linalg.LinAlgError) as exc:
        raise ValueError(f"几何观测结构错误或求解失败：{exc}") from exc
    base = {"schema_version": "1.0.0", "device_config_hash": binding, "provenance": provenance,
            "status": "synthetic" if provenance == "synthetic" else "preliminary",
            "image_size_px": size, "max_pose_rms_px": limit}
    return {
        "camera_intrinsics": {
            **base, "kind": "camera_intrinsics", "camera_matrix_px": K.tolist(),
            "pixel_origin": "top_left_pixel_corner", "distortion_model": "brown_conrady",
            "distortion_order": ["k1", "k2", "p1", "p2", "k3"],
            "distortion_coefficients": distortion.ravel().tolist(), "fixed_zero": ["k3", "skew"],
            "board_source": board_source, "views": reproj, "observability_ratio": ratio,
            "parameter_uncertainty": camera_uncertainty,
        },
        "screen_extrinsics": {
            **base, "kind": "screen_extrinsics", "T_C_D": transform,
            "screen_axes": "center; x right, y up, z toward viewer",
            "width_m": screen["width_m"], "height_m": screen["height_m"],
            "display_measurement_source": display_source, "views": checks,
            "independent_center_distance": screen["independent_center_distance"],
            "center_distance_error_m": distance_error,
            "parameter_uncertainty": screen_uncertainty,
            "rotation_uncertainty_convention": _ROTATION_UNCERTAINTY_CONVENTION,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True, help="新建几何条目目录")
    args = parser.parse_args(argv)
    try:
        results = solve_geometry(json.loads(args.input.read_text(encoding="utf-8")))
        target = args.output_dir
        if target.exists():
            raise ValueError(f"输出目录已存在：{target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            bundle = Path(tmp) / "items"
            bundle.mkdir()
            for kind, item in results.items():
                (bundle / f"{kind}.json").write_text(
                    json.dumps(item, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
                )
            bundle.rename(target)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"几何标定失败：{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
