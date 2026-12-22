# FORK_NOTES — performance regression & diagnostic infrastructure

Working notes for the Rustudio web performance harness. Keep this file short;
update it after each phase.

## Scope

- Fork under test: `wtr61973-debug/rustudio-fork` (fork of `rustudio-org/rustudio`).
- Objective: reproduce/measure memory, freeze and startup problems on large
  places + Play mode. No engine optimization until the problem is measured.
- Phase 1: hosted web testing (`official_web`) only.

## Harness files

- `.github/workflows/performance-web.yml` — `workflow_dispatch` (10 inputs:
  target, fixture, part_count, memory_limit, repetitions, simulation_duration,
  enable_play, enable_profiling, compare_upstream, capture_screenshots).
  `ubuntu-latest`, Python 3.12, Playwright Chromium (software rendering),
  uploads `reports/` (retention from repo variable `PERF_ARTIFACT_RETENTION_DAYS`,
  default 14).
- `tools/perf/generate_fixtures.py` — deterministic `.rbxlx` fixtures
  (baseplate, small, parts_1000/5000/10000/20000, parts, meshes_repeated,
  meshes_unique, texture_heavy, script_heavy, physics_heavy). Seed 42.
  Extras via CLI: `--parts --scripts --meshes --textures --anchored-ratio`.
- `tools/perf/resource_monitor.py` — independent monitor process (500 ms):
  browser tree RSS/PSS/swap/CPU/IO/major faults/proc count, system
  MemAvailable/swap/vmstat page-fault counters, cgroup v2 memory.max/current/
  peak/events/swap. Writes JSONL with flush per sample + summary JSON.
- `tools/perf/run_web_bench.py` — Playwright driver + phases + reports
  (`summary.json`, `metrics.csv`, `phases.json`, `errors.log`,
  `screenshots/`, `performance.md`).
- `tools/perf/requirements.txt` — `playwright==1.66.1`, `psutil==7.2.2`.

## Confirmed facts (from source + local hosted validation, 0.11.4)

- Hosted app entry: `crates/rustudio-web/src/main.rs` → `RustudioApp::new_web`
  (the old `WebShellApp` in `lib.rs` is not the hosted app).
- URL parameters read by the web build: `?webgl=1` (force WebGL2),
  `?webgpu=1`, `?perf=1`, `?diag=1`, `?nocache=1`, `?core=1`, `?extra=1`,
  `?place=demo|castle`, `?dpr=`.
- Ready signals: `window.__rswWasmReady`, canvas `#rustudio_canvas`,
  `#loading_overlay` removed, `window.__rswSetUnsavedChanges` function; console
  log `rustudio 0.11.4 ready. Reflection database has 932 classes.`
- Open a place in web: synthetic drag-and-drop of a `File` on
  `#rustudio_canvas`/`body`/`document` works (`app.rs` wasm branch
  `ctx.input(|i| i.raw.dropped_files)` → `dialogs.start_dropped` → `open_bytes`).
  Console logs `Opened <name> (<n> instances)` or `Could not open <name>: ...`.
- Play/Stop: `F5` (test) and `Shift+F5` (stop) in `src/shortcuts.rs`; the page
  `keydown` handler lets them reach egui. Play start logs
  `[startup] Play started in <ms> ms: <stage counters>` from
  `crates/rustudio-core/src/load_trace.rs` (`play_step`). Stage counters seen:
  runtimes made, server DataModel copied, core scripts installed, client
  DataModel replicated, physics built, globals bound, server queries warmed,
  server scripts started, DataModels running + compiled-module summary.
- Stop Play logs `■ Stopped after ...` only in the editor Output panel (not the
  browser console), so the harness can only verify stop visually.
- Local headless Chromium (Playwright 1.66.1, SwiftShader) against
  `https://web.rustudio.org`: WebGPU adapter unavailable (`No available
  adapters`), automatic fallback to WebGL2 software rendering (ANGLE Vulkan
  SwiftShader), weak-GPU mode. baseplate + parts_1000 loaded, Play started.
- Background startup: asset packs / `DataModelPatch.rbxm` load after the UI is
  ready; on software rendering a long main-thread stall was observed locally
  while those decoded. The harness waits for background settle before dropping
  the place.
- `diag=1` (`web/index.html`) already tracks WASM linear memory growth and GL
  texture/buffer MB but only sends them via `sendBeacon("/__diag")`; it does
  not expose them to a reader. The harness injects its own browser-side
  `__perf` (rAF frame gaps, long tasks, WebAssembly.Memory size, JS heap via
  CDP) without changing engine code.

## Latest local benchmark results (not CI; software rendering, 4 GB VM)

- baseplate (rep 1, 8 s sim): init 4.76 s, load 1.24 s, Play start 7.26 s
  (engine-reported 1345 ms), 3 console resource errors (unsigned run).
- parts_1000 (rep 1, 6 s sim): init 7.01 s, load 1.39 s, Play start 8.52 s
  (engine 1628 ms; 102 scripts compiled), wasm linear memory peak ~476 MB,
  browser tree RSS peak ~3.33 GB on a 4 GB VM (RSS over-counts shared pages).

## Hypotheses (all unconfirmed; none investigated yet)

Memory: excessive allocations, deep document cloning, server/client data
duplication, eager CoreScripts, unbounded caches, texture/mesh duplication,
physics init, blocking operations, Luau scheduler starvation, OS paging.

## Known limitations

- GitHub-hosted Ubuntu uses software rendering (SwiftShader WebGL2); timings
  and FPS are not comparable to a Windows PC with a GPU. WebGPU is reported
  unavailable there; the harness records backend, adapter and class.
- Hosted web is unsigned: mesh/asset downloads may fail with 401/404 and are
  counted as console errors; mesh-heavy fixtures exercise the paths but asset
  authentication needs sign-in (out of scope).
- cgroup v2 memory limit needs passwordless sudo on the runner; the harness
  verifies `memory.max`/`cgroup.procs` and fails the run if the limit is not
  applied. It was not verifiable locally (no sudo/cgroup).
- System-wide swap/page-fault counters are recorded but not attributed to the
  browser; high disk activity alone is not classified as paging.
- Stop Play confirmation is visual only (see above).
- Private fixtures: expected as secret `PERF_PRIVATE_PLACE_B64` (base64 of the
  place). Never commit a private place; never log its contents.
- `compare_upstream` is recorded in config only in Phase 1.

## Completed

- Phase 1 harness (workflow + fixtures + monitor + driver + reports) on branch
  `perf/phase1-web-harness`.
- Local validation: hosted web baseplate + parts_1000, memory limit failure
  path, all fixture generators.

## Next steps

1. Run `Performance Web` on Actions: baseplate (default) and parts_1000; store
   artifacts; check whether CI sees the same startup stall and memory profile.
2. Phase 2: add `upstream_build` / `fork_build` targets (reuse `docs/WEB.md`,
   `scripts/build-web-release.sh`, `scripts/serve-web.mjs`,
   `scripts/build-web-bundle.py`; cache cargo, wasi-sdk, trunk, wasm artifacts).
3. Phase 3: optional Cargo-feature instrumentation if external metrics cannot
   isolate the cause (load_trace + stage timers already exist natively).
4. Phase 4: native Windows benchmark workflow (`--play`, `--shots`, `--bench`,
   `--stats`, `--self-test`).
