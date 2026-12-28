# H02–H04：条带模板、实测布局登记与路径可见性检查（PR-05）

在仓库根目录运行，需 Python ≥ 3.11，无第三方运行时依赖。初次准备先用下面的合成示例试算站位，
无需打印、连接设备或准备实测数据。实际登记时再按第 2–4 节准备记录。本文对应实施方案 v2 §4.3–§4.6、§11.2 与 PR-05。

```powershell
$env:PYTHONPATH='python'
$env:PYTHONUTF8='1'
python -m mirror_cli template --preset bench_A --output out/bench_A
'{"width_px":1920,"height_px":1080,"fx_px":1600,"fy_px":1600,"cx_px":960,"cy_px":540,"source":"estimated"}' | Set-Content -LiteralPath out/bench_A/demo-camera.json -Encoding ascii
python -m mirror_cli visibility --layout out/bench_A/template.json --camera out/bench_A/demo-camera.json --y -0.21 --distance 4 --output out/bench_A/far.json
python -m mirror_cli visibility --layout out/bench_A/template.json --camera out/bench_A/demo-camera.json --y -0.21 --distance 0.8 --output out/bench_A/nearer.json
```

第一次退出 1 是预期结果。条带长 0.42 m，取中间高度 y = −0.21 m，沿 x 从 −0.2 m 到 +0.2 m 取五站。
4 m 时全部 14 枚标记都入画，每边只有 1600 × 0.03 ÷ 4 = 12 px，小于 15 px 可见下限。
再退到 5 m 会缩到 9.6 px。按候选改到 0.8 m 时每边 60 px，五站均为 `ok`，退出 0。
把距离改成 0.11 m，第一站则一枚都拍不全。两次看不到标记的原因和调整方向相反。

相机数据只用于这次合成演练。要练习登记，双击同目录的 `measurement-form.html`，按第 3 节填写。
演练用的布局名可填 `bench-A-01`，安装编号可填 `2026-11-22-a`。把导出的 `measurement.json`
另存到本次目录，核对文件名后运行下列命令。实际使用请换成自己的目录、安装编号和同一成像配置的相机文件。

```powershell
python -m mirror_cli register --template out/bench_A/template.json --measurement out/bench_A/measurement.json --output out/layouts
python -m mirror_cli check out/layouts/bench-A-01--2026-11-22-a.json
python -m mirror_cli visibility --layout out/layouts/bench-A-01--2026-11-22-a.json --camera out/bench_A/demo-camera.json --y -0.21 --distance 0.8 --output out/bench_A/registered.json
```

> 合成演练只能说明从表单到站位试算的流程可用。登记成功与标记入画都无法证明实物尺寸、检测率或真实镜面的定量资格。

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
python -m mirror_cli template --preset channel_B --output out/long_A3 --page-size A3 --family sofast16h4 --no-svg
```

预设（标称值，单位 mm）：

| 预设 | 纸张 | 每段 | 条带宽 | 标记边长 | 间距 | 端余量 | 标记数/条 | 条长 | 页数/条 | 两条中線标称间距 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `bench_A` | A4 纵向 | 240 | 40 | 30 | 60 | 15 | 7 | 420 | 2 | 200 |
| `channel_B` | A4 纵向 | 240 | 40 | 30 | 60 | 15 | 19 | 1140 | 5 | 200 |

A3 时每段 360 mm。接缝只会落在两枚标记之间的空隙（`paginate()` 校验，否则报错）。

每批选独立目录。只有文件齐全且生成内容一致时才允许原目录重试，不改写打印件、草稿或已填记录。
切换纸型、码字、标记数量、是否生成 SVG 或生成工具版本时，请换新目录。生成中断或报错的目录请保留，勿从中挑页混印。
`--no-svg` 只省去单页 SVG，仍有多页 PDF、模板、打印引用和离线表单。

输出包含 `measurement-form.html`（本地表单）、`template-reference.json`（附在测量表上的打印配置引用）、`template.json`（回读时校验必需字段、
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
7. 在本批表单中复核并导出 `measurement.json`，把实际文件名交给 `register`。

### 在电脑上离线填写

用支持 JavaScript 的现代浏览器直接打开 `measurement-form.html`。表单已经带有同批打印引用，
不需要服务器、Node、插件或相机。它无法辨认手里的纸张。请按页头核对模板名、版本、纸型、标记族、左右、编号和接缝。
两次打印即使配置相同也要分开保留，分别记录安装编号。

| 操作 | 怎么填 | 不确定时怎么办 |
| --- | --- | --- |
| 记录本次安装 | 先选合成演练或实物记录。填写布局名、安装编号、记录人和 UTC 时间。 | 未完成可随时保存草稿。照抄本文的数值只能选合成演练。 |
| 核对打印与拼缝 | 填毫米读数。100.2 mm 检查线转为比例 1.002。接缝 31.5 mm 转为 0.0315 m。每组注明量具、分辨率和估计误差。 | 留空表示未知。边长逐枚填写时，某轴留空沿用同轴条带均值，无均值才用标称值与缩放。拼缝确实相接时可填 0。 |
| 登记位置关系 | 面朝印刷面，x 向右，y 向上。右条顶端比左条低 4 mm，高差填 `-4`。角度填度，按 L 轴右手法则，导出时转弧度。 | 没测过不填 0。未定镜面参考时先存草稿。只有确认两系各轴同向才选同向，否则按行录入已知的旋转矩阵。 |
| 复核与导出 | 逐项核对量具、单位、正负号和未知项。点击项目名可回到原处修改。勾选复核后导出。 | 遇到提示可按项目返回。浏览器未保存文件时，展开完整 JSON，复制全部内容，另存为 UTF-8 纯文本。 |

镜面参考需要填 **L 原点在 M 中的三个坐标** 和确定方法。双条未提供绝对位姿时，L 原点取两个顶端的中点。
单条取条带顶端中线。M 按玻璃前表面定义。把参考平面真实量清后再登记。表单不拟合位姿，不估计旋转误差。

- **标记重叠**　按提示查找两枚编号。问题列表可跳转到两枚各自采用的纵向边长、条带均值或打印比例。同一个读数只列一次，修改后请再复核。同条先核对毫米与米、逐枚纵向边长、均值和纵向打印比例。跨页时查看实测黑边间隙。跨条则核对中线间距、高差与转角。如果实际平行错层，使用高级记录分别给出位姿。请保留原始读数。程序检查的是登记几何中同一平面的黑边重叠，无法确认纸面能否安装或不同平面是否遮挡。
- **继续填写**　关闭页面前保存 `measurement-draft.json`。重开原表单，选择“继续填写”，选取文件或粘贴完整草稿。核对安装场次和记录人，再确认替换。页面不会自动保存。替换前请另存当前填写。
- **文件不符**　不完整的草稿、不同纸张、页码或码字的草稿不能恢复。找回原批表单和完整草稿。不要手改引用或使用新批表单套用旧读数。下载文件可能带有 `(1)` 后缀，请核对实际文件名。
- **保留原始资料**　草稿、测量表和布局分开保存，均可能包含记录人信息。草稿只用于恢复。正式表交给 `register`，重开登记用 `check`。每次复核输出另取文件名。

### 手写测量表或使用高级记录

若需要逐枚使用不同量具、独立的 `T_L_S`、平行错层的双条位姿、旋转不确定度或照片引用，保留原始 JSON，直接交给 `register`。
表单不导入这类记录，以免遗漏高级字段。手写时请把同批 `template-reference.json` 的完整对象放入 `template`。
未知读数写 `"unknown"`，不得按模板填为实测。旧表只有名称和版本时，先找回原始打印件与当时的模板。

以下内容仅作合成演练。可在新目录中保存为 `out/bench_A/demo-readings.json`，按后面的命令生成独立测量表。

```json
{
  "schema_version": "1.0.0",
  "provenance": "synthetic",
  "layout_name": "bench-A-01",
  "template": {},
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
    "method": "合成演练，假设条带平面位于玻璃前表面前方 12 mm",
    "glass_thickness": "unknown", "uncertainty": "unknown"
  },
  "installation": {"installation_id": "2026-11-22-a", "installed_utc": "2026-11-22T01:00:00Z", "operator": "tester", "photos": []}
}
```

```powershell
@'
import json
from pathlib import Path

root = Path("out/bench_A")
def read(name):
    return json.loads((root / name).read_text(encoding="utf-8-sig"))

data = read("demo-readings.json")
data["template"] = read("template-reference.json")
with (root / "demo-measurement.json").open("x", encoding="utf-8") as output:
    json.dump(data, output, ensure_ascii=False, indent=2)
'@ | python -
python -m mirror_cli register --template out/bench_A/template.json --measurement out/bench_A/demo-measurement.json --output out/demo-layouts
```

示例命令保留输入，不覆盖已有的 `demo-measurement.json`。日常使用表单可省去此步。

程序生成自定义模板时，单条的顶端中线就是原点。双条优先遵守 `left` 与 `right` 的含义，其他名称按传入顺序从左到右分配。条带名用于坐标系标识，须用字母、数字或下划线，首位是字母或数字，不区分大小写时也必须唯一。

可选：`strips[i].pose.T_L_S`（from `S_<ID>`→`L`）直接给出条带实测位姿。已知玻璃厚度用与边长相同的米制测量对象录入；布局的 `mirror_reference.glass_thickness` 保留米数，`measurement.glass_thickness` 保留工具、分辨率及误差。
`strips[i].tags.<tag_id>.horizontal_m/vertical_m` 逐枚覆盖边长（未覆盖的轴沿用该条带的记录）。标记边长汇总值取已测轴的平均值；单轴已测时仅取这一轴的读数。

## 4. 布局版本化与登记表

`register` 输出 `out/layouts/<layout_id>.json` 与 `index.json`，其中
**`layout_id = <layout_name>--<installation_id>`**，两段都是受限标识（§3 第 6 步），
同时就是文件名。新登记的两段均不得含保留分隔符 `--`，单个连字符可用；历史文件可按已存的两段及原 ID 回读。

- 同一安装记录的内容一致时，重试不会重写原件。旧记录的边长假定按逐枚横纵轴重新统计，原文件保持不变。
- 布局目录单独保存。`index.json` 和 `index.lock` 留给登记程序。输入文件与它们冲突或已有其他项目的索引时，
  保留原文件，换一个独立登记目录。若操作中断，请先核对同名布局是否已经存在。
- **不覆盖历史**：同一 `installation_id` 但内容不同（条带被移动、重贴、重印后复用了旧标识）
  直接拒绝；必须换新的 `installation_id` 登记为新 `layout_id`，旧版本保留。记录文件以
  “不可替换”方式发布（Windows `os.rename`、POSIX `os.link`；不支持时安全失败并可换用支持的文件系统），目标已存在时
  任何情况下都不会被覆盖，即使是无法解析的旧文件也只报错不动它。
- **索引是派生缓存**：`index.json` 在锁内由目录内的记录文件重建并原子写入。若记录文件集合与
  索引不一致（例如进程在发布记录后、刷新索引前被中断），`load_registry` 直接按记录文件返回
  结果而不写回；索引损坏则报错，`load_registry(refresh=True)` 重建；无法解析的记录列入
  `unreadable` 而不被删除。缺少布局编号或索引字段类型不符的 JSON 也列在这里，登记时会提示文件名。同一安装用相同内容重试时，如果登记目录中的索引 JSON 已经截断，
  先把损坏内容另存为 `index.json.damaged`，再重建索引。已有同名备份、索引含陌生字段或类型不符时，
  保留原件，先将整个目录复制到别处核对。
- **并发/中断安全**：索引刷新由操作系统在常驻的 `index.lock` 上加锁串行化（Windows
  `msvcrt.locking`、POSIX `fcntl.flock`）。锁文件是 0 字节、始终存在、**不按时间清理**：锁随持锁
  进程结束由系统自动释放，因此既没有“陈旧锁”也没有误删活锁的风险；同进程内另一线程/句柄同样
  会被阻塞。等待超过 10 s 报契约错误，此时记录本身已安全发布。`load_registry(refresh=True)` 可从记录重建列表。
  要把索引写回磁盘，请用同一份数据重试 `register`。确认登记已停止后，可以清理中断留下的 `*.tmp` 文件。
- Windows 上其他程序占用 `index.json` 时，登记程序会短暂等待，重新检查文件后再尝试更新。
  如果读取或取得登记锁失败，请看提示确认保存状态。「布局记录已保存，索引未更新」表示记录已落盘，
  请保留原布局编号和测量文件。关闭占用索引的程序，
  检查目录写入权限和剩余空间，再用同一份测量数据登记。若提示文件发生变化或已有损坏备份，先复制整个目录核对。
- `check` 核对保存的布局编号和文件中已有的打印清单、位姿、边长与角点关系。与 `register` 一样显示来源、镜面参考与假定项。
  旧档缺少的依据不能从角点倒推。遇到不符时，先找回匹配的表单和模板，保留旧布局以便复查。
- 布局 `template` 随记录保存本次打印配置。每条 `seams` 包含模板中每个接缝及其 `edge_gap_m` 测量对象或 `"unknown"`。重复接缝编号会报错。
- 打印缩放关于条带顶端均匀作用。各接缝以下的标记累计修正量等于实测边距与预计边距之差。预计边距用缩放后的中心距减去相邻两枚标记各自的半边长。
- 两条都未登记绝对位姿时，L 原点为两顶端中点，右减左的顶端高差 δ 分别给出左条 −δ/2、右条 +δ/2。L.x 向右、L.y 向上、L.z 朝相机，角点顺序为左上、右上、右下、左下。
- 只测一个 `T_L_S` 时，以这个顶端为锚点，由横向间距和顶端高差求另一端。相对倾角以 L 系轴表达从左条到右条的旋转。左右按模板的横向位置确定，录入顺序任意。
- 两个 `T_L_S` 都已测量时，角点与公布的相对几何由这两个位姿确定。同时给出独立测量时，间距、高差和旋转必须在所报 `error_estimate_m` 或 `error_estimate_rad` 内一致。未提供误差时仅容许浮点舍入差异。`measurement.strip_relations` 保存直接测量及其原始来源。无直接测量、也无双实测位姿时，对应相对量为 `"unknown"`。
- `coplanarity` 可记录 `checked_coplanar`、`not_coplanar`、`unknown`。已知共面时两条顶端须在同一平面，法线须平行；已知不共面时请测出两条法线的夹角；平行但错面的情况须提供两侧实测位姿。

## 5. 怎样决定下一站放在哪里

### 先核对输入

- `--layout` 可用 template.json 预估，标称尺寸按毫米换算成米，假定 L 系与镜面参考系 M 重合。
  若角点和印刷用的边长、中心坐标或标称间距对不上，请找回生成打印件时的模板，勿手改角点来消除提示。
  登记的 layout.json 则使用各标记在 L 系的四角和记录中的 `T_M_L`。从文件读取时，按已有的模板、打印比例、分轴实测和接缝核对角点。
  未量的轴按标称边长乘该轴打印比例。逐枚实测可以覆盖条带值。登记时保留的锚点、间距、高差与相对转角须能复算出条带位姿。
  两条位姿均实测时，独立读数可在登记的误差范围内不同。遇到冲突，请查回同次安装的模板和原始测量表，勿拼接两次的 `strips`。
  旧档缺少对应依据时，只能按所列角点计算。即使几何一致，也要另行核对实物、安装编号、量具误差和假定项。
  `synthetic` 表示合成，`device` 仅为来源声明。两者均不会自动获得实物资格。
- `--camera` 所用 JSON 应与采集的输出画幅、裁切、相机和焦距对应。宽高为 `width_px`、`height_px`。
  有内参时填写 `fx_px/fy_px/cx_px/cy_px`。也可仅给水平视场角 `hfov_deg` 估算焦距。
  同时提供焦距和水平视场角时，投影采用 `fx_px`。根据主点和焦距计算的角度应与所给角度一致，允许按输入角度的小数位四舍五入。请勿混用不同裁切或画幅下的参数。
  缺主点时使用画幅中心，缺 fy 时用 fx。报告在 `camera_model.derived_fields` 标出推导或默认项。
  `source` 支持 `estimated`、`nominal` 和 `calibrated`。最后一项只是用户声明，本命令不读取或验证标定档案。
  由视场角推得焦距仍标记为估计。针孔投影不含畸变或实际清晰度。
  优先保留原相机文件。也可把本版报告的整个 `camera_model` 对象单独另存并传给 `--camera`。
  命令会按 `derived_fields` 和原始视场角重新推导并核对数值。只摘录 fx 会丢失这项来源信息。
- 横扫可选 `--x-min`、`--x-max`、`--x-step`、`--y`、`--distance` 和 `--frame L` 或 `--frame M`。
  `--distance` 给出所选坐标系的 z 坐标，单位为米。相机朝向该系的负 z 方向。
  自定义姿态用 `--path path.json`，根对象的 `stations` 数组逐站记录 `station_id`、`frame` 和
  完整的 `T`（C → L 或 C → M，按行的右手正交旋转与米制平移）。相机系 C 为 x 右、y 下、z 沿光轴向前。
  M 系站位通过布局的 `T_M_L` 换算，须先核对镜面参考。变换必须为右手正交旋转。
  保留原始精度，手工传递旋转矩阵建议至少保留六位小数，不要把显示时取整的角度或矩阵用于复算。过长路径请分段检查。

### 先读当前路径，再看候选

| 观察 | 如何复查 |
|---|---|
| 完整入画少，或只看见单侧 | 核对缺失的条带和标记号、主点、留边与横扫端点。先居中或收窄范围。背面或相机后方要先核对姿态。 |
| 入画很多但投影太小 | 查看最短边与阈值。缩短距离后再检查两端是否仍然拍全。 |
| 过斜、条带相距太近或约束不足 | 分别检查入射角、前缩比、两侧基线和每条可见数量。换站位后复算整条路径。 |
| `ok` | 原路径每站的可见标记满足现有规则，仍可能有裁切。检查 `projected_inside_count` 和逐枚原因，实拍时还要核对检测和同焦清晰度。 |

每站 `markers` 记录投影边长、前缩比（最短边 / 最长边）、入射角和 `rejection_reasons`。
先判断角点能否投影、四角是否在画内（默认留边 8 px）、是否正对印刷面。入画的正面标记还需
最短边至少为 `--min-tag-px` 的一半（默认 15 px）、前缩比 ≥ 0.2、面积比代理量
`area_ratio = |cos(入射角)|` ≥ 0.2。后三项可能同时失败，`rejection_counts` 不能直接相加。
站位 `min_tag_px` 只统计可见标记。即使不可见，仍可根据逐枚记录找出尺寸不足的原因。

双条带只剩一侧或无标记时为 `insufficient`。可见尺寸低于质量阈值（默认 30 px）、太大（超过 400 px）、
前缩比低于 `--min-foreshortening`（默认 0.5）、入射角超过 60°、每条可见少于 2 枚或两条平均横向间距
低于画宽 15% 等问题会产生 `degraded` 提示。只有原路径每站都 `ok` 才退出 0。
候选试算不会改变原结论和退出码。

再看报告中的 `coverage`。全程至少见过一次的数量为 `seen_tags`，未见编号按条带列入
`never_visible`，`all_visible_stations` 只数全部标记可见的站位。这里的“可见”均指针孔规则。
`layout_evidence.inventory_source` 说明覆盖分母能否对照打印页、模板标记或打印码字。
遇到丢条、漏枚、标记位置与登记位姿或接缝不符，请找回原文件，不要删除没入画的编号。
旧记录缺少独立清单时仅按输入所列标记计算，不能证明全部打印件都已列出。
本命令不检查实物张贴或未给出的测量项目，文件中多处一致的错误也可能无法识别。

例如仍用开头的假设相机，把模板换成 channel_B。取 y = −0.57 m、z = 0.8 m，五站都能
`ok`，全程却只看到 18/38 枚，两端各有缺口。固定 z = 1 m，分别将 y 改为 −0.28 m 和
−0.86 m 做两条横扫。两次各能看到 20 枚，中间 2 枚重叠，合起来能覆盖 38 枚。
按十个站位一起复查时，全程覆盖为 38/38，全部标记可见的站位仍是 0/10。
若任务要求每站看全，不能靠这个并集满足要求。分段之间能否配准、真机能否解码还须另验。

每站 `framing_distance_range_m` 为沿当前光轴移动后、所有角点能入画的 L 原点深度区间。
`min` 为下界，兼容字段 `required_distance_for_all_tags_m` 取同一值。
偏心主点可能使 `max` 有上界，`max: null` 表示无上界，整个区间为 `null` 表示沿该方向无法全部入画。
`summary.common_framing_distance_range_m` 是各站区间的交集。这些区间都只核对取景。

`distance_trial` 仅在 L 系同高、同距、面向条带正面的自动横扫上尝试改变 z。
候选必须在不改变相机、各站 x/y、姿态与阈值的情况下，每站都 `ok` 且每枚标记均可见。
看到 `candidate` 时只替换原命令的 `--distance`，把结果写入另一文件进行复核。
最多试 40 个距离，并限制额外标记投影数为 65,536。未找到、未试算或不适用均不代表无解。
例如同一相机对 channel_B 取 y = −0.57 m，全高入画至少约 1.669 m，30 px 又要求不超过 1.6 m。
可以复查画幅、标记尺寸、分段覆盖条件。同一次对焦还要能看清条带及屏幕虚像（约在两倍镜面距离处），须靠实拍验证。

### 复用报告中的站位

```powershell
python -m mirror_cli visibility --layout out/bench_A/template.json --camera out/bench_A/demo-camera.json --path out/bench_A/nearer.json --output out/bench_A/recheck.json
```

保留布局、相机与路径原件。报告中的 `diagnostic_version`、`layout_evidence`、`camera_model`、
`thresholds` 及逐站 `T`、`T_L_C` 可用来复查。传入新报告时沿用其中站位及两项可配置阈值，显式参数优先。
命令使用本次指定的相机和布局重新投影，不复用旧结论。`reused_path` 列出改变的已记录条件与资格声明、
与旧结果不同的站位序号（从 0 开始）和有差异的汇总项。`input` 和 `distance_trial` 不参加比对。原横扫参数与候选应另跑横扫复核。
报告缺诊断版本或无法恢复阈值时，请找回原件。也可以单独提供只包含 `stations` 的路径，明确指定阈值。
站位由这份路径文件提供，若连站位和旧结果
一起改过，重算一致也无法证明原件未变。请保留原文件，给新报告指定不同的输出位置。
传入 `--path` 后不使用横扫参数（包括 `--distance`），也不生成横扫候选。
要改变距离，可按原报告 `input.raster` 中的参数重新横扫，或另存站位文件并修改相应变换。
更早的报告缺少完整旋转，需要原始路径文件或原横扫命令。任何版本均不据此判断镜面成像或定量资格。

## 6. 未验证事项

- 真实打印缩放与纸张变形只有量具能定，模板本身不保证尺寸。
- 内置标记族尚无检测器实现（PR-06），解码鲁棒性未测。
- PDF 以手写后端生成，已用 PyMuPDF（可选工具）核对页数、MediaBox、文本与像素；
  未在实体打印机上验证。
