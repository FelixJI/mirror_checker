# H05 电脑端标定档生成指南（PR-06）

> 适用：把一台平板的**诊断采集**（H03/H04 得到的会话 ZIP）与人工实测记录，在电脑上生成一个
> 可供安卓导入的**标定档 ZIP**。对应实施方案 §10.3 PR-06 与 §11 H05。
> 本流程产出的所有条目只有 `synthetic`（合成会话）或 `preliminary`（真机会话）两种状态，
> **不授予设备定量检测资格**；`validated` 必须走 PR-12 的独立验证流程。

## 0. 本流程能给出什么、不能给出什么

| 条目 | 来源 | 能给出 | 不能给出（会明示为缺失或 unknown） |
| --- | --- | --- | --- |
| `screen_mapping.json` | 实测有效发光尺寸 + device.json 的 Surface 像素 | 像素→米比例、每像素不确定度、遮挡区（米） | 未实测尺寸则**拒绝生成** |
| `gray_response.json` | 黑/白/灰 solid 帧的有界像素 ROI | 各灰阶均值、端点、对比度、截止比例及逐行跳变。至少 6 级含黑白端点，亮度和曝光条件固定时拟合 γ | 自动模式、证据缺失或实际曝光/ISO 漂移时仅输出诊断统计 |
| `display_exposure_timing.json` | 帧元数据（曝光、时间戳源、回调等待） | 实际曝光时间、回调域等待是否满足配方 | **不证明曝光落在稳定显示窗口**（记 `unknown`） |
| `camera_intrinsics.json` / `screen_extrinsics.json` | 几何工具 `python -m mirror_core.calibration_geometry` | 原样转发，含逐姿态 fit/holdout 视图与独立距离核对 | 本工具不生成几何条目；缺则明示 |

绑定关系只使用会话 `device.json` 既有的 `device_config_hash`，不另造哈希；标定档只对同一
`device_config_hash` 的配置有效，旋转/分屏/窗口尺寸变化都会使其失效。`device_config_hash`
**不覆盖**采集时的焦点、裁切与畸变校正状态——这三项由索引 `applicable_conditions.observed_camera`
按帧记录（见 §2.5）。索引 `applicable_conditions.source_device` 复制原包的 `device_id`、型号和可用的 Android 版本、SDK 及固件标识。固件相同的多台平板可能具有相同标识，导入前须由操作者确认同一台实物设备。旧档缺设备或相机条件时会明示。即使是同一台平板，系统、亮度、实际曝光或几何条件变化也须复核。

## 1. 准备

1. 电脑安装 Python 3.11+（仅标准库即可运行；运行测试套件需 `jsonschema`）。
2. 取得已通过契约校验的诊断会话 ZIP（H03 §4），会话及每次 attempt 均须为 `complete`。同一 attempt 中，每帧须引用独立原始文件，传感器时间戳须按帧序严格递增。先在仓库根目录执行：

   ```powershell
   $env:PYTHONPATH='python'
   python -m mirror_cli validate path\to\session.zip
   ```

   看到 `契约校验通过` 后，记下会话 ID、来源、配方、绑定档案与 `device_config_hash`。与平板上的记录核对。首次标定可以显示「未绑定」。配置相符仍需确认是同一台实物设备，并按 [H03](h03-diagnostic-apk.md) 复核原帧。合成样本仅用于回归。
3. 准备测量工具：钢直尺或游标卡尺（分辨力 0.5 mm 或更好），记录工具名称、分辨力与误差估计。

## 2. 人工实测（人工证据：measurement.json）

### 2.1 实测有效发光尺寸

1. 平板保持采集时的显示方向与全屏状态，用尺具实测**有效发光矩形**（点亮区域，不含边框）
   的宽与高，单位米。
2. 同一尺寸测 3 次取平均；误差估计按尺具分辨力与读数偏差给出（例：钢直尺 0.5 mm 分辨力
   取 1 mm 误差估计）。
3. 若 `device.json` 已记录有效发光尺寸，实测值必须与其在误差估计内一致，否则工具报
   「配置冲突」——说明测量对象或配置与采集时不同，需重新核对。

### 2.2 选择像素 ROI

1. 从会话中导出一张 `diag_gray` 帧（或用 H03 的观察照片定位），选一块**平整、无遮挡、
   无开孔/圆角、亮度均匀**的矩形区域，记录像素坐标 `[x0,x1)×[y0,y1)`（半开区间）。
2. ROI 每边至少 8 像素；不指定时工具默认取帧中央 1/2×1/2，并在条目中明示「操作者未指定」。

### 2.3 时序时钟域（可选）

帧元数据里的 `surface_buffer_post_elapsed_realtime_ns` / `request_submit_elapsed_realtime_ns`
属于应用回调时钟域（elapsedRealtimeNanos），`sensor_timestamp_ns` 属于传感器时间戳源
（REALTIME/UNKNOWN）。**没有实测依据时保持 `clock_domain_relation_verified: false`**；
操作者确认并记录核对方法后，可对时间戳源为 Android `REALTIME` 的帧比较请求提交与曝光先后，两者共用 elapsedRealtimeNanos 基准。缺少 Surface post 时仍可比较提交与曝光，回调等待时长则记为未知。`UNKNOWN` 帧无法作跨域比较。只要观察到一次曝光早于提交，全序列判据即为 false；其余帧证据不足时，部分帧满足判据只能得出未知。

黑白序列可在 `gray_response.points[].frames[]` 中按 attempt 和 frame_index 定位原帧。逐帧的 `row_mean_range_y`、`max_adjacent_row_jump_y`、`max_jump_row_px` 记录 ROI 内行均值极差、最大相邻行跳变及跳变后首行的原图行号。照明不均也可造成跳变；统计仅覆盖该 ROI 与已采帧，曝光窗口内是否稳定保持 `unknown`。

### 2.4 measurement.json 模板

```json
{
  "schema_version": "1.0.0",
  "provenance": "device",
  "calibration_id": "cal-tablet01-20261201-01",
  "operator": "张三",
  "notes": "钢直尺三次平均；ROI 避开右下圆角",
  "roi_px": {"x0": 400, "y0": 300, "x1": 880, "y1": 780},
  "screen": {
    "effective_luminous": {
      "width_m":  {"measured": {"value": 0.2160, "tool": "钢直尺", "resolution_m": 0.0005, "error_estimate_m": 0.001}},
      "height_m": {"measured": {"value": 0.1360, "tool": "钢直尺", "resolution_m": 0.0005, "error_estimate_m": 0.001}}
    },
    "rotation_at_measurement_deg": 0
  },
  "timing": {"clock_domain_relation_verified": false}
}
```

字段说明：

- `provenance`：必须与会话一致。合成会话（`make-sample` 产物）只能配 `synthetic`，
  真机会话只能配 `device`；混用会被拒绝（合成包与真实来源隔离）。
- `calibration_id`：受限标识符（字母数字开头，其后字母数字/下划线/连字符，≤41 位）。
- `roi_px`、`rotation_at_measurement_deg`、`timing` 可省略；`created_utc` 可省略（默认当前 UTC），
  测试复现时可固定。
- 测量值一律写成 `{"measured": {...}}`，`tool` 与 `error_estimate_m` 必填。

### 2.5 相机实际状态（同焦/裁切/几何处理约束，自动记录）

实施方案 §5.2 要求标定档绑定采集配置与有效条件，焦点、裁切、分辨率或几何处理改变后须重新验证。
安卓采集端把每帧的 CaptureResult 子集写入 `attempt.json` 的 `frames[*].capture_result`，其中
`focus_distance_diopters`（LENS_FOCUS_DISTANCE）、`distortion_correction_mode`（DISTORTION_CORRECTION_MODE）、
`crop_region_px`（SCALER_CROP_REGION，`{left, top, width, height}`）是采集时的**实际值**，
不在 `device_config_hash` 的覆盖范围内。生成工具逐帧核对这三个字段，并写入
`index.applicable_conditions.observed_camera`：

- **全部帧都有且完全一致** → `status: fixed`，记录该固定值（原样，不做单位换算或枚举映射）；
- **任一帧缺失** 或 **帧间不一致** → `status: diagnostic_review`、`value: null`，附 `reason`、缺失帧数、
  不同值个数与最多 4 个观察到的值，供人工复核。

`diagnostic_review` 只表示「待复核」，**不得当作已匹配的条件**：几何条目与灰度响应只在焦点、裁切、
畸变校正三者固定的采集条件下有效；有待复核字段时，每个分析条目的 `qualification.reasons` 也会
写明这一点。回读校验会拒绝把待复核字段改成带值的档案（`value` 非 null）或把 `fixed` 字段置空的档案。
旧版 1.0 索引没有 `observed_camera`，照常打开，不臆造。诊断采集若用自动对焦或相机不上报这些键，
得到 `diagnostic_review` 是正常结果；要让几何条目有效，需用固定焦距（`CONTROL_AF_MODE_OFF` +
`LENS_FOCUS_DISTANCE`）并锁定畸变校正后重新采集。

## 3. （可选）相机与屏幕几何条目

几何条目由另一工具 `python -m mirror_core.calibration_geometry` 从观测解算，输出同目录的
`camera_intrinsics.json`（kind=`camera_intrinsics`）与 `screen_extrinsics.json`
（kind=`screen_extrinsics`，相机—屏幕外参 `T_C_D`，D→C）。本流程按该工具的真实输出结构核对后
**原样转发**，不改写、不补写任何字段。核对内容：

- 顶层 `kind` 与文件一致、`schema_version`、`status`、`provenance`、`device_config_hash`；
  `device_config_hash` 必须等于源会话的配置哈希。几何观测可来自同一台设备、同一配置下的不同会话。通过各视图的 `source` 追溯原帧，并人工核对焦点、裁切、系统与屏幕条件；
- `provenance` 必须与会话一致；合成会话的条目只能是 `synthetic`，真机会话只能是 `preliminary`；
  声明 `validated` 的条目会被拒绝下发（资格由 PR-12 授予）；
- `image_size_px` 必须等于会话相机流的宽高（分辨率不同的解算不能套用）；
- `views[]` 每个姿态含 `pose_id`、`source`、`split`（`fit`/`holdout`）与 `rms_px`，`rms_px` 不得超过
  条目自身的 `max_pose_rms_px`，至少 3 个独立拟合姿态与 1 个留出姿态；
- 内参：`camera_matrix_px` 为 `[[fx,0,cx],[0,fy,cy],[0,0,1]]`、主点在图像内、`pixel_origin` 为
  `top_left_pixel_corner`、`distortion_model` 为 `brown_conrady`、系数与 `distortion_order` 一一对应、
  `fixed_zero` 声明的系数确实为 0；
- 外参：`T_C_D` 必须 `from_frame=D`、`to_frame=C`，旋转矩阵正交且行列式 +1；`width_m/height_m`
  必须与本次实测输入在 `error_estimate_m` 内一致（几何解算所用屏幕尺寸与本档实测记录不同则拒绝）；
  每个镜面视图含单位法向的 `reference_plane`。工具重算平移向量的模与独立 `distance_m` 的绝对差，核对 `center_distance_error_m` 和 `tolerance_m`。

生成和核对命令会列出已报告的参数不确定度、单位与口径，以及仍未知的参数。JSON 报告的 `geometry.<kind>.parameter_uncertainty` 保留每个分量的测量记录来源、数值与口径，或缺测原因。外参的 `screen.rotation_uncertainty_convention` 给出 C 系局部旋转扰动约定。标准不确定度和绝对误差界分别标记为 `standard_uncertainty` 和 `absolute_bound`。旧几何条目缺少整项时，在报告中记为 `null`。逐姿态重投影 RMS 和独立距离偏差单列。单位与方向定义见[几何标定指南](h05-geometry.md#参数不确定度)。

## 4. 生成标定档

```powershell
$env:PYTHONPATH='python'
python -m mirror_cli calibrate path\to\session.zip --measurement measurement.json --output cal-tablet01.zip
```

可选参数：

- `--roi X0,Y0,X1,Y1`：临时覆盖 ROI（优先于 measurement.json 的 `roi_px`）。
- `--geometry-dir DIR`：读取目录内的 `camera_intrinsics.json` 与 `screen_extrinsics.json`（两份都必须存在）。
- `--camera-intrinsics FILE` / `--screen-extrinsics FILE`：显式指定单份文件（不能与 `--geometry-dir` 同用）。
- `--report report.json` 成对写出标定档和复核报告。保留索引、几何摘要、原始会话文件名和编号，另记采用的测量、取样来源、程序提交（能确认时）、算法、已有会话清单及分析结果。
- `--require-geometry`：缺几何条目时退出码 1（ZIP 仍写出）。

预期输出示例（合成范例包，1 级灰，无几何条目）：

```
标定档已生成并通过回读校验: cal-tablet01.zip
  calibration_id=cal-synthetic-0001  provenance=synthetic  created_utc=2026-12-01T08:00:00Z
  device_config_hash=42e8c5fe…
  与本次提供的设备配置一致。仍需核实设备身份和实际拍摄条件。
  条目: screen_mapping=synthetic, gray_response=synthetic, display_exposure_timing=synthetic
  三项分析来自会话 5f2c1a4e-8b3d-4c6a-9e0f-1a2b3c4d5e6f，记录人 测试操作者。只核对档内记录，未重读源帧。
  已按档内逐帧记录核对灰阶均值与时长范围。未重做拟合，未验证时钟或屏幕稳定性。
  按已登记的五类条目核对，缺项: camera_intrinsics, screen_extrinsics（不能用于定量采集）
  相机实际状态（18 帧 CaptureResult）: 焦点距离 待复核（全部 18 帧的 capture_result 都没有 focus_distance_diopters（相机未上报或采集端未写入））；畸变校正模式 待复核（…）；裁切区域 待复核（…）
          待复核字段未建立固定条件，不得视为已匹配；几何条目与灰度响应仅在焦点/裁切/校正固定时有效
  屏幕映射: 0.2000 m × 0.1350 m / 1280×800 px → 156.2 × 168.8 µm/px（±0.78 / ±1.25）
  灰阶响应: 1 级 [127]，黑/白端点缺失，γ 未拟合，ROI [16,48)×[12,36)（operator）
  若要拟合 γ，先找回含黑、白且至少 6 级的记录。缺少此类帧时用 H05 标定配方采集，仅检查数据包无需重采。
  时序: 曝光 5.00–5.00 ms，无回调等待记录，时钟域映射未验证，曝光窗口内屏幕稳定: unknown
  备注: 合成预标定档：条目状态 synthetic，不授予定量检测资格；缺少几何条目 camera_intrinsics, screen_extrinsics。
  安卓不可导入：provenance=synthetic，合成档案仅用于契约回归，不能套用到真机
```

带几何条目时另有两行，例如：

```
  几何条目 camera_intrinsics: status=synthetic，图像 1280×960 px，视图 fit 5 / holdout 1，留出最大 RMS 0.0031 px（上限 0.05），K fx=802.0 fy=791.0 cx=641.4 cy=472.8 px，brown_conrady {'k1': -0.13, 'k2': 0.04, …}，observability_ratio=0.52
  几何条目 screen_extrinsics: status=synthetic，图像 1280×960 px，视图 fit 3 / holdout 1，留出最大 RMS 0.0027 px（上限 0.05），T_C_D D→C 平移模 0.0742 m，屏幕 0.185×0.123 m（synthetic/emitting-area），独立距离偏差 1.2e-05 m
```

逐项核对：

1. `provenance` 与条目状态：合成会话全部 `synthetic`，真机全部 `preliminary`；不应出现 `validated`。
2. `缺项`：缺几何条目时标定档只能用于诊断与布局检查，不能用于定量采集。
3. `相机实际状态`：三个字段都应显示「固定=…」；出现「待复核」说明该会话的焦点/裁切/校正没有建立
   固定条件（自动对焦、相机不上报或旧采集端），几何条目不能视为在该配置下已验证，需按 §2.5 重采。
4. `几何条目`：`holdout` 视图数必须 ≥1，留出 RMS 小于上限；`T_C_D` 的屏幕尺寸应与实测输入一致。
5. `灰阶响应`　H03 的黑、白和灰 128 只有 3 级，γ 不会拟合。[H05 标定配方](h05-android-calibration.md) 包含黑白和 9 个中间灰阶。要得到响应曲线需采集 ≥6 级灰
   并保持设备固定亮度与配方一致。真实采集需选手动或 AE 锁定模式，每帧有对应 CaptureResult，实际曝光时间与 ISO 均固定。拟合结果记录上述条件，留出检查仍待独立完成。
6. `时序`：「曝光窗口内屏幕稳定」必须显示 `unknown`；若显示「时钟域映射已验证」，确认
   measurement.json 中记录了实测方法。
7. `屏幕映射`：µm/px 与平板规格书数量级一致（10 英寸级约 100–200 µm/px）。
8. 末行 `安卓可导入/不可导入`：见 §5 的适用边界。

## 5. 核对与导入

先单独打开 ZIP。假设标定档名为 `cal-tablet01.zip`，在仓库根目录执行以下命令。

```powershell
$env:PYTHONPATH='python'
python -m mirror_cli check-calibration cal-tablet01.zip
```

把摘要中的来源会话号、记录人和创建时间与原始测量表核对。**本次准备采集的会话号可以不同**。
还要核对使用条件时，在下面的提示中粘贴第 1 节 `validate` 对目标会话显示的 `device_config_hash`。
不要从待核对的标定档自己复制这个值。

```powershell
$config = Read-Host '粘贴目标会话的 device_config_hash'
python -m mirror_cli check-calibration cal-tablet01.zip --device-config-hash $config
```

第一条只检查档内已有记录。第二条还将设备配置与提供的值对照，不匹配时返回退出码 1。
两条命令都不能确认实物设备身份。先看以下三处，再决定下一步。

| 核对项 | 可以从档内确认 | 需要另找的证据 |
| --- | --- | --- |
| 来源与缺项 | 屏幕映射、灰阶和时序来自同一声明的会话，创建时间和记录人一致。缺项按五类实际登记条目列出。 | 原会话 ZIP 与人工记录。几何条目可来自另一独立会话。缺内参、外参时先找回已有几何资料。 |
| 尺度 | 0.2 m ÷ 1280 px 得 156.25 µm/px，0.001 m 的误差估计对应约 0.78 µm/px。横纵两轴分别计算。 | 量具记录、方向、实际发光区和显示区域。把一整组值一起抄错仍可能自洽。 |
| 相机条件和图像范围 | 声明为固定的条件不能同时记有缺帧或多个取值。已给出的内外参图像宽高必须一致且容纳取样区。若标为默认中央取样，按图像宽高复核坐标。 | 需要原始逐帧相机结果及对应分辨率。缺图像尺寸时，不能从档案独立确认取样区没有超出画面。 |
| 灰阶与时间 | 按轮次、图案和帧号核重复次数与覆盖，检查像素数、取样范围和均值。核对逐轮间隔、回调等待、缺失曝光与声明。若列出 γ，按灰阶帧核曝光，按所报 γ 和均值核系数及残差。 | 源图像、取样区域是否合适、亮度和 ISO 的实际值、最优 γ 与留出结果、时钟映射实测和屏幕稳定证据。回调为负先看帧顺序与时钟。等待或先后矛盾时请找回原始回调时刻。若极差、行跳变或全黑白比例矛盾，请核对原图和取样区，先排除档案混用。 |

旧档没有这些分析依据时会明确说明来源未核对。只有数据包检查需求时，缺少 γ 或几何条目无需重采。
需要响应曲线时先找回 H05 的多灰阶原包，复核固定亮度、实际曝光和 ISO。确认缺帧或条件不满足后再安排采集。

### 如何确认报告对应这一次取样

```powershell
python -m mirror_cli calibrate session.zip --measurement measurement.json --output cal.zip --report report.json
python -m mirror_cli check-calibration cal.zip --report report.json
python -m mirror_cli check-calibration cal.zip --report report.json --session session.zip --measurement measurement.json
```

第一步生成一对文件。第二步只对照 ZIP 与报告，不会按报告里的文件名打开任何原件。第三步用你指定的会话和测量记录只读复算。若有原始几何条目，可在第三步加 `--geometry-dir geometry` 或按生成时的种类指定 `--camera-intrinsics`、`--screen-extrinsics`。未提供时沿用档内几何，均未重新求解几何。

- 在 `summary` 查看可用范围、取样区、尺度、灰阶、时序、缺项与下一步。命令行 `--roi` 优先于测量记录，其次才用默认中央区域。复算沿用所记覆盖值和生成时间，无须自己再抄一次。
- 会话编号相同仍可能包含不同帧。若提示 `source.files`，请按相对路径找回同批原件。若提示 `measurement` 或 `roi`，请先核对量具、输入值和取样方式。保留原程序与全部原件，换版本时先核对提交。仅有旧四字段报告时无法区分同批不同取样，请保留旧件，另用新路径生成一对。
- 报告和标定档含操作者、测量及设备记录，请按原始资料保管。复算一致不能证明两份材料未被同时修改，也不能确认物理同步和真实精度。

### 5.1 文件与导入范围

- 先核对 ZIP 清单：条目数 ≤ 32、单文件声明 ≤ 1 MiB、总量 ≤ 4 MiB、根目录安全文件名
  （字母数字开头，仅 `[A-Za-z0-9._-]`，无路径分隔、无 `..`）、无目录条目、无重名；
- 再有界读取每个条目（不信任头部声明的大小，超限即拒绝）；
- `index.json` 符合 calibration-index 1.0.0、`applicable_conditions.device_config_hash` 为 64 位哈希；
  `observed_camera` 若存在，`fixed` 字段必须带值、`diagnostic_review` 字段必须 `value: null`；
- 每个条目文件存在、为 JSON 对象、无未登记文件、kind 不重复；条目正文的 `kind/status/provenance`
  及 `device_config_hash/calibration_id/schema_version` 若存在必须与索引登记一致（旧版 1.0 条目没有这些字段时跳过）。

`标定档校验通过` 的范围限于这些文件检查。摘要末行另给出安卓导入判断。
只有来源为 `device` 且全部条目为 `preliminary` 的档案才可导入安卓。合成档案（包括
`make-sample` 与本工具对合成会话的产物）只用于演练和回归。当前电脑生成器不能给分析条目授予
`validated`，旧档的状态声明也不能替代独立验证。安卓导入后仅用于诊断与布局检查。

工具在写文件前检查 ZIP 和报告路径，禁止任一输出与原包、测量记录、几何输入或另一输出指向同一文件，包括软链接与硬链接。单独生成 ZIP 时仍在同目录暂存回读再原子替换。指定 `--report` 时先准备并回读两份文件，再先写报告、后写 ZIP。不会覆盖内容不同的旧文件。跨文件不能保证断电时同时落盘，若只剩一份完整产物，请保留它，用同一程序、原输入文件名、测量和参数在原路径重试，自动生成的时间可从已有记录恢复。若有冲突或残缺，请改用两个新路径。

标定 ZIP 的结构（平铺，索引复用 `schemas/session/calibration-index.schema.json`）：

```
index.json
screen_mapping.json
gray_response.json
display_exposure_timing.json
camera_intrinsics.json   （可选，原样转发）
screen_extrinsics.json   （可选，原样转发）
```

安卓导入时把这些文件整体放入会话的 `calibration/` 目录，即可被现有 1.0 校验器读取
（与 `validate` 的校验路径一致）。

## 6. 失败路径与处理

| 提示 | 原因 | 处理 |
| --- | --- | --- |
| `missing_kinds`、`source.session_id`、`operator` 或资格冲突 | 索引与条目对不上，或把诊断档标为可定量 | 保留原 ZIP。找回同一来源的档案和测量记录，在独立目录重新生成。勿只修改标签。 |
| `m_per_px_x`、`roi`、`points` 或 `exposure_time_ns` 与记录矛盾 | 尺度、取样或时序不能从档内复核 | 按错误中的文件和字段与原始记录核对。先重新导出或重新计算，证据确实缺失才补采。 |
| 包内 `provenance`、`source_device.device_id`、`applicable_calibration_id` 或配置冲突 | 清单、设备、配方或档案指向不同来源或条件 | 保留原包，核对会话编号，从同一次完整记录重新导出。不要修改来源标签或拼接条目。仍有冲突才按正确配置重采。 |
| 纳秒值或帧间隔超出标定计算范围 | 时间戳可以排序，但当前机器无法计算这组时序统计 | 记录提示中的尝试和帧号，核对时钟、单位与导出程序，重新导出。不要删位、改写时间或关闭解释器限制。 |
| `provenance=… 与会话 … 不一致（合成包与真实来源隔离）` | 实测输入或几何条目的来源与会话不同 | 真机会话用 `device`，合成会话用 `synthetic`；不得混用 |
| `screen.effective_luminous… 缺少实测值` / `缺少 tool` / `缺少 error_estimate_m` | 未实测或没有不确定度 | 补实测记录；不接受 `"unknown"` |
| `实测 width_m=… 与会话 device.json 记录 … 之差超过误差估计` | 测量对象/配置与采集时不同 | 核对方向、全屏状态与设备配置 |
| `ROI … 超出帧` / `每边至少 8 像素` | ROI 越界或过小 | 重新选 ROI |
| `没有黑/白/灰 solid 帧` | 会话只采了条纹/掩膜 | 用诊断配方（黑白 + 灰阶）重新采集 |
| `status='validated'；本工具只下发 …` | 几何条目声明了 validated | 改为 preliminary；资格走 PR-12 |
| `device_config_hash=… 与会话 … 不一致` | 几何观测与本次标定的配置不同 | 依据各视图 source 找回同配置观测重跑 |
| `image_size_px=… 与会话相机流 … 不一致` | 几何解算的分辨率与采集配置不同 | 用相同流配置的观测重跑 |
| `views 缺少 split=['holdout'] 的姿态` | 外参/内参没有留出视图 | 补留出姿态后重跑几何工具 |
| `rms_px=… 超出条目上限 max_pose_rms_px` | 某姿态重投影误差超限 | 检查该姿态观测质量后重跑 |
| `width_m=… 与实测输入 … 不一致` | 几何解算所用屏幕尺寸与本档实测记录不同 | 核对实测值与观测文件，统一后重跑 |
| `T_C_D 必须 from_frame=D、to_frame=C` / `rotation 不是正交矩阵` | 外参帧约定或数值错误 | 几何工具输出有问题，不要手工改 |
| `center_distance_error_m=… 超过容差` | 独立距离核对未通过 | 检查物理测量初值与独立约束 |
| `--geometry-dir …: 缺少几何工具输出 […]` | 目录不完整 | 先运行几何工具，或用显式参数指定已有文件 |
| `check-calibration` 报「存在未登记条目」/「不在 ZIP 内」/「与索引登记的 … 不一致（档案损坏）」 | ZIP 被手工改动 | 重新生成，不要手工编辑标定档 |
| `条目数 … 超过上限` / `超过单文件上限` / `必须是根目录下的安全文件名` / `不支持目录条目` / `重名条目` | ZIP 不符合安卓导入限制 | 重新生成；不要往标定 ZIP 里加子目录或额外文件 |
| `diagnostic_review 的字段 value 必须为 null` / `fixed 的字段必须带固定值` | `observed_camera` 被手工改成「已匹配」 | 重新生成；待复核字段不能手工填值 |

## 7. 自动化验证

```powershell
$env:PYTHONPATH='python'
python -m unittest discover -s tests -p "test_*.py" -t .
```

`tests/python/test_calibration_profile.py` 覆盖：平铺结构与索引 schema、绑定既有哈希、
3 级灰不拟合 γ、≥6 级灰的 γ 拟合、合成/真机状态隔离、几何条目按真实结构核对与原样转发、
缺留出视图/超限 RMS/分辨率或屏幕尺寸不一致/外参帧约定错误/validated 等拒绝、ROI/实测缺失/
配置冲突/时钟域声明等失败路径、`observed_camera` 的固定/待复核判定与篡改拒绝、篡改 ZIP 与
超限/不安全条目的回读拒绝、旧版 1.0 内容平铺后的核对与适用边界、写出失败不破坏既有输出，
以及真实 CLI 的退出码。几何组合测试使用仓库锁定的 CPython 3.11、NumPy 和 OpenCV，直接调用几何模块解算。
