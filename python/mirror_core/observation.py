"""固定安装参考下的局部成像比较，全部坐标采用 M 系和 SI 单位。"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace

from .contracts import ContractError
from .optics.cases import run_case
from .optics.linalg import (
    Vec3, point_on_ray, vec_cross, vec_dot, vec_normalize, vec_reflect, vec_sub,
)
from .optics.solve import SolveResult, _FittedSurface
from .optics.surfaces import HeightSurface, Plane, RippleSurface


@dataclass(frozen=True)
class Scene:
    """M 系下的眼点及平行于 M-XY 的目标平面上的一个指定目标点。"""

    eye_m: Vec3 = (0.0, 0.0, 1.0)
    target_m: Vec3 = (0.0, 0.0, 1.0)
    distance_step_m: float = 0.0

    def __post_init__(self):
        for point in (self.eye_m, self.target_m):
            if len(point) != 3 or not all(math.isfinite(v) for v in point) or point[2] <= 0:
                raise ContractError("观察点和目标点须为 M 系前方的有限三维坐标")
        if not 0 <= self.distance_step_m < min(self.eye_m[2], self.target_m[2]):
            raise ContractError("距离扰动须非负且小于两点的 z 坐标")


class _Reference(HeightSurface):
    def __init__(self, plane: Plane):
        self.point, self.n = plane
        if not all(map(math.isfinite, (*self.point, *self.n))) or self.n[2] <= 1e-8:
            raise ContractError("参考平面必须朝向 M 系正 z 方向")

    def gradient(self, x, y):
        return -self.n[0] / self.n[2], -self.n[1] / self.n[2]

    def height(self, x, y):
        px, py, pz = self.point
        a, b = self.gradient(x, y)
        return pz + a * (x - px) + b * (y - py)


def _inverse(matrix):
    (a, b), (c, d) = matrix
    det = a * d - b * c
    if not math.isfinite(det) or det <= 1e-7 * max(a*a + b*b + c*c + d*d, 1.0):
        raise ValueError("映射奇异或方向翻转")
    return ((d / det, -b / det), (-c / det, a / det))


def _product(left, right):
    return tuple(tuple(a*x + b*y for x, y in zip(*right)) for a, b in left)


def _trace(surface, scene, x, y):
    hit = (x, y, surface.height(x, y))
    ray = vec_normalize(vec_sub(hit, scene.eye_m))
    normal = surface.normal(x, y)
    reflected = vec_reflect(ray, normal)
    if ray[2] >= 0 or vec_dot(ray, normal) >= 0 or reflected[2] <= 1e-8 or scene.target_m[2] <= hit[2]:
        raise ValueError("光路超出前向反射范围")
    distance = (scene.target_m[2] - hit[2]) / reflected[2]
    return point_on_ray(hit, reflected, distance), ray, hit


def _derivatives(surface, scene, x, y):
    # 用镜面坐标作中间参数，同时微分目标位置和视线单位向量。
    step = 1e-6
    columns = []
    for dx, dy in ((step, 0), (0, step)):
        plus = _trace(surface, scene, x + dx, y + dy)
        minus = _trace(surface, scene, x - dx, y - dy)
        columns.append(tuple((a-b)/(2*step) for a, b in zip(plus[0][:2]+plus[1], minus[0][:2]+minus[1])))
    rows = tuple(zip(*columns))
    target = rows[:2]
    (a, b), (c, d) = target
    # 强单调分支。两轴均翻转时行列式仍为正，需单独排除。
    if a <= 0 or a*d <= ((b+c)/2)**2:
        raise ValueError("目标映射折叠或多值")
    return _inverse(target), tuple(zip(*rows[2:]))


def _image(surface, scene, bounds):
    xmin, xmax, ymin, ymax = bounds
    x, y = (xmin+xmax)/2, (ymin+ymax)/2
    # 对整个局部孔径筛查折叠，避免只检查中心而接受多值区域。
    nx = 4
    if isinstance(surface, RippleSurface):
        wavelength = surface.ripple_wavelength
        if not math.isfinite(wavelength) or wavelength < 32e-6:
            raise ValueError("波纹超出差分分辨率")
        nx = max(nx, math.ceil(16 * (xmax-xmin) / wavelength))
        if nx > 4096:
            raise ValueError("波纹折叠检查超出局部采样预算")
    for i in range(nx+1):
        for j in range(5):
            _derivatives(surface, scene, xmin+(xmax-xmin)*i/nx, ymin+(ymax-ymin)*j/4)
    for _ in range(16):
        if not (xmin < x < xmax and ymin < y < ymax):
            raise ValueError("视线落在局部孔径外")
        target, ray, hit = _trace(surface, scene, x, y)
        dx, dy, _ = vec_sub(scene.target_m, target)
        inverse, rays = _derivatives(surface, scene, x, y)
        if math.hypot(dx, dy) < 1e-11:
            break
        (a, b), (c, d) = inverse
        x += a*dx + b*dy
        y += c*dx + d*dy
    else:
        raise ValueError("未找到稳定的目标对应视线")
    g = _angular_derivative(ray, inverse, rays)
    return {"hit_m": hit, "ray": ray, "G_rad_per_m": g, "J_m_per_rad": _inverse(g)}


def _angular_derivative(ray, inverse, rays):
    # 局部单位球切平面，水平沿 +X 在视线正交平面上的投影。
    vertical = vec_normalize(vec_cross((1.0, 0.0, 0.0), ray))
    horizontal = vec_cross(ray, vertical)
    angles = tuple(tuple(vec_dot(axis, v) for v in rays) for axis in (horizontal, vertical))
    return _product(angles, inverse)


def angular_derivative_at(surface, scene, hit):
    """核对已知命中点并在该点求角度导数。无需搜索光路或求解面形。"""
    x, y, _ = hit
    target, ray, point = _trace(surface, scene, x, y)
    if math.dist(point, hit) > 1e-12 or math.dist(target[:2], scene.target_m[:2]) > 1e-10:
        raise ValueError("存档光路与面形或场景目标不符")
    return _angular_derivative(ray, *_derivatives(surface, scene, x, y))


def angular_magnifications(actual, ideal):
    """local-angular-1 两个目标轴上，实际与参考角度导数的列范数之比。"""
    return tuple(math.hypot(*u)/math.hypot(*v) for u, v in zip(zip(*actual), zip(*ideal)))


def _compare(surface, reference, scene, bounds, supported):
    actual = _image(surface, scene, bounds)
    if supported is not None and not supported(*actual["hit_m"][:2]):
        raise ValueError("实际光路缺少局部支持")
    ideal = _image(reference, scene, bounds)
    ga, gi = actual["G_rad_per_m"], ideal["G_rad_per_m"]
    mx, my = angular_magnifications(ga, gi)
    matrix = _product(ga, ideal["J_m_per_rad"])
    (a, b), (c, d) = matrix
    return {
        "Mx": mx, "My": my, "ratio": mx/my, "ratio_change": mx/my - 1,
        "rotation_rad": math.atan2(c-b, a+d),
        "shear_rad": math.atan2(a*b+c*d, a*d-b*c),
        "A": matrix, "actual": actual, "ideal": ideal,
    }


def observe_surface(surface: HeightSurface, scene: Scene, *, reference_plane: Plane,
                    bounds_m, supported=None) -> dict:
    """局部光滑高度场。supported(x,y) 可屏蔽缺测或遮挡位置。"""
    xmin, xmax, ymin, ymax = bounds_m
    if not all(map(math.isfinite, bounds_m)) or not (xmin < xmax and ymin < ymax):
        raise ContractError("局部孔径的坐标范围无效")
    reference = _Reference(reference_plane)
    result = {
        "metric_version": "local-angular-1", "quantitative": False,
        "scene": asdict(scene), "target_axes": ["+X", "+Y"],
        "angular_metric": "orthonormal_unit_sphere_tangent",
        "reference_plane": {"point_m": reference.point, "normal": reference.n,
                            "source": "fixed_input", "version": 1, "uncertainty": "unknown"},
        "bounds_m": bounds_m, "status": "unavailable", "metrics": None, "intervals": None,
    }
    try:
        metrics = _compare(surface, reference, scene, bounds_m, supported)
        samples = [metrics]
        step = scene.distance_step_m
        if step:
            for de in (-step, 0, step):
                for dt in (-step, 0, step):
                    if de or dt:
                        varied = replace(scene, eye_m=(*scene.eye_m[:2], scene.eye_m[2]+de),
                                         target_m=(*scene.target_m[:2], scene.target_m[2]+dt))
                        samples.append(_compare(surface, reference, varied, bounds_m, supported))
            result["intervals"] = {
                key: [min(s[key] for s in samples), max(s[key] for s in samples)]
                for key in ("Mx", "My", "ratio", "shear_rad", "rotation_rad")
            }
    except (ValueError, ArithmeticError) as error:
        result["reason"] = str(error)
        return result
    result.update(status="model_inference", metrics=metrics)
    return result


def observe_solution(solution: SolveResult, scene: Scene) -> dict:
    """只接受落在相邻四个活动像素构成的局部网格内的光路。"""
    return _observe_grid(solution, scene, _FittedSurface(solution.fit))


def _observe_grid(solution, scene, surface):
    points = {pixel.pixel: pixel.intersection_m[:2] for pixel in solution.pixels}
    if not points:
        raise ContractError("求解结果没有有效交点")
    xs, ys = zip(*points.values())
    cells = []
    for i, j in points:
        keys = ((i, j), (i+1, j), (i+1, j+1), (i, j+1))
        if all(key in points for key in keys):
            cells.append([points[key] for key in keys])

    def supported(x, y):
        for cell in cells:
            cross = [(u-x)*(b-y)-(v-y)*(a-x) for (u, v), (a, b) in zip(cell, cell[1:]+cell[:1])]
            if min(cross) >= -1e-16 or max(cross) <= 1e-16:
                return True
        return False

    report = observe_surface(surface, scene,
                             reference_plane=solution.reference_plane,
                             bounds_m=(min(xs), max(xs), min(ys), max(ys)), supported=supported)
    report["coverage"] = {"pixels": len(points), "complete_cells": len(cells)}
    report["max_slope_residual"] = [solution.fit.max_residual_x, solution.fit.max_residual_y]
    return report


def observe_case(name, eye_distance_m=1.0, target_distance_m=1.0):
    """标准合成案例沿 M-Z 轴观察，默认检查 ±1 mm 的距离敏感性。"""
    scene = Scene((0.0, 0.0, eye_distance_m), (0.0, 0.0, target_distance_m), 0.001)
    run = run_case(name)
    report = observe_solution(run.solve_result, scene)
    report.update(provenance="synthetic", case=name, interval_method="distance_grid_3x3")
    return report


def observe_station(doc, eye_distance_m=1.0, target_distance_m=1.0):
    """把安装参考面与局部拟合同时变换到固定的 M 系。"""
    from .station import solve_station
    from .transforms import Transform

    scene = Scene((0.0, 0.0, eye_distance_m), (0.0, 0.0, target_distance_m), 0.001)
    solution = solve_station(doc)
    pose = Transform.from_mapping(doc["T_M_P"], "T_M_P")
    point, normal = solution.reference_plane
    plane = pose.apply_point(point), pose.apply_vector(normal)
    surface, _ = station_surfaces(pose, plane, solution.fit)
    pixels = tuple(replace(p, intersection_m=pose.apply_point(p.intersection_m))
                   for p in solution.pixels)
    report = _observe_grid(replace(solution, pixels=pixels, reference_plane=plane), scene, surface)
    report.update(provenance="synthetic", station_id=doc["station_id"],
                  T_M_P=doc["T_M_P"], interval_method="distance_grid_3x3")
    return report


def station_surfaces(pose, plane, fit):
    """由已知安装变换和拟合构造 M 系下的模型与理想参考。"""
    reference = _Reference(plane)
    inverse = pose.inverse()
    local = _FittedSurface(fit)

    class MountedSurface(HeightSurface):
        def height(self, x, y):
            # 沿 M 的竖线求交。隐函数 F = z_P - h_P(x_P, y_P)。
            z = reference.height(x, y)
            for _ in range(12):
                u, v, w = inverse.apply_point((x, y, z))
                residual = w - local.height(u, v)
                if abs(residual) < 1e-13:
                    return z
                gx, gy = local.gradient(u, v)
                derivative = pose.apply_vector((-gx, -gy, 1))[2]
                if derivative <= 1e-8:
                    raise ValueError("安装姿态不支持单值高度场")
                z -= residual / derivative
            raise ValueError("安装面求交未收敛")

        def normal(self, x, y):
            u, v, _ = inverse.apply_point((x, y, self.height(x, y)))
            normal = pose.apply_vector(local.normal(u, v))
            if normal[2] <= 1e-8:
                raise ValueError("安装面法线超出高度场范围")
            return normal

    return MountedSurface(), reference
