"""可序列化的模拟单站。只允许 PR-02 固定针孔台架，不接收设备会话。"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math

from .contracts import ContractError, check_identifier
from .optics.cases import CAMERA, SCREEN, case_definition
from .optics.forward import ForwardResult, trace_scene
from .optics.fringes import default_periods, encode_intensities
from .optics.linalg import vec_cross, vec_dot
from .optics.solve import SolveResult, decode_screen_uv, solve_from_observations
from .transforms import Transform

_WIDTH, _HEIGHT = CAMERA.image_width_px, CAMERA.image_height_px
_PERIODS = default_periods()
_IDENTITY = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
_FLIP = ((1, 0, 0), (0, -1, 0), (0, 0, -1))
_ORIGIN = (0, 0, 0)
_T_P_C = Transform.from_pose("C", "P", _FLIP, CAMERA.center_m)
_T_P_D = Transform.from_pose("D", "P", _IDENTITY, SCREEN.center_m)
_T_C_D = _T_P_C.inverse().compose(_T_P_D)
_PATTERN = ["black", "white"] + [
    f"{axis}/{period}/{shift}"
    for axis in ("y", "x") for period in _PERIODS for shift in range(4)
]


@dataclass(frozen=True)
class _Observation:
    """刻意省去正向模拟的真值字段，求解端只接触射线和相移强度。"""

    pixel: tuple[int, int]
    ray_direction: tuple[float, float, float]
    y_intensities: tuple[float, ...]
    x_intensities: tuple[float, ...]


def _rig() -> dict:
    return {
        "format": "synthetic-station-v1",
        "provenance": "synthetic",
        "image_size_px": [_WIDTH, _HEIGHT],
        "focal_length_px": CAMERA.focal_length_px,
        "screen_size_m": [SCREEN.width_m, SCREEN.height_m],
        "image_axes": "right-down-unmirrored",
        "screen_uv_axes": "right-up",
        "T_P_C": _T_P_C.to_mapping(),
        "T_C_D": _T_C_D.to_mapping(),
        "distance": {
            "start": {"frame": "P", "point_m": list(_ORIGIN)},
            "end": {"frame": "D", "point_m": list(_ORIGIN)},
            "value_m": math.dist(_ORIGIN, SCREEN.center_m),
            "uncertainty_m": 0.0,
            "source": "synthetic-exact-geometry",
        },
    }


def _strip_pixels() -> dict[int, int]:
    # 左右独立编码，四个角的 4×4 码均有白色外框和不同内部码。
    strip = {}
    for side, x in enumerate((0, _WIDTH - 4)):
        for row in range(_HEIGHT):
            for dx in range(4):
                strip[row * _WIDTH + x + dx] = 0
        for end, y in enumerate((2, _HEIGHT - 6)):
            for dy in range(4):
                for dx in range(4):
                    border = dx in (0, 3) or dy in (0, 3)
                    white = border or (dx == 1 + side and dy == 1 + end)
                    strip[(y + dy) * _WIDTH + x + dx] = int(white)
    return strip


_STRIP = _strip_pixels()


def make_station(name: str) -> dict:
    """生成黑白掩膜帧和两轴多频四步相移帧，行主序、线性归一化。"""
    surface = case_definition(name).surface
    point, normal = surface.reference_plane
    scene = trace_scene(surface, CAMERA, SCREEN)
    frames = []
    for pattern in _PATTERN:
        pixels = [0.0] * (_WIDTH * _HEIGHT)
        for index, value in _STRIP.items():
            pixels[index] = value
        frames.append({"pattern": pattern, "intensities": pixels})
    for obs in scene.observations:
        x, y = obs.pixel
        index = y * _WIDTH + x
        if index in _STRIP:
            continue
        values = (0.0, 1.0) + obs.y_intensities + obs.x_intensities
        for frame, value in zip(frames, values, strict=True):
            frame["intensities"][index] = value
    return {
        **_rig(), "station_id": name, "frames": frames,
        "reference_plane_p": {"point_m": list(point), "normal": list(normal)},
        "T_M_P": Transform.from_pose("P", "M", _IDENTITY, _ORIGIN).to_mapping(),
    }


def _pose(doc: dict) -> Transform:
    try:
        pose = Transform.from_mapping(doc.get("T_M_P"), "T_M_P")
    except OverflowError as exc:
        raise ContractError("T_M_P 数值溢出") from exc
    if (pose.from_frame, pose.to_frame) != ("P", "M"):
        raise ContractError("T_M_P 必须从 P 变换到 M")
    a, b, c = pose.rotation
    if (any(abs(math.hypot(*row) - 1) > 1e-10 for row in pose.rotation)
            or abs(vec_dot(a, b)) > 1e-10 or math.dist(vec_cross(a, b), c) > 1e-10):
        raise ContractError("T_M_P 旋转矩阵必须右手正交")
    return pose


def _read_frames(doc: dict) -> list[list[float]]:
    frames = doc.get("frames")
    if not isinstance(frames, list) or len(frames) != len(_PATTERN):
        raise ContractError("相移组缺帧或多帧")
    result = []
    for i, (frame, expected) in enumerate(zip(frames, _PATTERN, strict=True)):
        if not isinstance(frame, dict) or frame.get("pattern") != expected:
            raise ContractError(f"第 {i} 帧配方或帧序不匹配")
        values = frame.get("intensities")
        if not isinstance(values, list) or len(values) != _WIDTH * _HEIGHT:
            raise ContractError(f"第 {i} 帧尺寸错误")
        if any(type(v) not in (int, float) or not 0 <= v <= 1 for v in values):
            raise ContractError(f"第 {i} 帧含非法灰度")
        if any(values[k] != v for k, v in _STRIP.items()):
            raise ContractError(f"第 {i} 帧固定标记缺失、移动或方向错误")
        result.append(values)
    return result


def _observations(frames: list[list[float]]) -> tuple[_Observation, ...]:
    observations = []
    split = 4 * len(_PERIODS)
    for index, (black, white, *signal) in enumerate(zip(*frames, strict=True)):
        if index in _STRIP:
            continue
        if black == white == 0 and not any(signal):
            continue
        if black != 0 or white != 1:
            raise ContractError(f"像素 {index} 黑白掩膜与相移帧不一致")
        y_signal, x_signal = tuple(signal[:split]), tuple(signal[split:])
        u, v = decode_screen_uv(y_signal, x_signal, _PERIODS, _PERIODS)
        expected = encode_intensities(v, _PERIODS) + encode_intensities(u, _PERIODS)
        if not (0 <= u <= 1 and 0 <= v <= 1) or max(
            abs(a - b) for a, b in zip(expected, signal, strict=True)
        ) > 1e-9:
            raise ContractError(f"像素 {index} 调制度或多频相位不一致")
        row, col = divmod(index, _WIDTH)
        observations.append(_Observation((col, row), CAMERA.pixel_ray(col, row), y_signal, x_signal))
    if len(observations) < (_WIDTH - 8) * _HEIGHT // 2:
        raise ContractError("有效掩膜覆盖不足")
    return tuple(observations)


def _matches(actual, expected) -> bool:
    # 不允许 JSON 的 true/false 冒充几何数值 1/0。
    if isinstance(expected, dict):
        return (isinstance(actual, dict) and actual.keys() == expected.keys()
                and all(_matches(actual[k], v) for k, v in expected.items()))
    if isinstance(expected, list):
        return (isinstance(actual, list) and len(actual) == len(expected)
                and all(_matches(a, b) for a, b in zip(actual, expected)))
    return not isinstance(actual, bool) and actual == expected


def _reference_plane(doc):
    plane = doc.get("reference_plane_p")
    if not isinstance(plane, dict) or not _matches(plane.get("point_m"), list(_ORIGIN)):
        raise ContractError("模拟台架 reference_plane_p 必须锚定 P 原点")
    normal = plane.get("normal")
    if (not isinstance(normal, list) or len(normal) != 3
            or any(type(v) not in (int, float) or not -1 <= v <= 1 for v in normal)
            or normal[2] <= 0 or abs(math.hypot(*normal) - 1) > 1e-10):
        raise ContractError("reference_plane_p 需要朝向正 z 的单位法线")
    return _ORIGIN, tuple(normal)


def solve_station(doc: dict) -> SolveResult:
    """从序列化输入重新生成射线，在 P 系求解。"""
    if not isinstance(doc, dict):
        raise ContractError("单站输入必须为对象")
    for key, expected in _rig().items():
        if not _matches(doc.get(key), expected):
            raise ContractError(f"模拟台架 {key} 不匹配")
    check_identifier(doc.get("station_id"), "station_id", "模拟台架")
    _pose(doc)
    reference = _reference_plane(doc)
    observations = _observations(_read_frames(doc))
    inputs = ForwardResult(CAMERA, SCREEN, "unknown", _PERIODS, _PERIODS, observations)
    try:
        return solve_from_observations(inputs, reference)
    except (ValueError, ArithmeticError) as exc:
        raise ContractError(f"单站求解失败：{exc}") from exc


def replay_station(doc: dict) -> dict:
    """输出局部求解及共同参考下的模型交点和法线，不授予实测资格。"""
    solved = solve_station(doc)
    pose = _pose(doc)
    pixels = [{
        "pixel": list(p.pixel),
        "ray_p": list(CAMERA.pixel_ray(*p.pixel)),
        "screen_uv": list(p.screen_uv),
        "point_p_m": list(p.intersection_m),
        "normal_p": list(p.normal_m),
        "point_m": list(pose.apply_point(p.intersection_m)),
        "normal_m": list(pose.apply_vector(p.normal_m)),
    } for p in solved.pixels]
    return {
        **_rig(), "station_id": doc["station_id"], "local_frame_id": "P", "mirror_frame_id": "M",
        "reference_plane_p": doc["reference_plane_p"],
        "reference_plane_m": {
            "point_m": list(pose.apply_point(solved.reference_plane[0])),
            "normal": list(pose.apply_vector(solved.reference_plane[1])),
        },
        "T_M_P": pose.to_mapping(), "T_M_C": pose.compose(_T_P_C).to_mapping(),
        "trans_alignment": Transform.from_pose("P", "P", _IDENTITY, _ORIGIN).to_mapping(),
        "alignment_center_p_m": list(_ORIGIN), "normal_convention": "positive P.z",
        "point_geometry_provenance": "model_intersection", "fit": asdict(solved.fit),
        "iterations": solved.iterations, "pixels": pixels,
        "quality": {
            "quantitative": False, "marker_check": "exact-synthetic-strip",
            "frames_checked": len(_PATTERN), "active_pixels": len(pixels),
            "expected_unoccluded_pixels": (_WIDTH - 8) * _HEIGHT,
            "parameter_uncertainty": "synthetic-exact-rig-only",
        },
    }
