"""合成重叠采样点的受约束融合。所有外部计量均为显式输入。"""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations
import math

from .contracts import ContractError
from .optics.linalg import vec_dot, vec_normalize
from .optics.solve import _solve_linear_system
from .transforms import Transform, rotation_from_axis_angle


def _finite(value):
    return type(value) in (float, int) and math.isfinite(value)


def _vector(value, size):
    if not isinstance(value, (list, tuple)) or len(value) != size or not all(map(_finite, value)):
        raise ContractError("融合坐标维度错误或非有限")
    return tuple(value)


def _pose(doc):
    pose = Transform.from_mapping(doc, "T_M_P")
    if (pose.from_frame, pose.to_frame) != ("P", "M"):
        raise ContractError("需要从 P 到 M 的变换")
    x, y, z = pose.rotation
    from .optics.linalg import vec_cross
    if (any(abs(vec_dot(row, row) - 1) > 1e-8 for row in pose.rotation)
            or abs(vec_dot(x, y)) > 1e-8 or math.dist(vec_cross(x, y), z) > 1e-8):
        raise ContractError("T_M_P 旋转不正交或含镜像")
    return pose


def _least_squares(size, rows):
    normal = [[0.0] * size for _ in range(size)]
    rhs = [0.0] * size
    for sparse, target, sigma in rows:
        for i, a in sparse.items():
            weight = a / sigma**2
            rhs[i] += weight * target
            for j, b in sparse.items():
                normal[i][j] += weight * b
    return _solve_linear_system(normal, rhs)


def _slopes(normal):
    x, y, z = normal
    if abs(math.hypot(x, y, z) - 1) > 1e-7 or z < 0.9:
        raise ContractError("要求近轴、朝向 +M.z 的单位法线")
    return -x / z, -y / z


def _adjust(stations, sites):
    # 外部先验限定 M 原点处的 z 平移和绕 x/y 的微小转角，x/y/yaw 固定。
    rows = []
    for i, station in enumerate(stations):
        for k, sigma in enumerate(station["pose_sigma"]):
            rows.append(({3*i+k: 1}, 0, sigma))
    edges = defaultdict(int)
    for observations in sites.values():
        for (i, p, n), (j, q, m) in combinations(observations, 2):
            edges[i, j] += 1
            u, v = 3*i, 3*j
            a, b = stations[i], stations[j]
            sigma_z = math.hypot(a["sigma_z_m"], b["sigma_z_m"])
            sigma_n = math.hypot(a["sigma_slope"], b["sigma_slope"])
            rows.append(({u: 1, u+1: p[1], u+2: -p[0],
                          v: -1, v+1: -q[1], v+2: q[0]}, q[2]-p[2], sigma_z))
            sx, sy = _slopes(n)
            tx, ty = _slopes(m)
            rows.append(({u+2: -1, v+2: 1}, tx-sx, sigma_n))
            rows.append(({u+1: 1, v+1: -1}, ty-sy, sigma_n))
    connected = {0}
    for _ in stations:
        for pair, count in edges.items():
            if count >= 3 and connected.intersection(pair):
                connected.update(pair)
    if len(connected) != len(stations):
        raise ContractError("各站没有足够的共同采样点形成连通重叠")
    offsets = _least_squares(len(stations)*3, rows)
    corrections = []
    for i, station in enumerate(stations):
        delta = offsets[3*i:3*i+3]
        if any(abs(d) > 3*s for d, s in zip(delta, station["pose_sigma"])):
            raise ContractError("重叠矛盾，位姿微调超出外部约束")
        dz, rx, ry = delta
        angle = math.hypot(rx, ry)
        axis = (rx, ry, 0) if angle else (1, 0, 0)
        corrections.append(Transform.from_pose(
            "M", "M", rotation_from_axis_angle(axis, angle), (0, 0, dz)))
    return corrections, [{"stations": [stations[i]["station_id"], stations[j]["station_id"]],
                          "count": count} for (i, j), count in sorted(edges.items())]


def _average(values, sigmas):
    weights = [1 / s**2 for s in sigmas]
    return sum(w*v for w, v in zip(weights, values)) / sum(weights)


def fuse_stations(stations, grid_m, *, match_tolerance_m=1e-6):
    """按事先登记的 M 系采样位置融合合成回放，不对未命中的格点插值。"""
    if not _finite(match_tolerance_m) or match_tolerance_m <= 0:
        raise ContractError("采样位置容差无效")
    grid = {key: _vector(xy, 2) for key, xy in grid_m.items()}
    if not grid or len(set(grid.values())) != len(grid) or not all(isinstance(k, str) and k for k in grid):
        raise ContractError("公共采样位置为空或重复")
    ids = [s.get("station_id") for s in stations]
    if len(ids) < 2 or not all(isinstance(k, str) and k for k in ids) or len(set(ids)) != len(ids):
        raise ContractError("需要至少两个不同站号")
    stations = sorted(stations, key=lambda s: s["station_id"])
    sites = defaultdict(list)
    poses = []
    for i, station in enumerate(stations):
        if (station.get("provenance") != "synthetic"
                or station.get("point_geometry_provenance") != "model_intersection"
                or station.get("local_frame_id") != "P" or station.get("mirror_frame_id") != "M"):
            raise ContractError("仅接受 P→M 的合成模型交点")
        for key in ("layout_id", "installation_id", "reference_id"):
            if not isinstance(station.get(key), str) or not station[key] or station[key] != stations[0][key]:
                raise ContractError(f"缺少共同参考或不一致 {key}")
        prior = _vector(station.get("pose_sigma"), 3)
        for s in (*prior, station.get("sigma_z_m"), station.get("sigma_slope")):
            if not _finite(s) or not 1e-12 <= s <= 1e-3:
                raise ContractError("缺少有效的近轴模拟不确定度")
        pose = _pose(station.get("T_M_P"))
        poses.append(pose)
        seen = set()
        for sample in station["pixels"]:
            key = sample.get("site_id")
            if key not in grid or key in seen:
                raise ContractError("采样点未登记或站内重复")
            seen.add(key)
            point = pose.apply_point(_vector(sample["point_p_m"], 3))
            normal = pose.apply_vector(_vector(sample["normal_p"], 3))
            _slopes(normal)
            if math.dist(point[:2], grid[key]) > match_tolerance_m:
                raise ContractError("变换后的交点偏离公共采样位置")
            sites[key].append((i, point, normal))

    corrections, overlaps = _adjust(stations, sites)
    rows = []
    samples = []
    worst = 0.0
    for key in sorted(sites):
        obs = sites[key]
        values = []
        for i, point, normal in obs:
            p = corrections[i].apply_point(point)
            if math.dist(p[:2], grid[key]) > match_tolerance_m:
                raise ContractError("修正后交点偏离公共采样位置")
            values.append((p[2], *_slopes(corrections[i].apply_vector(normal))))
        merged = []
        for k, field in enumerate(("sigma_z_m", "sigma_slope", "sigma_slope")):
            sigmas = [stations[i][field] for i, _, _ in obs]
            for a, b in combinations(range(len(obs)), 2):
                diff = abs(values[a][k] - values[b][k])
                worst = max(worst, diff / math.hypot(sigmas[a], sigmas[b]))
            merged.append(_average([v[k] for v in values], sigmas))
        z, sx, sy = merged
        x, y = grid[key]
        sigma = 1 / math.sqrt(sum(1/stations[i]["sigma_slope"]**2 for i, _, _ in obs))
        rows.extend([({0: 1, 2: 2*x, 3: y}, sx, sigma), ({1: 1, 3: x, 4: 2*y}, sy, sigma)])
        samples.append({"site_id": key, "point_m": [x, y, z], "normal_m": list(vec_normalize((-sx, -sy, 1))),
                        "slope_xy": [sx, sy], "contributors": [stations[i]["station_id"] for i, _, _ in obs]})
    if worst > 4:
        raise ContractError("位姿修正后的重叠残差仍超出预算")
    cx, cy, cxx, cxy, cyy = _least_squares(5, rows)
    for sample in samples:
        x, y, _ = sample["point_m"]
        sx, sy = sample["slope_xy"]
        sample["slope_residual"] = [sx-cx-2*cxx*x-cxy*y, sy-cy-cxy*x-2*cyy*y]
    return {
        "provenance": "synthetic", "qualified": False, "point_geometry_provenance": "model_intersection",
        "layout_id": stations[0]["layout_id"], "installation_id": stations[0]["installation_id"],
        "reference_id": stations[0]["reference_id"], "overlaps": overlaps, "max_overlap_sigma": worst,
        "poses": [{"station_id": station["station_id"], "T_M_P": pose.to_mapping(),
                   "corrected_T_M_P": correction.compose(pose).to_mapping(),
                   "pose_sigma": station["pose_sigma"], "sigma_slope": station["sigma_slope"],
                   "sigma_z_m": station["sigma_z_m"]}
                  for station, pose, correction in zip(stations, poses, corrections)],
        "fit": {"cx": cx, "cy": cy, "cxx": cxx, "cxy": cxy, "cyy": cyy, "z0": None},
        "samples": samples, "coverage_fraction": len(samples)/len(grid),
        "missing": [{"site_id": k, "xy_m": list(grid[k])} for k in sorted(grid.keys() - sites.keys())],
    }


def simulation_blocks(name):
    """同一回放分块，模拟已知布点与局部坐标变化，不代表独立复测。"""
    from .station import make_station, replay_station

    solved = replay_station(make_station(name))
    grid = {}
    blocks = []
    for i, angle in enumerate((0, math.pi/2, math.pi)):
        pose = Transform.from_pose("P", "M", rotation_from_axis_angle((0, 0, 1), angle),
                                   (0, (i-1)*0.025, 0))
        inverse = pose.inverse()
        pixels = []
        for sample in solved["pixels"]:
            col, row = sample["pixel"]
            key = f"{col}-{row}"
            point = sample["point_m"]
            grid[key] = point[:2]
            if col == 24 or not i*8 <= row < i*8+16:
                continue
            pixels.append({"site_id": key, "point_p_m": list(inverse.apply_point(point)),
                           "normal_p": list(inverse.apply_vector(sample["normal_m"]))})
        blocks.append({
            "station_id": f"{name}-{i}", "provenance": solved["provenance"],
            "local_frame_id": "P", "mirror_frame_id": "M", "T_M_P": pose.to_mapping(),
            "layout_id": "synthetic-grid", "installation_id": name, "reference_id": "synthetic-M",
            "point_geometry_provenance": solved["point_geometry_provenance"], "pixels": pixels,
            "pose_sigma": [5e-6, 2e-5, 2e-5], "sigma_z_m": 1e-6, "sigma_slope": 1e-6,
        })
    return blocks, grid


def simulate_fusion(name):
    blocks, grid = simulation_blocks(name)
    return {"case": name, "source": "single_replay_partition", **fuse_stations(blocks, grid)}
