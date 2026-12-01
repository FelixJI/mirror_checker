# H05 几何标定与独立留出检查

这一步从已登记坐标的板角点和参考镜反射点求出固定配置的相机内参、畸变及屏幕到相机的刚体变换。现场人员负责测量、标注和保留原始记录。实机条目初始状态为 `preliminary`，合成条目始终为 `synthetic`。

## 采集与计量

1. 固定相机、焦点、分辨率、裁切、几何处理、Surface 方向和设备配置。对包内原始 Y 帧标注亚像素中心，写入每帧的 `device_config_hash`。镜像预览、缩放窗口上的坐标需要先还原到原始帧。标定前依据测点精度及误差预算确定每姿态允许的重投影 RMS 和独立距离容差。
2. 使用量过点距和横纵跨度、检查过平整度的标定板。标定板自身坐标以米登记，板面取 z=0。直接拍摄至少三个倾斜且位置有差异的拟合姿态。让点覆盖实际工作视野，在不同画面位置和距离另拍留出组。每张图按同一顺序标注同一组至少六个二维分布的角点。
3. 测有效发光矩形宽、高，记录方向、遮挡区和量具。在矩形内显示至少六个能辨认点序的标记，登记归一化坐标。使用经独立检查的参考反射面，在每次放置时独立取得其在相机坐标系中的单位法线和距离。例如在镜架上布置已测位置的基准标记，并实测标记面到反射面的偏移。地面或机壳到玻璃的读数须按端点及方向换算到 C 系的真实反射面。背镀镜需要处理厚度、重影及选用的反射面，资料不足时停止。
4. 调整参考镜以形成明显不同的反射视角，至少三个拟合姿态及一个预先留出的新姿态。逐姿态拍下同一屏幕点集。另用独立几何测量给出**相机光心到有效屏幕中心的三维直线距离**和容差，以光心位置与矩形中心定位记录支撑这项检查。记录物理初估和量具误差。求解器由反射射线直接求初解，无需把外观估计作为优化输入。
5. 保存设备配置快照、原始帧、点序、量具/测量日期和原始计量记录。每个 `source` 写成能定位到具体记录的标识，例如包、attempt 和 Y 帧的组合或带测点编号的记录路径。留出采集须独立，重复保存同一图像无法构成留出姿态。

## 输入文件

输入是 UTF-8 JSON。所有长度为米，像点为原始图像左上像素**左上角**为原点的连续像素坐标，像素中心为 `(列+0.5, 行+0.5)`。OpenCV 默认角点像素中心为整数，转入时两个分量都加 0.5。输出的 K 与这里的像素边界原点一致。

| 位置 | 字段与取值 |
| --- | --- |
| 顶层 | `schema_version="1.0.0"`、`provenance="device"` 或 `"synthetic"`、会话既有 `device_config_hash`、`image_size_px=[宽,高]`、`max_pose_rms_px`、`board`、`screen` |
| `board` | `source` 指向已测平面板坐标记录；`points_m=[[x,y],…]`；`views=[…]` |
| `screen` | `source` 指向发光矩形测量记录；`width_m,height_m`；`points_uv=[[u,v],…]`；`views=[…]`；`independent_center_distance={"source":记录,"distance_m":实测值,"tolerance_m":容差}` |
| 每个 `views[]` | 全局唯一 `pose_id` 和原始帧 `source`，本帧 `device_config_hash`，`split="fit"` 或 `"holdout"`，`image_points_px=[[x,y],…]`。每个像点与上级点列表按索引一一对应 |
| 每个 `screen.views[]` | 增加 `reference_plane={"source":计量记录,"unit_normal_C":[nx,ny,nz],"offset_m":d}`，平面方程 n·X=d，选择 d>0 的单位法线 |

C 系与原始未镜像图像一致，x 向右、y 向下、z 沿光轴向前。D 系以发光矩形中心为原点，x 向屏幕右、y 向屏幕上、z 指向屏幕观看者。输入屏幕 `(u,v)` 按会话契约向右、向下，D 系对应 `((u−0.5)W,(0.5−v)H,0)`。接入采用 v 向上的 PR-02 仿真屏幕坐标时需取 `1−v`。[会话坐标约定](../contracts/README.md) · [仿真坐标约定](../optics.md)

### 参数不确定度

现场有重复标定、量具误差传播或独立误差预算时，在 `board.parameter_uncertainty` 或 `screen.parameter_uncertainty` 下逐分量登记。每项的 `source` 指向可复核的具体测量记录或预算表行。旧输入可省略该对象，部分记录也可只给已知分量。输出的同名字段包含全部分量；缺项写 `status="unknown"`、单位、输入字段位置和缺测原因。

| 输入对象 | 分量 | 单位与定义 |
| --- | --- | --- |
| `board` | `fx,fy,cx,cy,skew` | `px`，其中 skew 对应 K 第一行第二列 |
| `board` | `k1,k2,p1,p2,k3` | `1`，Brown–Conrady 模型的无量纲系数 |
| `screen` | `rx,ry,rz` | `rad`，C 系三个轴上局部旋转误差向量 δr 的分量；约定 `R_true=Exp([δr_C]×)·R_C_D`，叉乘矩阵的指数表示左乘轴角扰动 |
| `screen` | `tx,ty,tz` | `m`，C 系三个轴上屏幕中心平移误差 `t_true−t_C_D` 的分量 |

下面的数字只演示 JSON 格式。将该对象放在 `screen` 内。

```json
{
  "parameter_uncertainty": {
    "rx": {"status": "reported", "unit": "rad", "basis": "standard_uncertainty", "value": 0.002, "source": "synthetic/example-budget#rx"},
    "tz": {"status": "unknown", "unit": "m", "source": "synthetic/example-fixture", "reason": "缺少光心到基准面的定位误差记录"}
  }
}
```

`basis` 支持单个标准不确定度 `standard_uncertainty` 和绝对误差上界 `absolute_bound`。`value` 为正有限数。误差类型、各分量间相关性及适用范围须保留在来源记录中。重投影 RMS 衡量像点残差，不能代替参数误差估计。固定 `skew` 和 `k3` 为零是模型假设，缺少误差依据时对应不确定度仍为未知。登记完整的误差预算只补充 H05 证据，设备定量资格仍按资格规程评定。

## 求解与归档

使用已安装标定依赖的 Python，在仓库根目录运行下面的 PowerShell 命令。输出目录须为新目录。

```powershell
$env:PYTHONPATH = "python"
python -m mirror_core.calibration_geometry --input geometry-observations.json --output-dir geometry-items
```

相机用平面靶多视图拟合零斜切针孔模型和 Brown–Conrady 畸变系数 `k1,k2,p1,p2`，固定 `k3=0`。留出图仅重新定位标定板。屏幕由独立已知平面反射后的相机射线三角化，随后将实测矩形刚体拟合到三维点。留出参考平面直接使用独立测量，固定相机及屏幕所有参数重新预测像点。[OpenCV 标定和投影定义](https://docs.opencv.org/4.x/d9/d0c/group__calib3d.html)

任一姿态超出预设像素残差、拟合几何退化、留出姿态重复、光路方向错误、独立中心距离超限时，命令返回非零。同一组原始像点出现在拟合与留出两侧时，即使记录标识或计量数字不同，也会被拒绝。内参检查将每姿态六个自由度投影掉后，对按图像宽高、焦距归一化的内参雅可比做奇异值检查。屏幕三角化前迭代反解畸变，将每条相机射线重新投影到原始像点检查反解精度，再逐点检查反射射线的视差。数值条件检查用于发现求解退化；实际可用距离、姿态、画面覆盖及不确定度仍须通过 H05 实物记录界定。

成功时归档 `camera_intrinsics.json` 和 `screen_extrinsics.json`。前者含 K、畸变模型和逐图误差，后者含行主序 `T_C_D`（`P_C=R·P_D+t`，t 单位 m）、使用的参考平面、独立距离偏差和逐姿态误差。随原始观测 JSON 保存两项，按 `kind` 和固定配置号纳入同一标定档。对应的程序性合成用例用独立透视公式及镜面交点生成已知真值，可用下列命令复查。

```powershell
python -m unittest tests.python.test_calibration_geometry
```
