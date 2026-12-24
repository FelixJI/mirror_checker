"""会话检查的操作提示。工作台、命令行和离线报告共用同一份证据和判断边界。"""

from .capture_review import inspect_capture


_ACTIONS = {
    "wait": (
        "等待本次采集保存",
        "这份记录仍在采集。先确认平板上的保存状态，完成后再导出整组，不要用中间副本标定。",
    ),
    "recover": (
        "采集中止，先找回原组",
        "保留现有记录。先找同一次采集的完整副本。若没有，排除中断原因后新建尝试，整组重采，不拼帧。",
    ),
    "check_export": (
        "亮度登记与原帧不符",
        "先核对会话和导出程序，从同一完整记录重新导出并传输。保留两份副本，不改登记或替换单帧。",
    ),
    "check_transfer": (
        "先确认本次传输已结束",
        "包内仍登记为传输中。先核对原组和传输结果，必要时从同一组重新导出并传输，再复核画面。",
    ),
    "retake": (
        "黑白图案下收到了相同画面",
        "先核对图案顺序、遮挡、反射位置和曝光，再找同次完整副本。确认原组也没有变化时，排查后为受影响的尝试整组重采。",
    ),
    "review": (
        "请核对原帧和图案顺序",
        "切换查看各次尝试，核对亮暗是否与图案相符。留意条带、混帧和移动。发现疑点时先核对曝光、等待时间和原组。",
    ),
}


def _evidence(review: dict, rows: list[dict]) -> list[str]:
    def at(point, field):
        return next(row for row in rows if row["attempt_index"] == point["attempt_index"]
                    and row["frame_index"] == point[field])

    lines = []
    if not review["frames"]:
        return ["没有可复核的原帧。不能判断黑白变化、曝光或时钟。"]
    if not review["pairs"]:
        lines.append("没有可唯一配对的黑白帧。请按配方逐帧复核，不能判断黑白变化。")
    else:
        p = review["first_unchanged_pair"] or review["first_pair"]
        black, white = at(p, "black_frame_index"), at(p, "white_frame_index")
        relation = "逐像素相同" if p["unchanged"] else "内容不同"
        lines.append(
            f"同一次尝试、同一轮图案内共 {review['pairs']} 对黑白帧，逐像素相同 {review['unchanged_pairs']} 对。"
            f"{black['patch_id']} / {black['attempt_id']}，第 {p['attempt_index'] + 1} 次尝试第 {p['cycle_index'] + 1} 轮，"
            f"黑帧 #{p['black_frame_index']} {black['pattern_id']} 和白帧 #{p['white_frame_index']} {white['pattern_id']} {relation}"
            f"（平均 Y 分别为 {p['black_mean_y']:.2f}、{p['white_mean_y']:.2f}，帧号从 0 起）。"
        )
    if lower := review["first_lower_white_pair"]:
        black = at(lower, "black_frame_index")
        lines.append(
            f"有 {review['lower_white_pairs']} 对白帧均值低于黑帧。首处在 {black['patch_id']} / {black['attempt_id']}，"
            f"第 {lower['attempt_index'] + 1} 次尝试第 {lower['cycle_index'] + 1} 轮，"
            f"黑帧 #{lower['black_frame_index']} 和白帧 #{lower['white_frame_index']}。"
            "请复核图案顺序和实际曝光，不能由均值推定图案颠倒或需要重采。"
        )
    if issue := review["first_conflict"]:
        row = at(issue, "frame_index")
        lines.append(
            f"亮度登记冲突 {review['conflict_frames']} 帧。首处在第 {issue['attempt_index'] + 1} 次尝试"
            f"的帧 #{issue['frame_index']}（{row['patch_id']} / {row['attempt_id']} · {row['pattern_id']}），"
            f"字段为 {', '.join(issue['conflicts'])}。请对照原包。"
        )
    lines.append(
        f"逐帧累计 Y=0 共 {review['y_zero_pixels']} 像素，Y=255 共 {review['y_full_scale_pixels']} 像素。"
        "端点计数和均值不能单独判定曝光或剪切。"
    )
    lines.append(
        f"实际曝光未记录 {review['missing_exposure_frames']} 帧，时钟来源未知 {review['unknown_clock_frames']} 帧，"
        f"混用时钟 {review['mixed_clock_attempts']} 次尝试。时间有序不证明显示和曝光同步。"
    )
    return lines


def capture_report(package, read_frame) -> tuple[dict, list[dict]]:
    review, rows = inspect_capture(package, read_frame)
    title, step = _ACTIONS[review["action"]]
    review.update(title=title, next_step=step, evidence=_evidence(review, rows),
                  limits="仅复核包内 raw8 亮度字节。画面有变化不代表采集合格，不能判断镜面成像或定量资格。")
    return review, rows


def guidance(report: dict) -> list[str]:
    """用于文本和静态 HTML。调用方已按原包核对本次报告。"""
    review = report["capture_review"]
    source = report["source"]
    origin = "合成会话，仅供回归" if source["provenance"] == "synthetic" else "设备来源记录，仍须核对实物"
    recipe = repr(source["recipe_id"]) if source["recipe_id"] is not None else "旧清单未登记编号"
    layout = repr(source["layout_id"]) if source["layout_id"] is not None else "未绑定"
    bound = repr(source["calibration_id"]) if source["calibration_id"] is not None else "未绑定"
    return [
        review["title"], review["next_step"],
        f"{origin} · {source['capture_status']} / {source['transfer_status']} · {review['attempts']} 次尝试 · {review['frames']} 帧 · {review['version']}",
        f"会话 {source['session_id']!r} · 配方 {recipe} · 标定 {bound}",
        f"设备记录 {source['device_id']!r} · 布局 {layout}。编号相同不能证明是同一实物或同一安装状态。",
        *review["evidence"], review["limits"],
    ]
