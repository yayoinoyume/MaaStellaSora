# 神经网络版自动爬塔（`climb_tower_neural`）Windows 性能 Profiling 指南

本工具链用于对神经网络版自动爬塔进行**全链路性能剖析**，回答两个核心问题：
1. **关键路径的时间到底花在哪了？** —— 精确拆分「等游戏（动画/战斗/页面切换/轮询）」、「MAA Framework C++（截图/OCR/模板匹配/IPC）」、「Python 神经网络推理（NumPy）」、「Python 业务逻辑」与「SQLite/磁盘 I/O」的占比。
2. **混合调用栈（Python + C++）热点在哪？** —— 结合进程内时间线、`py-spy --native` 混合栈与 Windows ETW（WPR）系统级 C++ 栈与线程阻塞（CSwitch）分析，做到有据可依、不闭眼优化。

> 默认关闭时零开销：只有在设置环境变量 `MAA_NEURAL_PROFILE=1` 时才会启用进程内埋点，平时正常运行不会加载 `profiler.py`。

---

## 一、Windows ETW 采样前置配置（必看）

Windows 上跑 ETW（`wpr` / `xperf` / `samply`）以及 `py-spy --native` 混合调用栈采样，必须先完成以下环境检查，否则常见报错为 `Access Denied (0x80070005)`、64 位调用栈截断或无法解析 C++ 符号：

1. **必须以「管理员身份」打开 PowerShell / Windows Terminal**
   - ETW 内核采样（`NT Kernel Logger`）需要 `SeSystemProfilePrivilege`，`py-spy --native` 读取目标进程原生栈需要 `SeDebugPrivilege`。
2. **开启 `DisablePagingExecutive`（防止 64 位内核栈换出导致 StackWalk 截断）**
   - 管理员 PowerShell 执行：
     ```powershell
     wpr -disablepagingexecutive on
     ```
   - **修改后需要重启一次 Windows 生效**（如果原本已是 `1` 则无需重启）。
3. **检查是否有残留的 ETW/WPR 会话**
   - 如果此前有未正常结束的录制，先执行 `wpr -cancel`。
4. **配置符号服务器 `_NT_SYMBOL_PATH`（确保 C++ / 系统 DLL 函数名可读）**
   - 推荐设置为：`srv*C:\SymCache*https://msdl.microsoft.com/download/symbols`
5. **安装 `py-spy`（用于 Python + C++ 混合调用栈火焰图）**
   ```powershell
   pip install py-spy
   ```

### 一键预检与自动修复脚本
在仓库根目录，以**管理员权限**运行：
```powershell
powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\check_windows_etw.ps1
```
如需自动设置 `DisablePagingExecutive`、清理残留 WPR 会话并写入 `_NT_SYMBOL_PATH`，加上 `-Fix`：
```powershell
powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\check_windows_etw.ps1 -Fix
```

---

## 二、Windows 实机采集步骤

### 方式 A：一键协调采集（推荐：同时采集时间线 + ETW + `py-spy --native`）

1. 以**管理员身份**打开 PowerShell，进入仓库根目录。
2. 运行采集脚本：
   ```powershell
   powershell -ExecutionPolicy Bypass -File tools\profile_neural_tower\run_profile_session.ps1
   ```
3. 脚本会打印本次会话目录（位于 `debug\neural_profile\session_<时间戳>\`，已被 `.gitignore` 忽略），并设置环境变量：
   - `MAA_NEURAL_PROFILE=1`
   - `MAA_NEURAL_PROFILE_DIR=<本次会话目录>`
4. **确保你的客户端（MFA / MXU / MaaPiCli）继承上述环境变量**（最简单的方式：在同一个管理员 PowerShell 窗口里启动客户端，或在启动客户端前临时设置这两个环境变量），然后启动「神经网络版自动爬塔」。
5. 脚本会自动检测到 `agent/main.py` 进程 PID，同时拉起：
   - **ETW (`wpr`)**：捕获 MAA Framework C++ Host 进程 + Python Agent 进程的 CPU 采样栈与 `CSwitch`/`ReadyThread` 线程等待事件；
   - **`py-spy record --native --subprocesses`**：捕获 Python + C++ 原生扩展的混合调用栈；
   - **进程内时间线 (`profiler.py`)**：通过 `TaskerEventSink`/`ContextEventSink` + Python 钩子记录每个 Pipeline 节点、`NextList` 等待、OCR/模板匹配、`run_recognition` IPC、`ValueModel.decide` 与 SQLite 落盘耗时。
6. 建议让爬塔完整跑 **1 局（或 3～5 分钟，覆盖背包初始化、潜能选择、商店、事件、战斗）**，然后回到 PowerShell 按 `Ctrl+C`（或使用 `-DurationSeconds 180` 自动结束）完成录制。

### 方式 B：单独用 `samply`（可选，Firefox Profiler 可视化）
如果你安装了 `samply`（同样需要管理员权限），也可以直接对客户端执行：
```powershell
samply record -- <你的客户端启动命令>
```
结束后浏览器会自动打开 Firefox Profiler 展示 C++ 线程时间线与调用栈。

---

## 三、查看时间线与火焰图

录制结束后，会话目录 `debug\neural_profile\session_<时间戳>\` 中会生成：

| 文件 | 用途与查看方式 |
|---|---|
| `feedback_report.md` | **核心文本报告**（关键路径占比、Top 耗时识别/IPC/动作/回调/混合栈、自动告警），直接发回即可做第一轮定位 |
| `feedback_package.zip` | 轻量级打包文件（包含 `feedback_report.md`、`feedback_bundle.json`、`timeline.json`、`pyspy_mixed.raw.txt` 等，不含大体积 `.etl`） |
| `timeline.json` | 打开 [Perfetto UI](https://ui.perfetto.dev/) 拖入即可查看完整时间线（分 10 条轨道展示 MAA C++ Pipeline / NextList 等游戏 / 识别 / 动作 / Python 回调 / IPC / NumPy 推理 / 磁盘 I/O） |
| `pyspy_mixed.raw.txt` | `py-spy --native` 折叠混合调用栈，可拖入 [Speedscope](https://www.speedscope.app/) 查看火焰图 |
| `etw_trace.etl` | Windows ETW 原始数据，用 **Windows Performance Analyzer (WPA)** 打开，可查看 `MAAFramework.dll` / `onnxruntime.dll` / `opencv_world*.dll` 的精确 C++ 栈与线程阻塞（`CSwitch`）原因 |

---

## 四、如何反馈结果

实机测试完成后，请将以下任意一项反馈给我：
1. 直接粘贴 `feedback_report.md` 的全部内容（或上传 `feedback_package.zip`）；
2. 如果在 WPA 中看到某个 MAA C++ 模块（如 `onnxruntime.dll`、`opencv`、`MaaWin32ControlUnit`）CPU/Wait 异常高，可以把 WPA 的 CPU Usage (Sampled) / Thread Wait 截图或导出文本保存为 `etw_wpa_summary.txt` 一并发来。

拿到实机 Profile 数据后，我们会按**「收益最大、改动最小」**的顺序逐项制定优化方案，目标是把关键路径中非「等游戏」的耗时压到最低。
