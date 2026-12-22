# 离线模拟单站回放

在仓库根目录设置 `PYTHONPATH=python` 后可运行以下 Python 代码。工作台的模拟输入 ZIP 内只放 `station.json`。

```python
import json
from pathlib import Path
from mirror_core.station import make_station, replay_station

path = Path("station.json")
path.write_text(json.dumps(make_station("saddle")), encoding="utf-8")
result = replay_station(json.loads(path.read_text(encoding="utf-8")))
print(result["quality"], result["fit"]["cxx"], result["fit"]["cyy"])
```

固定针孔台架使用 PR-02 的 48×32 射线模型。输入是黑、白和 y 后 x 两轴共 32 帧线性相移强度，每帧行主序，图像向右向下，屏幕分数向右向上。模拟可见区域由黑白帧与条带遮挡共同决定，屏幕反射边缘不定义镜子边框。左右各 4 列包含四个独立编码的合成角标，每帧逐像素与固定布局比较，任何可见位移或遮挡均拒收。相移重编码绝对容差 1e-9，要求有效像素至少占净窗口一半。这些是无噪声模拟回归条件。真实标签角点、亚像素运动、位姿与曝光仍须另用实物帧验证。

P 系正 z 朝屏幕。生成时用 reference_plane_p 显式记录安装参考面，其锚点是 P 原点，单位法线可倾斜。求解与成像使用同一参考面，回放将其锚点和法线按 T_M_P 变换到 M 系。缺少安装参考面的模拟输入须重新生成。屏幕原点 D 到 P 原点距离 0.25 m，相机光心距 P 原点 0.18 m。几何取模拟精确值，实际设备不确定度未知。模拟求解没有额外对齐，保留恒等对齐、P 原点与外部指定的刚体 T_M_P。模型交点经过旋转和平移，法线仅旋转。回放保留低阶项及拟合残差，常数高度固定为零。像素列表只包含有效光路，不能用模型交点声明独立高度精度。条带改变拟合窗口，尤其会改变波纹在低阶多项式上的投影。

输入不携带解析曲面与真值法线。station_id 仅用于标识，可修改后回放。此接口只处理 synthetic-station-v1，尚未支持实物单站和定量资格。
