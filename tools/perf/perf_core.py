#!/usr/bin/env python3
"""Rustudio Web performance benchmark / diagnostic harness.

Drives the hosted or self-hosted Rustudio Web build in headless Chromium with
Playwright, with an independent resource monitor process (resource_monitor.py)
and optional cgroup v2 memory limit. Writes the reports/ layout:

  summary.json  metrics.csv  phases.json  errors.log  screenshots/  performance.md

PHASE 1 scope: target=official_web (https://web.rustudio.org). No Rustudio
engine code is modified or compiled here.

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

TAG_PATTERNS = [
    ("script_timeout", re.compile(
        r"exhausted allowed execution time|script timeout|script timed out|TimeoutException", re.I)),
    ("wasm_trap", re.compile(
        r"RuntimeError|unreachable|wasm-function\[|panicked at|wasm trap|memory access out of bounds", re.I)),
    ("gpu_loss", re.compile(
        r"GPU device lost|device lost|DXGI_ERROR_DEVICE|device removed|device_lost", re.I)),
    ("oom", re.compile(
        r"\bOOM\b|out of memory|Aw, Snap|Cannot allocate memory|allocation failed|Out of memory", re.I)),
]

RE_READY = re.compile(r"rustudio .* ready\. Reflection database|rustudio \d+\.\d+\.\d+ ready")
RE_BACKGROUND_DONE = re.compile(r"Loaded Studio SVG textures|Loaded DataModelPatch\.rbxm")
RE_PLAY_STARTED = re.compile(r"\[startup\] Play started in (\d+) ms:\s*(.*)")
RE_PLAY_8S = re.compile(r"\[startup\] 8 s into Play(.*)")
SOFTWARE_RE = re.compile(r"swiftshader|llvmpipe|softpipe|software|basic render|warp|mesa offscreen", re.I)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def git_commit() -> str | None:
    env = os.environ.get("GITHUB_SHA")
    if env:
        return env
    try:
        out = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception:
        pass
    return None


def median_or_none(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def classify_text(text: str):
    return [tag for tag, rx in TAG_PATTERNS if rx.search(text or "")]


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------
class Recorder:
    def __init__(self):
        self.events = []            # dict(ts, ts_utc, phase, kind, text, tags)
        self.phases = []            # dict(phase, start, end, duration_ms, extra)
        self.browser_samples = []   # dict(ts, phase, ...)
        self.current_phase = "setup"
        self.phase_start = None
        self.phase_t0 = None
        self.error_count = 0
        self.crash_events = 0
        self.unresponsive_events = 0

    def phase_begin(self, name: str):
        self.current_phase = name
        self.phase_start = time.monotonic()
        return self.phase_start

    def phase_end(self, name: str, extra: dict | None = None):
        now = time.monotonic()
        start = self.phase_start if self.phase_start is not None else now
        dur_ms = round((now - start) * 1000.0, 1)
        self.phases.append({
            "phase": name,
            "start_mono": round(start, 3),
            "end_mono": round(now, 3),
            "start_utc": self.phase_t0,
            "end_utc": now_iso(),
            "duration_ms": dur_ms,
            "extra": extra or {},
        })
        self.phase_start = None
        self.phase_t0 = now_iso()
        return dur_ms

    def add_event(self, kind: str, text: str, ts: float | None = None, level: str = "info"):
        text = (text or "").replace("\n", " ")[:1200]
        tags = classify_text(text)
        ev = {
            "ts": round(ts if ts is not None else time.monotonic(), 3),
            "ts_utc": now_iso(),
            "phase": self.current_phase,
            "kind": kind,
            "level": level,
            "text": text,
            "tags": tags,
        }
        self.events.append(ev)
        if kind in ("pageerror", "crash"):
            self.error_count += 1
        if kind == "crash":
            self.crash_events += 1
        if kind == "console" and level == "error":
            self.error_count += 1
        return ev

    def console_lines(self):
        return [e for e in self.events if e["kind"] == "console"]

    def find_console(self, pattern, since: float | None = None):
        if isinstance(pattern, str):
            pattern = re.compile(pattern)
        for e in self.events:
            if e["kind"] != "console":
                continue
            if since is not None and e["ts"] < since:
                continue
            m = pattern.search(e["text"])
            if m:
                return e, m
        return None, None

    def count_tag(self, tag: str) -> int:
        return sum(1 for e in self.events if tag in e["tags"])

    def freeze_events(self) -> int:
        # unresponsive probes + long main-thread frame gaps (> 5 s) seen in browser samples
        gaps = 0
        seen_gap = False
        for s in self.browser_samples:
            if s.get("unresponsive"):
                continue
            gap = s.get("max_frame_gap_ms") or 0
            if gap > 5000 and not seen_gap:
                gaps += 1
                seen_gap = True
        return self.unresponsive_events + gaps


# --------------------------------------------------------------------------
# Browser-side instrumentation (injected before the page's own scripts)
# --------------------------------------------------------------------------
INIT_SCRIPT = r"""
(() => {
  const P = window.__perf = {
    frames: 0, firstFrameAt: 0, lastFrameAt: 0, maxGapMs: 0,
    longtasks: [], wasmMaxBytes: 0, wasmGrowCount: 0, wasmMemory: null,
    chunks: [],
  };
  const tick = () => {
    const now = performance.now();
    if (P.frames === 0) { P.firstFrameAt = now; }
    else {
      const gap = now - P.lastFrameAt;
      if (gap > P.maxGapMs) P.maxGapMs = gap;
    }
    P.lastFrameAt = now;
    P.frames++;
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
  const noteMemory = (m) => {
    if (!m) return;
    const bytes = m.buffer ? m.buffer.byteLength : 0;
    const cur = P.wasmMemory && P.wasmMemory.buffer ? P.wasmMemory.buffer.byteLength : 0;
    // Track the largest linear memory seen (a page can instantiate several).
    if (!P.wasmMemory || bytes >= cur) P.wasmMemory = m;
    if (bytes > P.wasmMaxBytes) P.wasmMaxBytes = bytes;
  };
  try {
    const origStream = WebAssembly.instantiateStreaming;
    if (origStream) {
      WebAssembly.instantiateStreaming = async function (...a) {
        const r = await origStream.apply(this, a);
        const inst = r && r.instance ? r.instance : r;
        if (inst && inst.exports && inst.exports.memory) noteMemory(inst.exports.memory);
        return r;
      };
    }
    const origInst = WebAssembly.instantiate;
    if (origInst) {
      WebAssembly.instantiate = async function (...a) {
        const r = await origInst.apply(this, a);
        const inst = r && r.instance ? r.instance : r;
        if (inst && inst.exports && inst.exports.memory) noteMemory(inst.exports.memory);
        return r;
      };
    }
    const origGrow = WebAssembly.Memory.prototype.grow;
    if (origGrow) {
      WebAssembly.Memory.prototype.grow = function (delta) {
        const r = origGrow.call(this, delta);
        P.wasmGrowCount++;
        noteMemory(this);
        return r;
      };
    }
  } catch (e) {}
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        if (P.longtasks.length < 400) {
          P.longtasks.push({ start: Math.round(e.startTime), duration: Math.round(e.duration) });
        }
      }
    }).observe({ type: 'longtask', buffered: true });
  } catch (e) {}
})();
"""

PROBE_GRAPHICS_JS = r"""
async () => {
  const out = {
    webgl2: false, webgl_renderer: null, webgl_vendor: null, webgl_error: null,
    webgpu_api: !!(navigator.gpu), webgpu_adapter: null, webgpu_error: null,
  };
  try {
    const c = document.createElement('canvas');
    const gl = c.getContext('webgl2');
    if (gl) {
      out.webgl2 = true;
      const ext = gl.getExtension('WEBGL_debug_renderer_info');
      out.webgl_renderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
      out.webgl_vendor = ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
    }
  } catch (e) { out.webgl_error = String(e); }
  if (navigator.gpu) {
    try {
      const a = await navigator.gpu.requestAdapter();
      if (a) {
        let info = a.info || null;
        if (!info && a.requestAdapterInfo) info = await a.requestAdapterInfo();
        out.webgpu_adapter = info ? {
          vendor: info.vendor || null, architecture: info.architecture || null,
          device: info.device || null, description: info.description || null,
        } : {};
        out.webgpu_fallback_adapter = !!a.isFallbackAdapter;
      }
    } catch (e) { out.webgpu_error = String(e); }
  }
  return out;
}
"""

PROBE_PERF_JS = r"""
(() => {
  const p = window.__perf || {};
  return {
    now: performance.now(),
    frames: p.frames || 0,
    maxFrameGapMs: p.maxGapMs || 0,
    latestFrameAgeMs: p.frames ? Math.max(0, performance.now() - (p.lastFrameAt || 0)) : null,
    longtasks: (p.longtasks || []).slice(-80),
    longtaskCount: (p.longtasks || []).length,
    wasmMaxBytes: p.wasmMaxBytes || 0,
    wasmCurrentBytes: (p.wasmMemory && p.wasmMemory.buffer) ? p.wasmMemory.buffer.byteLength : 0,
    wasmGrowCount: p.wasmGrowCount || 0,
    chunks: 0,
  };
})()
"""

DROP_FILE_JS = r"""
(name) => {
  const b64 = (window.__perf && window.__perf.chunks || []).join('');
  if (window.__perf) window.__perf.chunks = [];
  const bin = atob(b64);
  const u8 = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
  const file = new File([u8], name, { type: 'application/octet-stream' });
  const dt = new DataTransfer();
  dt.items.add(file);
  const targets = [document.getElementById('rustudio_canvas'), document.body, document];
  for (const t of targets) {
    if (!t) continue;
    t.dispatchEvent(new DragEvent('dragenter', { bubbles: true, cancelable: true, dataTransfer: dt }));
    t.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt }));
    t.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
  }
  return bin.length;
}
"""


# --------------------------------------------------------------------------
# cgroup v2 memory limit
# --------------------------------------------------------------------------
class MemoryLimitError(RuntimeError):
    pass


class CgroupLimit:
    """Puts only the browser process tree in a cgroup v2 directory with
    memory.max set. Needs passwordless sudo on the runner, which GitHub's
    ubuntu-latest runners provide. Raises MemoryLimitError if the limit cannot
    be verified as applied."""

    def __init__(self, limit_mb: int, run_id: str):
        self.limit_mb = int(limit_mb)
        self.bytes = self.limit_mb * 1024 * 1024
        safe = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id)[:60]
        self.root = f"/sys/fs/cgroup/rustudio-perf"
        self.path = f"{self.root}/{safe}"
        self.wrapper_dir = None
        self.wrapper_path = None
        self.applied = False
        self.events = {}
        self.swap_max = None

    def _sudo(self, *cmd, input_text: str | None = None, check: bool = True):
        res = subprocess.run(["sudo", "-n", *cmd], input=input_text, capture_output=True, text=True, timeout=30)
        if check and res.returncode != 0:
            raise MemoryLimitError(f"sudo {' '.join(cmd)} failed: {res.stderr.strip()[:300]}")
        return res

    def setup(self, real_chrome: str):
        if not Path("/sys/fs/cgroup/cgroup.controllers").exists():
            raise MemoryLimitError("cgroup v2 not available at /sys/fs/cgroup")
        if shutil.which("sudo") is None:
            raise MemoryLimitError("sudo not available; cannot create a cgroup")
        if self._sudo("true", check=False).returncode != 0:
            raise MemoryLimitError("passwordless sudo is not available; cannot apply a cgroup memory limit")
        self._sudo("mkdir", "-p", self.root)
        self._sudo("mkdir", "-p", self.path)
        for base in ("/sys/fs/cgroup", self.root):
            ctrl = Path(base, "cgroup.subtree_control")
            try:
                txt = ctrl.read_text()
            except OSError:
                txt = ""
            if "memory" not in txt.split():
                self._sudo("sh", "-c", f"echo +memory > {base}/cgroup.subtree_control", check=False)
        if not Path(self.path, "memory.max").exists():
            raise MemoryLimitError("memory controller is not available on the new cgroup")
        self._sudo("sh", "-c", f"echo {self.bytes} > {self.path}/memory.max")
        res = self._sudo("sh", "-c", f"echo 0 > {self.path}/memory.swap.max", check=False)
        if res.returncode == 0:
            self.swap_max = 0
        got = Path(self.path, "memory.max").read_text().strip()
        if got != str(self.bytes):
            raise MemoryLimitError(f"memory.max verification failed: wrote {self.bytes}, read {got}")

        self.wrapper_dir = tempfile.mkdtemp(prefix="rustudio-cgroup-wrap-")
        self.wrapper_path = os.path.join(self.wrapper_dir, "chrome-in-cgroup")
        script = (
            "#!/bin/sh\n"
            f'sudo -n sh -c "echo $$ > {self.path}/cgroup.procs" || exit 97\n'
            f'exec "{real_chrome}" "$@"\n'
        )
        with open(self.wrapper_path, "w", encoding="utf-8") as fh:
            fh.write(script)
        os.chmod(self.wrapper_path, 0o755)

    def verify_applied(self, timeout: float = 5.0) -> bool:
        if not self.wrapper_path:
            return False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                procs = Path(self.path, "cgroup.procs").read_text().split()
            except OSError:
                procs = []
            if procs:
                self.applied = True
                return True
            time.sleep(0.1)
        raise MemoryLimitError("browser processes did not appear in the cgroup; limit not applied")

    def snapshot(self):
        if not self.wrapper_path:
            return None
        base = Path(self.path)
        def rd(name):
            try:
                t = (base / name).read_text().strip()
                return None if t == "max" else int(t)
            except Exception:
                return None
        events = {}
        try:
            for line in (base / "memory.events").read_text().splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1].isdigit():
                    events[parts[0]] = int(parts[1])
        except Exception:
            pass
        self.events = events
        return {
            "requested_mb": self.limit_mb,
            "applied": self.applied,
            "cgroup_path": self.path,
            "memory_max_bytes": rd("memory.max"),
            "memory_current_bytes": rd("memory.current"),
            "memory_peak_bytes": rd("memory.peak"),
            "memory_swap_max_bytes": rd("memory.swap.max"),
            "memory_events": events,
        }

    def cleanup(self):
        self._sudo("rmdir", self.path, check=False)
        self._sudo("rmdir", self.root, check=False)
        if self.wrapper_dir:
            shutil.rmtree(self.wrapper_dir, ignore_errors=True)


# --------------------------------------------------------------------------
# Sampling helpers
# --------------------------------------------------------------------------
def cdp_eval(cdp, expression: str, timeout_ms: int = 2000):
    """Evaluate a trivial expression over CDP with a server-side timeout.
    Returns (value, elapsed_ms, error_string_or_None)."""
    t0 = time.monotonic()
    try:
        res = cdp.send("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "timeout": timeout_ms,
        })
        elapsed = (time.monotonic() - t0) * 1000.0
        if res.get("exceptionDetails"):
            desc = (res["exceptionDetails"].get("exception") or {}).get("description") \
                or res["exceptionDetails"].get("text") or "exception"
            return None, elapsed, str(desc)[:200]
        return (res.get("result") or {}).get("value"), elapsed, None
    except Exception as exc:  # target closed, timeout, etc.
        return None, (time.monotonic() - t0) * 1000.0, str(exc)[:200]


def sample_browser(cdp, rec: Recorder, phase: str, probe_timeout_ms: int = 2000):
    ts = time.monotonic()
    sample = {
        "ts": round(ts, 3),
        "phase": phase,
        "js_heap_used_bytes": None,
        "js_heap_total_bytes": None,
        "wasm_memory_max_bytes": None,
        "frames": None,
        "max_frame_gap_ms": None,
        "longtask_count": None,
        "responsiveness_ms": None,
        "unresponsive": False,
        "error": None,
    }
    try:
        heap = cdp.send("Runtime.getHeapUsage")
        sample["js_heap_used_bytes"] = heap.get("usedSize")
        sample["js_heap_total_bytes"] = heap.get("totalSize")
    except Exception as exc:
        sample["error"] = f"heap: {str(exc)[:120]}"
    perf, elapsed, err = cdp_eval(cdp, PROBE_PERF_JS, probe_timeout_ms)
    sample["responsiveness_ms"] = round(elapsed, 1)
    if err is not None:
        sample["unresponsive"] = True
        sample["error"] = (sample["error"] + " | " if sample["error"] else "") + err
        rec.unresponsive_events += 1
        rec.add_event("unresponsive", f"main-thread probe failed after {elapsed:.0f} ms: {err}", ts=ts, level="warning")
    elif isinstance(perf, dict):
        sample["frames"] = perf.get("frames")
        sample["max_frame_gap_ms"] = perf.get("maxFrameGapMs")
        sample["longtask_count"] = perf.get("longtaskCount")
        wasm_cur = perf.get("wasmCurrentBytes") or 0
        sample["wasm_memory_max_bytes"] = max(perf.get("wasmMaxBytes") or 0, wasm_cur)
        if perf.get("latestFrameAgeMs") is not None:
            sample["latest_frame_age_ms"] = perf.get("latestFrameAgeMs")
    rec.browser_samples.append(sample)
    return sample


def wait_with_sampling(cdp, rec: Recorder, seconds: float, phase: str, probe_interval: float = 1.0):
    end = time.monotonic() + seconds
    while True:
        sample_browser(cdp, rec, phase)
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(probe_interval, remaining))


def drop_place_file(page, place_path: Path):
    raw = place_path.read_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    page.evaluate("() => { if (window.__perf) window.__perf.chunks = []; }")
    step = 512 * 1024
    for i in range(0, len(b64), step):
        page.evaluate("(c) => { if (window.__perf) window.__perf.chunks.push(c); }", b64[i:i + step])
    return page.evaluate(DROP_FILE_JS, place_path.name)


def screenshot(page, path: Path, timeout_ms: int = 20000):
    try:
        page.screenshot(path=str(path), timeout=timeout_ms)
        return True
    except Exception:
        return False


def last_monitor_sample(path: Path):
    """Read the newest flushed monitor sample (monitor flushes every 0.5 s)."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 65536))
            tail = fh.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except Exception:
                    continue
    except OSError:
        pass
    return None


def start_monitor(out_jsonl: Path, out_summary: Path, root_pid: int, marker: str, cgroup: str):
    cmd = [
        sys.executable, str(MONITOR),
        "--out-jsonl", str(out_jsonl),
        "--out-summary", str(out_summary),
        "--interval", "0.5",
        "--root-pid", str(root_pid),
        f"--marker={marker}",
    ]
    if cgroup:
        cmd += ["--cgroup", cgroup]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def stop_monitor(proc, stop_file: Path, summary_path: Path):
    try:
        stop_file.write_text("stop", encoding="utf-8")
    except OSError:
        pass
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    if not summary_path.exists():
        # last chance: give the monitor time to flush its summary
        time.sleep(0.5)
    stderr_text = ""
    if not summary_path.exists() and proc.stderr is not None:
        try:
            stderr_text = proc.stderr.read() or ""
        except Exception:
            pass
    return summary_path.exists(), stderr_text.strip()
