#!/usr/bin/env python3
"""Rustudio Web performance benchmark / diagnostic harness.

Drives the hosted or self-hosted Rustudio Web build in headless Chromium with
Playwright, with an independent resource monitor process (resource_monitor.py)
and optional cgroup v2 memory limit. Writes the reports/ layout:

  summary.json  metrics.csv  phases.json  errors.log  screenshots/  performance.md

Targets: official_web (https://web.rustudio.org), or a locally built/served
fork_build (http://127.0.0.1:8088, built by the workflow). upstream_build is
not implemented yet.

How the app is driven (verified against 0.11.4 sources, see FORK_NOTES.md):
  * readiness: window.__rswWasmReady, #loading_overlay removed,
    window.__rswSetUnsavedChanges set, console log "rustudio ... ready."
  * load a place: synthetic drag-and-drop of a File on the page (the app's
    wasm path reads the dropped file's bytes)
  * Play: focus canvas, press F5; stop: Shift+F5
  * signals from console logs:
      "Opened <name> (<n> instances)" / "Could not open <name>: ..."
      "[startup] Play started in <ms> ms: <stage counters>"
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1]
MONITOR = SCRIPT_DIR / "resource_monitor.py"

from perf_core import *  # noqa: F401,F403
from perf_iteration import *  # noqa: F401,F403


# --------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------
def fmt_bytes(n):
    if n is None:
        return "n/a"
    v = float(n)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(v) < 1024 or unit == "GiB":
            return f"{v:.1f} {unit}" if unit != "B" else f"{int(v)} B"
        v /= 1024.0
    return f"{v:.1f} GiB"


def write_reports(out_dir: Path, args, place: Path, fixture_hash: str, commit: str, iterations):
    out_dir.mkdir(parents=True, exist_ok=True)
    screenshots = out_dir / "screenshots"
    screenshots.mkdir(exist_ok=True)

    oks = [r for r in iterations if r["status"] == "pass"]
    status = "pass" if oks and len(oks) == len(iterations) else "fail"
    reasons = [f"rep{r['repetition']}: {r['failure_reason']}" for r in iterations if r["failure_reason"]]
    first = iterations[0]
    graphics = first.get("graphics") or {}
    backend = graphics.get("chosen_backend")
    adapter = graphics.get("adapter_text")

    def med(key):
        return median_or_none([r.get(key) for r in oks])

    peak_vals = [r.get("peak_memory_bytes") for r in oks]
    mem_sources = sorted({r.get("peak_memory_source") for r in oks if r.get("peak_memory_source")})
    after_vals = [r.get("memory_after_stop_bytes") for r in oks]
    after_sources = sorted({r.get("memory_after_stop_source") for r in oks if r.get("memory_after_stop_source")})

    iteration_rows = []
    for r in iterations:
        iteration_rows.append({
            k: v for k, v in r.items() if not k.startswith("_")
        })

    summary = {
        "schema": 1,
        "generated_utc": now_iso(),
        "commit_sha": commit,
        "target": args.target,
        "url": args.url,
        "platform": platform.platform(),
        "browser_version": first.get("browser_version"),
        "graphics_backend": backend,
        "graphics_adapter": adapter,
        "graphics_adapter_class": graphics.get("adapter_class"),
        "webgpu_available": bool(graphics.get("webgpu_adapter") is not None),
        "webgl2_available": bool(graphics.get("webgl2")),
        "fixture_name": place.name,
        "fixture_scenario": args.fixture_scenario,
        "fixture_hash": fixture_hash,
        "test_config": {
            "target": args.target,
            "fixture": args.fixture_scenario,
            "place": place.name,
            "part_count": args.part_count,
            "memory_limit_mb": args.memory_limit_mb,
            "repetitions": args.repetitions,
            "simulation_duration_s": args.simulation_duration,
            "enable_play": args.enable_play,
            "enable_profiling": args.enable_profiling,
            "compare_upstream": args.compare_upstream,
            "capture_screenshots": args.capture_screenshots,
            "backend": args.backend,
            "viewport": f"{args.viewport_width}x{args.viewport_height}",
            "idle_seconds": args.idle_seconds,
            "post_load_idle_seconds": args.post_load_idle_seconds,
            "post_stop_seconds": args.post_stop_seconds,
            "startup_timeout_s": args.startup_timeout,
            "load_timeout_s": args.load_timeout,
            "play_timeout_s": args.play_timeout,
            "run_id": args.run_id,
        },
        "startup_duration_s": med("startup_duration_s"),
        "place_loading_s": med("place_loading_s"),
        "play_startup_s": med("play_startup_s"),
        "engine_reported_play_start_ms": med("engine_reported_play_start_ms"),
        "peak_memory_bytes": median_or_none(peak_vals),
        "peak_memory_source": mem_sources[0] if len(mem_sources) == 1 else (mem_sources or None),
        "memory_after_stop_bytes": median_or_none(after_vals),
        "memory_after_stop_source": after_sources[0] if len(after_sources) == 1 else (after_sources or None),
        "cpu_usage_percent": med("cpu_usage_percent"),
        "disk_activity": {
            "read_bytes": med("disk_read_bytes"),
            "write_bytes": med("disk_write_bytes"),
        },
        "error_count": sum(r.get("error_count") or 0 for r in iterations),
        "script_timeout_count": sum(r.get("script_timeout_count") or 0 for r in iterations),
        "freeze_events": sum(r.get("freeze_events") or 0 for r in iterations),
        "oom_events": sum(r.get("oom_events") or 0 for r in iterations),
        "crash_events": sum(r.get("crash_events") or 0 for r in iterations),
        "gpu_loss_events": sum(r.get("gpu_loss_events") or 0 for r in iterations),
        "test_status": status,
        "failure_reason": "; ".join(reasons) if reasons else None,
        "iterations": iteration_rows,
        "notes": [
            "Peak/after-stop memory use the best available source per run: cgroup memory.peak/current "
            "when a memory limit is applied, else summed PSS, else summed RSS (RSS over-counts shared pages).",
            "JavaScript heap (CDP Runtime.getHeapUsage) is NOT total browser/WASM memory; WASM linear "
            "memory comes from instrumented WebAssembly.Memory size (initial instantiate + JS-initiated grow).",
            "Chromium on GitHub-hosted Ubuntu uses SwiftShader software rendering (WebGL2); timings and "
            "frame rates are not comparable to a hardware-accelerated Windows PC.",
            "System-wide swap/page-fault counters from /proc/vmstat are not attributed to the browser; "
            "high disk activity alone is not classified as paging.",
            "Stop Play is sent with Shift+F5; the app logs the stop line only in its Output panel, so "
            "stop confirmation is visual (screenshots).",
        ] + (["compare_upstream is recorded but not run in Phase 1 (needs upstream_build/fork_build targets)."]
             if args.compare_upstream else []),
        "unavailable_metrics": sorted({m for r in iterations
                                       for m in ((r.get("monitor_summary") or {}).get("unavailable") or [])}),
    }

    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    # phases.json
    phases_json = {"iterations": [
        {"repetition": r["repetition"], "phases": r.get("_phases") or []} for r in iterations
    ]}
    (out_dir / "phases.json").write_text(json.dumps(phases_json, indent=2), encoding="utf-8")

    # errors.log
    lines = []
    for r in iterations:
        for ev in r.get("_events") or []:
            interesting = ev["kind"] in ("pageerror", "crash", "exception", "unresponsive") or ev["tags"] \
                or (ev["kind"] == "console" and ev["level"] == "error")
            if not interesting:
                continue
            tags = f" tags={','.join(ev['tags'])}" if ev["tags"] else ""
            lines.append(f"[rep {r['repetition']}] [{ev['ts_utc']}] [{ev['phase']}] [{ev['kind']}/{ev['level']}]{tags} {ev['text']}")
    (out_dir / "errors.log").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    # metrics.csv: merge monitor samples with nearest browser-side sample
    csv_path = out_dir / "metrics.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["repetition", "ts_mono", "ts_utc", "phase", "browser_proc_count",
                    "browser_rss_bytes", "browser_pss_bytes", "cgroup_memory_current_bytes",
                    "system_avail_bytes", "swap_free_bytes", "cpu_percent",
                    "disk_read_bytes", "disk_write_bytes", "browser_major_page_faults",
                    "monitor_lag_s", "js_heap_used_bytes", "wasm_memory_max_bytes",
                    "frames_total", "max_frame_gap_ms", "responsiveness_ms"])
        for r in iterations:
            bs = r.get("_browser_samples") or []
            for s in r.get("_monitor_samples") or []:
                ts = s.get("ts_mono")
                near = None
                if ts is not None and bs:
                    near = min(bs, key=lambda b: abs(b["ts"] - ts))
                    if abs(near["ts"] - ts) > 2.0:
                        near = None
                cg = s.get("cgroup") or {}
                w.writerow([
                    r["repetition"], ts, s.get("ts_utc"), near.get("phase") if near else None,
                    s.get("browser_proc_count"), s.get("browser_rss_bytes"), s.get("browser_pss_bytes"),
                    cg.get("memory_current_bytes"), s.get("system_avail_bytes"), s.get("swap_free_bytes"),
                    s.get("cpu_percent"), s.get("disk_read_bytes"), s.get("disk_write_bytes"),
                    s.get("browser_major_page_faults"), s.get("monitor_lag_s"),
                    near.get("js_heap_used_bytes") if near else None,
                    near.get("wasm_memory_max_bytes") if near else None,
                    near.get("frames") if near else None,
                    near.get("max_frame_gap_ms") if near else None,
                    near.get("responsiveness_ms") if near else None,
                ])

    # performance.md
    md = []
    md.append(f"# Rustudio Web performance report — {args.target} / {args.fixture_scenario}")
    md.append("")
    md.append(f"- Status: **{status.upper()}**" + (f" — {summary['failure_reason']}" if reasons else ""))
    md.append(f"- Generated: {summary['generated_utc']}")
    md.append(f"- Commit: `{commit or 'unknown'}`")
    md.append(f"- Platform: {summary['platform']}")
    md.append(f"- Browser: {first.get('browser_version') or 'unknown'}")
    md.append(f"- Graphics: backend={backend or 'n/a'}, adapter={adapter or 'n/a'}, class={graphics.get('adapter_class') or 'unknown'}")
    md.append(f"- WebGPU adapter available: {summary['webgpu_available']}; WebGL2 available: {summary['webgl2_available']}")
    md.append(f"- Fixture: `{place.name}` scenario=`{args.fixture_scenario}` sha256=`{fixture_hash[:16]}…` ({fmt_bytes(place.stat().st_size)})")
    md.append(f"- Config: repetitions={args.repetitions}, simulation_duration={args.simulation_duration}s, "
              f"play={'on' if args.enable_play else 'off'}, memory_limit={args.memory_limit_mb or 'unrestricted'} MB, "
              f"backend={args.backend}")
    md.append("")
    md.append("## Key metrics (median over passing repetitions)")
    md.append("")
    md.append("| Metric | Value | Source / unit |")
    md.append("| --- | --- | --- |")
    md.append(f"| Editor init (startup) | {summary['startup_duration_s'] if summary['startup_duration_s'] is not None else 'n/a'} | seconds, go→ready log |")
    md.append(f"| Place loading | {summary['place_loading_s'] if summary['place_loading_s'] is not None else 'n/a'} | seconds, drop→Opened log |")
    md.append(f"| Play startup | {summary['play_startup_s'] if summary['play_startup_s'] is not None else 'n/a'} | seconds, F5→'Play started' log |")
    md.append(f"| Engine-reported Play start | {summary['engine_reported_play_start_ms'] if summary['engine_reported_play_start_ms'] is not None else 'n/a'} | ms, from `[startup] Play started in …` |")
    md.append(f"| Peak memory | {fmt_bytes(summary['peak_memory_bytes'])} | {summary['peak_memory_source']} |")
    md.append(f"| Memory after Stop | {fmt_bytes(summary['memory_after_stop_bytes'])} | {summary['memory_after_stop_source']} |")
    md.append(f"| CPU usage | {summary['cpu_usage_percent'] if summary['cpu_usage_percent'] is not None else 'n/a'} | % of one core, tree, avg |")
    md.append(f"| Disk read / write | {fmt_bytes(summary['disk_activity']['read_bytes'])} / {fmt_bytes(summary['disk_activity']['write_bytes'])} | bytes, tree /proc/pid/io |")
    md.append(f"| Errors / script timeouts / freezes / OOM / crashes | {summary['error_count']} / {summary['script_timeout_count']} / {summary['freeze_events']} / {summary['oom_events']} / {summary['crash_events']} | counts |")
    md.append("")
    md.append("## Per repetition")
    md.append("")
    for r in iterations:
        md.append(f"- rep{r['repetition']}: status={r['status']}, init={r.get('startup_duration_s')}s, "
                  f"load={r.get('place_loading_s')}s, play_start={r.get('play_startup_s')}s, "
                  f"peak={fmt_bytes(r.get('peak_memory_bytes'))}, after_stop={fmt_bytes(r.get('memory_after_stop_bytes'))}, "
                  f"errors={r.get('error_count')}, script_timeouts={r.get('script_timeout_count')}, "
                  f"freezes={r.get('freeze_events')}, oom={r.get('oom_events')}"
                  + (f", reason={r['failure_reason']}" if r.get("failure_reason") else ""))
        bs = r.get("browser_side") or {}
        if bs:
            md.append(f"  - browser-side: js_heap_peak={fmt_bytes(bs.get('js_heap_peak_bytes'))}, "
                      f"wasm_memory_peak={fmt_bytes(bs.get('wasm_memory_peak_bytes'))}, "
                      f"max_frame_gap_ms={bs.get('max_frame_gap_ms')}, "
                      f"max_probe_ms={bs.get('max_responsiveness_ms')}, unresponsive_probes={bs.get('unresponsive_probe_count')}")
        if r.get("engine_reported_play_start_ms") is not None:
            md.append(f"  - engine Play start: {r['engine_reported_play_start_ms']} ms; "
                      f"counters={json.dumps((r.get('engine') or {}).get('play_start_counters') or {})}")
        if r.get("memory_limit"):
            ml = r["memory_limit"]
            md.append(f"  - memory limit: requested={ml.get('requested_mb')} MB applied={ml.get('applied')} "
                      f"memory.max={ml.get('memory_max_bytes')} peak={ml.get('memory_peak_bytes')} "
                      f"events={json.dumps(ml.get('memory_events') or {})}")
        for k, v in (r.get("screenshots") or {}).items():
            md.append(f"  - screenshot {k}: {v}")
        for n in r.get("notes") or []:
            md.append(f"  - note: {n}")
    md.append("")
    if summary["unavailable_metrics"]:
        md.append("Unavailable metrics: " + ", ".join(summary["unavailable_metrics"]))
        md.append("")
    md.append("## Files")
    md.append("")
    md.append("`summary.json` (full AI-readable result), `metrics.csv` (0.5 s samples), "
              "`phases.json` (phase timestamps), `errors.log` (errors/classified events), `screenshots/`.")
    md.append("")
    md.append("See `FORK_NOTES.md` for hypotheses, known limitations and next steps.")
    (out_dir / "performance.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return summary


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", default="official_web", choices=["official_web", "upstream_build", "fork_build"])
    ap.add_argument("--url", default="https://web.rustudio.org")
    ap.add_argument("--place", type=Path, required=True)
    ap.add_argument("--fixture-scenario", default="custom")
    ap.add_argument("--out-dir", type=Path, default=Path("reports"))
    ap.add_argument("--fixture-meta", type=Path, default=None)
    ap.add_argument("--part-count", type=int, default=None)
    ap.add_argument("--repetitions", type=int, default=1)
    ap.add_argument("--simulation-duration", type=float, default=30.0)
    ap.add_argument("--enable-play", dest="enable_play", action="store_true", default=True)
    ap.add_argument("--no-enable-play", dest="enable_play", action="store_false")
    ap.add_argument("--enable-profiling", action="store_true", default=False)
    ap.add_argument("--compare-upstream", action="store_true", default=False)
    ap.add_argument("--capture-screenshots", action="store_true", default=True)
    ap.add_argument("--no-capture-screenshots", dest="capture_screenshots", action="store_false")
    ap.add_argument("--backend", default="auto", choices=["auto", "webgl", "webgpu"])
    ap.add_argument("--memory-limit-mb", type=int, default=0)
    ap.add_argument("--viewport-width", type=int, default=1280)
    ap.add_argument("--viewport-height", type=int, default=800)
    ap.add_argument("--idle-seconds", type=float, default=5.0)
    ap.add_argument("--post-load-idle-seconds", type=float, default=3.0)
    ap.add_argument("--post-stop-seconds", type=float, default=3.0)
    ap.add_argument("--background-settle-timeout", type=float, default=60.0)
    ap.add_argument("--startup-timeout", type=float, default=180.0)
    ap.add_argument("--load-timeout", type=float, default=180.0)
    ap.add_argument("--play-timeout", type=float, default=180.0)
    ap.add_argument("--run-id", default="")
    ap.add_argument("--fixture-name", default=None)
    ap.add_argument("--allow-target-passthrough", action="store_true", default=False)
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.target == "upstream_build":
        print("target 'upstream_build' is not implemented yet; use official_web or fork_build.", file=sys.stderr)
        return 2
    if args.target != "official_web" and "web.rustudio.org" in args.url:
        print(f"target {args.target!r} needs the URL of the local build (e.g. --url http://127.0.0.1:8088).", file=sys.stderr)
        return 2
    if args.repetitions < 1:
        print("--repetitions must be >= 1", file=sys.stderr)
        return 2
    args.url = os.environ.get("RUSTUDIO_PERF_URL", args.url)
    if not args.run_id:
        args.run_id = f"{int(time.time())}-{os.getpid()}"
    place = args.place
    if not place.is_file():
        print(f"place file not found: {place}", file=sys.stderr)
        return 2
    if args.fixture_name:
        # The opened log prints the browser File name. Copy/link under that name if needed.
        if place.name != args.fixture_name:
            renamed = place.with_name(args.fixture_name)
            if not renamed.exists():
                shutil.copyfile(place, renamed)
            place = renamed
    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.fixture_meta and args.fixture_meta.exists():
        try:
            meta = json.loads(args.fixture_meta.read_text(encoding="utf-8"))
            args.fixture_scenario = meta.get("scenario", args.fixture_scenario)
            if args.part_count is None:
                args.part_count = (meta.get("params") or {}).get("parts")
        except Exception:
            pass
    fixture_hash = sha256_file(place)
    commit = git_commit()
    iterations = []
    with sync_playwright() as pw:
        for rep in range(1, args.repetitions + 1):
            print(f"[perf] repetition {rep}/{args.repetitions} target={args.target} place={place.name} "
                  f"sha256={fixture_hash[:12]}", flush=True)
            res = run_iteration(pw, args, rep, args.run_id, place, out_dir, commit)
            iterations.append(res)
            print(f"[perf] repetition {rep} status={res['status']} failure={res['failure_reason']} "
                  f"init={res.get('startup_duration_s')}s load={res.get('place_loading_s')}s "
                  f"play={res.get('play_startup_s')}s peak={res.get('peak_memory_bytes')} "
                  f"after_stop={res.get('memory_after_stop_bytes')}", flush=True)
            if rep < args.repetitions:
                time.sleep(2.0)
    summary = write_reports(out_dir, args, place, fixture_hash, commit, iterations)
    print(f"[perf] {summary['test_status'].upper()} — reports in {out_dir}/", flush=True)
    return 0 if summary["test_status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
