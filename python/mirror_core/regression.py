"""合成数学回归与现场重复性、独立对照分列。"""
from __future__ import annotations

import math
from statistics import mean, stdev

from .contracts import ContractError
from .observation import Scene, observe_solution
from .optics.cases import CASES, run_case, verify_case


def _id(row, key):
    value = row.get(key)
    if not isinstance(value, str) or not value.strip() or value.strip() != value:
        raise ContractError(f"回归清单 {key} 需要非空标识")
    return value


def _ratio(row, key):
    value = row.get(key)
    if type(value) not in (float, int) or not 0 < value <= 1e6:
        raise ContractError(f"回归清单 {key} 需要有限正比例")
    return value


def _devices(manifest):
    if not isinstance(manifest, dict) or set(manifest) != {"fit_ids", "records"}:
        raise ContractError("回归清单须包含 fit_ids 和 records")
    fit_ids, records = manifest["fit_ids"], manifest["records"]
    if not isinstance(fit_ids, list) or not isinstance(records, list):
        raise ContractError("fit_ids 和 records 必须为列表")
    used = {_id({"fit_id": value}, "fit_id") for value in fit_ids}
    if len(used) != len(fit_ids):
        raise ContractError("fit_ids 重复")
    groups = {"phone": {}, "tablet": {}}
    references = set()
    for row in records:
        if not isinstance(row, dict) or row.get("device") not in ("phone", "tablet"):
            raise ContractError("回归记录需要 phone 或 tablet")
        sample = _id(row, "sample_id")
        if sample in used or sample in references:
            raise ContractError("验证样本重复或与拟合、独立参考重叠")
        used.add(sample)
        key = tuple(_id(row, field) for field in ("device_id", "config_id", "scene_id", "cell_id"))
        group = groups[row["device"]].setdefault(key, {"repeats": [], "comparisons": []})
        ratio = _ratio(row, "ratio")
        if row.get("role") == "repeat":
            group["repeats"].append(ratio)
        elif row.get("role") == "independent":
            ref = _id(row, "reference_id")
            if ref in used:
                raise ContractError("独立对照与求解样本或拟合数据重叠")
            references.add(ref)
            error = 100 * (ratio - _ratio(row, "reference_ratio"))
            group["comparisons"].append({"sample_id": sample, "reference_id": ref, "error_pp": error})
        else:
            raise ContractError("未知验证角色")
    result = {}
    for device, cases in groups.items():
        rows = []
        for key, group in sorted(cases.items()):
            repeats = group["repeats"]
            errors = [c["error_pp"] for c in group["comparisons"]]
            rows.append({
                "device_id": key[0], "config_id": key[1], "scene_id": key[2], "cell_id": key[3],
                "repeat_count": len(repeats),
                "repeat_sd_pp": 100 * stdev(repeats) if len(repeats) > 1 else None,
                "independent": group["comparisons"],
                "worst_abs_pp": max(map(abs, errors)) if errors else None,
                "mean_signed_pp": mean(errors) if errors else None,
            })
        result[device] = {"status": "summary_only" if rows else "missing", "groups": rows}
    return result


def run_regression(manifest=None):
    """all_passed 只概括合成案例，现场数据只作分组统计。"""
    devices = _devices({"fit_ids": [], "records": []} if manifest is None else manifest)
    synthetic = []
    for name in CASES:
        run = run_case(name)
        checks = verify_case(run)
        observed = observe_solution(run.solve_result, Scene(distance_step_m=0.001))
        metrics = observed["metrics"]
        synthetic.append({
            "case": name, "passed": checks["all_passed"] and metrics is not None,
            "optical_checks": checks["checks"],
            "ratio": metrics["ratio"] if metrics else None,
            "distance_sensitivity_1mm": observed["intervals"],
            "reason": observed.get("reason"),
        })
    return {
        "quantitative": False, "all_passed": all(item["passed"] for item in synthetic),
        "scope": "synthetic_only", "synthetic": synthetic, "devices": devices,
    }
