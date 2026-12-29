"""Opt-in performance profiler for the neural auto-tower task.

Enabled only when ``MAA_NEURAL_PROFILE=1`` (or ``true`` / ``yes`` / ``on``).
When disabled this module is never imported and adds zero runtime overhead.

What it captures:
1. MAA Framework C++ Pipeline / NextList / Recognition / Action / Tasker events
   via ``ContextEventSink`` and ``TaskerEventSink`` (distinguishing waiting/polling
   for game transitions vs actual recognition/action work).
2. Python Agent CustomAction / CustomRecognition callbacks and ``ui_flow`` waits.
3. Python -> MAA Framework C++ IPC calls (``run_recognition``, ``run_task``,
   ``get_node_data``, ``override_pipeline``).
4. Key Python compute / I/O phases (``ValueModel.decide``, ``Actor.read``,
   ``JointRuntime.prepare_scoring``, ``FirstOfferBag.visit``, ``ResearchStore``).
5. Synchronized hardware telemetry (System CPU %, Agent Process CPU %, RAM %,
   Agent RSS MB, Disk Read/Write KB/s, and NVIDIA GPU % / VRAM MB when available)
   emitted both to ``hardware_metrics.jsonl`` and as Chrome Trace counters.
6. Optional lightweight in-process Python stack sampling (complementing external
   ``py-spy --native`` and Windows ETW/WPR sampling).

Outputs are written under ``debug/neural_profile/<session>/`` (or
``MAA_NEURAL_PROFILE_DIR`` if set):
- ``events.jsonl``: Crash-safe incremental span/event log.
- ``hardware_metrics.jsonl``: Synchronized hardware telemetry samples.
- ``timeline.json``: Chrome Trace / Perfetto UI compatible timeline (with hardware counters).
- ``profile_summary.json`` / ``profile_summary.md``: Critical-path breakdown.
"""
from __future__ import annotations

import atexit
from collections import Counter, defaultdict
import ctypes
from datetime import datetime
import functools
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

_ENV_ENABLED = "MAA_NEURAL_PROFILE"
_ARM_FILE = ".arm"
_ENV_DIR = "MAA_NEURAL_PROFILE_DIR"
_ENV_PY_SAMPLE = "MAA_NEURAL_PROFILE_PY_SAMPLE"
_ENV_PY_SAMPLE_HZ = "MAA_NEURAL_PROFILE_PY_SAMPLE_HZ"
_ENV_HW_SAMPLE = "MAA_NEURAL_PROFILE_HW_SAMPLE"
_ENV_HW_INTERVAL_MS = "MAA_NEURAL_PROFILE_HW_INTERVAL_MS"

_TRUTHY = {"1", "true", "yes", "on"}

# Track (tid) assignments for clean Perfetto / Chrome Trace visualization.
_TRACKS = {
    "tasker": (1, "01 MAA Tasker Lifecycle"),
    "pipeline_node": (2, "02 MAA C++ Pipeline Nodes"),
    "next_list": (3, "03 MAA C++ Wait/Poll (NextList)"),
    "maa_reco": (4, "04 MAA C++ Recognition (OCR/TM)"),
    "maa_action": (5, "05 MAA C++ Action (Click/Delay/Freeze)"),
    "py_callback": (6, "06 Python Agent Callbacks"),
    "py_ipc": (7, "07 Python -> MAA IPC Calls"),
    "py_nn": (8, "08 Python Neural Inference (NumPy)"),
    "py_logic": (9, "09 Python Logic / Bag / UI Flow"),
    "py_io": (10, "10 Python SQLite / Disk I/O"),
}


def _armed_session_dir() -> str:
    """Read the one-shot arm file so profiling works without inherited env vars."""
    path = Path(__file__).resolve().parents[3] / "debug" / "neural_profile" / _ARM_FILE
    try:
        return path.read_text(encoding="utf-8-sig").strip() if path.is_file() else ""
    except OSError:
        return ""


def is_profiling_enabled() -> bool:
    return os.getenv(_ENV_ENABLED, "").strip().lower() in _TRUTHY or bool(_armed_session_dir())


class _WinHardwareProbe:
    """Zero-dependency Windows hardware sampler using kernel32/psapi ctypes."""

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32),
            ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_uint32),
            ("PageFaultCount", ctypes.c_uint32),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    def __init__(self) -> None:
        self._k32 = ctypes.windll.kernel32
        self._psapi = ctypes.windll.psapi
        self._hproc = self._k32.GetCurrentProcess()
        self._ncpu = max(1, os.cpu_count() or 1)
        self._prev_sys: tuple[int, int, int] | None = None
        self._prev_proc: tuple[int, float] | None = None
        self._prev_io: tuple[int, int, float] | None = None

    @staticmethod
    def _ft_to_int(ft) -> int:
        return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)

    def sample(self) -> dict[str, float]:
        now = time.perf_counter()
        out: dict[str, float] = {}

        idle, kernel, user = self._FILETIME(), self._FILETIME(), self._FILETIME()
        if self._k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            i_val, k_val, u_val = self._ft_to_int(idle), self._ft_to_int(kernel), self._ft_to_int(user)
            if self._prev_sys is not None:
                di = i_val - self._prev_sys[0]
                dk = k_val - self._prev_sys[1]
                du = u_val - self._prev_sys[2]
                total = dk + du
                if total > 0:
                    out["cpu_total_pct"] = round(max(0.0, min(100.0, 100.0 * (total - di) / total)), 2)
            self._prev_sys = (i_val, k_val, u_val)

        c_ft, e_ft, pk_ft, pu_ft = self._FILETIME(), self._FILETIME(), self._FILETIME(), self._FILETIME()
        if self._k32.GetProcessTimes(
            self._hproc, ctypes.byref(c_ft), ctypes.byref(e_ft), ctypes.byref(pk_ft), ctypes.byref(pu_ft)
        ):
            proc_100ns = self._ft_to_int(pk_ft) + self._ft_to_int(pu_ft)
            if self._prev_proc is not None:
                dt = max(1e-6, now - self._prev_proc[1])
                d_sec = (proc_100ns - self._prev_proc[0]) * 1e-7
                out["cpu_proc_pct"] = round(max(0.0, min(100.0, 100.0 * d_sec / (dt * self._ncpu))), 2)
            self._prev_proc = (proc_100ns, now)

        mem = self._MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(mem)
        if self._k32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            out["ram_total_pct"] = float(mem.dwMemoryLoad)

        pmc = self._PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        if self._psapi.GetProcessMemoryInfo(self._hproc, ctypes.byref(pmc), pmc.cb):
            out["ram_proc_mb"] = round(pmc.WorkingSetSize / (1024.0 * 1024.0), 2)

        ioc = self._IO_COUNTERS()
        if self._k32.GetProcessIoCounters(self._hproc, ctypes.byref(ioc)):
            r_bytes, w_bytes = int(ioc.ReadTransferCount), int(ioc.WriteTransferCount)
            if self._prev_io is not None:
                dt = max(1e-6, now - self._prev_io[2])
                out["disk_read_kbps"] = round(max(0.0, (r_bytes - self._prev_io[0]) / 1024.0 / dt), 2)
                out["disk_write_kbps"] = round(max(0.0, (w_bytes - self._prev_io[1]) / 1024.0 / dt), 2)
            self._prev_io = (r_bytes, w_bytes, now)

        return out


class _PosixHardwareProbe:
    """Zero-dependency Linux/POSIX hardware sampler via /proc."""

    def __init__(self) -> None:
        self._ncpu = max(1, os.cpu_count() or 1)
        self._prev_sys: tuple[int, int] | None = None
        self._prev_proc: tuple[float, float] | None = None
        self._prev_io: tuple[int, int, float] | None = None

    def sample(self) -> dict[str, float]:
        now = time.perf_counter()
        out: dict[str, float] = {}

        try:
            parts = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0].split()[1:]
            vals = [int(x) for x in parts]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals)
            if self._prev_sys is not None:
                dt_tot = total - self._prev_sys[0]
                dt_idle = idle - self._prev_sys[1]
                if dt_tot > 0:
                    out["cpu_total_pct"] = round(max(0.0, min(100.0, 100.0 * (dt_tot - dt_idle) / dt_tot)), 2)
            self._prev_sys = (total, idle)
        except OSError:
            pass

        proc_cpu = time.process_time()
        if self._prev_proc is not None:
            dt = max(1e-6, now - self._prev_proc[1])
            out["cpu_proc_pct"] = round(max(0.0, min(100.0, 100.0 * (proc_cpu - self._prev_proc[0]) / (dt * self._ncpu))), 2)
        self._prev_proc = (proc_cpu, now)

        try:
            meminfo = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meminfo[k.strip()] = int(v.strip().split()[0])
            tot = meminfo.get("MemTotal", 0)
            avail = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
            if tot > 0:
                out["ram_total_pct"] = round(100.0 * (tot - avail) / tot, 2)
        except (OSError, ValueError):
            pass

        try:
            for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    out["ram_proc_mb"] = round(kb / 1024.0, 2)
                    break
        except (OSError, ValueError):
            pass

        try:
            r_bytes = w_bytes = 0
            for line in Path("/proc/self/io").read_text(encoding="utf-8").splitlines():
                if line.startswith("read_bytes:"):
                    r_bytes = int(line.split()[1])
                elif line.startswith("write_bytes:"):
                    w_bytes = int(line.split()[1])
            if self._prev_io is not None:
                dt = max(1e-6, now - self._prev_io[2])
                out["disk_read_kbps"] = round(max(0.0, (r_bytes - self._prev_io[0]) / 1024.0 / dt), 2)
                out["disk_write_kbps"] = round(max(0.0, (w_bytes - self._prev_io[1]) / 1024.0 / dt), 2)
            self._prev_io = (r_bytes, w_bytes, now)
        except (OSError, ValueError):
            pass

        return out


class _HardwareSampler:
    """Background hardware telemetry sampler synchronized to profiler's perf_counter origin."""

    def __init__(self, profiler: NeuralProfiler, interval_ms: float = 250.0):
        self._profiler = profiler
        self._interval = max(0.1, min(interval_ms / 1000.0, 5.0))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._probe = _WinHardwareProbe() if sys.platform == "win32" else _PosixHardwareProbe()
        self._nvidia_smi = shutil.which("nvidia-smi")
        self._last_gpu_poll = 0.0
        self._cached_gpu: dict[str, float] = {}

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="neural-profile-hw-sampler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def _poll_gpu(self, now: float) -> dict[str, float]:
        if not self._nvidia_smi or (now - self._last_gpu_poll) < 1.0:
            return self._cached_gpu
        self._last_gpu_poll = now
        try:
            kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "timeout": 0.6,
                "check": False,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = 0x08000000
            res = subprocess.run(
                [
                    self._nvidia_smi,
                    "--query-gpu=utilization.gpu,memory.used,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                **kwargs,
            )
            if res.returncode == 0 and res.stdout.strip():
                parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
                if len(parts) >= 3:
                    self._cached_gpu = {
                        "gpu_util_pct": float(parts[0]),
                        "gpu_vram_used_mb": float(parts[1]),
                        "gpu_vram_total_mb": float(parts[2]),
                    }
        except Exception:
            pass
        return self._cached_gpu

    def _run(self) -> None:
        try:
            self._probe.sample()
        except Exception:
            return
        while not self._stop.wait(self._interval):
            try:
                ts_us = self._profiler._now_us()
                metrics = self._probe.sample()
                gpu = self._poll_gpu(time.perf_counter())
                if gpu:
                    metrics.update(gpu)
                if metrics:
                    self._profiler.record_hardware(ts_us, metrics)
            except Exception:
                continue


class _PythonStackSampler:
    """Lightweight fallback sampler using sys._current_frames() for Python stacks."""

    def __init__(self, hz: float = 100.0):
        self._interval = 1.0 / max(10.0, min(hz, 500.0))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stacks: Counter[str] = Counter()
        self._sample_count = 0

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="neural-profile-py-sampler",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _run(self) -> None:
        self_ident = threading.get_ident()
        while not self._stop.wait(self._interval):
            frames = sys._current_frames()
            captured = []
            for tid, frame in frames.items():
                if tid == self_ident:
                    continue
                parts = []
                cur = frame
                depth = 0
                while cur is not None and depth < 64:
                    code = cur.f_code
                    filename = code.co_filename
                    marker = "climb_tower_neural"
                    idx = filename.find(marker)
                    if idx != -1:
                        filename = filename[idx:]
                    else:
                        filename = Path(filename).name
                    parts.append(f"{code.co_name} ({filename}:{cur.f_lineno})")
                    cur = cur.f_back
                    depth += 1
                if parts:
                    parts.reverse()
                    captured.append(";".join(parts))
            if captured:
                with self._lock:
                    for stack in captured:
                        self._stacks[stack] += 1
                    self._sample_count += 1

    def snapshot(self) -> tuple[int, list[tuple[str, int]]]:
        with self._lock:
            return self._sample_count, self._stacks.most_common(200)


class NeuralProfiler:
    """Thread-safe span/event/hardware recorder and Chrome Trace exporter."""

    def __init__(self, output_dir: Path):
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._origin_ns = time.perf_counter_ns()
        self._wall_start = datetime.now().astimezone().isoformat()
        self._pid = os.getpid()
        self._events_path = self.output_dir / "events.jsonl"
        self._events_fp = self._events_path.open("a", encoding="utf-8")
        self._hw_path = self.output_dir / "hardware_metrics.jsonl"
        self._hw_fp = self._hw_path.open("a", encoding="utf-8")
        self._events: list[dict[str, Any]] = []
        self._hw_samples: list[dict[str, Any]] = []
        self._open_spans: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = defaultdict(list)
        self._installed_hooks: set[str] = set()
        self._finalized = False

        py_sample_enabled = os.getenv(_ENV_PY_SAMPLE, "1").strip().lower() in _TRUTHY
        hz = float(os.getenv(_ENV_PY_SAMPLE_HZ, "100") or "100")
        self._sampler: _PythonStackSampler | None = _PythonStackSampler(hz=hz) if py_sample_enabled else None
        if self._sampler is not None:
            self._sampler.start()

        hw_enabled = os.getenv(_ENV_HW_SAMPLE, "1").strip().lower() in _TRUTHY
        hw_ms = float(os.getenv(_ENV_HW_INTERVAL_MS, "250") or "250")
        self._hw_sampler: _HardwareSampler | None = _HardwareSampler(self, interval_ms=hw_ms) if hw_enabled else None
        if self._hw_sampler is not None:
            self._hw_sampler.start()

        self._write_meta()
        atexit.register(self.finalize, reason="process_exit")

    def _now_us(self) -> float:
        return (time.perf_counter_ns() - self._origin_ns) / 1000.0

    def _write_meta(self) -> None:
        meta = {
            "pid": self._pid,
            "wall_start": self._wall_start,
            "python_version": sys.version,
            "platform": platform.platform(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "argv": sys.argv,
            "output_dir": str(self.output_dir),
        }
        (self.output_dir / "session_meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def record_hardware(self, ts_us: float, metrics: dict[str, float]) -> None:
        sample = {"ts": round(ts_us, 2), **metrics}
        with self._lock:
            self._hw_samples.append(sample)
            self._hw_fp.write(json.dumps(sample, ensure_ascii=False) + "\n")

    def record_span(
        self,
        *,
        track: str,
        category: str,
        name: str,
        start_us: float,
        dur_us: float,
        args: dict[str, Any] | None = None,
    ) -> None:
        tid = _TRACKS.get(track, (99, track))[0]
        event = {
            "ph": "X",
            "pid": self._pid,
            "tid": tid,
            "track": track,
            "cat": category,
            "name": name,
            "ts": round(start_us, 2),
            "dur": round(max(0.0, dur_us), 2),
            "py_tid": threading.get_ident(),
            "args": args or {},
        }
        with self._lock:
            self._events.append(event)
            self._events_fp.write(json.dumps(event, ensure_ascii=False) + "\n")

    def record_instant(
        self,
        *,
        track: str,
        category: str,
        name: str,
        args: dict[str, Any] | None = None,
    ) -> None:
        tid = _TRACKS.get(track, (99, track))[0]
        event = {
            "ph": "i",
            "s": "p",
            "pid": self._pid,
            "tid": tid,
            "track": track,
            "cat": category,
            "name": name,
            "ts": round(self._now_us(), 2),
            "py_tid": threading.get_ident(),
            "args": args or {},
        }
        with self._lock:
            self._events.append(event)
            self._events_fp.write(json.dumps(event, ensure_ascii=False) + "\n")

    def on_maa_notification(self, source: str, msg: str, details: dict[str, Any]) -> None:
        """Convert MaaFramework Starting/Succeeded/Failed notifications into spans."""
        now_us = self._now_us()
        if "." not in msg:
            return
        prefix, _, phase = msg.rpartition(".")
        node_name = (
            details.get("name")
            or (details.get("node_details") or {}).get("name")
            or details.get("entry")
            or prefix
        )

        track_map = {
            "Tasker.Task": ("tasker", "maa_tasker"),
            "Node.PipelineNode": ("pipeline_node", "maa_pipeline"),
            "Node.NextList": ("next_list", "wait_game"),
            "Node.Recognition": ("maa_reco", "maa_cpp_reco"),
            "Node.RecognitionNode": ("maa_reco", "maa_cpp_reco"),
            "Node.Action": ("maa_action", "maa_cpp_action"),
            "Node.ActionNode": ("maa_action", "maa_cpp_action"),
            "Node.WaitFreezes": ("maa_action", "wait_game"),
        }
        track, category = track_map.get(prefix, ("pipeline_node", f"maa_{source}"))
        simple_key = (track, f"{prefix}:{node_name}")

        if phase == "Starting":
            meta = {"msg": msg, "node": node_name}
            if "next_list" in details and isinstance(details["next_list"], list):
                meta["next_count"] = len(details["next_list"])
            with self._lock:
                self._open_spans[simple_key].append((now_us, meta))
            return

        if phase in ("Succeeded", "Failed", "Completed"):
            start_us = None
            meta = {}
            with self._lock:
                stack = self._open_spans.get(simple_key)
                if stack:
                    start_us, meta = stack.pop()
            if start_us is None:
                self.record_instant(
                    track=track,
                    category=category,
                    name=f"{prefix}:{node_name}",
                    args={"status": phase, "source": source},
                )
                return

            meta["status"] = phase
            if "reco_details" in details and isinstance(details["reco_details"], dict):
                rd = details["reco_details"]
                meta["algorithm"] = rd.get("algorithm")
                meta["hit"] = rd.get("hit")
            if "action_details" in details and isinstance(details["action_details"], dict):
                ad = details["action_details"]
                meta["action"] = ad.get("action")
                meta["success"] = ad.get("success")
            if "reason" in details:
                meta["reason"] = details["reason"]

            final_cat = category
            if prefix in ("Node.NextList", "Node.WaitFreezes"):
                final_cat = "wait_game"
            elif prefix.startswith("Node.Recognition") and phase == "Failed":
                final_cat = "maa_cpp_reco_miss"

            self.record_span(
                track=track,
                category=final_cat,
                name=f"{node_name}",
                start_us=start_us,
                dur_us=now_us - start_us,
                args=meta,
            )

    def wrap_callable(
        self,
        fn,
        *,
        track: str,
        category: str,
        name: str | None = None,
        arg_extractor=None,
    ):
        label = name or getattr(fn, "__qualname__", getattr(fn, "__name__", "callable"))

        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            start_us = self._now_us()
            extra: dict[str, Any] = {}
            err_name = None
            try:
                result = fn(*args, **kwargs)
                if arg_extractor is not None:
                    try:
                        extra = arg_extractor(args, kwargs, result) or {}
                    except Exception:
                        extra = {}
                return result
            except Exception as exc:
                err_name = type(exc).__name__
                raise
            finally:
                dur_us = self._now_us() - start_us
                if err_name:
                    extra["error"] = err_name
                self.record_span(
                    track=track,
                    category=category,
                    name=label,
                    start_us=start_us,
                    dur_us=dur_us,
                    args=extra,
                )

        return wrapped

    def flush(self) -> None:
        with self._lock:
            self._events_fp.flush()
            self._hw_fp.flush()

    def export_artifacts(self, reason: str = "task_end") -> None:
        """Write timeline.json, python_stacks.folded.txt, and summary files."""
        with self._lock:
            self._events_fp.flush()
            self._hw_fp.flush()
            events_copy = list(self._events)
            hw_copy = list(self._hw_samples)

        trace_events: list[dict[str, Any]] = [
            {
                "ph": "M",
                "pid": self._pid,
                "tid": 0,
                "name": "process_name",
                "args": {"name": f"MaaStellaSora Agent (PID {self._pid})"},
            }
        ]
        for _, (tid, label) in sorted(_TRACKS.items(), key=lambda kv: kv[1][0]):
            trace_events.append(
                {
                    "ph": "M",
                    "pid": self._pid,
                    "tid": tid,
                    "name": "thread_name",
                    "args": {"name": label},
                }
            )
            trace_events.append(
                {
                    "ph": "M",
                    "pid": self._pid,
                    "tid": tid,
                    "name": "thread_sort_index",
                    "args": {"sort_index": tid},
                }
            )

        for ev in events_copy:
            item = {
                "ph": ev["ph"],
                "pid": ev["pid"],
                "tid": ev["tid"],
                "cat": ev["cat"],
                "name": ev["name"],
                "ts": ev["ts"],
                "args": ev.get("args", {}),
            }
            if ev["ph"] == "X":
                item["dur"] = ev["dur"]
            elif "s" in ev:
                item["s"] = ev["s"]
            trace_events.append(item)

        for s in hw_copy:
            ts = s["ts"]
            if "cpu_total_pct" in s or "cpu_proc_pct" in s:
                trace_events.append({
                    "ph": "C",
                    "pid": self._pid,
                    "name": "HW CPU (%)",
                    "ts": ts,
                    "args": {k: s[k] for k in ("cpu_total_pct", "cpu_proc_pct") if k in s},
                })
            if "gpu_util_pct" in s:
                trace_events.append({
                    "ph": "C",
                    "pid": self._pid,
                    "name": "HW GPU (%)",
                    "ts": ts,
                    "args": {"gpu_util_pct": s["gpu_util_pct"]},
                })
            if "ram_proc_mb" in s or "ram_total_pct" in s:
                trace_events.append({
                    "ph": "C",
                    "pid": self._pid,
                    "name": "HW Memory",
                    "ts": ts,
                    "args": {k: s[k] for k in ("ram_proc_mb", "ram_total_pct") if k in s},
                })
            if "disk_read_kbps" in s or "disk_write_kbps" in s:
                trace_events.append({
                    "ph": "C",
                    "pid": self._pid,
                    "name": "HW Disk (KB/s)",
                    "ts": ts,
                    "args": {k: s[k] for k in ("disk_read_kbps", "disk_write_kbps") if k in s},
                })

        (self.output_dir / "timeline.json").write_text(
            json.dumps({"traceEvents": trace_events, "displayTimeUnit": "ms"}, ensure_ascii=False),
            encoding="utf-8",
        )

        py_samples = 0
        top_stacks: list[tuple[str, int]] = []
        if self._sampler is not None:
            py_samples, top_stacks = self._sampler.snapshot()
            folded_lines = [f"{stack} {count}" for stack, count in top_stacks]
            (self.output_dir / "python_stacks.folded.txt").write_text(
                "\n".join(folded_lines) + ("\n" if folded_lines else ""),
                encoding="utf-8",
            )

        summary = _build_summary(events_copy, py_samples=py_samples, top_stacks=top_stacks, reason=reason, hw_samples=hw_copy)
        (self.output_dir / "profile_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (self.output_dir / "profile_summary.md").write_text(
            _render_summary_markdown(summary),
            encoding="utf-8",
        )

    def finalize(self, reason: str = "process_exit") -> None:
        if self._finalized:
            return
        self._finalized = True
        if self._sampler is not None:
            self._sampler.stop()
        if self._hw_sampler is not None:
            self._hw_sampler.stop()
        try:
            self.export_artifacts(reason=reason)
        finally:
            with self._lock:
                if not self._events_fp.closed:
                    self._events_fp.flush()
                    self._events_fp.close()
                if not self._hw_fp.closed:
                    self._hw_fp.flush()
                    self._hw_fp.close()


def _merge_intervals(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    ordered = sorted(intervals)
    cur_start, cur_end = ordered[0]
    total = 0.0
    for start, end in ordered[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    total += cur_end - cur_start
    return total


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _summarize_hardware(hw_samples: list[dict[str, Any]]) -> dict[str, Any]:
    if not hw_samples:
        return {}
    keys = ("cpu_total_pct", "cpu_proc_pct", "gpu_util_pct", "gpu_vram_used_mb", "ram_total_pct", "ram_proc_mb", "disk_read_kbps", "disk_write_kbps")
    stats: dict[str, Any] = {"sample_count": len(hw_samples)}
    for k in keys:
        vals = [float(s[k]) for s in hw_samples if k in s and s[k] is not None]
        if vals:
            stats[k] = {
                "avg": round(sum(vals) / len(vals), 2),
                "p95": round(_percentile(vals, 95), 2),
                "max": round(max(vals), 2),
            }
    return stats


def _aggregate_spans(events: list[dict[str, Any]], *, track: str | None = None, cat_prefix: str | None = None) -> list[dict[str, Any]]:
    grouped: dict[str, list[float]] = defaultdict(list)
    hits: Counter[str] = Counter()
    misses: Counter[str] = Counter()
    for ev in events:
        if ev.get("ph") != "X":
            continue
        if track is not None and ev.get("track") != track:
            continue
        if cat_prefix is not None and not str(ev.get("cat", "")).startswith(cat_prefix):
            continue
        name = ev["name"]
        grouped[name].append(ev["dur"] / 1000.0)
        args = ev.get("args") or {}
        if "hit" in args:
            if args["hit"]:
                hits[name] += 1
            else:
                misses[name] += 1
        elif args.get("status") == "Succeeded":
            hits[name] += 1
        elif args.get("status") == "Failed":
            misses[name] += 1

    rows = []
    for name, durs in grouped.items():
        total = sum(durs)
        count = len(durs)
        row = {
            "name": name,
            "count": count,
            "total_ms": round(total, 2),
            "avg_ms": round(total / count, 2),
            "p95_ms": round(_percentile(durs, 95), 2),
            "max_ms": round(max(durs), 2),
        }
        if hits[name] or misses[name]:
            row["hits"] = hits[name]
            row["misses"] = misses[name]
        rows.append(row)
    rows.sort(key=lambda r: r["total_ms"], reverse=True)
    return rows


def _exclusive_by_bucket(spans: list[dict[str, Any]], bucket_of) -> tuple[dict[str, float], dict[str, float]]:
    """Split the wall clock into non-overlapping slices, each owned by the innermost span."""
    points: list[tuple[float, int, float, int]] = []
    for index, span in enumerate(spans):
        start = span["ts"]
        end = start + span["dur"]
        points.append((start, 1, -span["dur"], index))
        points.append((end, 0, 0.0, index))
    points.sort()
    exclusive = [0.0] * len(spans)
    stack: list[int] = []
    previous = points[0][0]
    for moment, kind, _size, index in points:
        gap = moment - previous
        if gap > 0 and stack:
            exclusive[stack[-1]] += gap
        previous = moment
        if kind == 1:
            stack.append(index)
        else:
            try:
                stack.remove(index)
            except ValueError:
                pass
    owned: dict[str, float] = defaultdict(float)
    covered: dict[str, float] = defaultdict(float)
    for index, span in enumerate(spans):
        bucket = bucket_of(span)
        if not bucket:
            continue
        covered[bucket] += span["dur"]
        owned[bucket] += exclusive[index]
    return owned, covered


def _build_summary(
    events: list[dict[str, Any]],
    *,
    py_samples: int = 0,
    top_stacks: list[tuple[str, int]] | None = None,
    reason: str = "task_end",
    hw_samples: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    spans = [e for e in events if e.get("ph") == "X"]
    hw_summary = _summarize_hardware(hw_samples or [])
    if not spans:
        return {
            "reason": reason,
            "wall_ms": 0.0,
            "event_count": len(events),
            "breakdown_ms": {},
            "hardware": hw_summary,
            "top_ipc": [],
            "top_maa_reco": [],
            "top_maa_action": [],
            "top_next_list": [],
            "top_py_callbacks": [],
            "top_py_nn": [],
            "py_sample_count": py_samples,
            "top_py_stacks": [],
        }

    min_ts = min(e["ts"] for e in spans)
    max_ts = max(e["ts"] + e["dur"] for e in spans)
    wall_us = max(1.0, max_ts - min_ts)

    by_bucket: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for e in spans:
        start, end = e["ts"], e["ts"] + e["dur"]
        track = e.get("track", "")
        cat = e.get("cat", "")
        if track == "py_nn":
            by_bucket["python_nn"].append((start, end))
        elif track == "py_io":
            by_bucket["python_io"].append((start, end))
        elif track == "py_ipc":
            by_bucket["python_to_maa_ipc"].append((start, end))
        elif track == "py_callback" or track == "py_logic":
            by_bucket["python_callbacks_total"].append((start, end))
        elif track == "maa_reco":
            by_bucket["maa_cpp_reco"].append((start, end))
        elif track == "maa_action":
            by_bucket["maa_cpp_action"].append((start, end))
        elif track == "next_list" or cat == "wait_game":
            by_bucket["wait_game_next_list"].append((start, end))

    def bucket_of(span: dict[str, Any]) -> str:
        track = span.get("track", "")
        cat = span.get("cat", "")
        if track == "py_nn":
            return "python_nn"
        if track == "py_io":
            return "python_io"
        if track == "py_ipc":
            return "python_to_maa_ipc"
        if track in ("py_callback", "py_logic"):
            return "python_callbacks_total"
        if track == "maa_reco":
            return "maa_cpp_reco"
        if track == "maa_action":
            return "maa_cpp_action"
        if track == "next_list" or cat == "wait_game":
            return "wait_game_next_list"
        if track == "pipeline_node":
            return "pipeline_node"
        return ""

    owned, covered = _exclusive_by_bucket(spans, bucket_of)
    wall_ms = wall_us / 1000.0
    breakdown = {}
    for key in set(owned) | set(covered):
        own_ms = owned.get(key, 0.0) / 1000.0
        covered_ms = covered.get(key, 0.0) / 1000.0
        breakdown[key] = {
            "wall_covered_ms": round(own_ms, 2),
            "inclusive_ms": round(covered_ms, 2),
            "pct_of_run": round(100.0 * own_ms / wall_ms, 2),
        }

    py_self_ms = breakdown.get("python_callbacks_total", {}).get("wall_covered_ms", 0.0)
    breakdown["python_self_estimated"] = {
        "wall_covered_ms": round(py_self_ms, 2),
        "inclusive_ms": round(py_self_ms, 2),
        "pct_of_run": round(100.0 * py_self_ms / wall_ms, 2),
    }

    return {
        "reason": reason,
        "wall_ms": round(wall_us / 1000.0, 2),
        "event_count": len(events),
        "span_count": len(spans),
        "breakdown_ms": breakdown,
        "hardware": hw_summary,
        "top_ipc": _aggregate_spans(spans, track="py_ipc")[:25],
        "top_maa_reco": _aggregate_spans(spans, track="maa_reco")[:25],
        "top_maa_action": _aggregate_spans(spans, track="maa_action")[:25],
        "top_next_list": _aggregate_spans(spans, track="next_list")[:25],
        "top_py_callbacks": _aggregate_spans(spans, track="py_callback")[:25],
        "top_py_nn": _aggregate_spans(spans, track="py_nn")[:15],
        "top_py_logic": _aggregate_spans(spans, track="py_logic")[:20],
        "top_py_io": _aggregate_spans(spans, track="py_io")[:15],
        "py_sample_count": py_samples,
        "top_py_stacks": [
            {"stack": s, "samples": c, "pct": round(100.0 * c / max(1, py_samples), 2)}
            for s, c in (top_stacks or [])[:25]
        ],
    }


def _render_table(rows: list[dict[str, Any]], *, show_hits: bool = False) -> str:
    if not rows:
        return "_No spans recorded._\n"
    if show_hits:
        lines = ["| Name | Count | Total (ms) | Avg (ms) | P95 (ms) | Max (ms) | Hits / Misses |",
                 "|---|---:|---:|---:|---:|---:|---:|"]
        for r in rows:
            hm = f"{r.get('hits', 0)} / {r.get('misses', 0)}" if ("hits" in r or "misses" in r) else "-"
            lines.append(
                f"| `{r['name']}` | {r['count']} | {r['total_ms']} | {r['avg_ms']} | {r['p95_ms']} | {r['max_ms']} | {hm} |"
            )
    else:
        lines = ["| Name | Count | Total (ms) | Avg (ms) | P95 (ms) | Max (ms) |",
                 "|---|---:|---:|---:|---:|---:|"]
        for r in rows:
            lines.append(
                f"| `{r['name']}` | {r['count']} | {r['total_ms']} | {r['avg_ms']} | {r['p95_ms']} | {r['max_ms']} |"
            )
    return "\n".join(lines) + "\n"


def _render_summary_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# MaaStellaSora Neural Tower Profile Summary",
        "",
        f"- **Trigger**: `{summary.get('reason')}`",
        f"- **Total Wall Time**: `{summary.get('wall_ms', 0.0)} ms` ({summary.get('wall_ms', 0.0) / 1000.0:.2f} s)",
        f"- **Recorded Events / Spans**: `{summary.get('event_count', 0)}` / `{summary.get('span_count', 0)}`",
        "",
        "## Critical Path & Category Coverage (Exclusive Self Time)",
        "",
        "Each bucket owns only the slices where it is the innermost span, so the percentages add up to ~100%.",
        "",
        "| Category | Exclusive (ms) | Inclusive (ms) | % of Run |",
        "|---|---:|---:|---:|",
    ]
    total_self = 0.0
    for cat, stats in summary.get("breakdown_ms", {}).items():
        if cat == "python_self_estimated":
            continue
        total_self += stats["pct_of_run"]
        inclusive = stats.get("inclusive_ms", stats["wall_covered_ms"])
        lines.append(f"| `{cat}` | {stats['wall_covered_ms']} | {inclusive} | {stats['pct_of_run']}% |")
    lines.append(f"| **Total** |  |  | **{round(total_self, 2)}%** |")

    hw = summary.get("hardware") or {}
    if len(hw) > 1:
        lines.extend([
            "",
            f"## Hardware Telemetry Summary ({hw.get('sample_count', 0)} samples)",
            "",
            "| Metric | Avg | P95 | Max |",
            "|---|---:|---:|---:|",
        ])
        for k, v in hw.items():
            if isinstance(v, dict):
                lines.append(f"| `{k}` | {v['avg']} | {v['p95']} | {v['max']} |")

    sections = [
        ("Top Python -> MAA IPC Calls (`run_recognition` / `run_task`)", summary.get("top_ipc", []), True),
        ("Top MAA C++ Recognitions (`Node.Recognition`)", summary.get("top_maa_reco", []), True),
        ("Top MAA C++ Actions (`Node.Action`: Click/Delay/WaitFreezes)", summary.get("top_maa_action", []), True),
        ("Top MAA C++ NextList Wait/Poll (`Node.NextList`)", summary.get("top_next_list", []), True),
        ("Top Python Agent Callbacks", summary.get("top_py_callbacks", []), False),
        ("Top Python Neural Inference (NumPy)", summary.get("top_py_nn", []), False),
        ("Top Python Logic / Bag / UI Flow", summary.get("top_py_logic", []), False),
        ("Top Python SQLite / Disk I/O", summary.get("top_py_io", []), False),
    ]
    for title, rows, show_hits in sections:
        lines.extend(["", f"## {title}", "", _render_table(rows, show_hits=show_hits)])

    if summary.get("top_py_stacks"):
        lines.extend([
            "",
            f"## Top In-Process Python Sampled Stacks (total samples: {summary.get('py_sample_count', 0)})",
            "",
            "| % | Samples | Stack |",
            "|---:|---:|---|",
        ])
        for item in summary["top_py_stacks"]:
            lines.append(f"| {item['pct']}% | {item['samples']} | `{item['stack']}` |")

    return "\n".join(lines) + "\n"


_active_profiler: NeuralProfiler | None = None


def get_profiler(app_dir: Path | None = None) -> NeuralProfiler | None:
    global _active_profiler
    if not is_profiling_enabled():
        return None
    if _active_profiler is not None:
        return _active_profiler
    override_dir = os.getenv(_ENV_DIR, "").strip() or _armed_session_dir()
    if override_dir:
        out_dir = Path(override_dir)
    else:
        base = Path(app_dir).resolve() if app_dir is not None else Path(__file__).resolve().parents[3]
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_dir = base / "debug" / "neural_profile" / f"run_{stamp}_pid{os.getpid()}"
    try:
        _active_profiler = NeuralProfiler(out_dir)
    except Exception:
        print(f"[profiler] disabled: cannot initialize {out_dir}", file=sys.stderr)
        return None
    return _active_profiler


def install_agent_sinks(agent_server_cls, task_entry: str) -> NeuralProfiler | None:
    """Register TaskerEventSink and ContextEventSink for MaaFramework C++ timing."""
    profiler = get_profiler()
    if profiler is None or "sinks" in profiler._installed_hooks:
        return profiler

    from maa.context import ContextEventSink
    from maa.tasker import TaskerEventSink

    class _ProfileTaskSink(TaskerEventSink):
        def on_raw_notification(self, tasker, msg, details):
            profiler.on_maa_notification("tasker", msg, details or {})
            if msg in ("Tasker.Task.Succeeded", "Tasker.Task.Failed"):
                if not details or not details.get("entry") or details.get("entry") == task_entry:
                    profiler.export_artifacts(reason=msg)

    class _ProfileContextSink(ContextEventSink):
        def on_raw_notification(self, context, msg, details):
            profiler.on_maa_notification("context", msg, details or {})

    profiler._task_sink = _ProfileTaskSink()
    profiler._context_sink = _ProfileContextSink()
    agent_server_cls.add_tasker_sink(profiler._task_sink)
    agent_server_cls.add_context_sink(profiler._context_sink)
    profiler._installed_hooks.add("sinks")
    _install_context_ipc_hooks(profiler)
    _install_ui_flow_hooks(profiler)
    return profiler


def _install_context_ipc_hooks(profiler: NeuralProfiler) -> None:
    if "context_ipc" in profiler._installed_hooks:
        return
    try:
        from maa.context import Context
    except Exception:
        return

    orig_reco = Context.run_recognition

    @functools.wraps(orig_reco)
    def profiled_run_recognition(self, entry, *args, **kwargs):
        start_us = profiler._now_us()
        result = orig_reco(self, entry, *args, **kwargs)
        dur_us = profiler._now_us() - start_us
        hit = getattr(result, "hit", None) if result is not None else None
        algo = getattr(result, "algorithm", None) if result is not None else None
        profiler.record_span(
            track="py_ipc",
            category="maa_ipc_reco",
            name=f"run_recognition:{entry}",
            start_us=start_us,
            dur_us=dur_us,
            args={"entry": str(entry), "hit": hit, "algorithm": str(algo) if algo else None},
        )
        return result

    orig_task = Context.run_task

    @functools.wraps(orig_task)
    def profiled_run_task(self, entry, *args, **kwargs):
        start_us = profiler._now_us()
        result = orig_task(self, entry, *args, **kwargs)
        dur_us = profiler._now_us() - start_us
        profiler.record_span(
            track="py_ipc",
            category="maa_ipc_task",
            name=f"run_task:{entry}",
            start_us=start_us,
            dur_us=dur_us,
            args={"entry": str(entry)},
        )
        return result

    orig_get_node = Context.get_node_data

    @functools.wraps(orig_get_node)
    def profiled_get_node_data(self, name, *args, **kwargs):
        start_us = profiler._now_us()
        result = orig_get_node(self, name, *args, **kwargs)
        dur_us = profiler._now_us() - start_us
        profiler.record_span(
            track="py_ipc",
            category="maa_ipc_meta",
            name=f"get_node_data:{name}",
            start_us=start_us,
            dur_us=dur_us,
            args={"node": str(name)},
        )
        return result

    Context.run_recognition = profiled_run_recognition
    Context.run_task = profiled_run_task
    Context.get_node_data = profiled_get_node_data
    profiler._installed_hooks.add("context_ipc")


def _install_ui_flow_hooks(profiler: NeuralProfiler) -> None:
    if "ui_flow" in profiler._installed_hooks:
        return
    try:
        from . import ui_flow
    except Exception:
        return

    ui_flow.capture = profiler.wrap_callable(
        ui_flow.capture, track="py_logic", category="wait_game", name="ui_flow.capture"
    )
    ui_flow.observe_frame = profiler.wrap_callable(
        ui_flow.observe_frame,
        track="py_logic",
        category="wait_game",
        name="ui_flow.observe_frame",
        arg_extractor=lambda args, kwargs, _: {"entry": str(args[1]) if len(args) > 1 else ""},
    )
    ui_flow.read_until = profiler.wrap_callable(
        ui_flow.read_until,
        track="py_logic",
        category="wait_game",
        name="ui_flow.read_until",
        arg_extractor=lambda args, kwargs, _: {"anchor": str(kwargs.get("anchor", ""))},
    )
    profiler._installed_hooks.add("ui_flow")


def instrument_runtime(runtime, callbacks: dict[str, Any]) -> None:
    """Instrument neural callbacks, model inference, bag scan, and research store."""
    profiler = get_profiler(getattr(runtime, "app_dir", None))
    if profiler is None or "runtime" in profiler._installed_hooks:
        return

    for cb_name, cb in callbacks.items():
        if hasattr(cb, "run"):
            cb.run = profiler.wrap_callable(
                cb.run, track="py_callback", category="py_action", name=f"action:{cb_name}"
            )
        if hasattr(cb, "analyze"):
            cb.analyze = profiler.wrap_callable(
                cb.analyze, track="py_callback", category="py_reco", name=f"reco:{cb_name}"
            )

    try:
        from .value_model import ValueModel
        from .joint._actor import Actor
        from .joint.runtime import JointRuntime

        ValueModel.decide = profiler.wrap_callable(
            ValueModel.decide,
            track="py_nn",
            category="python_nn",
            name="ValueModel.decide",
            arg_extractor=lambda args, kwargs, res: {
                "routes": (res.evaluation or {}).get("evaluation_route_count") if res is not None else None,
                "eval_ms": (res.evaluation or {}).get("evaluation_elapsed_ms") if res is not None else None,
            },
        )
        Actor.read = profiler.wrap_callable(
            Actor.read, track="py_nn", category="python_nn", name="Actor.read"
        )
        JointRuntime.prepare_scoring = profiler.wrap_callable(
            JointRuntime.prepare_scoring,
            track="py_nn",
            category="python_nn",
            name="JointRuntime.prepare_scoring",
        )
    except Exception:
        pass

    try:
        from .bag_setup import FirstOfferBag
        from .research_store import ResearchStore

        FirstOfferBag.visit = profiler.wrap_callable(
            FirstOfferBag.visit, track="py_logic", category="python_logic", name="FirstOfferBag.visit"
        )
        ResearchStore.close_run = profiler.wrap_callable(
            ResearchStore.close_run, track="py_io", category="python_io", name="ResearchStore.close_run"
        )
        ResearchStore.finalize_run = profiler.wrap_callable(
            ResearchStore.finalize_run, track="py_io", category="python_io", name="ResearchStore.finalize_run"
        )
    except Exception:
        pass

    profiler._installed_hooks.add("runtime")
