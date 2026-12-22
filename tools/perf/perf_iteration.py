#!/usr/bin/env python3
"""Rustudio Web performance benchmark / diagnostic harness.

Drives the hosted or self-hosted Rustudio Web build in headless Chromium with
Playwright, with an independent resource monitor process (resource_monitor.py)
and optional cgroup v2 memory limit. Writes the reports/ layout:

  summary.json  metrics.csv  phases.json  errors.log  screenshots/  performance.md
"""
from __future__ import annotations

import base64
import csv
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


# --------------------------------------------------------------------------
# One iteration (one fresh browser + monitor)
# --------------------------------------------------------------------------
class IterationResult(dict):
    pass


def run_iteration(pw, args, rep: int, run_id: str, place: Path, out_dir: Path, commit: str):
    rep_tag = f"r{rep}"
    shots_dir = out_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    marker_value = f"rustudio-perf-marker={run_id}-{rep_tag}"
    marker = f"--{marker_value}"
    rec = Recorder()
    result = IterationResult({
        "repetition": rep,
        "status": "error",
        "failure_reason": None,
        "graphics": None,
        "browser_version": None,
        "phases": [],
        "engine": {},
        "startup_duration_s": None,
        "place_loading_s": None,
        "play_startup_s": None,
        "engine_reported_play_start_ms": None,
        "peak_memory_bytes": None,
        "peak_memory_source": None,
        "memory_after_stop_bytes": None,
        "memory_after_stop_source": None,
        "post_load_memory_bytes": None,
        "retained_after_stop_bytes": None,
        "cpu_usage_percent": None,
        "disk_read_bytes": None,
        "disk_write_bytes": None,
        "error_count": 0,
        "script_timeout_count": 0,
        "freeze_events": 0,
        "oom_events": 0,
        "crash_events": 0,
        "unresponsive_probe_count": 0,
        "browser_side": {},
        "monitor_summary": None,
        "memory_limit": None,
        "screenshots": {},
        "notes": [],
    })

    monitor_jsonl = out_dir / f"monitor_{rep_tag}.jsonl"
    monitor_summary_path = out_dir / f"monitor_{rep_tag}_summary.json"
    stop_file = out_dir / f"monitor_{rep_tag}.stop"
    for p in (monitor_jsonl, monitor_summary_path, stop_file):
        try:
            p.unlink()
        except OSError:
            pass

    cgroup = None
    monitor = None
    browser = None
    context = None
    page = None
    cdp = None
    failure_reason = None
    bg_settle_done = False
    failure_phase = None
    monitor_stderr = ""

    try:
        if args.memory_limit_mb and args.memory_limit_mb > 0:
            cgroup = CgroupLimit(args.memory_limit_mb, f"{run_id}-{rep_tag}")
            result["memory_limit"] = {"requested_mb": args.memory_limit_mb, "applied": False}

        monitor = start_monitor(monitor_jsonl, monitor_summary_path, os.getpid(), marker_value,
                                cgroup.path if cgroup else "")

        launch_args = [
            "--no-sandbox",
            "--enable-unsafe-swiftshader",
            "--ignore-gpu-blocklist",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--mute-audio",
            marker,
        ]
        launch_kwargs = {"headless": True, "args": launch_args}
        rec.phase_t0 = now_iso()
        rec.phase_begin("browser_startup")
        if cgroup:
            cgroup.setup(pw.chromium.executable_path)
            launch_kwargs["executable_path"] = cgroup.wrapper_path
        browser = pw.chromium.launch(**launch_kwargs)
        result["browser_version"] = browser.version
        context = browser.new_context(viewport={"width": args.viewport_width, "height": args.viewport_height})
        context.add_init_script(INIT_SCRIPT)
        page = context.new_page()
        cdp = context.new_cdp_session(page)
        if cgroup:
            cgroup.verify_applied()
            result["memory_limit"] = cgroup.snapshot()

        page.on("console", lambda msg: rec.add_event("console", msg.text, level=msg.type))
        page.on("pageerror", lambda err: rec.add_event("pageerror", str(err), level="error"))
        page.on("crash", lambda _: rec.add_event("crash", "page crashed", level="error"))
        browser.on("disconnected", lambda: rec.add_event("disconnected", "browser disconnected"))

        # Graphics probe on about:blank before the app loads
        page.goto("about:blank")
        graphics = page.evaluate(PROBE_GRAPHICS_JS)
        webgpu_info = graphics.get("webgpu_adapter")
        webgpu_ok = bool(graphics.get("webgpu_api") and webgpu_info is not None)
        webgl_ok = bool(graphics.get("webgl2"))
        chosen = None
        if args.backend == "webgpu":
            chosen = "webgpu" if webgpu_ok else None
        elif args.backend == "webgl":
            chosen = "webgl2" if webgl_ok else None
        else:
            chosen = "webgpu" if webgpu_ok else ("webgl2" if webgl_ok else None)
        adapter_text = ""
        if chosen == "webgpu":
            adapter_text = " ".join(str(v) for v in (webgpu_info or {}).values() if v)
        elif chosen == "webgl2":
            adapter_text = " / ".join(str(v) for v in (graphics.get("webgl_renderer"), graphics.get("webgl_vendor")) if v)
        graphics_class = "unknown"
        if adapter_text:
            graphics_class = "software" if SOFTWARE_RE.search(adapter_text) else "hardware"
        graphics.update({"chosen_backend": chosen, "adapter_text": adapter_text, "adapter_class": graphics_class})
        result["graphics"] = graphics
        rec.phase_end("browser_startup")
        if chosen is None:
            raise RuntimeError(f"no supported graphics backend available: {json.dumps(graphics)[:400]}")

        url = args.url.rstrip("/") + "/"
        params = []
        if chosen == "webgl2":
            params.append("webgl=1")
        elif chosen == "webgpu":
            params.append("webgpu=1")
        if args.enable_profiling:
            params.append("perf=1")
        final_url = url + ("?" + "&".join(params) if params else "")

        # --- editor initialization -------------------------------------
        rec.phase_t0 = now_iso()
        t_init = rec.phase_begin("editor_init")
        page.goto(final_url, wait_until="domcontentloaded", timeout=int(args.startup_timeout * 1000))
        page.wait_for_function(
            "() => window.__rswWasmReady === true && !!document.getElementById('rustudio_canvas')"
            " && !document.getElementById('loading_overlay') && typeof window.__rswSetUnsavedChanges === 'function'",
            timeout=int(args.startup_timeout * 1000),
        )
        ready_ev, ready_m = rec.find_console(RE_READY)
        deadline = time.monotonic() + 20
        while ready_ev is None and time.monotonic() < deadline:
            time.sleep(0.25)
            ready_ev, ready_m = rec.find_console(RE_READY)
        init_done = time.monotonic()
        result["startup_duration_s"] = round(init_done - t_init, 3)
        if ready_m:
            result["engine"]["ready_line"] = ready_ev["text"]
        rec.phase_end("editor_init")

        # Let Rustudio's background Studio assets / DataModelPatch finish so a
        # drop does not land while the main thread is decoding them.
        rec.phase_begin("background_asset_load")
        t_bg = time.monotonic()
        deadline = t_bg + args.background_settle_timeout
        prev_frames = None
        while time.monotonic() < deadline:
            ev, _ = rec.find_console(RE_BACKGROUND_DONE)
            if ev is not None:
                bg_settle_done = True
                break
            # Fallback signal: console quiet for >2.5 s AND the frame counter is
            # still advancing (not a main-thread stall).
            perf, _, err = cdp_eval(cdp, PROBE_PERF_JS, 1500)
            frames = perf.get("frames") if isinstance(perf, dict) else None
            last_console_ts = max((e["ts"] for e in rec.console_lines()), default=t_bg)
            if (err is None and frames is not None and prev_frames is not None
                    and frames > prev_frames and time.monotonic() - last_console_ts > 2.5):
                bg_settle_done = True
                break
            prev_frames = frames
            time.sleep(0.5)
        time.sleep(1.0)
        result["background_assets_settled"] = bg_settle_done
        rec.phase_end("background_asset_load", {"settled": bg_settle_done})

        # --- idle baseline ---------------------------------------------
        t_idle = rec.phase_begin("idle_baseline")
        wait_with_sampling(cdp, rec, args.idle_seconds, "idle_baseline")
        rec.phase_end("idle_baseline")
        if args.capture_screenshots and screenshot(page, shots_dir / f"{rep_tag}_idle.png"):
            result["screenshots"]["idle"] = f"screenshots/{rep_tag}_idle.png"

        # --- place load -------------------------------------------------
        rec.phase_t0 = now_iso()
        t_load = rec.phase_begin("place_load")
        drop_place_file(page, place)
        opened = None
        open_fail = None
        open_ev = None
        deadline = t_load + args.load_timeout
        last_sample = 0.0
        while time.monotonic() < deadline:
            for ev in rec.console_lines():
                if ev["ts"] < t_load:
                    continue
                if re.search(rf"Opened\s+{re.escape(place.name)}\s+\(\d+ instances\)", ev["text"]):
                    opened = ev
                    break
                m = re.search(rf"Could not open\s+{re.escape(place.name)}\s*:?\s*(.*)", ev["text"])
                if m:
                    open_fail = m.group(1) or ev["text"]
                    open_ev = ev
                    break
            if opened or open_fail:
                break
            if time.monotonic() - last_sample >= 1.0:
                sample_browser(cdp, rec, "place_load")
                last_sample = time.monotonic()
            time.sleep(0.2)
        if opened:
            result["place_loading_s"] = round(opened["ts"] - t_load, 3)
            result["engine"]["opened_line"] = opened["text"]
            rec.phase_end("place_load", {"opened_line": opened["text"]})
        elif open_fail:
            result["place_loading_s"] = round(open_ev["ts"] - t_load, 3)
            rec.phase_end("place_load", {"error": open_fail})
            failure_reason = f"place_load_failed: {open_fail[:200]}"
            failure_phase = "place_load"
        else:
            rec.phase_end("place_load", {"timeout": True})
            failure_reason = "place_load_timeout"
            failure_phase = "place_load"
        if args.capture_screenshots and screenshot(page, shots_dir / f"{rep_tag}_loaded.png"):
            result["screenshots"]["loaded"] = f"screenshots/{rep_tag}_loaded.png"

        if failure_reason is None:
            # --- post-load idle ------------------------------------------
            rec.phase_begin("post_load_idle")
            wait_with_sampling(cdp, rec, args.post_load_idle_seconds, "post_load_idle")
            rec.phase_end("post_load_idle")
            result["_post_load_done"] = True
            result["_after_stop_monitor"] = last_monitor_sample(monitor_jsonl)

            # --- Play ----------------------------------------------------
            if args.enable_play:
                rec.phase_t0 = now_iso()
                t_play = rec.phase_begin("play_init")
                try:
                    box = page.locator("#rustudio_canvas").bounding_box()
                    if box:
                        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    else:
                        page.mouse.click(args.viewport_width / 2, args.viewport_height / 2)
                except Exception as exc:
                    rec.add_event("action", f"canvas focus click failed: {exc}", level="warning")
                time.sleep(0.3)
                page.keyboard.press("F5")
                play_started = None
                play_start_m = None
                deadline = t_play + args.play_timeout
                last_sample = 0.0
                while time.monotonic() < deadline:
                    ev, m = rec.find_console(RE_PLAY_STARTED, since=t_play)
                    if ev is not None:
                        play_started = ev
                        play_start_m = m
                        break
                    if browser is None or not browser.is_connected():
                        break
                    if time.monotonic() - last_sample >= 1.0:
                        sample_browser(cdp, rec, "play_init")
                        last_sample = time.monotonic()
                    time.sleep(0.2)
                if play_started is not None:
                    result["play_startup_s"] = round(play_started["ts"] - t_play, 3)
                    ms = int(play_start_m.group(1))
                    detail_raw = play_start_m.group(2)
                    counters = {}
                    for token in detail_raw.split(", "):
                        mt = re.match(r"^(.*?)\s+(\d+)$", token.strip())
                        if mt:
                            counters[mt.group(1)] = int(mt.group(2))
                    result["engine"]["play_started_line"] = play_started["text"]
                    result["engine_reported_play_start_ms"] = ms
                    result["engine"]["play_start_counters"] = counters
                    rec.phase_end("play_init", {"engine_reported_ms": ms, "counters": counters})

                    # --- active simulation --------------------------------
                    rec.phase_begin("active_simulation")
                    t_sim = time.monotonic()
                    sim_end = t_sim + args.simulation_duration
                    shot_taken = False
                    while time.monotonic() < sim_end:
                        sample_browser(cdp, rec, "active_simulation")
                        if (not shot_taken and args.capture_screenshots
                                and time.monotonic() - t_sim >= args.simulation_duration / 2.0):
                            if screenshot(page, shots_dir / f"{rep_tag}_play.png"):
                                result["screenshots"]["play"] = f"screenshots/{rep_tag}_play.png"
                            shot_taken = True
                        remaining = sim_end - time.monotonic()
                        if remaining <= 0:
                            break
                        time.sleep(min(1.0, remaining))
                    rec.phase_end("active_simulation", {"duration_requested_s": args.simulation_duration})

                    # --- stop Play ----------------------------------------
                    rec.phase_t0 = now_iso()
                    rec.phase_begin("stop_play")
                    try:
                        page.keyboard.press("Shift+F5")
                        result["stop_sent"] = True
                    except Exception as exc:
                        result["stop_sent"] = False
                        rec.add_event("action", f"Shift+F5 failed: {exc}", level="warning")
                    wait_with_sampling(cdp, rec, args.post_stop_seconds, "stop_play")
                    if args.capture_screenshots and screenshot(page, shots_dir / f"{rep_tag}_stopped.png"):
                        result["screenshots"]["stopped"] = f"screenshots/{rep_tag}_stopped.png"
                    rec.phase_end("stop_play")
                    result["_after_stop_monitor"] = last_monitor_sample(monitor_jsonl)
                    result["notes"].append(
                        "Stop Play is sent as Shift+F5. Rustudio prints 'Stopped after ...' only in the "
                        "editor Output panel, not the browser console, so stop confirmation is visual "
                        "(screenshots/stopped) only.")
                else:
                    rec.phase_end("play_init", {"timeout": True})
                    if rec.unresponsive_events > 0:
                        failure_reason = "play_init_freeze"
                    elif browser is None or not browser.is_connected():
                        failure_reason = "browser_crash_during_play_init"
                    else:
                        failure_reason = "play_init_timeout"
                    failure_phase = "play_init"
        result["_post_idle_samples"] = None

    except Exception as exc:
        failure_reason = failure_reason or f"exception: {type(exc).__name__}: {str(exc)[:300]}"
        failure_phase = failure_phase or rec.current_phase
        try:
            rec.add_event("exception", f"{type(exc).__name__}: {exc}", level="error")
        except Exception:
            pass
        if page is not None:
            try:
                if screenshot(page, shots_dir / f"{rep_tag}_error.png", timeout_ms=8000):
                    result["screenshots"]["error"] = f"screenshots/{rep_tag}_error.png"
            except Exception:
                pass
    finally:
        # Close browser before stopping monitor so post-stop / exit is clean.
        try:
            if context is not None:
                context.close()
        except Exception:
            pass
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        monitor_stderr = ""
        if monitor is not None:
            _, monitor_stderr = stop_monitor(monitor, stop_file, monitor_summary_path)
        if cgroup is not None:
            try:
                result["memory_limit"] = cgroup.snapshot() or result.get("memory_limit")
            except Exception:
                pass
            cgroup.cleanup()

    # ------------------------------------------------------------------
    # Collect monitor data and build the iteration summary
    # ------------------------------------------------------------------
    monitor_samples = []
    if monitor_jsonl.exists():
        for line in monitor_jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                monitor_samples.append(json.loads(line))
            except Exception:
                pass
    monitor_summary = None
    if monitor_summary_path.exists():
        try:
            monitor_summary = json.loads(monitor_summary_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    result["monitor_summary"] = monitor_summary
    if monitor_summary is None and failure_reason is None:
        failure_reason = f"resource_monitor_failed: {(monitor_stderr or 'no summary produced')[:200]}"
        failure_phase = failure_phase or "monitor"
    result["_monitor_samples"] = monitor_samples
    result["_browser_samples"] = rec.browser_samples
    result["_events"] = rec.events
    result["_phases"] = rec.phases

    cg = (result.get("memory_limit") or {})
    cg_present = bool(cg.get("applied"))
    # Peak memory: cgroup memory.peak > PSS > RSS
    if cg_present and cg.get("memory_peak_bytes"):
        result["peak_memory_bytes"] = cg["memory_peak_bytes"]
        result["peak_memory_source"] = "cgroup.memory.peak"
    elif monitor_summary and monitor_summary.get("peak_browser_pss_bytes"):
        result["peak_memory_bytes"] = monitor_summary["peak_browser_pss_bytes"]
        result["peak_memory_source"] = "browser_pss_bytes (sum smaps_rollup Pss)"
    elif monitor_summary and monitor_summary.get("peak_browser_rss_bytes"):
        result["peak_memory_bytes"] = monitor_summary["peak_browser_rss_bytes"]
        result["peak_memory_source"] = "browser_rss_bytes (sum VmRSS, over-counts shared pages)"

    # Memory after Stop: the monitor sample captured just before the browser closed
    live = result.get("_after_stop_monitor")
    with_procs = [s for s in monitor_samples if s.get("browser_proc_count")]
    if live is None and with_procs:
        live = with_procs[-1]
    live_cg = (live or {}).get("cgroup") or {}
    if live is not None:
        if cg_present and live_cg.get("memory_current_bytes") is not None:
            result["memory_after_stop_bytes"] = live_cg["memory_current_bytes"]
            result["memory_after_stop_source"] = "cgroup.memory.current"
        elif live.get("browser_pss_bytes") is not None:
            result["memory_after_stop_bytes"] = live["browser_pss_bytes"]
            result["memory_after_stop_source"] = "browser_pss_bytes (sum smaps_rollup Pss)"
        elif live.get("browser_rss_bytes") is not None:
            result["memory_after_stop_bytes"] = live["browser_rss_bytes"]
            result["memory_after_stop_source"] = "browser_rss_bytes (sum VmRSS, over-counts shared pages)"

    # CPU and disk over the run (monitor samples that had browser processes)
    if monitor_samples:
        last = with_procs[-1] if with_procs else monitor_samples[-1]
        result["disk_read_bytes"] = last.get("disk_read_bytes")
        result["disk_write_bytes"] = last.get("disk_write_bytes")
        cpus = [s.get("cpu_percent") for s in (with_procs or monitor_samples) if s.get("cpu_percent") is not None]
        if cpus:
            result["cpu_usage_percent"] = round(sum(cpus) / len(cpus), 2)
        last_cg = next((s.get("cgroup") for s in reversed(with_procs) if s.get("cgroup")), None)
        if cg_present and last_cg:
            result["memory_limit"] = {**cg, **last_cg,
                                      "requested_mb": args.memory_limit_mb, "applied": True}

    bs = rec.browser_samples
    if bs:
        result["browser_side"] = {
            "js_heap_peak_bytes": max((s.get("js_heap_used_bytes") or 0) for s in bs) or None,
            "wasm_memory_peak_bytes": max((s.get("wasm_memory_max_bytes") or 0) for s in bs) or None,
            "max_frame_gap_ms": max((s.get("max_frame_gap_ms") or 0) for s in bs) or None,
            "unresponsive_probe_count": rec.unresponsive_events,
            "max_responsiveness_ms": max((s.get("responsiveness_ms") or 0) for s in bs) or None,
            "samples": len(bs),
        }
    result["error_count"] = rec.error_count
    result["script_timeout_count"] = rec.count_tag("script_timeout")
    result["oom_events"] = rec.count_tag("oom") + sum(
        1 for s in monitor_samples if (s.get("cgroup") or {}).get("memory_events", {}).get("oom_kill", 0) > 0)
    result["crash_events"] = rec.crash_events
    result["unresponsive_probe_count"] = rec.unresponsive_events
    result["freeze_events"] = rec.freeze_events()
    result["phases"] = rec.phases
    result["reported_status"] = None
    result["gpu_loss_events"] = rec.count_tag("gpu_loss")

    if failure_reason is None:
        result["status"] = "pass"
        result["failure_reason"] = None
    else:
        result["status"] = "fail"
        result["failure_reason"] = failure_reason
    result["failure_phase"] = failure_phase
    return result
