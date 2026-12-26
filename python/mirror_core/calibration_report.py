"""离线标定报告。报告中的文件名只供人查找，重读原件必须显式传入。"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import stat

from . import calibration as cal
from .contracts import ContractError

FORMAT = "mirror_checker.calibration-report/1"
ALGORITHM = "mirror_cli.calibrate/1"
MAX_REPORT_BYTES = 4 * cal.MAX_TOTAL_BYTES


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复字段 {key}")
        result[key] = value
    return result


def _decode(data, where):
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_object)
        if not isinstance(value, dict):
            raise ValueError("应为 JSON 对象")
        # 拒绝 NaN、无穷大及无法以 UTF-8 交接的孤立代理项。
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return value
    except (ValueError, RecursionError) as exc:
        raise ContractError(f"{where}: JSON 记录不可用（{exc}），请找回同批完整文件") from exc


def _load(path):
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ContractError(f"{path}: 报告超过 {MAX_REPORT_BYTES} 字节，请核对文件")
    return _decode(data, path)


def _compare(actual, expected, field):
    """比较有效字段，忽略对象键顺序、缩进和 ZIP 封装。布尔值不能冒充数量。"""
    if type(actual) is type(expected):
        if isinstance(expected, dict):
            for key, value in expected.items():
                if key not in actual:
                    raise ContractError(f"{field}.{key} 缺失，请核对所选原件和报告")
                _compare(actual[key], value, f"{field}.{key}")
            extra = next((k for k in actual if k not in expected), None)
            if extra is not None:
                raise ContractError(f"{field}.{extra} 不属于这份记录，请保留原件并核对来源和版本")
            return
        if isinstance(expected, list) and len(actual) == len(expected):
            for i, (a, b) in enumerate(zip(actual, expected)):
                _compare(a, b, f"{field}[{i}]")
            return
        if actual == expected:
            return
    raise ContractError(f"{field} 不一致，请核对同批原件、参数与程序版本，勿混用结果")


def _source(package):
    # 直接沿用会话契约已验证的清单。即使只改动了取样区外的像素也能定位原件差异。
    return {
        "session_id": package.session_id,
        "created_utc": package.session["created_utc"],
        "recipe_id": package.recipe["recipe_id"],
        "recipe_hash": package.recipe["recipe_hash"],
        "files": {item["path"]: {k: item[k] for k in ("size_bytes", "sha256")}
                  for item in sorted(package.session["files"], key=lambda item: item["path"])},
    }


def _roi_name(record):
    if record["roi_override"] is not None:
        return "命令行 --roi 覆盖"
    return "测量记录 roi_px" if record["measurement"]["roi_px"] is not None else "默认帧中央 1/2"


def _contents(index, entries):
    return {item["kind"]: entries[item["file"]] for item in index["items"]}


def _geometry(contents):
    return {k: v for k, v in contents.items() if k in cal.GEOMETRY_FILES}


def _document(index, contents, source_name):
    conditions = index["applicable_conditions"]
    record = conditions["replay"]
    docs = {k: _decode(v, k) for k, v in contents.items()}
    gray, timing = docs["gray_response"], docs["display_exposure_timing"]
    mapping = docs["screen_mapping"]
    missing = conditions["missing_kinds"]
    fit = gray["gamma_fit"]
    steps = []
    if missing:
        steps.append("如需几何参数，请找回缺少的独立几何资料，用新路径生成完整档案。")
    if fit is None:
        steps.append("未拟合响应曲线。请查看灰阶级数、端点与固定曝光条件，仅检查包无需补采。")
    else:
        steps.append("拟合残差来自同批灰阶。请用独立留出帧验证。")
    if timing["callback_wait_meets_recipe_min_gap"] is False or timing["exposure_after_request_submit"] is False:
        steps.append("存在不符合等待要求或曝光顺序的记录，请复核时钟和逐帧时序。")
    steps.append("先用 check-calibration 对照随附 ZIP。要复算，请显式提供原会话与测量记录。")
    summary = {
        "scope": "合成演练" if index["provenance"] == "synthetic" else "设备诊断，须另核同台设备与实际条件",
        "quantitative": False,
        "limits": "仅据本次记录。无法证明物理同步、屏幕稳定、几何准确或镜面定量资格。",
        "next": steps,
        "algorithm": record["algorithm"],
        "code_commit": record["code_commit"],
        "created_utc": index["created_utc"],
        "operator": gray["operator"],
        "missing_kinds": missing,
        "roi_source": _roi_name(record),
        "roi": gray["roi"],
        "measurement": record["measurement"],
        "recipe_id": record["source"]["recipe_id"],
        "camera_conditions": conditions["observed_camera"],
        "uncertainty_m_per_px": {axis: mapping["uncertainty_m_per_px_" + axis] for axis in ("x", "y")},
        "m_per_px": {axis: mapping["m_per_px_" + axis] for axis in ("x", "y")},
        "gray_levels": gray["levels"],
        "gamma_fit": fit,
        "timing": {k: timing[k] for k in ("frames_total", "exposure_time_ns", "callback_wait_ns",
                                          "callback_wait_meets_recipe_min_gap", "exposure_after_request_submit",
                                          "clock_domain_relation_verified", "display_stable_during_exposure")},
        "unknown_exposures": sum(frame["exposure_time_ns"] is None
                                 for attempt in timing["attempts"] for frame in attempt["frames"]),
    }
    return {
        "format": FORMAT, "session_id": gray["source"]["session_id"],
        "source_session": source_name, "summary": summary,
        "geometry": {k: cal.geometry_summary(v) for k, v in _geometry(contents).items()},
        "index": index, "entries": docs,
    }


def load_measurement(path):
    """成对报告不接受同一对象中互相覆盖的测量字段。"""
    return _decode(Path(path).read_bytes(), f"--measurement {path}")


def _existing_output(path):
    try:
        entry = Path(path).lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise ContractError(f"{path} 不是独立的普通文件，请使用新的输出路径")
    return True


def _generated_at(report_path, archive_path, record):
    """只在同批产物重试时沿用生成时间。发布仍会完整核对两份文件。"""
    if _existing_output(report_path):
        path = report_path
        report = _load(path)
        index = report.get("index") if report.get("format") == FORMAT else None
    elif _existing_output(archive_path):
        path = archive_path
        index = cal.open_profile(path)["index"]
    else:
        return None
    conditions = index.get("applicable_conditions") if isinstance(index, dict) else None
    if not isinstance(conditions, dict) or "replay" not in conditions:
        raise ContractError(f"{path} 未保存复算条件，请保留原件并更换输出路径")
    _compare(record, conditions.get("replay"), "重试输入")
    stamp = index.get("created_utc")
    if not isinstance(stamp, str) or not stamp.strip():
        raise ContractError(f"{path} 缺少 created_utc，请使用新的输出路径")
    return stamp


def prepare(package, measurement, geometry, *, roi_override, code_commit, report_path, archive_path):
    measured = cal.parse_measurement(measurement)
    record = {
        "algorithm": ALGORITHM,
        "code_commit": code_commit,
        "source_file": Path(package.path).name,
        "source": _source(package),
        "measurement": measured,
        "roi_override": roi_override,
    }
    if not measured["created_utc"]:
        stamp = _generated_at(report_path, archive_path, record)
        if stamp:
            measurement = dict(measurement, created_utc=stamp)
    index, files = cal.build_profile(package, measurement, geometry, roi_override=roi_override)
    index["applicable_conditions"]["replay"] = record
    document = _document(index, _contents(index, files), Path(package.path).name)
    _record(index, document["entries"])
    try:
        data = (json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    except (RecursionError, ValueError) as exc:
        raise ContractError(f"标定报告包含无法交接的内容（{exc}），请核对原件") from exc
    if len(data) > MAX_REPORT_BYTES or len(cal._json_bytes(index)) > cal.MAX_ENTRY_BYTES:
        raise ContractError("标定报告或档案索引超过交接上限。请拆分采集批次，或先省略 --report 仅生成 ZIP。")
    _compare(_decode(data, "生成报告"), document, "生成报告")
    return index, files, data


def _legacy(document, index, contents, source_name):
    if not set(cal.ANALYZED_FILES).issubset(contents):
        raise ContractError("旧档缺少标定分析条目，无法核对报告。请单独检查 ZIP。")
    for kind in cal.ANALYZED_FILES:
        source = _decode(contents[kind], kind).get("source")
        if not isinstance(source, dict) or not source.get("session_id"):
            raise ContractError(f"旧档 {kind} 未记录源会话，无法与报告对应，请单独检查 ZIP")
        _compare(document.get("session_id"), source["session_id"], f"{kind}.source.session_id")
    expected = {
        "session_id": document["session_id"], "source_session": source_name, "index": index,
        "geometry": {k: cal.geometry_summary(v) for k, v in _geometry(contents).items()},
    }
    # 旧版以 sqrt(sum(x²)) 写入平移模。仅重现旧解释器的两种累加结果，
    # 原始三轴向量、实测距离、误差及其余报告字段仍须完全一致。
    screen = expected["geometry"].get("screen_extrinsics", {}).get("screen")
    if screen and screen["translation_norm_m"] is not None:
        try:
            declared = document["geometry"]["screen_extrinsics"]["screen"]["translation_norm_m"]
            x, y, z = (float(t) ** 2 for t in screen["T_C_D"]["translation_m"])
            if type(declared) is float and declared in (math.sqrt(x + y + z), math.sqrt(math.fsum((x, y, z)))):
                screen["translation_norm_m"] = declared
        except (KeyError, TypeError, OverflowError):
            pass  # 缺项、格式错误或溢出不参与旧版兼容，交给下方逐字段检查。
    _compare(document, expected, "旧版报告")
    return ["旧版报告仅对上会话编号、索引和几何摘要。无法核实 ROI、灰阶及时序结果，未重读原帧。",
            "请保留旧件，用原始会话和测量记录生成新的一对文件。"]


def _recompute(package, measurement, geometry, index, contents, record):
    _compare(_source(package), record["source"], "source")
    measured = cal.parse_measurement(measurement)
    _compare(measured, record["measurement"], "measurement")
    if not measured["created_utc"]:
        measurement = dict(measurement, created_utc=index["created_utc"])
    embedded = _geometry(contents)
    if geometry is not None:
        _compare({k: _decode(v, k) for k, v in geometry.items()},
                 {k: _decode(v, k) for k, v in embedded.items()}, "geometry")
        scope = "已对照显式指定的几何原件，未重新求解几何参数。"
    elif embedded:
        scope = "沿用 ZIP 内的几何条目，未核对几何原件，未重新求解几何参数。"
    else:
        scope = "无几何条目，未求解几何参数。"
    rebuilt, files = cal.build_profile(package, measurement, embedded, roi_override=record["roi_override"])
    rebuilt["applicable_conditions"]["replay"] = record
    _compare(rebuilt, index, "复算.index")
    for k, v in _contents(rebuilt, files).items():
        _compare(_decode(v, k), _decode(contents[k], k), f"复算.entries.{k}")
    return ["按指定会话和测量记录复算一致，已核对清单、有效测量、屏幕映射、灰阶、时序和相机记录。", scope]


def _record(index, docs):
    """用档内已知事实自检复算参数。原件、设备与实际测量仍需独立核对。"""
    record = index["applicable_conditions"]["replay"]
    _compare(record["algorithm"], ALGORITHM, "replay.algorithm")
    commit = record["code_commit"]
    if commit is not None and (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        raise ContractError("replay.code_commit 不是可识别的提交，请找回生成时的版本记录")
    measured = record["measurement"]
    source = record["source"]
    gray, timing, mapping = (docs[k] for k in ("gray_response", "display_exposure_timing", "screen_mapping"))
    _compare(source["session_id"], gray["source"]["session_id"], "replay.source.session_id")
    if not isinstance(source["files"], dict) or not source["files"]:
        raise ContractError("replay.source.files 缺少来源清单")
    for key in ("provenance", "calibration_id"):
        _compare(measured[key], index[key], "replay.measurement." + key)
    if measured["created_utc"]:
        _compare(measured["created_utc"], index["created_utc"], "replay.measurement.created_utc")
    _compare(measured["operator"], gray["operator"], "replay.measurement.operator")
    for dim in ("width_m", "height_m"):
        _compare(measured["screen"]["effective_luminous"][dim], mapping["effective_luminous_" + dim],
                 "replay.measurement.screen." + dim)
    _compare(measured["screen"]["rotation_at_measurement_deg"], mapping["rotation_at_measurement_deg"],
             "replay.measurement.screen.rotation_at_measurement_deg")
    _compare(measured["timing"]["method"], timing["clock_domain_method"], "replay.measurement.timing.method")
    _compare(measured["timing"]["clock_domain_relation_verified"], timing["clock_domain_method"] is not None,
             "replay.measurement.timing.clock_domain_relation_verified")
    roi = cal._parse_roi(record["roi_override"]) or cal._parse_roi(measured["roi_px"])
    if roi is not None:
        _compare(roi, {key: gray["roi"][key] for key in roi}, "replay.roi")
    prefix = "operator" if roi else "default_center_half"
    _compare(gray["roi"]["source"].split("：")[0], prefix, "replay.roi.source")
    return record


def verify(profile, report_path, *, package=None, measurement=None, geometry=None, current_commit=None):
    """核对一对指定的产物，有原件时在内存中重新计算。"""
    document = _load(report_path)
    entries = profile["entries"]
    index = _decode(entries[cal.INDEX_NAME], cal.INDEX_NAME)
    contents = _contents(index, entries)
    source_name = document.get("source_session")
    if not isinstance(source_name, str) or not source_name.strip():
        raise ContractError("报告缺少 source_session，须使用同批报告")
    if "replay" not in index["applicable_conditions"]:
        if "format" in document or package is not None:
            raise ContractError("旧版 ZIP 未保存复算依据，无法与新版报告配对或复算。请另存新的一对文件。")
        return _legacy(document, index, contents, source_name)
    if document.get("format") != FORMAT:
        raise ContractError(f"报告 format 缺失或版本不支持，需要 {FORMAT}。请找回同批报告。")
    try:
        expected = _document(index, contents, index["applicable_conditions"]["replay"]["source_file"])
        _compare(document, expected, "报告")
        record = _record(index, expected["entries"])
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError, RecursionError) as exc:
        raise ContractError(f"报告或 ZIP 的复算依据不完整（{exc}）。请找回同批原件，勿手工修改。") from exc
    commit = record["code_commit"]
    lines = [
        f"已核对报告与 ZIP 的记录和条目。源会话 {document['session_id']}，ROI 来自{_roi_name(record)}。",
        f"算法 {ALGORITHM}，生成时程序提交 {commit or '未知'}，本次程序提交 {current_commit or '未知'}。",
    ]
    if not commit or not current_commit or commit != current_commit:
        lines.append("两次程序版本不同或无法确认一致。若有差异，请用生成时的程序和原件复核。")
    if package is None:
        lines.append("未重读原帧。复算需同时指定 --session 原会话.zip 和 --measurement 原测量.json。")
    else:
        lines.extend(_recompute(package, measurement, geometry, index, contents, record))
    lines.append("记录一致无法证明原件真实、实测正确、物理同步或设备具备定量资格。")
    return lines
