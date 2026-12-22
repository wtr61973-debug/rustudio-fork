#!/usr/bin/env python3
"""Independent resource monitor for the Rustudio web benchmark.

Runs as its own process, outside the constrained browser cgroup. It samples
Linux /proc and (when given) a cgroup v2 directory every --interval seconds
and appends one JSON object per sample to --out-jsonl, flushing each line so
the data survives a browser or runner crash. On SIGTERM/stop-file it writes a
summary JSON.

Metrics that cannot be read are left null and listed in
summary["unavailable"].

Labels (do not confuse these):
  browser_rss_bytes   sum of VmRSS over the browser process tree (over-counts
                      pages shared between processes; see PSS/cgroup)
  browser_pss_bytes   sum of PSS from smaps_rollup (shared pages split fairly)
  cgroup_memory_current_bytes  kernel-charged memory of the browser cgroup
  system_avail_bytes  MemAvailable from /proc/meminfo
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import psutil
except Exception:  # pragma: no cover
    psutil = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def read_text(path: str):
    try:
        with open(path, "r", encoding="ascii", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return None


def read_int(path: str):
    text = read_text(path)
    if text is None or text == "max":
        return None
    try:
        return int(text)
    except ValueError:
        return None


def parse_kv_lines(text: str):
    out = {}
    if not text:
        return out
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            try:
                out[parts[0][:-1]] = int(parts[1])
            except ValueError:
                pass
    return out


def read_meminfo():
    vals = parse_kv_lines(read_text("/proc/meminfo") or "")
    return {
        "system_total_bytes": vals.get("MemTotal", 0) * 1024 if "MemTotal" in vals else None,
        "system_avail_bytes": vals.get("MemAvailable", 0) * 1024 if "MemAvailable" in vals else None,
        "system_free_bytes": vals.get("MemFree", 0) * 1024 if "MemFree" in vals else None,
        "swap_total_bytes": vals.get("SwapTotal", 0) * 1024 if "SwapTotal" in vals else None,
        "swap_free_bytes": vals.get("SwapFree", 0) * 1024 if "SwapFree" in vals else None,
    }


def read_vmstat():
    vals = parse_kv_lines(read_text("/proc/vmstat") or "")
    out = {}
    for src, dst in (("pswpin", "system_pages_swapped_in"),
                     ("pswpout", "system_pages_swapped_out"),
                     ("pgmajfault", "system_major_page_faults"),
                     ("pgscan_direct", "system_direct_reclaim_pages")):
        if src in vals:
            out[dst] = vals[src]
    return out


def proc_tree(root_pid: int):
    """All descendants of root_pid (inclusive), as psutil.Process objects."""
    if psutil is None or root_pid <= 0:
        return []
    try:
        root = psutil.Process(root_pid)
    except Exception:
        return []
    try:
        procs = [root] + root.children(recursive=True)
    except Exception:
        procs = [root]
    return procs


def is_browser_proc(proc, marker: str, root_pid: int) -> bool:
    try:
        cmdline = " ".join(proc.cmdline() or [])
    except Exception:
        cmdline = ""
    if marker and marker in cmdline:
        return True
    return False


def find_browser_tree(marker: str, root_pid: int):
    """Browser processes: those carrying the marker, plus all descendants;
    fallback: chrome-like descendants of root_pid."""
    if psutil is None:
        return []
    matched = {}
    own_pid = os.getpid()
    if marker:
        for p in psutil.process_iter(["pid", "cmdline", "name"]):
            pid = p.info.get("pid")
            if pid == own_pid:
                continue
            name = (p.info.get("name") or "").lower()
            cmd = " ".join(p.info.get("cmdline") or [])
            # The marker also appears in the monitor's own arguments and in
            # the shell that started it; only browser-like processes count.
            browser_like = (
                "chrome" in name or "chromium" in name or "headless" in name
                or "chrome" in cmd.lower() or "chromium" in cmd.lower()
            )
            if marker in cmd and browser_like:
                matched[pid] = p
                try:
                    for c in p.children(recursive=True):
                        matched[c.pid] = c
                except Exception:
                    pass
    if not matched and root_pid > 0:
        for p in proc_tree(root_pid):
            try:
                name = (p.name() or "").lower()
            except Exception:
                continue
            if "chrome" in name or "chromium" in name or "headless" in name:
                matched[p.pid] = p
                try:
                    for c in p.children(recursive=True):
                        matched[c.pid] = c
                except Exception:
                    pass
    return list(matched.values())


def read_proc_metrics(pid: int):
    rss = None
    swap = None
    status = read_text(f"/proc/{pid}/status")
    if status:
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1]) * 1024
            elif line.startswith("VmSwap:"):
                swap = int(line.split()[1]) * 1024
    pss = None
    smaps = read_text(f"/proc/{pid}/smaps_rollup")
    if smaps:
        for line in smaps.splitlines():
            if line.startswith("Pss:"):
                pss = int(line.split()[1]) * 1024
                break
    io_r = io_w = None
    io_text = read_text(f"/proc/{pid}/io")
    if io_text:
        kv = {}
        for line in io_text.splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                try:
                    kv[parts[0].strip()] = int(parts[1].strip())
                except ValueError:
                    pass
        io_r = kv.get("read_bytes")
        io_w = kv.get("write_bytes")
    cpu_ticks = majflt = None
    stat_text = read_text(f"/proc/{pid}/stat")
    if stat_text and ")" in stat_text:
        rest = stat_text.rsplit(")", 1)[1].split()
        if len(rest) > 12:
            try:
                cpu_ticks = int(rest[11]) + int(rest[12])  # utime + stime
                majflt = int(rest[9])
            except ValueError:
                pass
    return {
        "rss": rss, "pss": pss, "swap": swap,
        "io_read": io_r, "io_write": io_w,
        "cpu_ticks": cpu_ticks, "majflt": majflt,
    }


def read_cgroup(cg: str):
    if not cg:
        return None
    base = Path(cg)
    if not base.is_dir():
        return {"present": False}
    events_text = read_text(str(base / "memory.events"))
    events = {}
    if events_text:
        for line in events_text.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                events[parts[0]] = int(parts[1])
    cpu_text = read_text(str(base / "cpu.stat"))
    cpu_usec = None
    if cpu_text:
        for line in cpu_text.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "usage_usec":
                cpu_usec = int(parts[1])
    return {
        "present": True,
        "memory_max_bytes": read_int(str(base / "memory.max")),
        "memory_current_bytes": read_int(str(base / "memory.current")),
        "memory_peak_bytes": read_int(str(base / "memory.peak")),
        "memory_swap_current_bytes": read_int(str(base / "memory.swap.current")),
        "memory_swap_max_bytes": read_int(str(base / "memory.swap.max")),
        "memory_events": events,
        "cpu_usage_usec": cpu_usec,
        "procs": len((read_text(str(base / "cgroup.procs")) or "").split()),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-jsonl", required=True)
    ap.add_argument("--out-summary", required=True)
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--root-pid", type=int, default=0)
    ap.add_argument("--marker", default="")
    ap.add_argument("--cgroup", default="")
    ap.add_argument("--stop-file", default="")
    ap.add_argument("--max-duration", type=float, default=3600.0)
    args = ap.parse_args()

    out_path = Path(args.out_jsonl)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path = Path(args.out_summary)
    summary_path.parent.mkdir(parents=True, exist_ok=True)

    stop = {"flag": False}

    def _stop(signum, frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    clk = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    unavailable = set()
    tone = time.monotonic()
    t0_iso = now_iso()
    prev_cpu_ticks = None
    prev_ts = None
    samples = 0
    peak = {"rss": None, "pss": None, "sys": None}
    max_procs = 0
    max_sample_lag = 0.0
    cgroup_peak_observed = None
    cgroup_seen = None
    overruns = 0
    next_tick = time.monotonic()

    with out_path.open("a", encoding="utf-8") as fh:
        while not stop["flag"]:
            if args.stop_file and os.path.exists(args.stop_file):
                break
            tick = time.monotonic()
            if tick - tone > args.max_duration:
                break
            if tick >= next_tick + args.interval:
                overruns += 1
            lag = tick - next_tick
            if lag > max_sample_lag:
                max_sample_lag = lag

            rec = {
                "ts_mono": round(tick, 3),
                "ts_utc": now_iso(),
                "phase": None,
                "browser_proc_count": 0,
                "browser_rss_bytes": None,
                "browser_pss_bytes": None,
                "browser_swap_bytes": None,
                "cpu_percent": None,
                "disk_read_bytes": None,
                "disk_write_bytes": None,
                "browser_major_page_faults": None,
                "monitor_lag_s": round(max(0.0, lag), 4),
            }
            rec.update(read_meminfo())
            rec.update(read_vmstat())
            cg = read_cgroup(args.cgroup)
            if cg is not None:
                cgroup_seen = cg
                rec["cgroup"] = cg
                if cg.get("memory_peak_bytes") is not None:
                    cur = cgroup_peak_observed
                    cgroup_peak_observed = cg["memory_peak_bytes"] if cur is None else max(cur, cg["memory_peak_bytes"])

            procs = find_browser_tree(args.marker, args.root_pid)
            if procs:
                rss_sum = pss_sum = swap_sum = 0
                rss_seen = pss_seen = False
                io_r = io_w = 0
                io_r_seen = io_w_seen = False
                fault_sum = 0
                fault_seen = False
                cpu_sum = 0
                cpu_seen = False
                for p in procs:
                    m = read_proc_metrics(p.pid)
                    if m["rss"] is not None:
                        rss_sum += m["rss"]; rss_seen = True
                    else:
                        unavailable.add("browser_rss_bytes")
                    if m["pss"] is not None:
                        pss_sum += m["pss"]; pss_seen = True
                    else:
                        unavailable.add("browser_pss_bytes")
                    if m["swap"] is not None:
                        swap_sum += m["swap"]
                    if m["io_read"] is not None:
                        io_r += m["io_read"]; io_r_seen = True
                    if m["io_write"] is not None:
                        io_w += m["io_write"]; io_w_seen = True
                    if m["majflt"] is not None:
                        fault_sum += m["majflt"]; fault_seen = True
                    if m["cpu_ticks"] is not None:
                        cpu_sum += m["cpu_ticks"]; cpu_seen = True
                rec["browser_proc_count"] = len(procs)
                max_procs = max(max_procs, len(procs))
                if rss_seen:
                    rec["browser_rss_bytes"] = rss_sum
                    peak["rss"] = max(peak["rss"] or 0, rss_sum)
                if pss_seen:
                    rec["browser_pss_bytes"] = pss_sum
                    peak["pss"] = max(peak["pss"] or 0, pss_sum)
                if swap_sum:
                    rec["browser_swap_bytes"] = swap_sum
                if io_r_seen:
                    rec["disk_read_bytes"] = io_r
                if io_w_seen:
                    rec["disk_write_bytes"] = io_w
                if fault_seen:
                    rec["browser_major_page_faults"] = fault_sum
                if cpu_seen:
                    if prev_cpu_ticks is not None and prev_ts is not None and tick > prev_ts:
                        d_ticks = cpu_sum - prev_cpu_ticks
                        rec["cpu_percent"] = round(max(0.0, d_ticks / clk / (tick - prev_ts) * 100.0), 2)
                    prev_cpu_ticks = cpu_sum
                    prev_ts = tick
            else:
                unavailable.add("browser_process_tree")

            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
            fh.flush()
            samples += 1
            av = rec.get("system_avail_bytes")
            if av is not None:
                peak["sys"] = av if peak["sys"] is None else min(peak["sys"], av)
            next_tick = tick + args.interval
            sleep_for = next_tick - time.monotonic()
            if sleep_for > 0:
                time.sleep(min(sleep_for, 0.2))

    summary = {
        "started_utc": t0_iso,
        "ended_utc": now_iso(),
        "duration_s": round(time.monotonic() - tone, 3),
        "interval_s": args.interval,
        "samples": samples,
        "sample_overruns": overruns,
        "max_monitor_lag_s": round(max_sample_lag, 4),
        "peak_browser_rss_bytes": peak["rss"],
        "peak_browser_pss_bytes": peak["pss"],
        "min_system_avail_bytes": peak["sys"],
        "max_browser_proc_count": max_procs,
        "cgroup": {
            "path": args.cgroup or None,
            "memory_peak_bytes": cgroup_peak_observed,
            "last": cgroup_seen,
        } if args.cgroup else None,
        "unavailable": sorted(unavailable),
        "notes": [
            "browser_rss_bytes sums VmRSS across the process tree and over-counts shared pages.",
            "browser_pss_bytes (smaps_rollup Pss) splits shared pages fairly when available.",
            "cgroup memory.current/memory.peak are kernel-charged totals for the browser cgroup only.",
            "System-wide swap/page-fault counters are not attributed to the browser.",
        ],
    }
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
