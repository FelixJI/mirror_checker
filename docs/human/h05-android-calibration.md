# H05 安卓标定采集与档案下发操作指南

> 适用：包含 PR-06 入口（`android/app` 的「标定采集与档案」屏）的诊断应用。
> 对应实施方案 §10.3 PR-06 与 §11 H05。应用只负责**采集、档案离线导入、配置匹配与绑定**；
> 内参、畸变、屏幕物理映射、外参与时序解算在电脑端完成，设备资格由 PR-12 实测流程决定。
> 安卓侧不生成档案、不另造任何哈希（目录名只用受限 `calibration_id`），也没有删除档案的功能。

## 1. 准备

1. 安装含 PR-06 的诊断 APK（与 H03 同一 artifact 来源），授予相机权限。
2. 支架固定平板，使前摄看到镜中的屏幕反射；退出分屏，保持应用前台。
3. 记录平板型号、系统版本、日期与操作者（应用内「操作者」字段会写入 `experiment.json`）。
4. 准备直尺或卡尺，用于量取屏幕**显示区**的宽、高（mm）。
5. 相机标定直接拍摄已测尺寸的标定板。屏幕映射用可信参考镜反射屏幕编码点。分别准备拟合姿态和独立留出姿态。
   配方可复算屏幕点像素中心。完整采集与计量要求见 [H05 几何标定与独立留出检查](h05-geometry.md)。

## 2. 标定配方（本屏采集一律 17 帧；H03 诊断屏仍为 5 帧）

本屏采集使用不可变的标定配方 `recipe_id=calibration-illumination`（`recipe.schema` 1.0 字段不变，兼容既有会话契约）：

| 顺序 | 图案 | 说明 |
| --- | --- | --- |
| 0–1 | `cal_black`、`cal_white` | 黑/白帧 |
| 2–10 | `cal_gray26 … cal_gray230` | 9 级均匀灰（26、51、77、102、128、153、179、204、230），两端硬编码，避免舍入差异 |
| 11–14 | `cal_mask_b0 … cal_mask_b3` | 编码点：`kind=mask`，`mask.code_bit=j`，点亮码字第 j 位为 1 的点 |
| 15–16 | `cal_fringe_h8`（0°）、`cal_fringe_v8`（90°） | 8 周期低频条纹 |

- **屏幕点↔像素中心可复核**：`recipe.json.screen_points` 公布 10 个点的归一化坐标 `(u, v)` 与 4 位码字，
  以及像素规则 `px = floor(u × surface_width_px)`、`py = floor(v × surface_height_px)`；
  像素中心 `((px + 0.5)/W, (py + 0.5)/H)`；点半径 `r = max(4, round(0.012 × min(W, H)))`。
  采集时实际 Surface 尺寸下的像素中心写入 `attempt.json` 的 `displayed_screen_points`
  （含 `surface_width_px/height_px`、`dot_radius_px`、每点 `px/py/u/v/code`）。
  电脑端只凭 `device.json` 的 Surface 尺寸与配方规则即可复算并对照；点表空间不对称，码字唯一（重量 2–3），
  点 ↔ 码字 ↔ 像素中心一一对应，镜像/旋转后仍可按点亮序列唯一还原。没有实物板也可用模拟成像验证。
- **固定曝光与自动曝光限制**：相机支持手动曝光时按 10 ms / ISO 100（以范围夹紧）固定曝光，
  `recipe.json.camera.ae_locked=true`，灰阶响应可用于 PC 估计；不支持的相机只能自动曝光
  （`ae_locked=false`，`exposure_time_ns` 逐帧记录），灰阶仅作参考，由 PC 按逐帧曝光核对；
  编码点与条纹不受影响。采集按钮下方会显示本机属于哪一种。
- 安卓不解析板角点、不生成几何量；相关实测在电脑端完成。

## 3. 第一轮：取得配置指纹并生成档案

1. 应用 →「标定采集与档案」。选择本组采集用途，填写姿态和轮次。不选用任何档案，点前摄按钮「不绑定档案 · 开始采集」。
   完成后在「本地采集记录」找到**标定采集**，本组应显示「未绑定档案」和 12 位配置指纹。
   记录会话编号与尝试编号。同一列表也会出现 5 帧的诊断采集，绑定状态不能用来区分配方。
2. 点该组的「导出 ZIP」。电脑根目录运行 `python -m mirror_cli validate <zip>`，
   核对会话 ID 与所选编号相同、1 次尝试、17 帧。若配方未知，先检查包内 `recipe.json`，
   不凭时间或导出文件名判断。若系统选择器返回后要求重选，忽略本次 ZIP，刷新并核对配方、会话和尝试编号。遇到异常记录时按 [H03 找回和重试](h03-diagnostic-apk.md#找不到记录或导出中断时) 操作。
3. 把 ZIP 交给软件实施者在电脑端解算。电脑端按包内 `device.json` 的 `device_config_hash`
   生成 `provenance=device`、`status=preliminary` 的档案 ZIP（根目录 `index.json` + 条目文件，
   复用 `calibration-index` 1.0 契约）。具体命令以电脑端说明为准（如 `docs/human/h05-pc-calibration.md`）。

## 4. 导入档案与配置匹配（人工证据：导入结果截图）

1. 把档案 ZIP 复制到平板，应用 →「导入档案 ZIP」→ 在系统文件选择器选中。
2. 成功时列表显示 `calibration_id`、条目摘要（如 `camera_intrinsics:preliminary`）与配置指纹，
   当最近一次历史会话明确且配置可读时，显示对照的会话号和「历史配置匹配」或「历史配置不匹配」。
   若有异常记录、最新时间相同或配置不可读，按会话编号查看各组的配置和匹配档案，开始采集时重新核对。
   选择前先对照标定来源会话、记录人和创建时间。标定来源与将要使用它的采集会话可以不同。
   按实际条目查看缺项。缺相机内参或屏幕外参时先找回几何记录，仍可保留诊断档。
   显示来源未核对的旧档请带回电脑，与原始测量和会话一同确认。条目齐全也不能证明精度。
   档案卡片还显示以下两类证据。
   - **观测条件**（`applicable_conditions.observed_camera`，电脑端按源会话逐帧 `CaptureResult` 得出）：
     `focus_distance_diopters`、`distortion_correction_mode`、`crop_region_px` 三项，
     `status=fixed` 表示固定条件并显示取值；`status=diagnostic_review`（`value=null`）表示待复核，
     显示原因并提示「待复核，不得视为已匹配」；旧档案没有该字段则提示「未记录观测条件」。
   - **源设备标识**（`applicable_conditions.source_device`，电脑端复制源会话 `device.json` 的设备元数据）：
     实际导出的只有 `device_id`（由固件指纹派生，系统更新后会改变）、`model`、`android.version_release/sdk_int`；
     若档案带有 `build_fingerprint` 也一并核对。
3. 预期拒绝并保留提示截图的情形（已有档案不受影响）：
   - 合成档案（`provenance=synthetic`）——不能套到真机；`status=validated`——设备资格不能由导入自动授予；
   - 包内缺 `index.json`、含未登记文件、目录条目或路径分隔、重名条目、超出大小/条目上限、不兼容的 `schema_version`；
   - 索引重复登记同一种 `kind` 或同一个条目文件，或把 `index.json` 登记成条目文件；
   - 条目体与索引的绑定字段（`kind/status/provenance/calibration_id/device_config_hash/schema_version`）不一致；
   - 电脑生成的三个分析条目在来源或记录人上冲突，缺项清单、屏幕尺度、灰阶取样或时序汇总与档内记录不符。若外参列出屏幕尺寸，须与映射实测在记录误差内相符。拟合的曝光须与全部参与灰阶统计的重复帧一致，其他图案可能缺少曝光记录。相机条件同时写着固定和缺失、默认取样区偏移、行跳变或截止比例矛盾、曝光先后不成立时，请先取回同一配置的原件核对。
     记录错误中标出的文件和字段，按[电脑端复核步骤](h05-pc-calibration.md#5-核对与导入)找回原件。
     已保存档案损坏时保留原目录，重新生成请用新编号。仅校验文件无需重采。
   - `observed_camera`/`source_device` 结构损坏（如 fixed 字段无值、待复核字段带值、列表与 fields 不一致）。
   完整性由既有会话清单负责；标定档不新增条目级或整包摘要（`items[]` 若带 `sha256` 仅忽略，不核对也不生成）。
4. 持久化：档案保存在 `profile-<calibration_id>` 目录（不生成新哈希）。同一 `calibration_id` 再次导入相同内容是幂等的；
   内容不同则拒绝、旧档原样保留——需要替换时由电脑端用**新的 `calibration_id`** 生成档案，应用没有删除按钮。
   导入中途强制停止应用后重新打开：旧档仍在，遗留的 `importing-*` 暂存目录被回收；
   已落盘但损坏的目录在列表中报告「无法读取」且不删除，其他档案不受影响。
5. 1.0 旧包（条目体无头部字段）仍可导入，按旧档案处理（见 §6 的「未记录」提示）。

## 5. 几何采集记录（实际操作入口，写入 `experiment.json`）

在「几何采集记录」区选择本组用途并填写轮次和姿态。在「设备设置」区填写实测尺寸，或将宽、高一并留空。
点开始采集后，应用给本组生成一条 `pose` 和一条 `setup` 记录，均带 UTC 时间。

| 控件 | 写入内容 | 说明 |
| --- | --- | --- |
| 操作者 | `operator` | 默认 `unknown` |
| 轮次标签 | `entries[].run_label` | 如 `cal-01`，便于与电脑端解算批次对应 |
| 用途：拟合集 / 留出集 | `entries[].purpose` = `fit` / `holdout` | 留出姿态必须单独成轮，不得混入拟合集 |
| 姿态说明 | `entries[].pose_label`、`note` | 如「正视居中」「右上倾斜约 15°」 |
| 屏幕显示区宽、高 | `entries[].screen_measured_mm = {present: true, width_mm, height_mm}` | 直尺量取显示区；软件不采用标称尺寸 |
| 宽、高都留空 | `entries[].screen_measured_mm = {present: false}` | 未实测时显式记录，进入误差分析 |

每组保存后，应用清空用途、轮次和姿态，保留操作者和屏幕尺寸。采集中止时保留当前表单，便于重试。
更换姿态后重新选择用途并填写轮次和姿态，再采集并单独导出。留出组只用于误差评估。

## 6. 绑定档案采集（人工证据：确认对话框截图 + 完整 ZIP + 回显截图）

1. 在档案列表点「选用」，采集按钮显示 `绑定 <calibration_id>`；再点一次可取消选用。
2. 点开始采集后，应用先弹出**「确认同一实物设备」**对话框：
   - 显示将绑定的档案、档案证据（源设备标识）与本机 `device_id`/型号/Android 版本；
   - 档案记录的 `device_id` 与本机一致（或档案未记录）时，「确认同一实物设备并开始」可用；
   - `device_id`、型号、系统版本或固件指纹不一致——按钮不可用并提示「不能套用」：系统更新或更换设备后
     固件派生的标识改变，必须回到 §3 重新解算，不得静默沿用；
   - 旧档案没有 `source_device`：明确提示「未记录源设备标识」，只能凭本次确认绑定，标注未经核验、仅诊断。
   `device_id` 由固件指纹派生，同型号同固件的两台设备标识相同，软件无法区分，因此必须由操作者实际确认；
   结果写入 `experiment.json` 的 `calibration_binding` 条目（`same_device_confirmed`、`device_evidence` =
   `matched/absent/unusable`、`source_device_id`）。
3. 确认后开始采集。开始时核对 `device_config_hash`：
   - 不匹配：立即中止并提示两侧指纹（`标定/配置不匹配`），不写入任何帧，本地无残留目录；
   - 匹配：按 17 帧配方采集。
4. 采集完成后**逐帧核对档案的固定观测条件**（仅 `status=fixed` 的字段；焦点容差 0.02 D，裁切/畸变校正精确比较）：
   - 全部一致：绑定生效。`session.json` 的 `calibration.present=true`、`recipe.json` 的 `applicable_calibration_id`
     与 `attempt.json` 的 `calibration_id` 均指向该档案，`calibration/index.json` 与条目按原字节写入包内；
     回显「已绑定档案 … 固定条件一致」；
   - 任一帧不一致、缺少有效观测值或存在本版本无法识别的固定条件：**不套用**，本次按无档诊断采集保存（包内没有 `calibration/`，
     `present=false`），回显列出帧号与两侧取值并提示「请在相同条件下重新采集」；
   - 档案字段为 `diagnostic_review`：不核对、也不视为匹配，允许绑定但提示「待复核（未核验，仅诊断）」；
     旧档案没有 `observed_camera`：允许绑定并提示「未记录观测条件，仅诊断」。
   配置变化复核：更换前摄分辨率、旋转平板、调整窗口或系统栏后再次采集，确认被明确报告为不匹配；
   回到原配置后应恢复匹配。
5. 在电脑验证导出的 ZIP（命令同 §3）：输出应为 `diagnostic`、`complete`、1 次尝试、17 帧；
   绑定档案的会话列出标定条目且与导入包逐字节一致；未套用的会话没有标定条目。
   `recipe_hash` 与 `displayed_screen_points` 可用 `recipe.json` 公布的规则在电脑端复算对照。
   绑定档案的会话仍是 `diagnostic`，**不自动获得定量资格**。

## 7. 命名与提交

- 标定采集包：保留应用导出的文件名（`mirror-diagnostic-<id>.zip`）；
  轮次标签写入 `experiment.json`，不要手工改包内 JSON。
- 截图：`H05_<设备型号>_<calibration_id或none>_<fit或holdout>_<序号>.png`；另附确认对话框截图。
- 提交内容：拟合组与留出组 ZIP、导入与匹配回显截图、拒绝情形截图、尺寸记录。

## 8. 提交与判定

- 通过：同一配置下档案可离线导入并匹配；同一实物设备经确认后绑定采集的包在电脑端校验通过且标定条目逐字节一致；
  固定观测条件不一致时明确不套用；配置或设备变化被明确报告；留出姿态有独立轮次记录。
- 未通过：保留提示与包，记录设备型号、配置指纹两侧取值、设备证据提示和操作步骤，交回软件侧。
- 开发期跨端命令证据（纯 Kotlin 模块生成安卓标定会话后，在仓库根目录实跑；仓库不保存 PC 中间产物 ZIP）：
  - `python -m mirror_cli validate <安卓标定会话.zip>` → `契约校验通过`，`diagnostic`、`complete`、1 次尝试、17 帧、清单 22 个；
  - 用 Python 按 `recipe.json.screen_points` 公布规则（`px=floor(u×W)`、像素中心、`r=max(4, round(0.012×min(W,H)))`）
    独立复算 `attempt.json.displayed_screen_points` 与 `recipe_hash`（排序键、紧凑分隔符的规范 JSON SHA-256）→ 全部一致；
  - `python -m mirror_cli make-sample` + `calibrate` 的合成产物形状（synthetic、18 帧、`observed_camera` 三项待复核、
    当时未写入 `source_device`）已在 Kotlin 测试中复现：合成来源被拒绝，`observed_camera` 结构可解析。
- 本次交付无法在本机定案、需实机确认的项：
  1. 本机没有 Android SDK，`:app` 未编译、未实机运行；界面、对话框与 SAF 文件选择器行为待 H05 实测。
  2. 电脑端写入源会话已有的 `applicable_conditions.source_device` 字段，真机档案按标识核对。旧档案若缺该字段，
     可凭操作者确认绑定，应用回显未经核验。
  3. 电脑端样例产物的相机未上报焦点/畸变校正/裁切，`observed_camera` 三项均为待复核；
     固定条件「一致→绑定 / 不一致→不套用」的分支已在纯 Kotlin 测试中按 PC 真实输出形状覆盖，待实机复核。
  4. 应用内只记录姿态用途、留出集与实测尺寸，不伪造标定板角点，也不生成任何几何量；
     角点提取与解算结果由电脑端给出。
  5. 配置匹配以开始采集时的全屏配置为准。列表展示已保存时的配置，不能证明此刻相机、屏幕或焦点相同。
