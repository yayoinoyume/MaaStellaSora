#!/usr/bin/env python3
"""Fuse in-process neural timeline, hardware telemetry, py-spy mixed native stacks,
and ETW metadata into:
  - timeline_viewer.html (offline NLE-style multi-track visual workbench)
  - feedback_report.md (concise text report for optimization)
  - feedback_bundle.json & feedback_package.zip

Usage:
    python tools/profile_neural_tower/analyze_profile.py <session_dir>
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import importlib.util
import json
from pathlib import Path
import re
import zipfile
from typing import Any


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


def _parse_pyspy_raw(path: Path) -> dict[str, Any]:
    """Parse `py-spy record --native --format raw` output into top leaf & mixed stacks."""
    if not path.is_file():
        return {}
    stacks: Counter[str] = Counter()
    leaf_counts: Counter[str] = Counter()
    native_samples = 0
    python_samples = 0
    total_samples = 0

    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.match(r"^(.*)\s+(\d+)$", line)
        if not match:
            continue
        stack, count_str = match.group(1), match.group(2)
        count = int(count_str)
        stacks[stack] += count
        total_samples += count
        frames = [f.strip() for f in stack.split(";") if f.strip()]
        if frames:
            leaf = frames[-1]
            leaf_counts[leaf] += count
            if any(ext in leaf.lower() for ext in (".dll", ".pyd", ".so", "ntdll", "kernel", "maa", "onnx", "opencv", "openblas", "numpy")):
                native_samples += count
            else:
                python_samples += count

    return {
        "source": path.name,
        "total_samples": total_samples,
        "native_leaf_samples": native_samples,
        "python_leaf_samples": python_samples,
        "native_leaf_pct": round(100.0 * native_samples / max(1, total_samples), 2),
        "top_leaves": [
            {"frame": f, "samples": c, "pct": round(100.0 * c / max(1, total_samples), 2)}
            for f, c in leaf_counts.most_common(25)
        ],
        "top_mixed_stacks": [
            {"stack": s, "samples": c, "pct": round(100.0 * c / max(1, total_samples), 2)}
            for s, c in stacks.most_common(25)
        ],
    }


def _parse_pyspy_speedscope(path: Path) -> dict[str, Any]:
    """Parse `py-spy record --native --format speedscope` JSON into hotspot summary."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except json.JSONDecodeError:
        return {}

    frames = data.get("shared", {}).get("frames", [])
    profiles = data.get("profiles", [])
    leaf_weights: Counter[str] = Counter()
    stack_weights: Counter[str] = Counter()
    total_weight = 0.0

    def _fmt_frame(idx: int) -> str:
        if 0 <= idx < len(frames):
            f = frames[idx]
            name = f.get("name", "?")
            file_ = f.get("file", "")
            line = f.get("line")
            if file_:
                short = Path(file_).name
                return f"{name} ({short}:{line})" if line else f"{name} ({short})"
            return name
        return f"frame#{idx}"

    for prof in profiles:
        if prof.get("type") == "sampled":
            samples = prof.get("samples", [])
            weights = prof.get("weights", [])
            for sample, weight in zip(samples, weights):
                if not sample:
                    continue
                total_weight += weight
                leaf_weights[_fmt_frame(sample[-1])] += weight
                stack_str = ";".join(_fmt_frame(i) for i in sample[-12:])
                stack_weights[stack_str] += weight

    return {
        "source": path.name,
        "total_weight": round(total_weight, 2),
        "profile_threads": len(profiles),
        "top_leaves": [
            {"frame": f, "weight": round(w, 2), "pct": round(100.0 * w / max(1e-9, total_weight), 2)}
            for f, w in leaf_weights.most_common(25)
        ],
        "top_mixed_stacks": [
            {"stack": s, "weight": round(w, 2), "pct": round(100.0 * w / max(1e-9, total_weight), 2)}
            for s, w in stack_weights.most_common(25)
        ],
    }


def _detect_suspicious_patterns(summary: dict[str, Any]) -> list[str]:
    alerts: list[str] = []
    breakdown = summary.get("breakdown_ms", {})
    wall_ms = summary.get("wall_ms", 0.0) or 1.0

    ipc_pct = breakdown.get("python_to_maa_ipc", {}).get("pct_of_run", 0.0)
    nn_pct = breakdown.get("python_nn", {}).get("pct_of_run", 0.0)
    py_self_pct = breakdown.get("python_self_estimated", {}).get("pct_of_run", 0.0)
    io_pct = breakdown.get("python_io", {}).get("pct_of_run", 0.0)
    wait_pct = breakdown.get("wait_game_next_list", {}).get("pct_of_run", 0.0)
    reco_pct = breakdown.get("maa_cpp_reco", {}).get("pct_of_run", 0.0)
    pipeline_pct = breakdown.get("pipeline_node", {}).get("pct_of_run", 0.0)

    if reco_pct > 40.0:
        alerts.append(
            f"MAA C++ 识别独占 {reco_pct}%：识别调用次数过多或单次识别过慢，优先看第 6 节的调用次数，合并同帧识别、缩小 ROI 或缓存结果。"
        )
    if pipeline_pct > 20.0:
        alerts.append(
            f"Pipeline 节点等待独占 {pipeline_pct}%：这部分不是 OCR/模板匹配本身，检查 post_delay、post_wait_freezes 与 timeout 是否可缩短。"
        )
    if ipc_pct > 25.0:
        alerts.append(
            f"Python -> MAA IPC (`run_recognition`/`run_task`) 占总耗时 {ipc_pct}%：建议检查高频 OCR/模板匹配节点是否可缩小 ROI、合并识别或缓存结果。"
        )
    if nn_pct > 15.0:
        alerts.append(
            f"Python 神经网络推理 (`ValueModel.decide`/`Actor.read`) 占总耗时 {nn_pct}%：建议检查路由展开数量、NumPy BLAS 线程数或批处理推理。"
        )
    if py_self_pct > 15.0:
        alerts.append(
            f"Python 自身逻辑（不含 IPC）占总耗时 {py_self_pct}%：重点查看 `py-spy --native` 混合调用栈定位热点函数。"
        )
    if io_pct > 5.0:
        alerts.append(
            f"SQLite / 磁盘写入占总耗时 {io_pct}%：建议确认是否可在后台线程异步落盘。"
        )
    if wait_pct < 50.0 and wall_ms > 5000:
        alerts.append(
            f"当前等游戏 (`NextList`) 仅占 {wait_pct}%，距离“关键路径 100% 在等游戏”的理想目标还有较大优化空间。"
        )

    for row in summary.get("top_ipc", [])[:10]:
        hits = row.get("hits", 0)
        misses = row.get("misses", 0)
        if misses >= 20 and misses > hits * 2:
            alerts.append(
                f"高未命中 IPC 识别：`{row['name']}` 命中 {hits} 次 / 未命中 {misses} 次，累计耗时 {row['total_ms']} ms。"
            )
    return alerts


def _generate_viewer_html(
    session_dir: Path,
    *,
    events: list[dict[str, Any]],
    hw_samples: list[dict[str, Any]],
    summary: dict[str, Any],
    pyspy: dict[str, Any],
    alerts: list[str],
    meta: dict[str, Any],
) -> Path | None:
    template_path = Path(__file__).resolve().parent / "viewer_template.html"
    if not template_path.is_file():
        return None
    spans = [
        {
            "track": e.get("track", ""),
            "cat": e.get("cat", ""),
            "name": e.get("name", ""),
            "ts": e.get("ts", 0),
            "dur": e.get("dur", 0),
            "args": e.get("args", {}),
        }
        for e in events
        if e.get("ph") == "X"
    ]
    payload = {
        "meta": meta,
        "summary": summary,
        "spans": spans,
        "hardware": hw_samples,
        "pyspy": pyspy,
        "alerts": alerts,
    }
    raw_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = template_path.read_text(encoding="utf-8").replace("__PROFILE_DATA_JSON__", raw_json)
    out_path = session_dir / "timeline_viewer.html"
    out_path.write_text(html, encoding="utf-8")
    return out_path


def analyze_session(session_dir: Path, *, create_zip: bool = True) -> Path:
    session_dir = session_dir.resolve()
    meta_path = session_dir / "session_meta.json"
    summary_path = session_dir / "profile_summary.json"
    events_path = session_dir / "events.jsonl"
    hw_path = session_dir / "hardware_metrics.jsonl"

    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
    events = _load_jsonl(events_path)
    hw_samples = _load_jsonl(hw_path)

    if not summary and events:
        repo_root = Path(__file__).resolve().parents[2]
        prof_file = repo_root / "agent" / "custom" / "climb_tower_neural" / "profiler.py"
        spec = importlib.util.spec_from_file_location("_neural_profiler_standalone", prof_file)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        summary = mod._build_summary(events, reason="rebuilt_from_jsonl", hw_samples=hw_samples)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    pyspy_raw = _parse_pyspy_raw(session_dir / "pyspy_mixed.raw.txt")
    pyspy_ss = _parse_pyspy_speedscope(session_dir / "pyspy_mixed.speedscope.json")
    pyspy = pyspy_raw or pyspy_ss
    etw_files = sorted(p.name for p in session_dir.glob("*.etl"))
    etw_summary_path = session_dir / "etw_wpa_summary.txt"
    etw_excerpt = etw_summary_path.read_text(encoding="utf-8", errors="ignore")[:8000] if etw_summary_path.is_file() else ""

    alerts = _detect_suspicious_patterns(summary)

    viewer_path = _generate_viewer_html(
        session_dir,
        events=events,
        hw_samples=hw_samples,
        summary=summary,
        pyspy=pyspy,
        alerts=alerts,
        meta=meta,
    )

    bundle = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "session_dir": str(session_dir),
        "meta": meta,
        "summary": summary,
        "pyspy_raw": pyspy_raw,
        "pyspy_speedscope": pyspy_ss,
        "etw_files": etw_files,
        "viewer_html": viewer_path.name if viewer_path else None,
        "alerts": alerts,
    }
    (session_dir / "feedback_bundle.json").write_text(
        json.dumps(bundle, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    lines = [
        "# MaaStellaSora 神经网络版自动爬塔实机 Profile 反馈报告",
        "",
        "## 1. 运行环境与会话概览",
        f"- **采集时间**: `{bundle['generated_at']}`",
        f"- **平台**: `{meta.get('platform', 'unknown')}` | **CPU 核心数**: `{meta.get('cpu_count', '?')}`",
        f"- **Python**: `{str(meta.get('python_version', 'unknown')).splitlines()[0]}`",
        f"- **总运行时间 (Wall Time)**: `{summary.get('wall_ms', 0.0)} ms` ({summary.get('wall_ms', 0.0) / 1000.0:.2f} s)",
        f"- **ETW Trace 文件**: `{', '.join(etw_files) if etw_files else '未采集或未找到 .etl'}`",
        f"- **离线时间线前端**: `{viewer_path.name if viewer_path else '未生成'}`",
        "",
        "## 2. 自动诊断提示",
    ]
    if alerts:
        for alert in alerts:
            lines.append(f"- {alert}")
    else:
        lines.append("- 未触发自动异常阈值告警，请结合下方时间线与热点表分析。")

    lines.extend([
        "",
        "## 3. 关键路径分类占比（等游戏 vs MAA C++ vs Python）",
        "",
        "独占耗时按最内层事件归属，各类别互不重叠、合计约 100%；包含子调用列用于看嵌套总量。",
        "",
        "| 分类 | 独占耗时 (ms) | 包含子调用 (ms) | 占总运行时间比例 |",
        "|---|---:|---:|---:|",
    ])
    total_self = 0.0
    for cat, stats in summary.get("breakdown_ms", {}).items():
        if cat == "python_self_estimated":
            continue
        total_self += stats["pct_of_run"]
        inclusive = stats.get("inclusive_ms", stats["wall_covered_ms"])
        lines.append(f"| `{cat}` | {stats['wall_covered_ms']} | {inclusive} | {stats['pct_of_run']}% |")
    lines.append(f"| **合计** |  |  | **{round(total_self, 2)}%** |")

    hw = summary.get("hardware") or {}
    if len(hw) > 1:
        lines.extend([
            "",
            f"## 4. 硬件负载统计 ({hw.get('sample_count', 0)} 个采样点)",
            "",
            "| 硬件指标 | 平均值 | P95 | 峰值 |",
            "|---|---:|---:|---:|",
        ])
        for k, v in hw.items():
            if isinstance(v, dict):
                lines.append(f"| `{k}` | {v['avg']} | {v['p95']} | {v['max']} |")

    def _add_span_table(title: str, rows: list[dict[str, Any]], show_hits: bool = False) -> None:
        lines.extend(["", f"## {title}", ""])
        if not rows:
            lines.append("_无记录_")
            return
        if show_hits:
            lines.append("| 节点 / 调用 | 次数 | 总耗时 (ms) | 平均 (ms) | P95 (ms) | 最大 (ms) | 命中/未命中 |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|")
            for r in rows[:20]:
                hm = f"{r.get('hits', 0)}/{r.get('misses', 0)}" if ("hits" in r or "misses" in r) else "-"
                lines.append(
                    f"| `{r['name']}` | {r['count']} | {r['total_ms']} | {r['avg_ms']} | {r['p95_ms']} | {r['max_ms']} | {hm} |"
                )
        else:
            lines.append("| 节点 / 调用 | 次数 | 总耗时 (ms) | 平均 (ms) | P95 (ms) | 最大 (ms) |")
            lines.append("|---|---:|---:|---:|---:|---:|")
            for r in rows[:20]:
                lines.append(
                    f"| `{r['name']}` | {r['count']} | {r['total_ms']} | {r['avg_ms']} | {r['p95_ms']} | {r['max_ms']} |"
                )

    _add_span_table("5. Top Python -> MAA C++ IPC 调用", summary.get("top_ipc", []), show_hits=True)
    _add_span_table("6. Top MAA C++ 识别 (`Node.Recognition`)", summary.get("top_maa_reco", []), show_hits=True)
    _add_span_table("7. Top MAA C++ 动作 (`Node.Action` / Delay / Freeze)", summary.get("top_maa_action", []), show_hits=True)
    _add_span_table("8. Top MAA C++ 等游戏轮询 (`Node.NextList`)", summary.get("top_next_list", []), show_hits=True)
    _add_span_table("9. Top Python Agent 回调", summary.get("top_py_callbacks", []))
    _add_span_table("10. Top Python 神经网络推理 (NumPy)", summary.get("top_py_nn", []))
    _add_span_table("11. Top Python 逻辑 / 背包 / UIFlow", summary.get("top_py_logic", []))
    _add_span_table("12. Top Python SQLite / 磁盘 I/O", summary.get("top_py_io", []))

    if pyspy:
        lines.extend([
            "",
            f"## 13. 混合调用栈热点 (`py-spy --native`, 来源: `{pyspy.get('source')}`)",
            "",
            "| 占比 | 样本/权重 | 栈顶函数 (Python / C++ Native) |",
            "|---:|---:|---|",
        ])
        for item in pyspy.get("top_leaves", [])[:20]:
            val = item.get("samples", item.get("weight", 0))
            lines.append(f"| {item['pct']}% | {val} | `{item['frame']}` |")
        lines.extend([
            "",
            "### Top 15 完整混合调用栈",
            "",
            "| 占比 | 样本/权重 | 调用栈 |",
            "|---:|---:|---|",
        ])
        for item in pyspy.get("top_mixed_stacks", [])[:15]:
            val = item.get("samples", item.get("weight", 0))
            lines.append(f"| {item['pct']}% | {val} | `{item['stack']}` |")

    if etw_excerpt:
        lines.extend(["", "## 14. ETW / WPA 摘要节选", "", "```text", etw_excerpt, "```"])

    report_path = session_dir / "feedback_report.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if create_zip:
        zip_path = session_dir / "feedback_package.zip"
        include_names = [
            "timeline_viewer.html",
            "feedback_report.md",
            "feedback_bundle.json",
            "profile_summary.md",
            "profile_summary.json",
            "timeline.json",
            "hardware_metrics.jsonl",
            "session_meta.json",
            "python_stacks.folded.txt",
            "pyspy_mixed.raw.txt",
            "pyspy_mixed.speedscope.json",
            "etw_wpa_summary.txt",
        ]
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fname in include_names:
                fpath = session_dir / fname
                if fpath.is_file():
                    zf.write(fpath, arcname=fname)

    return report_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze MaaStellaSora neural tower profile session.")
    parser.add_argument("session_dir", type=Path, help="Path to debug/neural_profile/<session> directory")
    parser.add_argument("--no-zip", action="store_true", help="Skip generating feedback_package.zip")
    args = parser.parse_args()
    report = analyze_session(args.session_dir, create_zip=not args.no_zip)
    print(f"[OK] Visual NLE timeline viewer: {args.session_dir.resolve() / 'timeline_viewer.html'}")
    print(f"[OK] Feedback report generated:  {report}")
    if not args.no_zip:
        print(f"[OK] Feedback package generated: {args.session_dir.resolve() / 'feedback_package.zip'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
