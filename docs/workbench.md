# 本地镜面工作台与离线回放

使用 Git 检出的仓库和 Python 3.11+，模拟流程只需标准库。Windows 在仓库根目录运行 `.\workbench.ps1`，浏览器打开 [本地工作台](http://127.0.0.1:8765/)。日常回放可离线运行，按 Ctrl+C 停止。脚本从 Git 读取当前提交写入任务，复现实验请使用干净的检出目录。请为每个工作台进程选择独立的任务目录。

## 重开与复算

1. 第一次使用可在「模拟示例」保留理想平面镜，点「开始模拟回放」。横向倍率 Mx 和纵向倍率 My 应接近 1。模拟观察默认取中心目标点，眼点和目标距离是 M 坐标系中的 z 坐标（米），与采集时的相机距离不同。
2. 已有安卓导出的会话时选「导入 ZIP」，保持原包完整。含 session.json 的会话只会得到 `inspection_only` 记录。检查通过不能判断镜面成像或是否需要重采。模拟相移包使用独立的 station.json，仅用于算法诊断。
3. 在「本地任务」中点选一条记录。「历史原包」读取这次任务的原包和距离，不使用示例或文件框里的其他输入。刷新保留地址中选定的任务和基准。直接打开根地址默认显示最近创建的一条。仅当使用同一任务目录时，旧地址才可找回这些记录。
4. 点「用此包重算」。输入 ZIP、配方、标定、参数、代码和依赖锁一致时会复用已有结果。修改距离后可先恢复存档距离，或提交新条件并保留原记录。重新打开旧任务只读归档，重新提交使用当前检出的代码。旧版本不会被自动安装。
5. 展开法线和原始帧，拖动滑杆检查黑白帧、标记和相移。每条记录的法线图按自身水平分量着色，颜色不能直接跨任务比较。模型交点也不代表实测高度。

## 比较两次回放

选择「柱面旋转 90°」并设置眼点 1.5 m、目标 1 m。分析后点「设为对照基准」，把眼点改为 1 m，再点「用此包重算」。基准和当前的宽高比变化（Mx/My − 1）约为 −0.6% 和 −0.5%，差为 **+0.1 个百分点**。换向后差值反号。正值表示相对基准变宽，不能据此判定实物发生形变。Mx 和 My 同比例缩放也可能保持宽高比不变。

展开来源与版本，核对任务、原包、配方、标定、参数、代码、依赖锁和指标版本。同一原包、同一计算口径且两次均有有效模拟推断才提供差值。不同包即使站名相同，也只能分列查阅。会话检查、缺测或记录矛盾时，按提示核对原包或重算。±1 mm 九组距离扰动只描述模型对观察距离的敏感性，不代表设备精度。

## 保存与恢复

下载报告 ZIP 后可解压并离线打开 report.html，或在安卓应用选择报告入口导入原 ZIP（只读取 report.json）。另存「原始包」供复算。保留原包和报告与完整 Git 提交的对应关系，模拟报告不能替代 H03–H09 现场证据。

完整原包先写入 SQLite，失败时保留已入队的原包，重启工作台可恢复中断队列。默认目录为用户目录下的 MirrorChecker，上传及展开内容各限 128 MiB，模拟 station.json 限 8 MiB。

## 命令行

在仓库根目录运行，示例与融合、回归输出使用新文件名。solve 在结果目录内按任务编号输出 job.json、report.zip 和模拟站的 result.json。

```powershell
$env:PYTHONPATH = "python"
python -m mirror_cli station --case cylinder_y --output station.zip
python -m mirror_cli solve station.zip --eye 1 --target 1 --output out
python -m mirror_cli fusion --case saddle --output fusion.json
python -m mirror_cli regression --output regression.json
python -m mirror_cli workbench --directory out
```

回归命令覆盖九个合成案例。可用 `--manifest records.json` 追加独立测量汇总，结构见[观察几何](observation.md)。all_passed 仅指合成回归。真实设备原始帧重算仍待 G0，设备资格按[实物验证协议](human/pr12-protocols-h06-h09.md)判断。

## USB 开发联调

安装 Android 平台工具、在设备授权 USB 调试后，用 `adb devices` 找到序列号。执行 `.\workbench.ps1 -Serial 设备序列号`，如需安装开发 APK 再指定 `-DebugApk .\app-debug.apk`。在该设备浏览器打开同一环回地址，上传已导出的完整 ZIP，下载报告并交由应用打开。脚本退出时清理本次建立的反向端口。USB 拔线后可重新提交同一包。采集和曝光由安卓端独立控制。

[单站输入](station.md) · [分站引导与恢复](scan-guide.md) · [受约束融合](fusion.md)
