# PR-12 误差预算实验协议

> 适用：实施方案 v2 §10.3 PR-12（误差传播）、§12.2「不确定度」行、§12.3。
> 功能基线：`2289215`（#18 / PR-04）。本文只给**协议与空白表**（T-09、T-10 见
> [pr12-record-templates.md](pr12-record-templates.md)），不含任何预算数值；
> §6 列出仓库已有的合成证据和尚需的数据/实现。实物协议见
> [pr12-protocols-h06-h09.md](pr12-protocols-h06-h09.md)。

## 0. 目的与输出

误差预算要回答三个问题，并分别给出数字（填 T-10）：

1. 每个误差源对 `Mx`、`My` 的**随机**贡献有多大（标准差）；
2. 每个误差源的**系统偏差**（均值偏移）有多大、方向如何；
3. 两项合起来与候选目标（重复性 ≤ 0.5 个百分点、独立准确度 ≤ 1 个百分点）对照，
   是否足以支持声明的范围。

百分点 = 比例差 ×100（有符号差值保留方向）。重复采样只能缩小随机项，**不能**消除固定系统偏差。

## 1. 误差层级

| 层级 | 含义 | 在一次会话中如何变化 | 平均 N 次后 |
| --- | --- | --- | --- |
| L1 逐帧 | 散粒噪声、屏幕 PWM、滚动快门混帧、时序抖动 | 每帧独立 | 按 1/√N 缩小 |
| L2 逐 attempt | 组内微动、对焦呼吸、温漂 | 每个 attempt 独立 | 按 1/√N 缩小 |
| L3 逐站 | 标记定位位姿、距离读数、支架复位 | 每个站位独立 | 按 1/√N 缩小 |
| L4 共享（逐会话） | 内参、屏幕物理映射、相机—屏幕外参、灰度响应、打印尺度、条带布局、参考平面、镜面安装 | 整个会话**一次扰动，所有站共用** | **不缩小** |
| L5 逐设备/版本 | 厂商更新、相机切换、裁切、几何处理 | 资格失效事件 | 重新标定，不平均 |

规则（§12.2）：L4 参数在一次会话扰动中**共同变化**，不能为每块独立随机化同一套标定；
模型交点与法线来自同一组对应关系，不能当作两类独立观测重复加权。

## 2. 误差源清单与承载字段

| 编号 | 误差源 | 层级 | 承载字段 / 文件 | 现场测量方法 |
| --- | --- | --- | --- | --- |
| E01 | 逐帧相位噪声 | L1 | `frames/*.bin`（raw8）、`recipe.json.repeats` | 同一 attempt 内 `repeats>1` 的帧间差；或 H06-A 的逐像素相位标准差 |
| E02 | 显示—曝光时序（混帧、抖动） | L1 | `attempt.json.frames[].exposure_time_ns / sensor_timestamp_ns / timestamp_source` | H03/H05 黑白切换与编码边缘检查；作为**门槛**处理，不按高斯传播 |
| E03 | 组内微动 | L2 | `observations.json.stationarity.max_corner_motion_px`、`imu.segments` | H06 全部 attempt 的分布；像素→米用标签边长与距离换算 |
| E04 | 标记定位位姿 | L3 | `observations.json.preliminary_pose`（`T_L_C`、`reprojection_error_px`、`assumptions`） | 各站相对于独立位姿基准的平移与旋转误差（m、rad）；平面位姿歧义按 PR-05 预检记录 |
| E05 | 距离约束 | L3 | `DistanceOpticScreen`（M 原点到屏幕中心，§6.3 端点语义） | 尺具 3 次读数的标准差 + 分辨率 + 视差 |
| E06 | 相机内参与畸变 | L4 | `calibration/index.json` 的 `camera_intrinsics` | 留出视角重投影残差；≥ 3 次独立标定的参数离散度 |
| E07 | 屏幕物理映射 | L4 | `device.json.display.effective_luminous.width_m/height_m` | 检查线图案下实测 2 次，工具分辨率 |
| E08 | 相机—屏幕外参 | L4 | `calibration/index.json` 中 `kind=screen_mapping` 等条目所指向的标定文件内的 `T_C_D`（§8.2 逐站结果字段；索引本身不含 `T_C_D`） | 参考镜标定重复 ≥ 3 次的离散度与残差 |
| E09 | 灰度响应 | L4 | `calibration/index.json` 的 `gray_response` | 响应拟合残差、调制度、相位残差图 |
| E10 | 打印尺度 | L4 | `layout.json.strips[].markers[].side_length_m`（横纵分别） | 卡尺量 ≥ 5 枚标签的边长，均值偏差 + 标准差 |
| E11 | 条带布局（间距、原点差、相对倾斜、不共面） | L4 | `layout.json.strip_relations`、`strips[].markers[].corners_layout_m` | H04 实测；直尺 + 塞尺跨两条检查共面性 |
| E12 | 参考平面与玻璃 | L4 | `layout.json.mirror_reference.T_M_L / glass_thickness / uncertainty` | H04 安装基准点与法线、玻璃和界面参数；有效反射面近似按 H07 §3.2 留出验证 |
| E13 | 镜面模型（单反射面 vs 双反射） | L4 | 求解参数（模型选择） | H07 玻璃光学模型留出残差、背镀镜鬼像幅度 |
| E14 | 配方（频率、相移、亮度） | L1/L2 | `recipe.json.patterns[]`、`display` | 改变频率组或亮度后 H06-A 重做；不同配方不共用预算 |
| E15 | 拟合模型形式（阶数、迭代） | L4 | `replay.json.fit.terms`、`solver.iterations`、`poly_order` | 合成案例残差（§6），不随实测平均 |
| E16 | 独立参考链 | 参考侧，按源分层 | T-03 ～ T-05 | 逐次互换噪声与复装、独立相机、参考镜、玻璃及几何残差；按实物协议 §3.3 传播到比例或剪切 |
| E17 | 报告场景定义（眼点、目标、`ReferencePlane`、视角度量） | 按实际共用输入登记 | 报告文件、`layout.json.mirror_reference` | H07 几何测量误差；`ReferencePlane` 来自镜面安装几何而非靶板平面；所有比较必须使用同一场景 |

## 3. 现场测量方法（填 T-09）

每个源记录：层级、承载字段、工具与分辨率、样本数、σ（随机）或界限、偏差估计。
最低要求：

- E01/E03：来自 H06-A 的 10 个 attempt，不得用更少样本估计标准差。
- E04：各站实测 `T_L_C` 相对独立基准的平移（m）、小旋转（rad）分量及协方差或界限，注明坐标系与基准不确定度；同站 ≥ 2 个 attempt 的离散度用于识别组内噪声；`reprojection_error_px`
  只是辅助，平面位姿假设须从 `assumptions` 读出并记入 T-09。
- E05：尺具分辨率、读数次数、视差估计；端点定义写入备注。
- E06/E08：PR-06 解算的留出残差；重复标定 ≥ 3 次。只有一次标定时，σ 记「未知」，
  用留出残差作为下界，并在 T-10 备注中声明。
- E10：横纵向分别量；模板名义值不能替代实测（§4.4）。
- E11/E12：按 H04；`coplanar_assumption` 若为假定而非实测，按界限计入。
- E16：记录逐格逐向参考区间和 U_ref（百分点），剪切另用 rad。注明零点试验已覆盖和需另加的来源，记录共享量的实测依据。
- 量不到的源写「未知」，在 T-10 中按「未约束」列出，不得按 0 处理。

## 4. 传播方法

### 4.1 Level 0：一阶敏感度（合成 harness，可在无实物时执行）

用仓库现有正向模型与回放求解生成「真值 + 扰动观测」，逐源求敏感度
`S_p = ∂Mx/∂p`、`∂My/∂p`（中心差分，步长取 `2σ_p` 或写明的固定步）。
现有接口（`python/mirror_core/optics/`）：

```python
from dataclasses import replace
from mirror_core.optics import forward, solve
from mirror_core.optics.forward import Camera, Screen
from mirror_core.optics.surfaces import CylinderSurface

cam = Camera(center_m=(..., ..., ...), image_width_px=..., image_height_px=..., focal_length_px=...)
screen = Screen(center_m=(..., ..., ...), width_m=..., height_m=...)
surface = CylinderSurface(radius_m=..., sign=..., axis="x")  # 真值表面（或 Plane/Sphere）
truth = forward.trace_scene(surface, cam, screen)

# E06 内参：保持强度不变，按扰动后的相机重新生成每像素射线
pert_cam = replace(cam, focal_length_px=cam.focal_length_px * (1 + dp))
obs = [replace(o, ray_direction=pert_cam.pixel_ray(*o.pixel)) for o in truth.observations]
case = replace(truth, camera=pert_cam, observations=tuple(obs))

# E07/E08 屏幕映射与外参：replace(case, screen=replace(screen, width_m=..., center_m=...))
# E12 参考平面：solve_from_observations(..., reference_plane=((0, 0, dz), (0, 0, 1)))
# E01/E09 相位与响应噪声：对 o.y_intensities / o.x_intensities 加噪后再解码
res = solve.solve_from_observations(case, reference_plane=surface.reference_plane)
```

`reference_plane` 是真值表面自己的名义基准平面（见 `python/mirror_core/optics/cases.py`
的 `run_case`），即外部距离/姿态约束。扰动真值与扰动求解端必须一致地处理：内参误差
只改**求解端**的射线，不改真值；
屏幕尺寸误差只改求解端的 `screen`；只有参考平面同时影响两侧时才按两侧处理，并写明。
当前可输出的敏感度量：`res.fit.cxx/cxy/cyy`、逐像素 `normal_m`、`slope_xy`；
`Mx/My` 敏感度依赖 PR-09（§6）。

### 4.2 Level 1：分层蒙特卡洛

1. 对每个 L4 源，**每次实现只抽一个值**，全部站共用；L3 每站一个值；L1/L2 每帧/每组一个值。
   禁止在站间独立随机化同一套标定。
2. 实现数 N ≥ 500（95% 区间的分位数估计需要此量级）；固定随机种子并写入 `parameter_hash`。
3. 输出：`Mx`、`My` 的标准差、2.5%/97.5% 分位、均值偏移；先逐源单独扰动（一次一源），
   再全部合成。逐源贡献 `c_p = 100 S_p · σ_p（比例换算为百分点）`，与蒙特卡洛结果互相核对。
4. 同一打印、装夹或标定参数引起的相关性须记录共同来源及协方差依据。以同一扰动传播至使用它的各项。无联合分布依据时，对容许的扰动组合取保守界限。

### 4.3 共享误差的合成规则

- 单站一次结果：`y = f(p_L4, p_L3, p_L2, p_L1)`。
- 固定重复（单个 attempt）：`Var_fixed = σ_L1² + σ_L2²`；重摆单个 attempt：`Var_remount = Var_fixed + σ_L3²`；
  跨会话/跨日再加 `σ_L4²`。H06-A/B 直接给出前两项。
- 以每站 k 个 attempt 的均值为统计单位时（H06-B 的 k = 2）：`Var(均值) = Var_fixed / k + σ_L3²`，
  反推 `σ_L3² = Var(均值) − Var_fixed / k`；不得把均值方差直接当作单个 attempt 的方差。
  这些方差分别由 Mx、My 的输出换算为百分点²。T-02 记录各自开方后的经验 L3 标准差（百分点）；估计 ≤ 0 时记录未检出及实物协议 §2.3 的 95% 上界。
- T-10 采用自下而上的物理传播形成 L3 预算：以独立测得的 E04 位姿输入（m、rad）、E05 距离输入（m）及其他已识别的站位输入联合传播，保留相关性，同一测量驱动多个参数时只扰动一次。另列其输出标准差与 T-02 的经验 L3 对照；经验值或上界均不作为输入乘敏感度，也不加入随机合计。物理输入缺失或实测与传播的差异无法解释时，标记未约束。
- N 站平均：`Var(mean_N) = (σ_L1² + σ_L2² + σ_L3²) / N + σ_L4²` —— L4 **不随 N 缩小**。
- 对单条链独立随机贡献可按方和根合成。系统偏差保留方向；仅知界限时传播上下界。标识输出为 SOFAST 本身、独立参考或两者差值。
- H07 按格与方向计算 d = 100(M_SOFAST−M_ref)，两端均用百分点。构建真实差值区间时，将两链的有符号误差（估计值减真值）相减；若差值误差区间为 [l,h]，真实差值区间为 [d−h,d−l]。互换噪声、复装、独立相机与参考镜残差进入参考侧，按实物协议 §3.3 区分随机量和系统界限。SOFAST 的独立误差进入 SOFAST 侧。E16 不加入设备自身的重复性。
- 仅有共同物理输入及协方差证据时才在联合传播中利用抵消。例如两链确实使用同一次布局测量时，按同一实测参数扰动两侧；差值方差为 V_S + V_R − 2Cov(S,R)，使用相同单位。源编号、同一镜子或相似残差不能证明抵消。无独立或相关证据时，传播容许的最坏组合。需要逐格 95% 差值区间时使用有依据的联合分布或同时覆盖的输入界限（例如两侧各 97.5% 的边际区间用并集界保证至少 95% 联合覆盖），不可把两个边际 95% 区间相减后直接宣称相同覆盖率。剪切按同法以 rad 另算。

### 4.4 Level 2：区间覆盖率的实证检查

1. 用 H06-A/B 的实测离散度对照预测的随机项；重摆分量对照 L3 预测。
2. 用独立留出平面及有独立真值界限的观测检查所报区间；对没有已知真值的样品只报告两链相容性。记录独立采集单位、n、命中数与覆盖水平；n < 10 不报告覆盖率，同照片的多个格不作独立样本。

3. 固定系统偏差只能由 H07 这类独立参考发现；重复采样不能替代。

### 4.5 解析核对项（用于校验 Level 0 的量级）

- 用相同装夹的理想平面检查横纵几何因子均为 1、格角修正为 0；已知平移或倾斜时，按实物协议 §3.2 对两套装夹的独立三维测量逐角点重算，再与留出复装照片比对。

- 深度—斜率耦合：基准平面偏离 1 mm 时法线出现 > 10× 的可测系统偏差
  （[docs/optics.md](../optics.md) §4.1，`test_reference_plane_must_match_external_constraint`）。
  E05/E12 对比例的敏感度通常远大于逐帧噪声，预算表中不得把二者同等对待。
- 打印尺度：`M` 对参考尺度误差近似一阶线性；横纵尺度误差分别进入 `Mx`、`My`，
  并直接进入 `Mx/My`。

## 5. 预算汇总与门槛判定（T-10）

1. 逐源列出 `S_p`、`σ_p`、`c_p`（Mx、My 分列）、`b_p`、相关源与「未知/未约束」。
2. 按 §4.3 分别汇总设备误差、参考误差及两链差值区间，注明量纲、区间覆盖口径与相关性。角度、像素、长度均先经传播，尺度结果用百分点，剪切用 rad。未知项列为未约束。
3. 候选门槛分别用于对应的量：
   - SOFAST 重复性标准差 ≤ 0.5 个百分点，设备系统偏差最坏绝对界限加随机标准差 ≤ 1 个百分点；
   - 参考侧 U_ref ≤ 1/3 个百分点，H07 留出样品逐格逐方向的差值区间落入 [−1,+1] 个百分点；
   - 影响声明的未约束源使该范围仅能标为 diagnostic。

4. 记录最差情况与系统趋势；标定拟合数据不兼任验证数据。
5. 任何算法改动后重算手机、平板与合成样例（PR-12 验收），比较 T-10 前后差异。

## 6. 仓库已有证据与尚缺项

**已有（合成，`provenance=synthetic`，只证明数学实现，不代表实物）**：
`docs/optics.md` §5 的案例误差表与 §4.1 的显式近似（基准平面 1 mm → 法线 > 10× 系统偏差；
波纹向二次项泄漏 −5.75%，预算 15%；3 轮迭代收敛）。这些是 E12/E15 的实现级证据。

**尚需数据**：全部 E01–E17 的现场测量（T-09 空白）；H06 方差分量；H07 零点核验。

**尚需实现**：
- PR-07：真实会话 → 单站点/法线/斜率（当前 `solve` 返回 2）；
- PR-09：`Mx/My` 与区间（没有它无法定义 `S_p`）；
- PR-06：内参与外参的协方差或重复标定离散度；
- PR-12 后续：Level 0/1 harness 代码、`parameter_hash` 纳入随机种子、回归清单自动重算。

## 7. 执行顺序

1. 现在：按 §2/§3 开始采集能测的 L4 源（E07、E10、E11、E12、E16 的参考链部分）。
2. PR-07/09 可用：Level 0 敏感度 → H06 方差分量 → Level 1 → T-10 初版。
3. H07 完成后：Level 2 覆盖率检查，更新 T-10 与资格判定。
