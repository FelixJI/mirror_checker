# 本地镜面工作台与离线回放

使用 Git 检出的仓库和 Python 3.11+，模拟流程只需标准库。Windows 在仓库根目录运行 `.\workbench.ps1`，浏览器打开 [本地工作台](http://127.0.0.1:8765/)。日常回放可离线运行，按 Ctrl+C 停止。脚本从 Git 读取当前提交写入任务，复现实验请使用干净的检出目录。请为每个工作台进程选择独立的任务目录。

1. 选择模拟场景，设置眼点距离与目标距离，开始分析。两者均沿参考面正法线计量，单位为米。默认场景取中心目标点。
2. 拖动帧选择器检查原始黑白帧、条带和两轴相移。法线图使用每个任务自己的水平分量色阶，比较数值请查看回放数据。模型交点不代表实测高度。
3. 在历史中选择任务，调整距离后点「用此包重算」。输入 ZIP、配方、标定、参数、代码和依赖锁一致时复用原任务。完整原包先写入 SQLite，失败时保留原包。重启工作台可恢复中断队列。默认目录为用户目录下的 MirrorChecker，上传及展开内容各限 128 MiB，模拟 station.json 限 8 MiB。
4. 下载报告 ZIP。解压后用浏览器查看 report.html，或在安卓应用选择报告入口导入原 ZIP。安卓只读取 report.json。带 session.json 的已有设备包只做契约检查，报告中的 inspection_only 表示未计算成像指标。模拟相移包单独使用 station.json，不能替代 H03–H09 现场证据。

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
