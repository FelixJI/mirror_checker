# mirror_checker

用一部安卓手机，检查镜中反射图案有没有横向偏宽或偏窄。先点「全屏试摆」，把白线移到
顶部前摄的位置，记住金环在哪里。首次允许相机后，先处理可能出现的全屏提示，再点
「开始快检」。竖握手机，屏幕朝向镜子，用金环所在的位置对准。手机会显示等距点阵并用
前摄拍摄，离线比较局部横纵点距。大镜子可分处检查。先用「标准」在 25–40 厘米处试，
再选「远距」，把手机拿到距镜约 60 厘米处，对准同一处复测。随身镜照不全时选「小镜」，
从约 20 厘米开始，按新的金环位置重新对准。
拍完可点「记录这次读数」，按位置查看「本轮对照」。记录仅在手机内存中，换镜前先清空。
没有相机也能先试模拟示例。安装方法见[诊断 APK 指南](docs/human/h03-diagnostic-apk.md)，
摆放、读数、复测和重试见[手机快检指南](docs/human/phone-quick-check.md)。

**结果范围**　快检未标定，只描述本次照片中局部图案的比例。不能换算成人体宽高变化，
也不能据此认定镜面平整。更完整的实验流程从首页「诊断工具」进入，安卓负责采集，
电脑用于离线复核、模拟与 SOFAST 参考计算。目标是指定观察位置相对理想平面镜的
横向、纵向成像比例变化（`Mx`、`My`、`Mx/My-1`）。

实施计划见 [docs/plans/SOFAST_安卓镜面检测实施方案_v2.md](docs/plans/SOFAST_安卓镜面检测实施方案_v2.md)。
已支持安卓诊断采集、标定档回传和[离线模拟工作台](docs/workbench.md)。
模拟回放用于核验算法与数据流。实际镜面的定量资格仍待现场验证。

**在电脑上开始**　收到离线包后，使用 Python 3.11 或更高版本运行 `python mirror-checker.pyz`，按终端提示打开本机页面。先用模拟示例练习，再检查会话、回看报告和比较记录。准备程序、指定任务目录与换机重开见[离线工作台指南](docs/workbench.md)。

## 目录结构

| 路径 | 内容 |
| --- | --- |
| `android/contracts`、`android/probe` | 纯 Kotlin 契约与探测模块（JDK 即可测试） |
| `android/app` | 手机快检、诊断 APK：Camera2 能力探测、试开相机流、像素确定的全屏图案、报告导出 |
| `python/mirror_core/` | 契约、坐标变换、会话校验与合成数据生成；PR-05：标记族、可打印条带模板、实测布局登记、路径可见性检查 |
| `python/mirror_core/optics/` | 光学核心（PR-02）：表面族、条纹编解码、正向光线模型、回放求解与合成案例 |
| `python/mirror_cli/` | `validate` / `make-sample` / `simulate` 命令；PR-05：`template` / `register` / `check` / `visibility`；模拟回放 `station` / `solve` / `workbench` / `fusion` / `regression` |
| `schemas/` | 会话、设备、标定、布局、配方、观测与结果的版本化 JSON Schema |
| `tests/` | Python 单元测试与双端共用合成范例包 `fixtures/synthetic_session_v1.zip` |
| `docs/` | 契约规范、上游固定、依赖管理、光学核心规范、实施方案 |
| `native/` | 后续可选 C++/JNI 核心；首版留空 |

## 快速开始

Python（零第三方依赖，需 Python 3.11+）：

```bash
# 校验会话包是否符合数据契约
PYTHONPATH=python python -m mirror_cli validate tests/fixtures/synthetic_session_v1.zip

# 运行全部 Python 测试
PYTHONPATH=python python -m unittest discover -s tests -p "test_*.py" -t .

# 生成明确标注为 synthetic 的合成范例会话
PYTHONPATH=python python -m mirror_cli make-sample --output sample.zip

# 执行标准合成案例：正向仿真 + 回放求解 + 解析交叉验证（PR-02）
PYTHONPATH=python python -m mirror_cli simulate --case sphere_pos --output out/sphere_pos

# 生成本批打印件和本地测量表单，请使用新目录
PYTHONPATH=python python -m mirror_cli template --preset bench_A --output out/bench_A
```

首次准备可按[条带与站位指南](docs/human/h02-h04-strip-template-and-layout.md)用合成相机先试算，
无需打印。准备登记时，打开 `out/bench_A/measurement-form.html` 离线填写，未量完先保存草稿。
核对后导出 `measurement.json`，按指南用 `register` 登记、`check` 重开、`visibility` 检查站位。
重印请另用新目录，重贴或移动条带后请重新测量并更换安装编号。

Android/Kotlin（契约与探测模块只需 JDK 17，Gradle wrapper 自动解析；
`:app` 诊断 APK 需要 Android SDK，无 SDK 时自动跳过）：

```bash
cd android
./gradlew --no-daemon :contracts:test :probe:test   # Windows: gradlew.bat ...
./gradlew --no-daemon :app:assembleDebug            # 需要 Android SDK（CI 提供）
```

诊断 APK 的真机操作步骤（H03）见
[docs/human/h03-diagnostic-apk.md](docs/human/h03-diagnostic-apk.md)。

## 数据契约

单位（米/弧度/纳秒字符串）、坐标系（M/C/D/P/L）、变换方向（`T_A_B` 把
B 系坐标变换到 A 系）、状态枚举、文件清单哈希与明确报错要求，统一见
[docs/contracts/README.md](docs/contracts/README.md)。Python 与 Kotlin
两端强制同一套规则，并共用同一份合成范例包做回归。

## 光学核心（PR-02）

上游 SOFAST 数学（条纹、相位解包、斜率求解）的零依赖公式移植与实跑
对比记录见 [docs/upstream.md](docs/upstream.md)；符号约定、正向仿真、
回放求解、显式近似与验收证据见 [docs/optics.md](docs/optics.md)。
合成案例仅用于数学与解析验证（`provenance: synthetic`），不代表任何
真实镜子的测量结论。

## 许可

Apache License 2.0（见 [LICENSE](LICENSE)）。上游 OpenCSP 固定提交与
复用范围见 [docs/upstream.md](docs/upstream.md)。
