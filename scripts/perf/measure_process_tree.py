"""Measure private RAM (USS) and CPU (% of one core) across the Scriber process tree.

Derived from tmp/proc_tree_baseline.py. Supports repeated runs (default: 5) with
median aggregation and structured JSON output for before/after phase verification.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import psutil

ROOT_PREFIX = "scriber-desktop"


def discover_tree(root_prefix: str = ROOT_PREFIX) -> dict[int, psutil.Process]:
    seen: dict[int, psutil.Process] = {}
    prefix = root_prefix.lower()
    for proc in psutil.process_iter(["name"]):
        name = (proc.info.get("name") or "").lower()
        if name.startswith(prefix):
            try:
                children = proc.children(recursive=True)
            except psutil.Error:
                children = []
            for p in [proc, *children]:
                seen[p.pid] = p
    return seen


def process_role(proc: psutil.Process) -> str:
    try:
        cmd = " ".join(proc.cmdline())
    except psutil.Error:
        return ""
    if "--type=" in cmd:
        return cmd.split("--type=", 1)[1].split()[0]
    return ""


def measure_window(window_seconds: float, root_prefix: str = ROOT_PREFIX) -> dict[str, Any]:
    procs_start = discover_tree(root_prefix)
    before: dict[int, float] = {}
    for pid, proc in procs_start.items():
        try:
            t = proc.cpu_times()
            before[pid] = float(t.user + t.system)
        except psutil.Error:
            pass

    t0 = time.monotonic()
    time.sleep(window_seconds)
    elapsed = max(0.001, time.monotonic() - t0)

    procs_end = discover_tree(root_prefix)
    rows: list[dict[str, Any]] = []
    total_uss_mb = 0.0
    total_rss_mb = 0.0
    total_private_mb = 0.0
    total_cpu_pct = 0.0
    webview_uss_mb = 0.0
    backend_uss_mb = 0.0
    shell_uss_mb = 0.0
    sidecar_uss_mb = 0.0

    for pid, proc in sorted(procs_end.items()):
        try:
            name = proc.name()
            role = process_role(proc)
            m = proc.memory_full_info()
            t = proc.cpu_times()
            cpu_now = float(t.user + t.system)
            cpu_prev = before.get(pid, cpu_now)
            cpu_pct = max(0.0, (cpu_now - cpu_prev) / elapsed * 100.0)
            uss_mb = m.uss / 1048576.0
            rss_mb = m.rss / 1048576.0
            priv_mb = m.private / 1048576.0
            threads = proc.num_threads()
        except psutil.Error:
            continue

        total_uss_mb += uss_mb
        total_rss_mb += rss_mb
        total_private_mb += priv_mb
        total_cpu_pct += cpu_pct

        low = name.lower()
        if "webview" in low:
            webview_uss_mb += uss_mb
        elif "backend" in low:
            backend_uss_mb += uss_mb
        elif low.startswith(root_prefix.lower()):
            shell_uss_mb += uss_mb
        elif "audio-sidecar" in low:
            sidecar_uss_mb += uss_mb

        rows.append(
            {
                "pid": pid,
                "name": name,
                "role": role,
                "uss_mb": round(uss_mb, 2),
                "rss_mb": round(rss_mb, 2),
                "private_mb": round(priv_mb, 2),
                "cpu_core_pct": round(cpu_pct, 3),
                "threads": threads,
            }
        )

    return {
        "elapsed_s": round(elapsed, 2),
        "process_count": len(rows),
        "total_uss_mb": round(total_uss_mb, 2),
        "total_rss_mb": round(total_rss_mb, 2),
        "total_private_mb": round(total_private_mb, 2),
        "total_cpu_core_pct": round(total_cpu_pct, 3),
        "breakdown_uss_mb": {
            "webview2": round(webview_uss_mb, 2),
            "backend": round(backend_uss_mb, 2),
            "shell": round(shell_uss_mb, 2),
            "audio_sidecar": round(sidecar_uss_mb, 2),
        },
        "logical_cpus": psutil.cpu_count(),
        "processes": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure Scriber process-tree RAM and CPU.")
    parser.add_argument("--state", default="tray-idle", help="Label for the measured state.")
    parser.add_argument("--window", type=float, default=30.0, help="Measurement window in seconds (default: 30).")
    parser.add_argument("--runs", type=int, default=1, help="Number of consecutive runs (default: 1; use 5 for gates).")
    parser.add_argument("--root-prefix", default=ROOT_PREFIX, help="Root process name prefix.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON output file path.")
    args = parser.parse_args()

    runs: list[dict[str, Any]] = []
    for idx in range(max(1, args.runs)):
        sample = measure_window(args.window, root_prefix=args.root_prefix)
        runs.append(sample)
        print(
            f"[{args.state} run {idx + 1}/{args.runs}] "
            f"procs={sample['process_count']} uss={sample['total_uss_mb']:.1f}MB "
            f"cpu={sample['total_cpu_core_pct']:.2f}%core "
            f"(webview={sample['breakdown_uss_mb']['webview2']:.1f}MB "
            f"backend={sample['breakdown_uss_mb']['backend']:.1f}MB "
            f"shell={sample['breakdown_uss_mb']['shell']:.1f}MB "
            f"sidecar={sample['breakdown_uss_mb']['audio_sidecar']:.1f}MB)",
            file=sys.stderr if args.output is None and args.runs == 1 else sys.stdout,
        )

    summary = {
        "state": args.state,
        "window_s": args.window,
        "runs_count": len(runs),
        "median_process_count": int(statistics.median(r["process_count"] for r in runs)),
        "median_uss_mb": round(statistics.median(r["total_uss_mb"] for r in runs), 2),
        "median_private_mb": round(statistics.median(r["total_private_mb"] for r in runs), 2),
        "median_cpu_core_pct": round(statistics.median(r["total_cpu_core_pct"] for r in runs), 3),
        "median_breakdown_uss_mb": {
            k: round(statistics.median(r["breakdown_uss_mb"][k] for r in runs), 2)
            for k in ("webview2", "backend", "shell", "audio_sidecar")
        },
        "runs": runs,
    }

    print(
        f"MEDIAN [{args.state}] procs={summary['median_process_count']} "
        f"uss={summary['median_uss_mb']:.1f}MB cpu={summary['median_cpu_core_pct']:.3f}%core"
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
