# PR-11 合成多站融合

在仓库根目录的 PowerShell 运行以下命令。

```powershell
$env:PYTHONPATH = 'python'
python -m unittest tests.python.test_fusion
python -c "from mirror_core.fusion import simulate_fusion; print(simulate_fusion('saddle')['fit'])"
```

`simulation_blocks(name)` 把 PR-07 同一份合成回放的有效交点裁为三个有重叠的窗口，分别转入 0°、90°、180° 的局部系，并人为遮掉第 24 列。图中标记条本身在单站阶段已被掩掉，覆盖率的分母是剩余候选点数，不可用作镜面面积覆盖率。每个缺测站点保留在 missing，不生成插值样本。模拟验证点云变换和合并，独立重采和实物精度需 H08。

`fuse_stations(stations, grid_m)` 接受用同一 installation_id、layout_id、reference_id 登记的合成回放。每站用 T_M_P 把 point_p_m 转成 M 系，normal_p 只转旋转部分。每条像素记录须附 site_id，对应 grid_m 预登记的 M 系 [x,y] 米坐标。默认允许 1 微米横向偏差，适用于已知对应关系的模拟。外部标准差 pose_sigma 按 z 平移（米）、绕 M 系 x 和 y 转角（弧度）排列。sigma_z_m 和 sigma_slope 分别为模型交点纵深和单轴斜率的模拟标准差。示例值仅供合成检查。

固定平面内平移和偏航，用共同格点的高差与斜率差在近轴条件下一阶联合解算其余三个自由度，外部先验参加加权最小二乘。要求每条连通边至少三个公共点，微调不超过各自先验的三倍标准差，精确刚体变换后的重叠差不超过合成标准差的四倍。重叠点对可能相关，阈值用于模拟筛查，不可解释为实测置信区间。

按逆方差合并后联合拟合斜率，面形约定为 cx·x + cy·y + cxx·x² + cxy·xy + cyy·y²。保留每点斜率残差。常数项不可观，z0 为 null。所有交点均来自模型，结果固定为 synthetic、qualified=false。
