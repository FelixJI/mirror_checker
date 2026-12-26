"""mirror_cli 入口。用法见 ``python -m mirror_cli --help``。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from mirror_core.contracts import ContractError
from mirror_core.optics import cases as optics_cases
from mirror_core.sample import write_sample_session
from mirror_core.session import SessionPackage


def _cmd_template(args: argparse.Namespace) -> int:
    from mirror_core import targets
    from mirror_core.markers import builtin_family, load_codes_file

    if args.codes_file and args.family:
        raise ContractError("--family 与 --codes-file 只能指定一个")
    family = load_codes_file(args.codes_file) if args.codes_file else (builtin_family(args.family) if args.family else None)
    overrides = {}
    if args.page_size:
        overrides["page_size"] = args.page_size
    if args.tags_per_strip is not None:
        overrides["tags_per_strip"] = args.tags_per_strip
    template = targets.build_template(args.preset, family=family, **overrides)
    paths = targets.write_template(template, args.output, svg=not args.no_svg)
    # PDF 已在发布前渲染。此处只回读模板的语义字段。
    targets.load_template(paths[0])
    print(f"条带模板已生成: {args.preset}（{template['title']}）")
    print(f"  页面: {template['page']['size']} 纵向，每段 {template['page']['segment_mm']:g} mm，标记边长 {template['strip']['tag_side_mm']:g} mm，间距 {template['strip']['pitch_mm']:g} mm")
    for strip in template["strips"]:
        ids = [m["tag_id"] for m in strip["markers"]]
        print(f"  条带 {strip['strip_id']}: {strip['page_count']} 页，长 {strip['length_mm']:g} mm，ID {ids[0]}–{ids[-1]}")
    print(f"  标记族: {template['marker_family']['family']}（{len(template['marker_family']['codes'])} 码）")
    print(f"  template_id: {template['template_id']} v{template['template_version']}（模板字段已核对）")
    for path in paths:
        print(f"  {path}")
    print("整套保存在同一目录。请核对页数和标记族，按 100% 打印，关闭适应页面。")
    print("双击 measurement-form.html 离线填写。中途保存草稿，复核后导出 measurement.json 再用 register 登记。")
    print("换纸型、标记族或重印请另用新目录。页面与程序均未核验实物尺寸。")
    return 0


def _print_layout_summary(layout: dict, notes: list[str]) -> None:
    source = {"synthetic": "合成演练", "device": "声明为实物记录，未核验设备或现场"}.get(
        layout.get("provenance"), "旧档未说明来源")
    template = layout.get("template", {})
    print(f"  来源 {source}。仅核对文件中已有的记录，无法确认打印质量、实物精度或标定资格。")
    installation = layout.get("installation")
    if isinstance(installation, dict):
        print(f"  安装记录 {installation.get('installation_id', '未记录')}，"
              f"时间 {installation.get('installed_utc', '未记录')}，记录人 {installation.get('operator', '未记录')}")
    if template.get("template_id"):
        family = template.get("marker_family", {})
        print(f"  模板 {template['template_id']} v{template.get('template_version', '?')}，"
              f"标记族 {family.get('family', '未记录') if isinstance(family, dict) else '未记录'}")
    poses = {"nominal": "标称位姿", "measured_pose": "按登记的独立位姿",
             "nominal_with_measured_relations": "按条带关系与假定计算"}
    for strip in layout["strips"]:
        description = poses.get(str(strip.get("pose_source")), "未记录位姿来源")
        print(f"  条带 {strip['strip_id']}，{len(strip['markers'])} 枚标记，{description}")
    relations = layout.get("strip_relations")
    if len(layout["strips"]) == 2 and isinstance(relations, dict):
        plane = relations.get("coplanar_assumption")
        status = "登记为共面" if plane is True else "登记为不共面" if plane is False else "共面性未确认"
        poses = [s.get("T_L_S") for s in layout["strips"]]
        if all(isinstance(p, dict) for p in poses):
            left, right = sorted(p["translation_m"] for p in poses)
            print(f"  按位姿计算，中线间距 {right[0] - left[0]:.6g} m，右减左高差 {right[1] - left[1]:.6g} m，{status}")
    ref = layout["mirror_reference"]
    print(f"  镜面参考 L → M，方法 {ref.get('method', '未记录')}，原点坐标 {ref['T_M_L']['translation_m']} m")
    if notes:
        print("  请核对以下未实测项或计算假设")
        for note in notes:
            print(f"    - {note}")
    print("  请先核对安装编号、方向与单位。条带有移动、重贴或重印时，重新测量并更换安装编号。")
    print("  准备同一成像配置的 camera.json 后，运行 visibility 试算站位。")


def _guard_registry(args, layout):
    from mirror_core import layout as records

    folder = Path(args.output)
    index = folder / records.INDEX_NAME
    lock = folder / records.LOCK_NAME
    _check_output_paths((args.template, args.measurement), (index, lock, folder / (layout["layout_id"] + ".json")))

def _cmd_layout_register(args: argparse.Namespace) -> int:
    from mirror_core import layout as records
    from mirror_core.layout_geometry import check_layout_geometry
    from mirror_core.targets import load_template

    template = load_template(args.template)
    measurement = records.load_json_document(args.measurement, "--measurement")
    if isinstance(measurement, dict) and measurement.get("kind") == "mirror_checker.layout_draft":
        raise ContractError("这是测量草稿。请用同批 measurement-form.html 继续填写，复核导出 measurement.json 后再登记")
    try:
        layout = records.build_layout(template, measurement)
    except (KeyError, TypeError, IndexError, ArithmeticError, RecursionError) as exc:
        raise ContractError(f"模板或测量表的条带、标记、接缝或数值有误，请核对原件（{exc}）") from exc
    check_layout_geometry(layout)
    _guard_registry(args, layout)
    path, created, index = records.register_layout(layout, args.output)
    print(f"{'布局已登记' if created else '已存在且内容一致（幂等，未重写）'}: {layout['layout_id']}")
    print(f"  文件 {path}（登记表 {len(index['layouts'])} 条）")
    if index.get("unreadable"):
        skipped = index["unreadable"]
        print(f"  另有 {len(skipped)} 份 JSON 无法列入索引，已保留原件。请先在目录中核对 "
              + "、".join(repr(name) for name in skipped[:5]) + (" 等文件" if len(skipped) > 5 else ""))
    _print_layout_summary(layout, layout["measurement"]["assumptions"])
    return 0


def _cmd_layout_check(args: argparse.Namespace) -> int:
    from mirror_core import layout as records
    from mirror_core.layout_geometry import check_layout_geometry

    layout = records.load_layout(args.layout)
    check_layout_geometry(layout)
    notes = records.review_assumptions(layout)
    print(f"布局校验通过: {args.layout}")
    print(f"  layout_id: {layout['layout_id']}")
    _print_layout_summary(layout, notes)
    return 0


def _check_output_paths(inputs, outputs) -> None:
    protected = [Path(p) for p in inputs if p]
    for output_path in outputs:
        if output_path is None:
            continue
        target = Path(output_path)
        for original in protected:
            if target.resolve() == original.resolve() or (target.exists() and original.exists() and target.samefile(original)):
                raise ContractError(f"输出路径冲突：{target} 与 {original} 指向同一文件，已保护输入和另一输出")
        protected.append(target)


def _cmd_visibility(args: argparse.Namespace) -> int:
    import json

    from mirror_core import layout as layout_mod
    from mirror_core import visibility as vis

    _check_output_paths((args.layout, args.camera, args.path), (args.output,))
    try:
        layout = vis.load_layout_for_visibility(args.layout)
        camera, _ = vis.load_camera(args.camera)
        previous = None
        if args.path:
            path_doc = layout_mod.load_json_document(args.path, "--path")
            if not isinstance(path_doc, dict) or not isinstance(path_doc.get("stations"), list):
                raise ContractError(f"{args.path}: 必须是含 stations 数组的对象")
            stations = path_doc["stations"]
            for i, st in enumerate(stations):
                if not isinstance(st, dict):
                    raise ContractError(f"{args.path}: stations[{i}] 必须是含 T 的对象")
                if "frame" in path_doc:
                    st.setdefault("frame", path_doc["frame"])
            # 残缺报告不能静默退回普通路径的默认阈值。用户自定义的纯站位文件仍可独立使用。
            report_keys = ("diagnostic_version", "layout_evidence", "distance_trial", "thresholds")
            if (any(key in path_doc for key in report_keys)
                    or ("summary" in path_doc and "camera_model" in path_doc)):
                version = path_doc.get("diagnostic_version")
                if not isinstance(version, str) or not version.strip():
                    raise ContractError(f"{args.path}: 报告缺少有效 diagnostic_version，请找回原报告，"
                                        "或提供独立站位文件并指定阈值")
                previous = path_doc
        else:
            stations = vis.raster_stations(args.x_min, args.x_max, args.x_step, args.y, args.distance, frame=args.frame)
        options = {"min_tag_px": args.min_tag_px, "min_foreshortening": args.min_foreshortening}
        if previous:
            saved = previous.get("thresholds")
            if not isinstance(saved, dict):
                raise ContractError(f"{args.path}: 报告缺少 thresholds，请核对原报告或提供独立站位文件")
            for field, override in options.items():
                if override is None:
                    if saved.get(field) is None:
                        raise ContractError(f"{args.path}: 报告缺少 thresholds.{field}，请核对原报告或显式指定参数")
                    options[field] = saved[field]
        inputs = {"camera_file": str(args.camera), "layout_file": str(args.layout),
                  "path": str(args.path) if args.path else "raster"}
        if not args.path:
            inputs["raster"] = {k: getattr(args, k) for k in ("x_min", "x_max", "x_step", "y", "distance", "frame")}
        report = vis.evaluate_path(layout, camera, stations, options=options, raster=not args.path, extra=inputs)
    except (ArithmeticError, RecursionError) as exc:
        raise ContractError("visibility: 数值或嵌套超出范围，请核对相机、布局和站位输入的单位及数量级") from exc
    if args.path:
        print("按 --path 给出的姿态重新投影，忽略横扫参数（包括 --distance）。")
    if previous:
        labels = {"schema_version": "数据版本", "diagnostic_version": "诊断版本", "disclaimer": "适用边界",
                  "layout_id": "布局编号", "layout_evidence": "布局几何与来源", "template": "模板",
                  "camera_model": "相机参数与来源", "thresholds": "阈值",
                  "calibration_verified": "标定核验声明", "quantitative": "定量声明",
                  "camera_model_is_estimate": "相机估计声明"}
        changes = [key for key in labels if previous.get(key) != report[key]]
        changed = [i for i, (old, new) in enumerate(zip(previous["stations"], report["stations"])) if old != new]
        totals = [key for key in ("summary", "coverage") if previous.get(key) != report[key]]
        report["reused_path"] = {"changed_conditions": changes, "changed_station_indices": changed,
                                 "changed_summaries": totals, "not_compared": ["input", "distance_trial"]}
        print("复走以各站 T 为准。未比对旧报告的输入路径、横扫参数和试算候选。")
        print("复用报告中的站位。"
              + ("条件有变化：" + "、".join(labels[k] for k in changes) if changes else "版本、几何、相机与阈值相同。"))
        print(f"逐站结果与原报告有 {len(changed)} 个站位不同。")
        if changed:
            indices = "、".join(map(str, changed[:12]))
            print(f"请按从 0 开始的站位序号核对：{indices}" + ("…（完整列表见 reused_path）" if len(changed) > 12 else ""))
        if totals:
            print("汇总或覆盖与原报告不同，请以本次投影为准，核对原始站位文件。")
    for line in vis.summarize_lines(report):
        print(line)
    if args.output:
        data = (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        _export(Path(args.output), data)
        print(f"报告已写入: {args.output}")
    return 0 if report["summary"]["status"] == vis.STATUS_OK else 1


def _cmd_validate(args: argparse.Namespace) -> int:
    package = SessionPackage.open(args.session)
    summary = package.summary()
    print(f"契约校验通过: {args.session}")
    print(f"  schema_version: {summary['schema_version']}")
    print(f"  会话 ID: {summary['session_id']}")
    print(f"  来源: {summary['provenance']}")
    recipe = package.session["recipe"].get("recipe_id", "旧清单未登记编号")
    calibration = repr(package.calibration_id) if package.calibration_id is not None else "未绑定"
    print(f"  配方: {recipe!r} / 标定: {calibration}")
    print(f"  device_config_hash: {package.device['device_config_hash']}")
    if summary.get("support_status") == "diagnostic":
        print("  支持状态: diagnostic（诊断原始数据）")
    print(f"  采集状态: {summary['capture_status']} / 传输状态: {summary['transfer_status']}")
    print(
        f"  补丁/尝试: {summary['patches']}/{summary['attempts']}"
        f"，帧合计 {summary['frames']}"
    )
    print(f"  清单文件: {summary['manifest_files']} 个，SHA-256 与大小全部一致")
    print("  仅核对包内记录。不能证明实物来源、画面质量或镜面定量资格。")
    if package.capture_status != "complete":
        print("  会话未完成，不能标定。请等待保存或找回同次完整记录。")
    elif package.provenance == "synthetic":
        print("  合成样本仅供回归，请勿将档案用于真机。")
    else:
        print("  请核对同一台设备与配置，按 H03 检查原帧的亮暗、混帧和稳定性。")
    print("  需要复核原帧时，请用电脑工作台导入此 ZIP，或运行 solve 生成诊断报告。")
    return 0


def _cmd_make_sample(args: argparse.Namespace) -> int:
    output = Path(args.output)
    write_sample_session(output)
    # 生成的包必须能被同一套契约校验通过
    SessionPackage.open(output)
    print(f"合成会话已生成并通过契约校验: {output}")
    return 0


def _cmd_simulate(args: argparse.Namespace) -> int:
    run = optics_cases.run_case(args.case)
    written = optics_cases.export_case(run, Path(args.output), protect_existing=True)
    verify = optics_cases.verify_case(run)
    print(f"合成案例已执行并导出: {args.case}")
    print(f"  输出目录: {args.output}")
    for path in written:
        print(f"  {path.name}")
    print(f"  活动像素: {run.forward_result.active_pixel_count}")
    print(f"  法线角误差(max): {verify['cross_validation']['max_normal_angle_error_rad']:.3e} rad")
    if verify["all_passed"]:
        print("  验收项: 全部通过")
        return 0
    failed = [check["name"] for check in verify["checks"] if not check["passed"]]
    print(f"  验收项未通过: {', '.join(failed)}", file=sys.stderr)
    return 1


def _calibration_commit() -> str | None:
    from mirror_core.runtime import provenance

    try:
        return provenance()[0]
    except ContractError:
        return None


def _geometry_sources(args: argparse.Namespace) -> dict[str, str]:
    from mirror_core import calibration as cal

    sources = {"camera_intrinsics": args.camera_intrinsics, "screen_extrinsics": args.screen_extrinsics}
    if args.geometry_dir is None:
        return {kind: path for kind, path in sources.items() if path is not None}
    if any(path is not None for path in sources.values()):
        raise ContractError("--geometry-dir 不能与 --camera-intrinsics / --screen-extrinsics 同时使用")
    if not args.geometry_dir:
        raise ContractError("--geometry-dir 不能为空，请指定几何原件目录")
    return {kind: str(Path(args.geometry_dir) / name) for kind, name in cal.GEOMETRY_FILES.items()}


def _read_geometry(sources: dict[str, str], directory: str | None) -> dict[str, bytes]:
    from mirror_core import calibration as cal

    if directory:
        missing = [p for p in sources.values() if not Path(p).is_file()]
        if missing:
            raise ContractError(f"--geometry-dir {directory}: 缺少几何工具输出 {missing}")
    return {kind: cal.read_geometry_file(path) for kind, path in sources.items()}


def _cmd_calibrate(args: argparse.Namespace) -> int:
    from mirror_core import calibration as cal

    sources = _geometry_sources(args)
    _check_output_paths((args.session, args.measurement, *sources.values()), (args.output, args.report))
    geometry = _read_geometry(sources, args.geometry_dir)
    package = SessionPackage.open(args.session)
    device_hash = package.device["device_config_hash"]
    roi = cal.parse_roi_cli(args.roi) if args.roi else None
    if args.report is not None:
        from mirror_core import calibration_report
        from mirror_core.calibration_output import publish_pair

        measurement = calibration_report.load_measurement(args.measurement)
        index, files, data = calibration_report.prepare(
            package, measurement, geometry, roi_override=roi, code_commit=_calibration_commit(),
            report_path=args.report, archive_path=args.output,
        )
        output, lines = publish_pair(args.output, args.report, index, files, data, device_config_hash=device_hash)
    else:
        measurement = cal.load_json_document(args.measurement, f"--measurement {args.measurement}")
        index, files = cal.build_profile(package, measurement, geometry, roi_override=roi)
        output, lines = cal.write_profile_with_summary(args.output, index, files, device_config_hash=device_hash)
    print(f"标定档已生成并通过回读校验: {output}")
    print(f"  源会话: {args.session}（{package.provenance}）")
    for line in lines:
        print(f"  {line}")
    if args.report is not None:
        print(f"  随附报告已核对: {args.report}")
    if args.require_geometry and index["applicable_conditions"]["missing_kinds"]:
        print(
            f"--require-geometry: 缺几何条目 {index['applicable_conditions']['missing_kinds']}，标定档不完整（退出码 1）",
            file=sys.stderr,
        )
        return 1
    return 0


def _cmd_check_calibration(args: argparse.Namespace) -> int:
    from mirror_core import calibration as cal
    from mirror_core.contracts import check_sha256

    replay = args.session is not None
    if replay != (args.measurement is not None) or (replay and args.report is None):
        raise ContractError("复算须同时指定 --report、--session 和 --measurement")
    sources = _geometry_sources(args)
    if sources and not replay:
        raise ContractError("几何原件仅用于复算，请同时指定 --report、--session 和 --measurement")
    device_hash = args.device_config_hash
    if device_hash is not None:
        device_hash = check_sha256(device_hash, "--device-config-hash", "")
    profile = cal.open_profile(args.profile, device_config_hash=device_hash)
    lines = []
    if args.report is not None:
        from mirror_core import calibration_report

        lines = calibration_report.verify(
            profile, args.report, current_commit=_calibration_commit(),
            package=SessionPackage.open(args.session) if replay else None,
            measurement=calibration_report.load_measurement(args.measurement) if replay else None,
            geometry=_read_geometry(sources, args.geometry_dir) if sources else None,
        )
    lines.extend(cal.summarize(profile, replayed=replay))
    print(f"标定档校验通过: {args.profile}")
    for line in lines:
        print(f"  {line}")
    if any(status == "validated" for status in profile["statuses"].values()):
        print("  注意: 含 validated 条目；资格须由 PR-12 独立验证授予，本命令只核对结构")
    return 0


def _export(path, data):
    import tempfile

    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _cmd_solve(args):
    from mirror_core.capture_report import guidance
    from mirror_core.jobs import Jobs, report_zip
    import json

    output = Path(args.output)
    jobs = Jobs(output)
    ident = jobs.submit(Path(args.session).read_bytes(), args.eye, args.target)
    jobs.process(ident)
    job = next(item for item in jobs.list() if item["job_id"] == ident)
    if job["status"] != "succeeded":
        raise ContractError(job["error"] or job["status"])
    folder = output / ident
    folder.mkdir(exist_ok=True)
    report = jobs.report(ident)
    _export(folder / "job.json", json.dumps(job, ensure_ascii=False, indent=2).encode())
    _export(folder / "report.zip", report_zip(report))
    if report["status"] == "synthetic":
        _export(folder / "result.json", jobs.read(ident, "result"))
    print(report.get("reason", "模拟回放完成"), folder)
    if "capture_review" in report:
        for line in guidance(report):
            print(f"  {line}")
        if report["source"]["frames"]:
            archive = getattr(__spec__.loader, "archive", None)
            command = f'python "{archive}"' if archive else "python -m mirror_cli"
            print(f'  查看原帧请用 {command} workbench --directory "{output}"，选择任务 {ident}。')
    return 0


def _cmd_workbench(args):
    from .workbench import serve
    if args.host != "127.0.0.1" or not 1 <= args.port <= 65535:
        raise ContractError("工作台仅支持 127.0.0.1 和有效端口")
    serve(args.port, args.directory)
    return 0


def _cmd_experiment(args):
    from mirror_core.canonical import canonical_json_bytes
    import json

    passed = True
    if args.mode == "station":
        from mirror_core.jobs import example
        payload = example(args.case)
    elif args.mode == "fusion":
        from mirror_core.fusion import simulate_fusion
        payload = canonical_json_bytes(simulate_fusion(args.case))
    else:
        from mirror_core.regression import run_regression
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8")) if args.manifest else None
        report = run_regression(manifest)
        payload = canonical_json_bytes(report)
        passed = report["all_passed"]
    with Path(args.output).open("xb") as stream:
        stream.write(payload)
    return int(not passed)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mirror_cli",
        description="镜面检测：会话校验、求解与工作台命令行（接口约定见实施方案 §14）；PR-05 提供 template / register / check / visibility，PR-06 提供 calibrate / check-calibration",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_validate = sub.add_parser("validate", help="校验一个会话 ZIP 是否符合数据契约")
    p_validate.add_argument("session", help="会话包路径（ZIP）")
    p_validate.set_defaults(func=_cmd_validate)

    p_sample = sub.add_parser("make-sample", help="生成明确标注为合成的范例会话 ZIP")
    p_sample.add_argument("--output", required=True, help="输出 ZIP 路径")
    p_sample.set_defaults(func=_cmd_make_sample)

    p_simulate = sub.add_parser(
        "simulate",
        help="执行标准合成案例:正向仿真 + 回放求解并导出中间量(PR-02)",
    )
    p_simulate.add_argument(
        "--case",
        required=True,
        help=f"案例名(可用:{', '.join(sorted(optics_cases.CASES))})",
    )
    p_simulate.add_argument(
        "--output", required=True, help="输出目录(写入 case/forward/replay/verify 四个 JSON)"
    )
    p_simulate.set_defaults(func=_cmd_simulate)

    p_template = sub.add_parser("template", help="生成可打印的条带模板与离线测量表单（A4/A3）")
    p_template.add_argument("--preset", default="bench_A", choices=sorted(targets_presets()), help="bench_A 台架双短条（默认）或 channel_B 固定双长条")
    p_template.add_argument("--output", required=True, help="本批专用目录，已有不同或残缺套件时请换目录")
    p_template.add_argument("--page-size", choices=["A4", "A3"], help="覆盖预设纸张")
    p_template.add_argument("--tags-per-strip", type=int, help="覆盖每条标记数")
    p_template.add_argument("--family", help="内置标记族 sofast16h5 / sofast16h4")
    p_template.add_argument("--codes-file", help="外部码表 JSON（OpenCV bytesList 等行主序位图）")
    p_template.add_argument("--no-svg", action="store_true", help="不生成单页 SVG，仍保留 PDF、模板、打印引用与离线测量表单")
    p_template.set_defaults(func=_cmd_template)

    p_register = sub.add_parser("register", help="将打印模板与测量表登记为版本化的布局文件")
    p_register.add_argument("--template", required=True, help="template.json 路径")
    p_register.add_argument("--measurement", required=True, help="已复核的 measurement.json，支持手写高级记录，草稿请回到原表单打开")
    p_register.add_argument("--output", required=True, help="布局登记目录（写 <layout_name>--<installation_id>.json 与 index.json；不覆盖历史）")
    p_register.set_defaults(func=_cmd_layout_register)

    p_layout_check = sub.add_parser("check", help="重开布局，核对编号、现有几何与假定项")
    p_layout_check.add_argument("layout", help="layout.json 路径")
    p_layout_check.set_defaults(func=_cmd_layout_check)

    p_vis = sub.add_parser("visibility", help="检查整个扫描路径的视野与标记像素（PR-05；估计相机模型仅作诊断）")
    p_vis.add_argument("--layout", required=True, help="layout.json 或 template.json（标称几何）")
    p_vis.add_argument("--camera", required=True, help="相机模型 JSON（px、fx/fy 或 hfov、source）")
    p_vis.add_argument("--path", help="站位 JSON 或本命令生成的报告（复用站位和可配置阈值，重新投影）")
    p_vis.add_argument("--x-min", type=float, default=-0.2)
    p_vis.add_argument("--x-max", type=float, default=0.2)
    p_vis.add_argument("--x-step", type=float, default=0.1)
    p_vis.add_argument("--y", type=float, default=0.0, help="横向扫描的高度（站位坐标系，米）")
    p_vis.add_argument("--distance", type=float, default=0.6, help="横扫站位在所选坐标系内的 z（米），默认 L 系")
    p_vis.add_argument("--frame", choices=["L", "M"], default="L", help="--path 缺省时站位所用坐标系")
    p_vis.add_argument("--min-tag-px", type=float, default=None)
    p_vis.add_argument("--min-foreshortening", type=float, default=None)
    p_vis.add_argument("--output", help="写入 JSON 报告")
    p_vis.set_defaults(func=_cmd_visibility)

    p_check_cal = sub.add_parser("check-calibration", help="核对平铺标定 ZIP（index.json + 条目；可校验 device_config_hash 绑定）")
    p_check_cal.add_argument("profile", help="标定 ZIP 路径（calibrate 产物或安卓导入包）")
    p_check_cal.add_argument("--device-config-hash", help="要求标定档绑定的 device_config_hash（64 位十六进制）")
    p_check_cal.add_argument("--report", help="只读核对与标定 ZIP 同批的 JSON 报告，默认不重读原件")
    p_check_cal.add_argument("--session", help="与 --report 和 --measurement 一同指定原会话 ZIP 以复算，可另提供几何原件")
    p_check_cal.add_argument("--measurement", help="与 --report 和 --session 一同指定原测量记录 JSON 以复算")
    p_check_cal.set_defaults(func=_cmd_check_calibration)

    p_calibrate = sub.add_parser("calibrate", help="由会话 ZIP + 实测记录生成可导入安卓的标定 ZIP（PR-06 / H05）")
    p_calibrate.add_argument("session", help="已校验的诊断或合成会话 ZIP")
    p_calibrate.add_argument("--measurement", required=True, help="H05 实测记录 JSON（provenance/calibration_id/operator/screen 实测尺寸）")
    p_calibrate.add_argument("--output", required=True, help="输出标定 ZIP 路径（平铺 index.json + 条目）")
    p_calibrate.add_argument("--roi", help="有界像素 ROI X0,Y0,X1,Y1（覆盖实测记录 roi_px；缺省帧中央 1/2）")
    for command in (p_calibrate, p_check_cal):
        command.add_argument("--geometry-dir", help="几何工具输出目录（读取 camera_intrinsics.json 与 screen_extrinsics.json）")
        command.add_argument("--camera-intrinsics", help="显式指定 camera_intrinsics.json（kind=camera_intrinsics）")
        command.add_argument("--screen-extrinsics", help="显式指定 screen_extrinsics.json（kind=screen_extrinsics，几何工具输出）")
    p_calibrate.add_argument("--report", help="成对写出可复算的 JSON 报告与 ZIP，已有不同文件时请换用新路径")
    p_calibrate.add_argument("--require-geometry", action="store_true", help="缺几何条目时退出码 1（仍写出 ZIP）")
    p_calibrate.set_defaults(func=_cmd_calibrate)

    p_solve = sub.add_parser("solve", help="回放模拟单站 ZIP 或检查设备会话 ZIP")
    p_solve.add_argument("session", help="会话包路径（ZIP）")
    p_solve.add_argument("--output", required=True, help="结果目录")
    p_solve.add_argument("--eye", type=float, default=1.0, help="眼点距离（米）")
    p_solve.add_argument("--target", type=float, default=1.0, help="目标距离（米）")
    p_solve.set_defaults(func=_cmd_solve)

    p_workbench = sub.add_parser("workbench", help="启动本地工作台（PR-08 交付）")
    p_workbench.add_argument("--host", default="127.0.0.1")
    p_workbench.add_argument("--port", type=int, default=8765)
    p_workbench.add_argument("--directory", default=str(Path.home() / "MirrorChecker"))
    p_workbench.set_defaults(func=_cmd_workbench)

    for mode, help_text in (("station", "创建模拟相移 ZIP"), ("fusion", "多站分块融合模拟"),
                            ("regression", "合成与设备回归清单")):
        command = sub.add_parser(mode, help=help_text)
        command.add_argument("--output", required=True)
        if mode == "regression":
            command.add_argument("--manifest")
        else:
            command.add_argument("--case", choices=optics_cases.CASES, required=True)
        command.set_defaults(func=_cmd_experiment, mode=mode)

    return parser


def main(argv: list[str] | None = None) -> int:
    # 输出统一 UTF-8：Windows 非 UTF-8 控制台（如 cp1252/cp936）下，
    # 中文消息会触发 UnicodeEncodeError 或被 backslashreplace 转义。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):  # pragma: no cover - 非常规流
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ValueError as exc:
        print(f"契约校验失败: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"无法读取输入: {exc}", file=sys.stderr)
        return 1


def targets_presets() -> tuple[str, ...]:
    from mirror_core.targets import PRESETS

    return tuple(sorted(PRESETS))


if __name__ == "__main__":
    sys.exit(main())
