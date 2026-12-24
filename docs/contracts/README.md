# 数据契约：单位、坐标、变换、哈希与状态

本文件是 `schemas/` 的规范说明，也是两端实现（`python/mirror_core`、
`android/contracts`）共同强制执行的规则。任何读取端遇到不符合本契约的
数据必须显式报错，不允许静默宽容解析（PR-01 验收项）。

## 1. 包结构与清单

离线交换单元是一个自包含 ZIP（实施方案 §8.1）：

```
session.json                                   清单、状态与引用
device.json                                    设备能力与配置快照
calibration/index.json (+ 条目文件)            本次使用的标定内容
layout.json                                    条带标记布局与镜面参考关系（诊断会话允许缺省）
recipe.json                                    采集配方（不可变、带哈希）
patches/<PID>/attempts/<AID>/attempt.json      一次尝试的绑定与逐帧元数据
patches/<PID>/attempts/<AID>/frames/<N>.bin    无损帧数据（raw8）
patches/<PID>/attempts/<AID>/observations.json 标记角点、IMU 与初步位姿
experiment.json                                人工操作记录
```

- `session.json` 的 `files` 数组登记**除自身外**的每一个文件：相对路径、
  SHA-256、字节数。清单与 ZIP 条目必须精确一致：清单里的文件不存在（缺文件/缺帧）、
  包内存在未登记文件、大小或哈希不一致，都是明确报错。
- 包内路径只用 ASCII 字母、数字、下划线、点、连字符和 POSIX 分隔符 `/`，首字符为字母、数字或下划线。禁止空段、`.`、`..` 和目录条目。补丁号、尝试号和标定索引中的 `file` 各占一个路径段。首字符限制适用于完整包路径，`calibration/-camera.json` 和 `calibration/.camera.json` 等单文件名仍可使用。
- 清单和文件内容一致仍不足以证明整组完整。`patches/` 下每个文件都要能追溯到已登记的尝试，每条原始帧文件路径只能由一帧引用。两份文件的像素相同本身不能证明混帧。
- `provenance` 字段区分 `synthetic`（合成数据，仅用于契约与回归）与
  `device`（真机采集）。合成包必须在各文件内显式标注。

## 2. 单位

| 量 | 单位 | 说明 |
| --- | --- | --- |
| 长度 | `m` | 所有 `_m` 后缀字段；未知单位（如 cm、mm）必须报错 |
| 角度 | `rad` | 所有 `_rad` / `_deg`（显式命名）后缀字段 |
| 时间 | `s` | 字段名以 `_ns` 结尾的纳秒时间戳使用**十进制字符串** |
| 图像坐标 | `pixel` | `_px` 后缀字段 |
| 屏幕对应坐标 | 归一化 `[0,1]` | 有效发光矩形内的 `u/v` |

`session.json` 的 `units` 对象固定为 `{"length": "m", "angle": "rad", "time": "s"}`；
读取端校验该对象，任何其他取值都是“未知单位”错误。

**纳秒时间戳必须是十进制字符串**（如 `"1773724800000000000"`），
避免 JavaScript 数值精度损失（实施方案 §8.1）。

## 3. 坐标系与变换方向

统一约定 `T_A_B` 表示**把 B 系坐标变换到 A 系**。JSON 对象：

```json
{
  "from_frame": "P",
  "to_frame": "M",
  "convention": "T_A_B",
  "rotation": [[r00, r01, r02], [r10, r11, r12], [r20, r21, r22]],
  "translation_m": [tx, ty, tz]
}
```

- 该对象即 `T_M_P`：`P_A = R @ P_B + t`（A=`to_frame`，B=`from_frame`）。
- `rotation` 是 3×3 **行主序**矩阵；`translation_m` 单位米。
- 维度错误（行/列数不为 3）、非有限数值、非法坐标系标识、约定字段不是
  `T_A_B`，都必须显式报错。
- 法线方向量跟随同一旋转（`n_A = R @ n_B`），没有平移项。

### 3.1 已登记坐标系

| 标识 | 含义 |
| --- | --- |
| `M` | 镜面参考系：右手系，原点在镜面参考点，x 向右、y 向上、z 指向观察者 |
| `C` | 相机系（Camera2 图像坐标系对应的相机坐标系） |
| `D` | 屏幕（Display）系 |
| `P` | 单站局部系（SOFAST 单站 facet 输出的局部坐标系） |
| `L` | 布局系（条带标记布局定义的坐标系，见 `layout.json` 的 `layout_frame`） |

坐标系标识为 `[A-Z][A-Z0-9_]*`。新坐标系在加入时必须先在本文件登记其定义。

### 3.2 图像与屏幕坐标

- **图像坐标**：原点在左上角像素的左上角，x 向右、y 向下，单位像素；
  角点可为亚像素浮点。角点顺序：左上、右上、右下、左下。
- **屏幕对应坐标**：`u`、`v` 为有效发光矩形内的归一化坐标 `[0,1]`，
  `u` 向右、`v` 向下，按 `device.json` 记录的实际渲染方向解释。
  `unwrap_phase` 等后续字段输出弧度、周期数还是归一化坐标，
  一律通过字段名与单位后缀显式表达（如 `_norm_u`、`_cycles`、`_rad`）。

## 4. 会话与结果状态

（实施方案 §8.3；枚举在 `schemas/results/job.schema.json` 与两端代码同步）

| 类别 | 取值 |
| --- | --- |
| 采集状态 | `collecting` / `complete` / `aborted` |
| 传输状态 | `local_only` / `transferring` / `verified` |
| 求解状态 | `queued` / `running` / `succeeded` / `failed` / `cancelled` |
| 结果支持状态 | `diagnostic` / `local_validated` / `global_validated` |

- 会话标记 `complete` 时至少有一次尝试，所有尝试也必须 `complete` 且帧序列完整。每个补丁的尝试数组非空，同一路径只登记一次。`session.json` 中的尝试状态必须与对应 `attempt.json` 相同。
- `collecting`、`aborted` 的记录仍可检查。未登记任何尝试时，`patches` 应为空，包内不能留有未引用的尝试文件。已登记的尝试仍需符合原有帧序列约束。未完成会话不能用于标定。
- 同一次尝试的 `sensor_timestamp_ns` 按帧序严格递增。即使配方要求重复某个图案，也应有独立文件和新的时间戳。尝试之间不比较时间。`UNKNOWN` 允许核对同一传感器的组内顺序，不能据此推断与屏幕、IMU 的时钟已同步。

### 收到异常包怎么办

在仓库根目录设置 `PYTHONPATH=python` 后运行 `python -m mirror_cli validate 会话.zip`。记录报错中的尝试路径与帧下标，`frames[1]` 表示该组的第二帧。

| 看到的结果 | 接下来做什么 |
| --- | --- |
| 缺文件、索引与正文冲突、文件重复或时间顺序异常 | 保留原 ZIP，先从原设备重新导出同一次记录，再传到电脑检查。若源记录仍冲突，新建尝试并整组重采。不要手改清单或从两次采集中拼帧。 |
| `collecting` 或 `aborted` | 查找同一位置已完整保存的尝试。仍在采集时等待保存完成，中止且没有完整副本时整组重采。 |
| `complete` 且校验通过 | 仅证明文件、引用和记录顺序满足契约。继续[检查诊断帧](../human/h03-diagnostic-apk.md)，尤其是亮暗、混帧和稳定性。不能据此认定画面合格或镜面达到定量资格。 |

显式标记为 `support_status=diagnostic` 的会话可独立登记下列缺项：

- 未登记参考布局时使用 `layout={"present": false}`，省略 `layout.json`；已有布局继续使用 `layout_id` 和 `path`。
- 未测量物理发光尺寸时使用 `device.display.effective_luminous={"present": false}`，仍记录实际 Surface 像素尺寸。
- 单帧触发诊断采集的 `camera.stream.fps` 为 `null`。计划值用 `target_fps`（Hz），Camera2
  请求范围用 `fps_range_min` 和 `fps_range_max`。相机提供的实际帧周期逐帧写入
  `capture_result.frame_duration_ns`，用于查看设备当时的传感器状态。
- 未指定请求曝光或相机未提供实际曝光时，对应 `exposure_time_ns` 使用 `null`。有值时仍使用纳秒字符串。
- `calibration.present` 独立记录是否具备适用的几何标定，未标定时为 `false`。
- 完整性、文件清单、配方绑定和序列校验仍然生效。诊断采集仅供设备与时序检查。

已有 1.0.0 会话可继续读取。包含上述诊断缺项的包应使用支持该扩展的验证器。

## 5. 绑定与完整性

会话清单和登记的 JSON 对象使用 UTF-8，禁止未加引号的 `NaN` 和 `Infinity` 等非标准字面量。为避免解析、比较或导出时耗尽调用栈，对象及数组最多嵌套 64 层，根对象计为第一层。字符串里的括号不计层数。

先按 `session.json` 核对来源和引用，再用配置、配方与每次尝试相互对照。所有核对只证明记录之间相符，不能识别整套伪造，也不能代替同一实物设备的人工确认。

- 设备、配方、已有布局和标定索引的 `provenance` 均须与会话相同。编号按清单与相应文件核对。新包必须登记配方编号。兼容旧本地清单缺少 `recipe_id` 的记录时，仍检查配方正文、配方摘要和尝试绑定，显示为未登记编号。
- 相机号、相机流宽高和格式须与配置快照中同名义的字段一致，兼容扁平 `stream_*` 和嵌套 `stream`。不把导出的 `raw8` 当相机流格式，也不把目标帧率当实测值。
- 无档案时，`calibration.present=false`，会话不指定档案路径或非空编号，包内不保留 `calibration/` 文件。配方的 `applicable_calibration_id` 和每次尝试的 `calibration_id` 均显式写 `null`。
- 有档案时，配方、会话、标定索引及每次尝试指向同一档案。索引逐项登记文件及类型，不能遗漏或重复。条目若明示来源、状态、类型、版本、标定编号或设备配置，必须与索引相符。如果源设备编号可用，还会核对两边都记载的型号、Android 版本、SDK 和固件标识。任一冲突即拒绝。旧档案缺少源设备编号时仍需人工确认。

每次尝试（attempt）绑定 `recipe_hash`、`calibration_id`、`device_config_hash`：

- `device_config_hash` = `device.json` 中 `device_config` 对象的规范 JSON SHA-256；
- `recipe_hash` = `recipe.json` 中除 `recipe_hash` 外全部内容的规范 JSON SHA-256；
- attempt 的绑定值必须与会话级引用一致，配方声明的适用标定/设备配置也必须
  与本次一致。任何不一致都归类为**标定/配置不匹配**并明确报错。
- 图案 ID 必须是完整的合法字符串，如 `"1"`，不能用数字 `1` 代替。
- `expected_frames` 必须等于配方图案按 `display_order` 排列并乘以 `repeats`
  的序列；实际 `frames` 与之逐项一致（缺帧、多余、重复、乱序都报错）。
- `raw8` 帧数据字节数必须等于 `width_px * height_px`，且帧尺寸与设备流
  配置一致。

### 5.1 诊断标定的复核范围

本版 `mirror_cli calibrate` 的屏幕映射、灰阶响应和曝光时序组成同一次分析。导入、重开和读取会话内嵌档案时核对三者的生成器、来源会话、记录人和创建时间。另行获取的几何条目与后续使用该档案的采集可以来自其他会话。诊断档无权声称定量就绪、已验证设备资格或曝光期间已证明屏幕稳定。

两端按有效尺寸和像素数复算每像素尺寸及其记录误差。按轮次和帧号唯一对应图案，核对取样区域、像素数、灰阶均值、端点、对比度、时长范围及拟合的必要条件。均值与对比度容许绝对误差 1e-9 Y，纳秒用整数比较，负的回调间隔保留作异常线索。这些检查不重读图像，不重做拟合或确认时钟映射。基础 1.0 档案没有分析条目时，仅核实已有绑定和状态，按实际登记的五类条目提示缺项。详见[电脑端复核说明](../human/h05-pc-calibration.md#5-核对与导入)。

## 6. 规范 JSON 与哈希

内容哈希基于“规范 JSON 字节串”：

- UTF-8 编码，无 BOM；
- 对象键按码点升序排序；
- 分隔符 `,` 与 `:`，无任何空白；
- 数值按源文本原样保留（生成端必须先写出规范形式再计算哈希）；
- 不允许 NaN / Infinity。

两端实现（`mirror_core.canonical`、`org.mirrorchecker.contracts.JsonUtil`）
对同一对象必须产生**完全相同的字节串**；Kotlin 测试通过校验 Python
生成的 `device_config_hash` / `recipe_hash` 来锁定这一一致性。

## 7. 版本策略

`schema_version` 当前为 `1.0.0`：

- **主版本**升级 = 不兼容变更；读取端对未知主版本显式报错。
- 追加可选字段属于**次版本**升级；旧读取端忽略未知字段。
- 每次契约变更需同步更新：`schemas/`、两端校验实现、双端测试与范例包。

## 8. 明确报错的最低要求（PR-01 验收）

1. 最小有效会话可解析；
2. 缺帧 / 缺文件 → 报错并指明缺失对象；
3. 未知单位 → 报错并指明字段与非法取值；
4. 变换维度错误 → 报错并指明期望维度；
5. 标定 / 配置不匹配 → 报错并指明两侧取值；
6. 范例数据同时被两端读取（Python 测试与 Kotlin 测试共用
   `tests/fixtures/synthetic_session_v1.zip`）。
