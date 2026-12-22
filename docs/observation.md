# 局部成像与模拟回归

在仓库根目录设置 `$env:PYTHONPATH='python'`，运行 `python -m unittest tests.python.test_observation`。调用示例

```python
from mirror_core.observation import observe_case, observe_station
from mirror_core.station import make_station

print(observe_case("sphere_neg")["metrics"])
print(observe_station(make_station("cylinder_pos"), 0.8, 1.2)["intervals"])
```

观察坐标沿用镜面参考系 M，长度为米。Scene 的 eye_m 和 target_m 支持偏轴点，y 为相对安装原点的高度，z 为轴向距离。目标平面平行于 M-XY。observe_surface 接受显式高度场、固定参考面、局部矩形孔径和可选的有效性函数。observe_solution 使用求解结果中的固定平面与斜率多项式，保留整体低阶项。模拟单站将固定参考点、法线和局部拟合一同变换到 M 系，沿 M 竖线求交，仅支持变换后仍为单值高度场的安装姿态。站位绕法线旋转会改变结果方向。

对实际与理想镜面分别从眼点经镜面反射，迭代寻找落在同一目标点的视线。以镜面 x、y 为中间变量，中心差分得到目标和单位视线的偏导。视线微分投影至局部正交切平面，水平轴为 +X 的投影。链式求导得到 G（rad/m），再求逆得到反向映射雅可比 J（m/rad）。Mx、My 分别比较两组 G 的列范数。ratio 是 Mx/My，ratio_change 是相对 1 的变化。A 按行存放实际 G 乘理想 J，rotation_rad 为极分解旋转角，shear_rad 为两列的夹角相对直角的收缩量。

仅用于局部平滑、单值、小变形模型。在孔径上至少按 5×5 筛查折叠，并在迭代中检查方向与条件。对解析 RippleSurface 沿 x 每周期至少采样 16 次，超过 4096 个分段或波长小于差分步长的 32 倍时拒绝。离散检查无法证明任意高频表面全域单值。实面交点需要相邻四个有效像素支持，仍只标为模型推断。缺测、折叠、无法收敛或超出局部范围时指标为空。默认报告将眼点与目标 z 各扰动 ±1 mm，取九种组合下的最小、最大值，表示距离敏感性。设备误差、独立真值与 H07 准确度待实测。
## 回归清单

`mirror_core.regression.run_regression()` 每次运行九个合成案例的原有数学检查和局部观察，报告 ±1 mm 距离敏感性。all_passed 仅覆盖合成检查与指标可求性。手机、平板缺数据时各自保留 missing。

可另传入下列结构的字典，按设备、配置、场景和格子分开汇总已得到的实物结果。ratio 和 reference_ratio 用无量纲比值，误差和样本标准差用百分点。repeat 记录同一实验条件下的重复测量，independent 记录独立成像对照。fit_ids 列出参与拟合的全部样本，样本及参考 ID 须跨设备唯一，允许多次使用同一独立参考。调用方须保证 ID 可回溯到物理样本，仍需按 H07 核对来源与独立性。

```json
{"fit_ids":["fit-1"],"records":[
  {"device":"tablet","device_id":"T","config_id":"cfg","scene_id":"s","cell_id":"a","sample_id":"hold-1","role":"independent","ratio":0.98,"reference_id":"camera-1","reference_ratio":0.981}
]}
```

现场汇总只统计输入比值，不从设备包重算。未做 H06 站位分量分解或完整 H07 不确定度传播，不能授予设备资格。
