# FORK_NOTES — performance regression & diagnostic infrastructure

Working notes for the Rustudio web performance harness. Keep this file short;
update it after each phase.

## Scope

- Fork under test: `wtr61973-debug/rustudio-fork` (fork of `rustudio-org/rustudio`).
- Objective: reproduce/measure memory, freeze and startup problems on large
  places + Play mode. No engine optimization until the problem is measured.
- Phase 1: hosted web testing (`official_web`). Phase 2a: build the fork in CI
  (`fork_build`) to measure before/after engine changes.

## Harness files

- `.github/workflows/performance-web.yml` — `workflow_dispatch` (10 inputs:
  target, fixture, part_count, memory_limit, repetitions, simulation_duration,
  enable_play, enable_profiling, compare_upstream, capture_screenshots).
  `ubuntu-latest`, Python 3.12, Playwright Chromium (software rendering),
  uploads `reports/` (retention from repo variable `PERF_ARTIFACT_RETENTION_DAYS`,
  default 14). For `fork_build` it also builds wasm (`trunk build --release`,
  wasi-sdk 34), builds Studio packs, serves `dist/` on 127.0.0.1:8088 and runs
  the same harness against that URL.
- `tools/perf/generate_fixtures.py` — deterministic `.rbxlx` fixtures
  (baseplate, small, parts_10000/5000/1000/20000, parts, meshes_repeated,
  meshes_unique, texture_heavy, script_heavy, physics_heavy). Seed 42.
  Extras via CLI: `--parts --scripts --meshes --textures --anchored-ratio`.
- `tools/perf/resource_monitor.py` — independent monitor process (500 ms):
  browser tree RSS/PSS/swap/CPU/IO/major faults/proc count, system
  MemAvailable/swap/vmstat page-fault counters, cgroup v2 memory.max/current/
  peak/events/swap. Writes JSONL with flush per sample + summary JSON.
- `tools/perf/run_web_bench.py` — Playwright driver + phases + reports
  (`summary.json`, `metrics.csv`, `phases.json`, `errors.log`,
  `screenshots/`, `performance.md`). Targets: `official_web`, `fork_build`.
  `upstream_build` is rejected for now.
- `tools/perf/studio_packs.py` — runs `scripts/build-web-bundle.py` skipping
  zip entries whose name ends in `\` or `/` (Roblox zips store directories as
  `\dir\`; upstream wrote them as files and failed with FileExistsError).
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
- `compare_upstream` is recorded in config only; `upstream_build` is pending.
- `fork_build` CI runs a cold wasm build (~20 min first time); later runs reuse
  the `Swatinem/rust-cache` and `actions/cache` Studio packs/wasi-sdk.

## Completed

- Phase 1 harness (workflow + fixtures + monitor + driver + reports) on branch
  `perf/phase1-web-harness`.
- Workflow registered on `main` (only `.github/workflows/performance-web.yml`,
  commit `ac8f60e`); workflow_dispatch needs the file on the default branch.
- Concurrency group now includes `inputs.fixture` (commit `a3855b7` on branch,
  `39dec3a` on main): different fixtures run in parallel.
- Actions validation (branch `perf/phase1-web-harness`, commit `773036b`,
  target `official_web`, 15 s Play, 1 repetition, Chromium 161 headless,
  WebGL2 SwiftShader, Ubuntu 24.04 runner, 16 GB RAM): 10/10 scenarios pass.
  Runs: baseplate #1, texture_heavy #3, physics_heavy #10, parts_10000 #11,
  parts_20000 #12, script_heavy #13, meshes_repeated #14, parts_1000 #15,
  parts_5000 #16, meshes_unique #17.
  https://github.com/wtr61973-debug/rustudio-fork/actions/workflows/performance-web.yml
- Phase 2a `fork_build` target (commits `5656c12`, `c8b4208`, `7f9129e` on the
  branch; workflow registered on `main` at `c3f6862`). Run #19
  `fork_build/baseplate` (commit `7f9129e`, 15 s Play, 1 rep): PASS.
  Peak PSS 1216.8 MB, after Stop 1204.7 MB, wasm peak 451.0 MB,
  init 1.18 s, load 1.01 s, Play start 3.04 s (engine 608 ms),
  CPU 302 %, max frame gap 1.41 s, 5 console errors. Matches hosted baseline
  (1265 MB / 463 MB / 673 ms) within noise, so this is the before/after base.
  Run: https://github.com/wtr61973-debug/rustudio-fork/actions/runs/51098693420

### CI baseline matrix (median of 1 run; PSS = smaps_rollup Pss, MB = 1e6 bytes)

| scenario | init s | load s | Play start s | engine Play ms | peak PSS MB | after Stop MB | wasm MB | CPU % avg | max frame gap ms |
|---|---|---|---|---|---|---|---|---|---|
| baseplate | 2.99 | 1.01 | 3.96 | 673 | 1265 | 1255 | 463 | 281 | 1535 |
| parts_1000 | 1.72 | 1.07 | 4.47 | 612 | 1267 | 1246 | 478 | 285 | 1407 |
| parts_5000 | 2.19 | 1.46 | 6.77 | 989 | 1335 | 1293 | 520 | 300 | 2512 |
| parts_10000 | 1.95 | 1.54 | 7.70 | 1399 | 1347 | 1322 | 538 | 277 | 2298 |
| parts_20000 | 1.62 | 1.95 | 6.32 | 2235 | 1436 | 1399 | 615 | 280 | 2729 |
| meshes_repeated | 1.56 | 1.03 | 3.24 | 636 | 1267 | 1258 | 478 | 290 | 1257 |
| meshes_unique | 1.48 | 1.04 | 4.33 | 659 | 1267 | 1253 | 476 | 294 | 1522 |
| texture_heavy | 2.36 | 1.16 | 3.56 | 585 | 1267 | 1251 | 471 | 285 | 1419 |
| script_heavy | 1.52 | 1.03 | 4.20 | 618 | 1250 | 1242 | 472 | 288 | 1507 |
| physics_heavy | 1.72 | 1.20 | 5.99 | 768 | 1274 | 1258 | 481 | 298 | 1682 |

Findings:
- Fixed baseline dominates: even baseplate (21 instances) uses ~1.26 GB PSS
  and ~463 MB wasm memory. 20k extra parts add only ~170 MB PSS / ~150 MB wasm.
- Memory is not returned after Stop: peak vs after-Stop differ by <50 MB in
  every scenario.
- Load/Play time scales with instance count (engine Play 673 ms -> 2235 ms;
  load 1.0 s -> 1.95 s); meshes/scripts/textures/physics fixtures barely move
  the numbers because unauthenticated mesh/texture assets fail fast.
- CPU is ~280-300 % (sum over browser processes, ~3 cores of the runner) in
  every phase, including idle baseline: software rendering (SwiftShader) keeps
  CPU busy; 15 s Play adds ~15 s wall time only.
- place_load itself is 2-4 s wall; the phases `idle_baseline` (5 s),
  `post_load_idle` (3-4 s) and `stop_play` (4-7 s) are harness waits, not app
  freezes. Largest single rAF gap is 1.3-2.7 s around load/Play.
- `disk_read_bytes` 2.6-5 MB, writes ~0.4 MB; no paging signal.
- Play counter breakdown: baseplate 608 ms = runtimes made 123, server
  DataModel copied 0, block ending at `core scripts installed` 464, client
  replicated 1, physics 9, globals 7. parts_20000 2235 ms = runtimes made 113,
  server DataModel copied 25, block ending at `core scripts installed` 1874,
  client replicated 1, physics 135, globals 54, queries 22, scripts 7.
  So the hot block for big places is between `server DataModel copied` and
  `core scripts installed` (server default scripts + client replication +
  `init_client_core_scripts`), not the edit→server DataModel copy.

### Where to look next to lower memory (hypotheses for Phase 2/3)

1. The ~451-463 MB wasm baseline at idle (before any place is loaded) is the
   biggest single block. Likely fixed startup loads: embedded CoreScripts
   sources/runtime, reflection database (932 classes), default fonts/Studio
   SVG textures, egui/wgpu buffers, wasm allocator retention.
2. After-Stop retention (<50 MB released): wasm linear memory never shrinks;
   server/client DataModels and Luau runtimes are dropped in `stop_play_now`.
   Reuse of the freed regions, or an explicit allocator trim on wasm, needs
   checking.
3. The Play block ending at `core scripts installed` scales with parts
   (464 ms -> 1874 ms for 20k parts). Needs finer marks to split server
   defaults, client replication and CoreScripts install.

## Next steps

1. Phase 3: add finer `load_trace` marks inside the Play block (server
   default scripts, `initial_client_for_with_index`, `populate_starting_tree`,
   `init_client_core_scripts`) and run `fork_build` on baseplate + parts_20000
   to locate the scaling cost. Then try one small engine change, measure it
   with the same matrix on `fork_build`, and keep it only if memory/CPU/Play
   improve without breaking load or correctness.
2. Decompose the wasm baseline (~451 MB at idle) with a Cargo-feature/allocator
   experiment; target the largest fixed block.
3. Implement `upstream_build` (build `rustudio-org/rustudio` the same way) so
   `compare_upstream` can run both targets in one dispatch.
4. Phase 4: native Windows benchmark workflow (`--play`, `--shots`, `--bench`,
   `--stats`, `--self-test`) to confirm on real GPU/OS memory.
