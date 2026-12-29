# 神经网络版自动爬塔（`climb_tower_neural`）Windows 性能 Profiling 指南

本工具链用于对神经网络版自动爬塔进行**全链路性能剖析**，回答三个核心问题：
1. **关键路径的时间到底花在哪了？** —— 精确拆分「等游戏（动画/战斗/页面切换/轮询）」、「MAA Framework C++（截图/OCR/模板匹配/IPC）」、「Python 神经网络推理（NumPy）」、「Python 业务逻辑」与「SQLite/磁盘 I/O」的占比。
2. **每个运行阶段的硬件负载如何？** —— 同步采集 CPU（总占用 + Agent 进程）、GPU（NVIDIA 显存与算力利用率）、内存（系统占比 + Agent RSS）与磁盘读写（KB/s），与时间轴严格对齐。
3. **混合调用栈（Python + C++）热点在哪？** —— 结合剪辑软件风格本地前端、`py-spy --native` 混合栈与 Windows ETW（WPR）系统级 C++ 栈和线程阻塞（CSwitch）分析，做到有据可依、不闭眼优化。

> 默认关闭时零开销：只有在设置环境变量 `MAA_NEURAL_PROFILE=1` 时才会启用进程内埋点，平时正常运行不会加载 `profiler.py`。

---

## 一、Windows ETW 采样前置配置（必看）

Windows 上跑 ETW（`wpr` / `xperf` / `samply`）以及 `py-spy --native` 混合调用栈采样，必须先完成以下环境检查，否则常见报错为 `Access Denied (0x80070005)`、64 位调用栈截断或无法解析 C++ 符号：

1. **必须以「管理员身份」打开 PowerShell / Windows Terminal**
   - ETW 内核采样（`NT Kernel Logger`）需要 `SeSystemProfilePrivilege`，`py-spy --native` 读取目标进程原生栈需要 `SeDebugPrivilege`。
2. **开启 `DisablePagingExecutive`（防止 64 位内核栈换出导致 StackWalk 截断）**
   - 管理员 PowerShell 执行：`wpr -disablepagingexecutive on`（**修改后需重启一次 Windows 生效**）。
3. **清理残留 WPR 会话**：若存在未关闭的录制，先执行 `wpr -cancel`。
4. **配置符号服务器 `_NT_SYMBOL_PATH`**：推荐 `srv*C:\SymCache*https://msdl.microsoft.com/download/symbols`。
5. **安装 `py-spy`**：`pip install py-spy`。

### 一键预检与自动修复脚本
在仓库根目录，以**管理员权限**运行：
```powershell
powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\check_windows_etw.ps1 -Fix
```

---

## 二、Windows 实机采集步骤

1. 以**管理员身份**打开 PowerShell，进入仓库根目录。
2. 运行采集脚本：
   ```powershell
   powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1
   ```
3. **确保你的客户端（MFA / MXU / MaaPiCli）继承终端输出的环境变量**（`MAA_NEURAL_PROFILE=1`、`MAA_NEURAL_PROFILE_DIR=<会话目录>`，最简单的方式是在同一个 PowerShell 窗口里启动客户端），然后启动「神经网络版自动爬塔」。
4. 建议让爬塔完整跑 **1 局（或 3～5 分钟，覆盖背包初始化、潜能选择、商店、事件、战斗）**，然后回到 PowerShell 按 `Ctrl+C`（或启动时传 `-DurationSeconds 180` 自动结束）完成录制。

---

## 三、查看剪辑软件风格时间线与火焰图

录制结束后，会话目录 `debug\neural_profile\session_<时间戳>\` 中会生成：

| 文件 | 用途与查看方式 |
|---|---|
| **`timeline_viewer.html`** | **离线剪辑软件风格时间线工作台（双击即可在浏览器打开）**：顶部总览缩略条 + 同步硬件波形轨（CPU/GPU/内存/磁盘）+ 10 条阶段/线程轨 + 红色时间游标；支持**滚轮缩放、拖拽平移、`Shift+拖拽` 框选任意阶段区间实时算「等游戏 vs MAA C++ vs Python」占比**，点击片段可看详情与子调用，顶部可一键切到热点排行表与 Python+C++ 混合调用栈视图 |
| `feedback_report.md` | **核心文本报告**（关键路径占比、硬件负载统计、Top 耗时识别/IPC/动作/回调/混合栈、自动告警），直接发回即可做第一轮定位 |
| `feedback_package.zip` | 轻量级打包文件（含 `timeline_viewer.html`、`feedback_report.md`、`timeline.json`、`hardware_metrics.jsonl`、`pyspy_mixed.raw.txt` 等，不含大体积 `.etl`） |
| `timeline.json` | 标准 Chrome Trace（含硬件 Counter 轨），也可拖入 [Perfetto UI](https://ui.perfetto.dev/) 查看 |
| `pyspy_mixed.raw.txt` | `py-spy --native` 折叠混合调用栈，可拖入 [Speedscope](https://www.speedscope.app/) 查看火焰图 |
| `etw_trace.etl` | Windows ETW 原始数据，用 **Windows Performance Analyzer (WPA)** 打开查看 Host 端 `MaaFramework.dll` / `onnxruntime.dll` / `opencv` 精确 C++ 栈与 `CSwitch` 线程等待 |

---

## 四、如何反馈结果

实机测试完成后，把会话目录里的 **`feedback_report.md`** 直接发给我（或上传 **`feedback_package.zip`**）；如果你用 `timeline_viewer.html` 框选了某个明显卡顿的阶段或用 WPA 看到了 Host 端 C++ 热点，也可以把截图或数值一并发来。

---

## 五、离线重放：不重新录制也能剖析

日常测试留下的日志已足够定位瓶颈，无需开启埋点：

```powershell
python tools\profile_neural_tower\offline_replay.py --debug-dir "<MaaStellaSora 安装目录>\debug"
```

数据来源与口径：

| 来源 | 内容 |
|---|---|
| `debug/vision/` | 每次 `run_recognition` 一行，文件名含毫秒时间戳与节点名 |
| `debug/maafw*.log` | `Controller.Action.Starting` 即一次截图帧 |
| `debug/agent/*.log` | `开始新一局` 作为局边界 |

输出 `debug/neural_profile/offline_<时间戳>/`：

| 文件 | 用途 |
|---|---|
| `offline_report.md` | 识别占用比例、按类别/批次/节点排行、最慢批次 |
| `offline_timeline.json` | Chrome Trace，可拖入 [Perfetto UI](https://ui.perfetto.dev/) |

判定口径：同一批次内，`run_recognition` 到下一次调用的间隔全部算给前一次调用，
这是关键路径的上界（Agent 必然在等 MAA 返回）；批次之间的空档归入等游戏。
优化目标是压低识别占用比例，而不是压缩等游戏时间。

实测结论与后续路线见 [神经网络爬塔性能剖析](../../docs/zh_cn/perf/神经网络爬塔性能剖析.md)。

---

## 六、一键启动

把下面内容存成安装目录下的 `Profile-NeuralTower.cmd`，双击（会自动请求管理员权限）即可：
脚本会自己拉起客户端、开 ETW，你只需要在游戏里开一局，跑完回窗口按 Enter。

```bat
@echo off
chcp 65001 >nul
set "HERE=%~dp0"
set "REPO=<仓库根目录绝对路径>"
set "PY=C:\Python315\python.exe"

net session >nul 2>&1
if errorlevel 1 (
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%REPO%\tools\profile_neural_tower\run_profile_session.ps1" -SkipPySpy -PythonExe "%PY%" -ClientPath "%HERE%MaaStellaSora.exe"
pause
```

要点：`-ClientPath` 让脚本自己启动客户端，环境变量才会被继承；
`-SkipPySpy` 在没有 py-spy 时跳过混合栈采集，不报错。

---

## 七、接线方式与资源上限（2026-12 修订）

上一版默认开启 ETW，在 27 fps 截图负载下 `CSwitch + ReadyThread` 带栈采集达到约 27 MB/s，
56 分钟写出了 93 GB 的 ETL，而进程内 profiler 因为环境变量没传进 agent 进程，一条记录都没采到。
现在改成：

1. **profiler 用标记文件启动**，不再依赖环境变量继承。
   `run_profile_session.ps1` 会在 `<安装目录>\debug\neural_profile\.arm` 写入本次会话目录，
   agent 里的 `profiler.py` 与 `__init__.py` 都读这个文件；录制结束自动删除。
2. **ETW 默认关闭**。需要 C++ 内核栈时显式加 `-WithETW`。
3. **ETW 瘦身**：只保留 `SampledProfile` 栈，去掉 `CSwitch` / `ReadyThread` / `DiskIO` / `FileIOInit`。
4. **ETL 看门狗**：超过 `-MaxEtlMegabytes`（默认 1024 MB）自动停止录制。
5. **启动后 20 秒自检**：agent 已启动但 `events.jsonl` 仍不存在时直接告警，
   不再出现「跑完才发现没采到」。

常用命令：

```powershell
# 只采进程内时间线（推荐，几 MB 级）
powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1 -SkipPySpy -ClientPath "<安装目录>\MaaStellaSora.exe"

# 需要 C++ 内核栈时
powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1 -SkipPySpy -WithETW -DurationSeconds 180 -MaxEtlMegabytes 512 -ClientPath "<安装目录>\MaaStellaSora.exe"
```
