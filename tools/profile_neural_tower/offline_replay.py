"""Offline replay of finished neural-tower runs from the MaaStellaSora debug logs.

The live profiler needs MAA_NEURAL_PROFILE=1 before a run starts. This script reads
what every run already leaves behind, so a slow session can be audited without
replaying it:

* debug/vision/*.jpg - one file per Python -> MAA run_recognition call, named with a
  millisecond timestamp and the node that produced it.
* debug/maafw*.log  - MAA Framework host log, one Controller.Action.Starting event
  per screencap frame.
* debug/agent/*.log - Python agent log, one "开始新一局" line per run.

It writes a Chrome Trace timeline plus a markdown report that splits wall clock time
into "Python -> MAA recognition calls" versus everything else (game wait, clicks,
animation).
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import json
import re
import statistics
import sys
from pathlib import Path


VISION_RE = re.compile(
    r"^(?P<stamp>\d{4}\.\d{2}\.\d{2}-\d{2}\.\d{2}\.\d{2}\.\d{3})_(?P<node>.+?)(?:_\d+)?(?:_agent)?\.(?:jpg|png)$")
AGENT_RE = re.compile(r"^(?P<stamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\|(?P<level>\w+)\|(?P<logger>[^|]*)\|")
MAAFW_RE = re.compile(r"^\[(?P<stamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\]")
SCREENCAP_RE = re.compile(r"\[message=Controller\.Action\.Starting\]")

BURST_GAP_SECONDS = 0.8
CATEGORIES = (
    ("bag_notes", ("背包_识别音符", "背包音符", "NoteOCR", "音符")),
    ("potential", ("潜能",)),
    ("shop", ("商店", "购物", "货架")),
    ("settlement", ("结算", "保存")),
    ("result", ("结果页",)),
    ("wallet", ("金币", "钱包")),
    ("other", ()),
)
TRACKS = {"run": 1, "recognition": 2}


def category_of(node: str) -> str:
    for name, needles in CATEGORIES:
        if any(needle in node for needle in needles):
            return name
    return "other"


def parse_vision(directory: Path) -> list:
    calls = []
    if not directory.is_dir():
        return calls
    for entry in directory.iterdir():
        match = VISION_RE.match(entry.name)
        if not match:
            continue
        stamp = dt.datetime.strptime(match["stamp"], "%Y.%m.%d-%H.%M.%S.%f")
        node = match["node"]
        calls.append(dict(ts=stamp, node=node, category=category_of(node)))
    calls.sort(key=lambda item: item["ts"])
    return calls


def open_log(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


def parse_screencap_frames(path: Path) -> list:
    frames = []
    with open_log(path) as handle:
        for line in handle:
            head = MAAFW_RE.match(line)
            if not head or not SCREENCAP_RE.search(line):
                continue
            try:
                frames.append(dt.datetime.strptime(head["stamp"], "%Y-%m-%d %H:%M:%S.%f"))
            except ValueError:
                continue
    frames.sort()
    return frames


def parse_agent_runs(directory: Path) -> list:
    runs = []
    if not directory.is_dir():
        return runs
    for path in sorted(directory.glob("*.log")):
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    match = AGENT_RE.match(line)
                    if not match or "开始新一局" not in line:
                        continue
                    runs.append(dict(ts=dt.datetime.strptime(match["stamp"], "%Y-%m-%d %H:%M:%S"),
                                     source=path.name))
        except OSError:
            continue
    runs.sort(key=lambda item: item["ts"])
    return runs


def split_bursts(calls: list) -> list:
    bursts, current, previous = [], [], None
    for index, call in enumerate(calls):
        if previous is not None and (call["ts"] - previous).total_seconds() > BURST_GAP_SECONDS:
            bursts.append(current)
            current = []
        current.append(index)
        previous = call["ts"]
    if current:
        bursts.append(current)
    return bursts


def attribute(calls: list, bursts: list) -> list:
    costs = [0.0] * len(calls)
    for burst in bursts:
        spans = [(calls[burst[k + 1]]["ts"] - calls[burst[k]]["ts"]).total_seconds()
                 for k in range(len(burst) - 1)]
        for k, span in enumerate(spans):
            costs[burst[k]] = max(0.0, span)
        if burst:
            tail = statistics.median(spans) if spans else 0.0
            costs[burst[-1]] = max(0.0, tail)
    return costs


def pick_maafw_log(debug_dir: Path, explicit) -> Path:
    if explicit is not None:
        return explicit if explicit.exists() else None
    candidates = [item for item in debug_dir.glob("maafw*.log") if item.is_file()]
    if not candidates:
        candidates = [item for item in debug_dir.glob("maafw*.log.gz") if item.is_file()]
    return max(candidates, key=lambda item: item.stat().st_size) if candidates else None


def to_us(delta: dt.timedelta) -> int:
    return int(delta.total_seconds() * 1e6)


def trace_events(calls: list, costs: list, runs: list, origin: dt.datetime) -> list:
    events = []
    for run in runs:
        events.append(dict(name="run", cat="run", ph="i", s="g", ts=to_us(run["ts"] - origin),
                           pid=1, tid=TRACKS["run"], args=dict(source=run["source"])))
    for index, call in enumerate(calls):
        events.append(dict(name=call["node"], cat=call["category"], ph="X",
                           ts=to_us(call["ts"] - origin), dur=max(1, int(costs[index] * 1e6)),
                           pid=1, tid=TRACKS["recognition"],
                           args=dict(node=call["node"], category=call["category"])))
    return events


def summarize(calls: list, costs: list, bursts: list, frames: list, runs: list) -> dict:
    window = (calls[-1]["ts"] - calls[0]["ts"]).total_seconds() if calls else 0.0
    busy = sum(costs)
    by_category = collections.defaultdict(lambda: [0, 0.0])
    by_node = collections.defaultdict(lambda: [0, 0.0])
    for index, call in enumerate(calls):
        by_category[call["category"]][0] += 1
        by_category[call["category"]][1] += costs[index]
        by_node[call["node"]][0] += 1
        by_node[call["node"]][1] += costs[index]

    rows = []
    burst_by_category = collections.defaultdict(lambda: [0, 0.0])
    for burst in bursts:
        start, end = calls[burst[0]]["ts"], calls[burst[-1]]["ts"]
        dominant = collections.Counter(calls[index]["category"] for index in burst).most_common(1)[0][0]
        span = (end - start).total_seconds()
        rows.append(dict(start=start, span=span, calls=len(burst), category=dominant))
        burst_by_category[dominant][0] += 1
        burst_by_category[dominant][1] += span
    rows.sort(key=lambda row: row["span"], reverse=True)

    frame_rate = 0.0
    windowed = [item for item in frames if calls[0]["ts"] <= item <= calls[-1]["ts"]]
    if len(windowed) > 1:
        span = (windowed[-1] - windowed[0]).total_seconds()
        frame_rate = len(windowed) / span if span else 0.0

    return dict(window=window, busy=busy, idle=max(0.0, window - busy), calls=len(calls),
                bursts=rows, by_category=dict(by_category), by_node=dict(by_node),
                by_burst_category=dict(burst_by_category), frame_rate=frame_rate,
                frames=len(frames), runs=runs)


def render_report(summary: dict, source: dict) -> str:
    window, busy = summary["window"], summary["busy"]
    share = 100 * busy / window if window else 0.0
    lines = ["# 神经网络爬塔离线重放报告", "", "数据源："]
    for key, value in source.items():
        lines.append("- " + key + ": " + str(value))
    lines += ["", "## 关键路径概览", "", "| 指标 | 数值 |", "| --- | --- |"]
    rows = (
        ("时间窗", "%.1f s" % window),
        ("Python → MAA 识别调用总耗时", "%.1f s" % busy),
        ("识别占用比例", "%.1f%%" % share),
        ("其余时间（游戏等待/点击/动画）", "%.1f s" % summary["idle"]),
        ("识别调用次数", str(summary["calls"])),
        ("页面读取批次", str(len(summary["bursts"]))),
        ("截图帧数", str(summary["frames"])),
        ("平均帧率", "%.1f fps" % summary["frame_rate"]),
        ("检出的局数", str(len(summary["runs"]))),
    )
    for name, value in rows:
        lines.append("| " + name + " | " + value + " |")
    lines += ["", "## 按类别", "", "| 类别 | 调用数 | 占用 s | 占识别时间 | 每次均值 ms |", "| --- | --- | --- | --- | --- |"]
    for name, values in sorted(summary["by_category"].items(), key=lambda item: -item[1][1]):
        count, cost = values[0], values[1]
        lines.append("| " + name + " | %d | %.1f | %.1f%% | %.0f |"
                     % (count, cost, 100 * cost / busy if busy else 0.0, 1000 * cost / count if count else 0.0))
    lines += ["", "## 按页面读取批次归因", "", "| 类别 | 批次 | 批次时长 s | 占比 |", "| --- | --- | --- | --- |"]
    burst_total = sum(values[1] for values in summary["by_burst_category"].values())
    for name, values in sorted(summary["by_burst_category"].items(), key=lambda item: -item[1][1]):
        lines.append("| " + name + " | %d | %.1f | %.1f%% |"
                     % (values[0], values[1], 100 * values[1] / burst_total if burst_total else 0.0))
    lines += ["", "## 单节点 Top 20", "", "| 节点 | 调用数 | 占用 s | 每次均值 ms |", "| --- | --- | --- | --- |"]
    for node, values in sorted(summary["by_node"].items(), key=lambda item: -item[1][1])[:20]:
        count, cost = values[0], values[1]
        lines.append("| " + node + " | %d | %.1f | %.0f |" % (count, cost, 1000 * cost / count if count else 0.0))
    lines += ["", "## 最长的页面读取批次", "", "| 开始 | 时长 s | 调用数 | 主导类别 |", "| --- | --- | --- | --- |"]
    for row in summary["bursts"][:15]:
        lines.append("| %s | %.1f | %d | %s |"
                     % (row["start"].strftime("%H:%M:%S"), row["span"], row["calls"], row["category"]))
    lines += [
        "",
        "## 判定规则",
        "",
        "识别占用比例只在同一批次内把 run_recognition 到下一次调用的间隔算给前一次调用，",
        "因此它是关键路径的上界：这段时间里 Agent 必然在等 MAA 返回。",
        "批次之间的空档归入其余时间，也就是真正的等游戏、点击动画和 Pipeline 轮询。",
        "",
        "优化目标是压低识别占用比例，而不是压缩等游戏时间。",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay a finished neural tower session from debug logs.")
    parser.add_argument("--debug-dir", type=Path, default=Path("debug"),
                        help="MaaStellaSora debug directory (default: ./debug)")
    parser.add_argument("--maafw-log", type=Path, default=None, help="Explicit MAA Framework host log")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory")
    args = parser.parse_args()

    debug_dir = args.debug_dir
    if not debug_dir.is_dir():
        print("debug directory not found: " + str(debug_dir), file=sys.stderr)
        return 2

    calls = parse_vision(debug_dir / "vision")
    if not calls:
        print("no recognition records found under debug/vision", file=sys.stderr)
        return 3

    maafw_log = pick_maafw_log(debug_dir, args.maafw_log)
    frames = parse_screencap_frames(maafw_log) if maafw_log else []
    runs = parse_agent_runs(debug_dir / "agent")

    bursts = split_bursts(calls)
    costs = attribute(calls, bursts)
    origin = calls[0]["ts"]
    summary = summarize(calls, costs, bursts, frames, runs)

    out_dir = args.out_dir or (debug_dir / "neural_profile" / ("offline_" + dt.datetime.now().strftime("%Y%m%d-%H%M%S")))
    out_dir.mkdir(parents=True, exist_ok=True)

    trace = dict(traceEvents=trace_events(calls, costs, runs, origin), displayTimeUnit="ms")
    (out_dir / "offline_timeline.json").write_text(json.dumps(trace, ensure_ascii=False), encoding="utf-8")

    source = dict(vision=debug_dir / "vision", maafw=maafw_log or "not found", agent=debug_dir / "agent")
    (out_dir / "offline_report.md").write_text(render_report(summary, source), encoding="utf-8")

    printable = dict(
        window_s=round(summary["window"], 1),
        recognition_s=round(summary["busy"], 1),
        recognition_share=round(100 * summary["busy"] / summary["window"], 1) if summary["window"] else 0.0,
        calls=summary["calls"], bursts=len(summary["bursts"]), frames=summary["frames"],
        fps=round(summary["frame_rate"], 1),
    )
    print(json.dumps(printable, ensure_ascii=False, indent=2))
    print("report: " + str(out_dir / "offline_report.md"))
    print("timeline: " + str(out_dir / "offline_timeline.json"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
