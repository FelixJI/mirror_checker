# H02–H04：条带模板、实测布局登记与路径可见性检查（PR-05）

本文对应实施方案 v2 §4.3–§4.6、§11.2 与 PR-05。所有命令零第三方运行时依赖
（Python ≥ 3.11），在仓库根目录执行：

```powershell
$env:PYTHONPATH='python'; $env:PYTHONUTF8='1'
python -m mirror_cli template     --preset bench_A --output out/bench_A
python -m mirror_cli register     --template out/bench_A/template.json --measurement out/bench_A/measurement.json --output out/layouts
python -m mirror_cli check        out/layouts/<layout_name>--<installation_id>.json
python -m mirror_cli visibility   --layout out/layouts/<layout_name>--<installation_id>.json --camera out/camera.json --distance 0.6 --output out/visibility.json
```

> 本仓库尚不输出任何实际镜子的测量结论。PR-05 只交付模板、登记与诊断工具。

## 1. 标记族（不是 AprilTag）

`python/mirror_core/markers.py` 内置两个**自定义**标记族，均可在离线环境确定性重新生成，
并由单元测试核对常量表与生成器输出一致：

| 族 | 数据区 | 位序 | 码数 | 最小汉明距离（含旋转） | 用途 |
| --- | --- | --- | --- | --- | --- |
| `sofast16h5` | 4×4 = 16 位 | `msb_top_left_row_major`，黑 = 1 | 39 | 5 | 默认；bench_A 用 ID 0–6 / 20–26，channel_B 用 0–18 / 20–38 |
| `sofast16h4` | 4×4 = 16 位 | 同上 | 64 | 4 | 需要更多码时 |

整标签为 6×6 格：1 圈黑边框 + 4×4 数据区。`corners` 对应**黑色外边框的边缘**，
不含白边（`marker_family.boundary`）。

**为什么不是 AprilTag 36h11**：标准码表无法在本环境离线复现，故不内嵌、也不伪造。
如需使用 AprilTag 或项目已有码表，用 `--codes-file codes.json` 提供外部码表
（`family`、`grid_size`、`border_cells`、`bit_layout`、`codes`，与 OpenCV
`cv.aruco.Dictionary(bytesList, markerSize)` 的行主序位图一致）；检测器仍由
PR-06 实现，本 PR 不声称任何解码率。

## 2. 可打印模板

```powershell
python -m mirror_cli template --preset bench_A --output out/bench_A [--page-size A3] [--family sofast16h4] [--no-svg]
```

预设（标称值，单位 mm）：

| 预设 | 纸张 | 每段 | 条带宽 | 标记边长 | 间距 | 端余量 | 标记数/条 | 条长 | 页数/条 | 两条中線标称间距 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `bench_A` | A4 纵向 | 240 | 40 | 30 | 60 | 15 | 7 | 420 | 2 | 200 |
| `channel_B` | A4 纵向 | 240 | 40 | 30 | 60 | 15 | 19 | 1140 | 5 | 200 |

A3 时每段 360 mm。接缝只会落在两枚标记之间的空隙（`paginate()` 校验，否则报错）。

输出：`template.json`（身份为 `template_id` + `template_version`，回读时做**语义校验**：必需字段、
受限标识、标称尺寸、标签 ID 唯一且属于标记族码表；没有内容哈希）、`template.pdf`（矢量，
Helvetica，多页）、每页一个 SVG（含中文标签，用于预览/刻绘）。PDF 标签为 ASCII；
图例对照：

| PDF 标签 | 含义 |
| --- | --- |
| `STRIP LEFT PAGE 1/2 TEMPLATE bench_A v1` | 条带、页号、模板名 |
| `PRINT AT 100% / NO FIT` | 必须按 100% 打印，禁止"适应页面" |
| `CHECK X 100 mm` / `CHECK Y 100 mm` | 横向/纵向 100 mm 检查线，用来量打印缩放 |
| `^ UP: TOP END OF STRIP` | 条带顶端（`s = 0`），箭头向上 |
| `CUT` | 沿外框裁切线 |
| `SEAM n: BUTT PAGE n+1 TOP LINE HERE` / `SEAM n LINE: ALIGN WITH PAGE n BOTTOM LINE` | 拼缝对齐线 |
| `MEASURE GAP TAG a -> b (NOMINAL 30 mm)` | 接缝处相邻标记的边距，需实测 |
| `ID k` | 标签 ID |
| `30 mm TAG EDGE = black border (no white)` | 标记边长以黑边为准 |

## 3. 打印、粘贴与测量流程（§4.4）

1. 100% 打印；先量 `CHECK X/Y`，与 100 mm 的比值即 `print_scale.x/y`。
2. 裁切、拼接：接缝线对接，量每条接缝的 `edge_gap_m`（接缝上方标记下边缘到下方标记上边缘）。
3. 粘贴两条条带，`UP` 朝同一方向；量两条中线间距 `center_separation_m`、顶端高差
   `longitudinal_origin_offset_m`、相对倾角 `relative_tilt`（可用平尺/塞尺判定是否共面）。
4. 用卡尺量若干标记的横向/纵向边长 `tag_side.horizontal_m/vertical_m`（每条至少 3 枚，取平均或逐枚登记）。
5. 登记镜面参考 `mirror_reference.T_M_L` 与 `method`（如何得到 L 与玻璃前表面 M 的关系）。
6. 给这次安装起一个**安装记录标识** `installation.installation_id`（受限标识：字母数字、`_`、`-`，
   首位字母数字，≤ 41 位，例如日期 `2026-11-22-a`）；它与 `layout_name` 组成 `layout_id`。
7. 填写 `measurement.json`，运行 `register`。

**未知值写 `"unknown"`，不要填模板默认值**；未测项会在 `measurement.assumptions`
中列出并进入误差分析。

**与模板绑定**：`measurement.template` 填写所用模板的 `template_id` 与 `template_version`
（即每页页眉 `TEMPLATE bench_A v1`），不一致会被拒绝；布局中的 `template.nominal` 保留
模板的标称尺寸，便于与打印页核对。

### measurement.json 示例

```json
{
  "schema_version": "1.0.0",
  "provenance": "device",
  "layout_name": "bench-A-01",
  "template": {"template_id": "bench_A", "template_version": 1},
  "print_scale": {
    "x": {"measured": {"value": 1.002, "tool": "steel ruler", "resolution_m": 0.0005, "error_estimate_m": 0.0005}},
    "y": {"measured": {"value": 0.998, "tool": "steel ruler", "resolution_m": 0.0005, "error_estimate_m": 0.0005}}
  },
  "strips": [
    {"strip_id": "left",
     "tag_side": {"horizontal_m": {"measured": {"value": 0.0301, "tool": "caliper", "error_estimate_m": 0.0002}},
                  "vertical_m": {"measured": {"value": 0.0299, "tool": "caliper", "error_estimate_m": 0.0002}}},
     "seams": [{"seam_index": 1, "edge_gap_m": {"measured": {"value": 0.0315, "tool": "steel ruler", "error_estimate_m": 0.0005}}}]},
    {"strip_id": "right", "tag_side": {"horizontal_m": "unknown", "vertical_m": "unknown"}}
  ],
  "strip_relations": {
    "center_separation_m": {"measured": {"value": 0.2015, "tool": "tape", "error_estimate_m": 0.001}},
    "longitudinal_origin_offset_m": "unknown",
    "relative_tilt": {"axis": [1, 0, 0], "angle_rad": 0.0175},
    "coplanarity": "not_coplanar"
  },
  "mirror_reference": {
    "T_M_L": {"from_frame": "L", "to_frame": "M", "convention": "T_A_B",
              "rotation": [[1,0,0],[0,1,0],[0,0,1]], "translation_m": [0, -0.6, 0.012]},
    "method": "钢尺：条带平面在玻璃前表面前方 12 mm",
    "glass_thickness": "unknown", "uncertainty": "unknown"
  },
  "installation": {"installation_id": "2026-11-22-a", "installed_utc": "2026-11-22T01:00:00Z", "operator": "tester", "photos": []}
}
```

可选：`strips[i].pose.T_L_S`（from `S_<ID>`→`L`）直接给出条带实测位姿，用于表达非共面条带；
`strips[i].tags.<tag_id>.horizontal_m/vertical_m` 逐枚覆盖边长（未覆盖的轴沿用该条带的记录）。

## 4. 布局版本化与登记表

`register` 输出 `out/layouts/<layout_id>.json` 与 `index.json`，其中
**`layout_id = <layout_name>--<installation_id>`**，两段都是受限标识（§3 第 6 步），
同时就是文件名；没有几何哈希，身份不依赖测量值的舍入结果。

- **幂等**：同一安装记录、内容一致的重试不会重写文件（CLI 提示“幂等”）。
- **不覆盖历史**：同一 `installation_id` 但内容不同（条带被移动、重贴、重印后复用了旧标识）
  直接拒绝；必须换新的 `installation_id` 登记为新 `layout_id`，旧版本保留。记录文件以
  “不可替换”方式发布（Windows `os.rename`、POSIX `os.link`、后备 `O_EXCL` 创建），目标已存在时
  任何情况下都不会被覆盖，即使是无法解析的旧文件也只报错不动它。
- **索引是派生缓存**：`index.json` 在锁内由目录内的记录文件重建并原子写入。若记录文件集合与
  索引不一致（例如进程在发布记录后、刷新索引前被中断），`load_registry` 直接按记录文件返回
  结果而不写回；索引损坏则报错，`load_registry(refresh=True)` 重建；无法解析的记录列入
  `unreadable` 而不被删除。
- **并发/中断安全**：索引刷新由操作系统在常驻的 `index.lock` 上加锁串行化（Windows
  `msvcrt.locking`、POSIX `fcntl.flock`）。锁文件是 0 字节、始终存在、**不按时间清理**：锁随持锁
  进程结束由系统自动释放，因此既没有“陈旧锁”也没有误删活锁的风险；同进程内另一线程/句柄同样
  会被阻塞。等待超过 10 s 报契约错误，此时记录本身已安全发布，重试 `register`（幂等）或
  `load_registry(refresh=True)` 即可补齐索引。中断留下的 `*.tmp` 文件无害，可手动删除。
- `check` 命令重新校验文档与 `layout_id`（必须等于 `layout_name--installation.installation_id`，
  标识模式不符或被篡改会被拒绝）。
- 与模板的绑定：`template.template_id/template_version` 必须与测量一致，`template.nominal`
  保留标称尺寸供核对。
- 打印缩放关于条带顶端均匀作用；接缝修正 = 实测边距 −（按打印缩放后的两枚标记中心距 −
  两枚标记实测/标称边长之半的和），只累计作用于接缝以下的标记，因此按比例完美打印时修正为 0。
- `longitudinal_origin_offset_m`（右条顶端相对左条顶端的高差 δ，向上为正）按差动方式进入几何：
  左条整体 −δ/2、右条整体 +δ/2，于是 L 原点始终是两条顶端中点连线的中点，与操作者量 δ 的方式一致；
  只贴一条时忽略。`strip_relations` 保留实测值。
- L 系：两条顶端中点连线的中点为原点，x 向右、y 向上、z 朝相机；角点顺序 TL, TR, BR, BL
  （`corners_layout_mm` 与 `corners_layout_m` 一致）。
- `strip_relations` 由位姿派生；只有两条位姿都是实测时相对量才标为实测，否则 `"unknown"`。
- `coplanar_assumption` 来自操作者的 `coplanarity`：`checked_coplanar`→true、`not_coplanar`→false、否则 `"unknown"`。

## 5. 路径可见性检查

```powershell
python -m mirror_cli visibility --layout L.json --camera camera.json --distance 0.6 [--x-min -0.2 --x-max 0.2 --x-step 0.1 --y 0] [--path path.json] [--output report.json]
```

- `--layout` 可以是登记的 layout.json，也可以是 template.json（标称几何，打印前预估）。
- `camera.json`：`width_px`、`height_px`、`fx_px/fy_px`（或 `hfov_deg`）、可选 `cx_px/cy_px`、
  `source`（`calibrated` | `estimated` | `nominal`）。针孔模型、不含畸变。
- 缺省生成面向条带的横向扫描站位；`--path path.json`（`{"frame": "L"|"M", "stations": [{"station_id", "T"}]}`）
  给出实际路径，`frame: "M"` 时用布局的 `T_M_L` 转换。相机系 C：x 右、y 下、z 沿光轴向前。
- 每站输出：可见条带、每枚标记的最小/最大边像素、前缩比（投影边长比）、入射角、面积比
  `area_ratio`（投影面积 / 正对面积）、`required_distance_for_all_tags_m`，以及两距离对焦提示
  （条带在 d、屏幕虚像约 2d，须同一对焦配置下都清晰）。
- 标记“可见”需满足：全部角点在画面内（留边框）、最小边 ≥ 阈值的一半（15 px）、前缩比 ≥ 0.2 且
  面积比 ≥ 0.2（相当于入射角 < ~78°）；介于该下限与 30 px / 0.5 之间的仍算可见但记为 `degraded`。
- `required_distance_for_all_tags_m`：单站看到全部标记所需的最小工作距离，以 L 原点沿光轴的深度
  表示——对每个角点取横、纵两轴的最远需求（`|X|·fx/(W/2−边框)`、`|Y|·fy/(H/2−边框)`），与相机
  当前距离无关，只取决于朝向与横向偏移；长条由纵向决定。只要求标记可见，不要求纸边可见。
- 状态：`ok`；`degraded`（标记 < 30 px、前缩比 < 0.5、两条太近、每条可见标记太少、`grazing_view`：
  可见标记入射角 > `max_incidence_deg`（默认 60°，见 `thresholds`）——绕对角轴倾斜的“塌缩菱形”
  边长比接近 1，只看前缩比会漏检）；
  `insufficient`（只剩单侧或无标记）。退出码 0 仅当全部站位 `ok`。
- **估计/标称相机模型只作布局诊断**，报告带 `camera_model_is_estimate: true` 与免责声明；
  PR-06 标定后必须用实测模型重跑。

## 6. 未验证事项

- 真实打印缩放与纸张变形只有量具能定，模板本身不保证尺寸。
- 内置标记族尚无检测器实现（PR-06），解码鲁棒性未测。
- PDF 以手写后端生成，已用 PyMuPDF（可选工具）核对页数、MediaBox、文本与像素；
  未在实体打印机上验证。
