"""只读工作台归档。对照只使用已保存的模型指标，不再次求解。"""
from __future__ import annotations

import json
import math
import re

from .canonical import canonical_json_bytes, canonical_sha256
from .contracts import PROVENANCES, ContractError, check_identifier, check_number, check_positive_int, check_sha256


def _text(value, *, identifier=False):
    # 会话与标定索引的原始标识允许空白字符，归档需原样保留。
    if not isinstance(value, str) or not (value if identifier else value.strip()):
        raise ValueError("缺少文本")
    return value


def _numbers(values, size):
    if not isinstance(values, list) or len(values) != size:
        raise ValueError("坐标或区间维度错误")
    return [check_number(v, "分量", "报告") for v in values]


def _result(report):
    source = report["source"]
    if (source["kind"] == "session" and report["status"] == "inspection_only" and "observation" not in report
            and "station_id" not in source and source["provenance"] in PROVENANCES):
        return "inspection_only", _text(source["session_id"], identifier=True)
    if (source["kind"] == "simulation" and report["status"] == "synthetic"
            and source.get("provenance", "synthetic") == "synthetic" and "session_id" not in source):
        observation = report["observation"]
        label = check_identifier(source["station_id"], "station_id", "报告")
        if observation["station_id"] == label and observation["provenance"] == "synthetic":
            if observation["status"] == "model_inference" and isinstance(observation["metrics"], dict):
                return "simulation", label
            if observation["status"] == "unavailable" and observation["metrics"] is None:
                return "unavailable", label
    raise ValueError("来源与结果类别不符")


def report_summary(job, data):
    """历史只读小型报告，单条损坏时仍保留任务及原包入口。"""
    if job["status"] == "succeeded":
        try:
            report = json.loads(data)
            if (report["job_id"] == job["job_id"] and report["input"] == job["input"]
                    and report["parameters"] == job["parameters"]):
                kind, label = _result(report)
                label.encode("utf-8")
                # 列表只显示登记信息，不从尚未核对原包的报告中摘取判断或建议。
                hint = None
                if kind == "inspection_only":
                    src = report["source"]
                    if (src.get("capture_status") in ("collecting", "aborted", "complete")
                            and all(type(src.get(k)) is int and 0 <= src[k] <= 4096 for k in ("attempts", "frames"))):
                        hint = {k: src[k] for k in ("capture_status", "attempts", "frames")}
                return kind, label, hint
        except (KeyError, TypeError, ValueError, RecursionError):
            pass
    return None, None, None


def _angular_matrix(image, eye):
    from .optics.linalg import vec_normalize, vec_sub

    hit = _numbers(image["hit_m"], 3)
    ray = _numbers(image["ray"], 3)
    if math.dist(ray, vec_normalize(vec_sub(hit, eye))) > 1e-12:
        raise ValueError("归档视线与眼点、命中点不符")
    rows = image["G_rad_per_m"]
    if not isinstance(rows, list) or len(rows) != 2:
        raise ValueError("角度导数矩阵维度错误")
    return [_numbers(row, 2) for row in rows]


def _check_observation(obs, params, quality):
    from .observation import angular_magnifications
    from .station import _pose

    active = check_positive_int(quality["active_pixels"], "active_pixels", "模型")
    if (obs["quantitative"] is not False or quality["quantitative"] is not False
            or obs["coverage"]["pixels"] != active):
        raise ValueError("模拟观察的诊断资格或覆盖范围不符")
    for key in ("metric_version", "angular_metric", "interval_method"):
        _text(obs[key])
    axes = obs["target_axes"]
    if not isinstance(axes, list) or len(axes) != 2 or _text(axes[0]) == _text(axes[1]):
        raise ValueError("目标坐标轴无效")
    _pose(obs)
    plane = obs["reference_plane"]
    _numbers(plane["point_m"], 3)
    normal = _numbers(plane["normal"], 3)
    if normal[2] <= 0 or abs(math.hypot(*normal) - 1) > 1e-9:
        raise ValueError("参考法线无效")
    check_positive_int(plane["version"], "version", "参考平面")
    _text(plane["source"])
    _text(plane["uncertainty"])
    xmin, xmax, ymin, ymax = _numbers(obs["bounds_m"], 4)
    if xmin >= xmax or ymin >= ymax:
        raise ValueError("孔径范围无效")

    scene = obs["scene"]
    step = check_number(scene["distance_step_m"], "distance_step_m", "场景", minimum=0)
    for name in ("eye", "target"):
        distance = _numbers(scene[name + "_m"], 3)[2]
        if distance != params[name + "_distance_m"] or step >= distance:
            raise ValueError("场景与距离不符")

    metrics, intervals = obs["metrics"], obs["intervals"]
    if obs["status"] == "unavailable":
        _text(obs["reason"])
        if intervals is not None:
            raise ValueError("不可用的观察含有区间")
        return
    check_positive_int(obs["coverage"]["complete_cells"], "complete_cells", "模型")
    for key in ("Mx", "My", "ratio"):
        value = check_number(metrics[key], key, "模型推断", minimum=0)
        low, high = _numbers(intervals[key], 2)
        if not 0 < low <= value <= high:
            raise ValueError("指标与距离敏感性区间不符")
    if obs["metric_version"] == "local-angular-1":
        # 相邻距离的敏感性区间可能重叠。使用归档矩阵核实标量，无需重新求解。
        expected = angular_magnifications(_angular_matrix(metrics["actual"], scene["eye_m"]),
                                          _angular_matrix(metrics["ideal"], scene["eye_m"]))
        if not all(math.isclose(metrics[k], v, rel_tol=1e-12) for k, v in zip(("Mx", "My"), expected)):
            raise ValueError("倍率与归档光路矩阵不符")
    change = check_number(metrics["ratio_change"], "ratio_change", "模型推断")
    if (metrics["ratio"] != metrics["Mx"] / metrics["My"] or change != metrics["ratio"] - 1
            or not math.isfinite(change * 100)):
        raise ValueError("宽高比与倍率不符")


def archived_report(job_id, inputs, parameters, created, data):
    """对照与单条详情共用任务绑定检查，不以当前检出版本替代归档版本。"""
    try:
        report, inputs, params = json.loads(data), json.loads(inputs), json.loads(parameters)
        canonical_json_bytes(report)  # 排除非有限数值与损坏的 Unicode，确保整份响应可读。
        if (report["job_id"] != job_id or report["created_utc"] != created
                or report["input"] != inputs or report["parameters"] != params
                or report["support_status"] != "diagnostic" or report["quantitative"] is not False):
            raise ValueError("报告与任务不符")
        for key in ("session_sha256", "recipe_hash", "dependency_lock_sha256", "parameter_hash"):
            check_sha256(inputs[key], key, "任务")
        if inputs["calibration_id"] is not None:
            _text(inputs["calibration_id"], identifier=True)
        if not re.fullmatch("[0-9a-f]{40}", inputs["code_commit"]):
            raise ValueError("代码版本不完整")
        if (not isinstance(params, dict) or set(params) != {"eye_distance_m", "target_distance_m"}
                or canonical_sha256(report["parameters"]) != inputs["parameter_hash"]
                or any(not 0.01 <= check_number(v, k, "任务") <= 100 for k, v in params.items())):
            raise ValueError("任务参数无效")
        kind, _ = _result(report)
        if kind == "inspection_only":
            _text(report["reason"])
            if "capture_review" not in report and any(
                key in report["source"] for key in ("device_config_hash", "recipe_id", "device_id", "layout_id")
            ):
                raise ValueError("缺少原帧复核记录")
            source = report["source"]
            if any(source[key] != inputs[key] for key in ("recipe_hash", "calibration_id")):
                raise ValueError("会话来源与任务不符")
            if any(type(source[key]) is not int or source[key] < 0 for key in ("patches", "attempts", "frames")):
                raise ValueError("会话记录数无效")
        else:
            if "capture_review" in report:
                raise ValueError("模拟结果混入原帧复核")
            _check_observation(report["observation"], params, report["quality"])
        return report
    except (KeyError, TypeError, ValueError, ArithmeticError, RecursionError) as exc:
        raise ContractError(f"任务 {job_id} 的报告缺失、损坏或与归档条件不符。请换选完整任务，"
                            "或在新任务目录中用原包复算。") from exc


def check_report_paths(report):
    """单份报告和差值都要核对支持的光路，不读帧或重新拟合。"""
    obs = report.get("observation")
    if not obs or obs["status"] != "model_inference" or obs["metric_version"] != "local-angular-1":
        return
    from .observation import Scene, angular_derivative_at, station_surfaces
    from .optics.solve import DEFAULT_POLY_ORDER, _integrate_surface_fit, poly_terms
    from .station import _pose

    try:
        fit = report["fit"]
        order = DEFAULT_POLY_ORDER
        size = len(poly_terms(order))
        if fit["poly_order"] != order:
            raise ValueError("不能核对该拟合阶数")
        # 只使用已知阶数和定长斜率系数，不将归档字段当作任意多项式求值。
        model = _integrate_surface_fit(_numbers(fit["slope_x_coefs"], size),
                                       _numbers(fit["slope_y_coefs"], size), order,
                                       fit["max_residual_x"], fit["max_residual_y"])
        if fit["height_coefs"] != list(map(list, model.height_coefs)):
            raise ValueError("面形和斜率系数不符")
        plane, scene = obs["reference_plane"], obs["scene"]
        pose = _pose(obs)
        if tuple(plane["point_m"]) != pose.translation_m:
            raise ValueError("模拟站点的参考点必须对应 P 系原点")
        surfaces = station_surfaces(pose, (plane["point_m"], plane["normal"]), model)
        recorded = Scene(scene["eye_m"], scene["target_m"], scene["distance_step_m"])
        for name, surface in zip(("actual", "ideal"), surfaces):
            image = obs["metrics"][name]
            # 即使总距离不变、单位视线重合，实际光路仍可能变化。
            expected = angular_derivative_at(surface, recorded, image["hit_m"])
            if any(not math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-14)
                   for row, ref in zip(image["G_rad_per_m"], expected) for a, b in zip(row, ref)):
                raise ValueError("角度导数与归档光路不符")
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise ContractError(f"任务 {report['job_id']} 的光路与归档拟合或观察条件不符。"
                            "请在新任务目录中用原包复算。") from exc


def _conditions(report):
    kind, label = _result(report)
    obs = report.get("observation", {})
    scene = obs.get("scene")
    return {
        "source_label": label, "status": kind,
        "fit": report.get("fit"), "quality": report.get("quality"), "coverage": obs.get("coverage"),
        **{key: report["input"][key] for key in ("session_sha256", "recipe_hash", "calibration_id",
                                                  "code_commit", "dependency_lock_sha256")},
        "capture_version": report.get("capture_review", {}).get("version"),
        **{key: report["source"].get(key) for key in (
            "capture_status", "transfer_status", "device_config_hash", "provenance", "device_id", "layout_id", "recipe_id"
        )},
        **{key: value if kind != "inspection_only" else None for key, value in report["parameters"].items()},
        **{key: obs.get(key) for key in ("metric_version", "reference_plane", "T_M_P", "bounds_m",
                                         "target_axes", "angular_metric", "interval_method")},
        # 两个 z 距离已在 parameters 中单列，允许单独改变它们。
        "scene": dict(scene, eye_m=scene["eye_m"][:2], target_m=scene["target_m"][:2]) if scene else None,
    }


def compare_reports(baseline, current):
    before, after = _conditions(baseline), _conditions(current)
    changes = [key for key in before if before[key] != after[key]]
    kinds = (before["status"], after["status"])
    delta = None
    incompatible = set(changes) - {"eye_distance_m", "target_distance_m"}
    try:
        check_report_paths(baseline)
        check_report_paths(current)
    except ContractError as exc:
        if not incompatible:
            raise
        # 保留可核实的条件差异，但不把单独读取时会拒绝的数字再放回并列表。
        return dict(baseline=None, current=None, changes=changes, delta=None, reason=str(exc))
    if "inspection_only" in kinds:
        reason = "会话仅检查采集记录，没有成像倍率或差值。请按各自的配方和原帧复核。"
    elif "unavailable" in kinds:
        reason = "观察不可用，无法计算差值。请查看观察原因并调整距离，或换选有效的模拟回放。"
    elif "session_sha256" in changes:
        reason = "两次回放的原包不同，同名也无法直接比较。请用同一原包复算。"
    elif incompatible:
        reason = "计算版本、参考或坐标条件不一致。请核对差异项，在同一版本下用同一原包复算。"
    elif before["metric_version"] != "local-angular-1":
        reason = "当前工作台无法核对该指标版本。请用支持该版本的工作台，或在同一版本下重新回放。"
    else:
        a, b = (report["observation"]["metrics"] for report in (baseline, current))
        delta = {"Mx": b["Mx"] - a["Mx"], "My": b["My"] - a["My"],
                 "ratio_change_pp": (b["ratio_change"] - a["ratio_change"]) * 100}
        reason = ("当前减基准，仅反映同一原包的合成模型推断。距离扰动区间只描述距离敏感性，"
                  "无法据此判断实物。请固定一个距离，单独调整另一个距离复算。")
    return dict(baseline=baseline, current=current, changes=changes, delta=delta, reason=reason)
