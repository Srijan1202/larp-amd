# Performance plan: i5-13420H + RTX 4050 Laptop

Branch `perf/rtx4050-laptop`. Measured findings, ranked changes, and how to test them.

## The machine

| Part | What it is | Why it matters here |
|---|---|---|
| CPU | i5-13420H: 4 performance cores (8 threads) + 4 efficiency cores, 12 threads | The title was written for 7 uniform Zen 2 cores. Our CPU is the limit. |
| RAM | 16 GB, **one** DDR5-4800 stick (single channel) | Half the memory bandwidth of dual channel. RAM is 93–97% used while playing. |
| GPU | RTX 4050 Laptop, 6 GB (5.9 GB usable, ~4.7 GB budget) | Mostly idle. Card memory spills ~1.2 GB into shared memory. |
| Runner | larp-amd 4.6.1 at `D:\games\CNF-Larp-AMD` | Custom `larp.exe` from this branch; the original is kept as `larp.exe.original`. |

## Baseline (session of 2026-12-09, `tools/perf/session-report.ps1`)

```
world     174 samples of 5 s (14.5 min at >= 1000 draws/frame) of 33.5 min
fps       median 14.3  p10 11.4  p90 18.5  mean 14.8
frame     70.2 ms: 14.3 ms preparing submissions, 0.1 ms waiting on the GPU, 6266 draws
start     held 964 s for pipelines
```

**The game is CPU-bound.** The layer waits 0.1 ms a frame for the GPU, and the card sits idle about 43 ms of every frame. Lowering graphics settings barely helps; the fps comes from CPU time.

Where a 70 ms frame goes (from the earlier `LARP_CARD_TIMES` run):
- **~45 ms:** the title's own work before it records draws (game logic, streaming, AI). This is native x86 code; the layer does not translate it.
- **~50 ms:** recording and submitting, overlapping the above. Inside the layer:
  - `ExecuteCommandLists` takes 22–27 ms.
  - The present takes ~22 ms, because it force-drains held submissions (`queue.rs` `release_held_at_present`).
  - About 14,600 descriptor table fills and 9,500 heap-feed copies a frame.
- **"Preparing"** (the submission's CPU work) scales with draws: 11 ms at 4k draws, 31 ms at 11k.

## Findings from this pass

1. **The shader cache survives custom builds.**
   - The custom `larp.exe` embeds the same translator digests as the release (`LARP_SHADER_SOURCES` a9752342…, `LARP_SHADER_CACHE_SOURCE` 43f6011a…). Both are keyed "by sources", because `translation-manifest.txt` is empty in the release too.
   - So the key is the same, and rebuilding with changes outside `larp-shader` and `shader_cache.rs` keeps every translation.
2. **The 16-minute start was pipelines, not shaders.**
   - The run queued 88,561 pipelines from earlier sessions (`pipeline_hold = all`).
   - Most were passed over because their blobs were on disk. The last ~18,500 compiled at about 24 a second.
   - That run wrote 5,205 new pipeline blobs and 2,129 new shader translations. The run before it wrote 307 and 347.
   - Cause not yet confirmed. Candidates:
     - The driver refused older blobs. NVIDIA's own cache `%LOCALAPPDATA%\NVIDIA\DXCache` is at 4.6 GB, about its default size limit.
     - New areas visited.
     - New quad-mask variants.
   - The blob counters (`pipeline/blobs.rs` `say`) are debug-level and only print in a `diagnostics` build.
3. **Thread placement is a real trade-off on this CPU.**
   - `cpu_cores = fast` (the default) binds the title's threads to the 4 performance cores.
   - `free` (current) lets Windows also use the 4 efficiency cores.
   - The layer runs 8 recording threads (`subrender`), so `free` may win on throughput while `fast` may win on the main thread's latency. This needs an A/B, not a guess.
4. **The layer's CPU optimisations are already on:** `LARP_FAST_HEAP_TABLES`, `LARP_OPT_COPY_BATCH`, `LARP_OPT_VIEW_MIRROR`, `LARP_OPT_LIST_REUSE`, `LARP_OPT_RELEASE_HELD`. Late submission (`host::late`) is also on, so the card already overlaps the next frame's recording.
5. **System settings are fine.**
   - Windows power mode is "Best performance" on AC.
   - The runner picks the RTX 4050 itself, so the missing per-app GPU preference for the new path does not matter.

## Ranked changes

### Tier 1: settings only, no rebuild (test first)

| # | Change | Where | Expected | Risk |
|---|---|---|---|---|
| 1 | `pipeline_hold = drawn` | `options.ini` | Start in ~1–2 min instead of up to 16. The title waits only for the ~2,760 drawn and ~1,230 dispatched pipelines; the rest build in the background. | Some hitching in the first minutes while the background compiles. |
| 2 | NVIDIA Control Panel → Manage 3D settings → Shader Cache Size → **10 GB** (or Unlimited) | Driver | Fewer driver-side recompiles; likely removes the slow ~18k tail at start. | None (disk space). |
| 3 | `cpu_cores = fast` vs `free` | `options.ini` | Unknown: ±10%. | None. |
| 4 | `LARP_SLEEP_CAP` on vs off (line 148 of `bin\launch.ps1`) | `launch.ps1` | Unknown: removes 16 ms title sleeps at three places. | Pacing may change; revert by commenting out the line. |
| 5 | `texture_detail = 2` levels down | `settings.ini` `[picture]` | Gets card memory under budget (no 1.2 GB spill into shared RAM), which also frees system RAM. | Blurrier textures. |

### Tier 2: hardware and habits (largest single wins for a CPU-bound game)

- **A second 16 GB DDR5-4800 SO-DIMM.** Dual channel doubles memory bandwidth and ends the 95% RAM pressure, which forces Windows to compress 3.5 GB. CPU-bound emulation-style workloads commonly gain 15–30% from this.
- **Run `E:\games\america\free-ram-before-play.cmd`, and close VS Code and browsers before playing.**

### Tier 3: code (needs a profile first; each change stays opt-in behind a switch)

The order follows the measured cost. Each needs a Tracy capture (`cargo build --release -p larp --features tracy`) of one open-world minute first, so the work goes where the time actually is.

1. **The present's forced drain (~22 ms).**
   - Today the title's present thread submits everything queues still hold, under one lock.
   - Candidate: hand the drain to the existing lander/relay thread and let the present return once the back-buffer copy is queued.
   - The ordering rules in `release_held_at_present` (a producer before any consumer forced past a wait) must hold; this is the riskiest item.
2. **Descriptor tables (~14.6k fills a frame).**
   - Measure the `LARP_FAST_HEAP_TABLES` hit rate.
   - Candidate: key transient tables by a hash of their source slots across frames, so an unchanged table is reused instead of rebuilt (most open-world draws repeat frame to frame).
3. **Heap-feed copies (~9.5k a frame in ~10 sends).**
   - Candidate: coalesce adjacent ranges into one `CopyDescriptors` call per send, as `LARP_OPT_COPY_BATCH` does for uploads.
4. **Pipeline blob diagnostics at info level:** print the blob counters once at exit in release builds, so finding 2 can be confirmed without a diagnostics build.

Done so far on this branch:
- `LARP_SLEEP_CAP` (commit 4b8492e): an opt-in cap on the title's long `Sleep` calls at chosen places.
- `tools/perf/session-report.ps1`: this document's numbers, for every A/B session.

## Test protocol

1. Change **one** thing at a time (one row of Tier 1).
2. Start the game and load the save. Play **at least 10 minutes in the same open-world area** (the same loop or drive each time), then quit normally. Do not kill the process: a kill loses unwritten pipeline blobs.
3. Run:
   ```powershell
   D:\dev\larp-amd\tools\perf\session-report.ps1 -Label "<what changed>" -Csv D:\perf-runs.csv
   ```
4. Compare `fps_median` and `fps_p10` in `D:\perf-runs.csv`. Keep a change only if the median rises by more than ~1 fps (session-to-session noise is about that).
5. Run the baseline again at the end. Driver caches warm up, so the first and last runs bracket the drift.

Suggested order: 2 (driver cache size) → 1 (pipeline hold) → 4 (sleep cap on vs off) → 3 (cores) → 5 (textures).

## Results of the Tier 1 tests (2026-12-09/10)

| Session | fps median | p10 | Preparing ms | Start hold | Kept? |
|---|---|---|---|---|---|
| Baseline (`free`, hold `all`, sleep cap on) | 14.3 | 11.4 | 14.3 | 964 s | — |
| NVIDIA cache 10 GB + `pipeline_hold = drawn` | 13.8 | 10.8 | 12.4 | 322 s | **yes** (start ~3× faster) |
| Sleep cap off | 13.2 | 10.8 | 16.5 | 268 s | no |
| Sleep cap on | 14.3 | 10.7 | 15.4 | 311 s | **yes** (+~1 fps, near noise) |
| `cpu_cores = fast` | 12.4 | 10.5 | 19.8 | 250 s | no (−~2 fps) |
| `texture_detail` 2 levels down | 13.0 | 9.9 | 17.9 | 335 s | no (CPU-bound; no gain) |

- **Kept:** `cpu_cores = free`, `pipeline_hold = drawn`, the sleep cap on, `texture_detail` 1 level down.
- **Cores:** binding the title to the 4 performance cores costs ~5 ms of submission preparing a frame. The 8 recording threads need the efficiency cores too.
- **Overall:** every setting moved fps by about ±1, so what is left is Tier 2 (RAM) and Tier 3 (code).

## Tracy profile (2026-12-10, 60 s in the open world)

Build: `cargo build --release -p larp --features tracy --target-dir target-tracy`. Captured with Tracy 0.14.1 `tracy-capture -s 60`; read with `tracy-csvexport` (`-s` tab, `-e` self times, `-u` per event).

- **Frames:**
  - 72 ms on average in steady state.
  - 84 ms while the pipelines left after a `drawn` hold were still being made in the background. That lasts ~1.5 min after the hold, with 2 workers at ~20 ms a frame each.
- **Busy per 72 ms frame, by thread** (outermost zones, steady state):

| Threads | Busy each | What |
|---|---|---|
| 8 recording threads | 36–39 ms | The title's recording phases (lighting, g-buffer, shadows, water…). The layer's own measured calls inside them are only ~2–3 ms (list reset 1.0, close 0.8, host calls 0.6). |
| 1 submission thread | 27 ms | `ExecuteCommandLists` 23.6 ms: host calls 11 ms, of which `copy_send` is ~19 calls at 380 µs (many small `CopyBufferRegion`s, then Close and Execute). The present is 4.5 ms. |
| 12 DirectStorage workers | 23 ms | ~1,800 requests a second, nearly all zlib. Inflate is **68 ms of CPU a frame** (about one core). Reads wait 1.7 ms each on the SSD. |
| Lander and relay | 10–15 ms | Mostly waiting for the card's fences. |

- **Reading:** the frame is the title's recording work on 8 threads plus a serial part. They share 12 hardware threads (4 P-cores with HT, 4 E-cores) with 12 DirectStorage workers that do the console's hardware decompression in software, at the same priority.
- **DirectStorage store:** the decoded-result store (`dstorage/store.rs`) serves only BCPack requests. zlib requests are read and inflated every time.

### Changes from the profile

| # | Change | Switch | Status |
|---|---|---|---|
| 6 | DirectStorage workers' thread priority | `LARP_DSTORAGE_PRIORITY=-1` (below normal; default 0 = unchanged) | Built; on in the runner's `launch.ps1` for the next A/B |
| 7 | Fewer DirectStorage workers | `LARP_DSTORAGE_WORKERS=6` (exists) | To test after 6 |
| 8 | Background pipeline workers during play | `LARP_PIPELINE_BACKGROUND_THREADS=1` (exists) | Optional: shorter hitch window vs. longer background |
| 9 | `copy_send`: fewer, larger copies | code | Candidate: merge runs that do not overlap into one list |
| 10 | zlib results in the decoded store | code | Candidate: needs a cap well under the 256 GB default (disk 512 GB) and a check that reads of the larger decoded entries cost less than the inflate they save |

## What other low-VRAM forks do (read 2026-12-10)

| Fork | Machine | What it reports | What gets it there |
|---|---|---|---|
| `ImTaneax/VIctory-RTX3050-4gb` (VIctory lineage) | RTX 3050 Laptop 4 GB, i5-12450H (4P+4E), 16 GB | **7–8 fps** native in the world (7–13 in its status). "RAM is still the limit; 30 fps not reached." | Descriptor-heap sync spread over threads, more frames in flight (`SUBMIT_FRAMES=3`), relay signalling earlier. Its 25–30 is frame generation (`PLAY_FRAMEGEN_LAPTOP.cmd`). |
| `nahueldlsl/VIctory-RTX3050-8GB-Hybrid` (larp v1.2.1) | RTX 3050 8 GB, **desktop Ryzen 5 3600, 32 GB** | 30 fps native only in scenes under 2,500 draws; **22 fps** in heavy outdoor scenes (2.5k–4.9k draws). 60 shown with FSR FG 2x. | DLSS Performance Preset E, **Reflex off** (measured +15.5 ms p95 sawtooth with it on), pipeline wait 6 ms, `-C target-cpu=znver2`, 32 GB RAM, ray tracing off. |
| `zhu120212-dot/larp-NVIDIA` | RTX 5060 Laptop, **Core Ultra 7 255HX** (8P+12E) | "Stable ~30" | DLSS frame generation 3x through Streamline; a far stronger CPU. |

**Comparison:**
- Our test area draws 5,000–11,000 a frame, two to four times their heavy scenes, on a weaker CPU with single-channel RAM.
- Our ~14 fps native there is not behind them. Their "25–30" is either light scenes on a desktop CPU, or frame generation.

**What carries over:**

| # | Change | How | Cost |
|---|---|---|---|
| 11 | DLSS frame generation 2x (Ada supports it; the log says "at most 1 generated") | F10 → Picture → Frame generation 2x (generator DLSS) | Latency of a 14 fps base; the GPU has room, it idles ~40 ms a frame |
| 12 | Reflex off | F10 → Picture → NVIDIA Reflex off | Measured by the 3050 8 GB fork to cut p95 spikes when CPU-bound |
| 13 | A build for this CPU | `RUSTFLAGS="-C target-cpu=native" cargo build --release -p larp --target-dir target-native` | A few % of CPU at most; the cache key is unchanged |

### Results of changes 6, 11–13 (2026-12-10)

| Session | fps median | p10 | Mean | Frame ms | Shown on screen | Kept? |
|---|---|---|---|---|---|---|
| Reflex on (earlier best) | 14.3 | 10.7 | 14.1 | 72.9 | — | — |
| `LARP_DSTORAGE_PRIORITY=-1` | 14.4 | 10.3 | 14.6 | 71.8 | — | yes (even; no loading cost seen) |
| + Reflex off | 14.4 | **11.8** | **15.3** | **68.7** | — | **yes** (better lows, as the 3050 8 GB fork found) |
| + DLSS frame generation 2x | 11.9 | 10.8 | 13.3 | 78.9 | ~24 | **yes**, for exploring and driving (title −2.5 fps: present ~3 ms more of CPU) |
| + `target-cpu=native` build | 12.5 | 10.7 | 13.1 | 78.8 | **24.7** (p10 21, p90 32) | yes (even; 17% more draws in that session) |

- **Settings and builds are exhausted.** What is left for real fps is code on the submission thread (~24 ms a frame) and RAM.
- **Frame generation** gets the shown rate to the 25–30 target band on average. The controls still respond at the title's ~12 fps.

### Joining the fed heap's copies (`LARP_FEED_JOIN=256`, 2026-12-10)

`LARP_COPY_STATS=1` measured the copy queue: ~9,500 `CopyBufferRegion` calls a frame at ~0.65 µs each, nearly all small fed-heap ranges. The join takes a range into an earlier queued copy when it lies within 256 bytes of it, gap bytes included.

| Session | What joins | Copy calls a frame | Recording | fps median | Shown | Preparing | Draws |
|---|---|---|---|---|---|---|---|
| native build | nothing | ~9,500 | ~5.7 ms | 12.5 | 24.7 | 19.5 ms | 6,798 |
| feed join 256 | after the last copy | — | — | 13.1 | 26.0 | 16.5 ms | 6,231 |
| feed join v2 | + inside the last copy | ~6,900 | ~4.3 ms | 10.9 | 22.4 | 20.7 ms | 8,368 |
| feed join v3 | + below the last copy | ~6,900 | ~4.1 ms | 11.6 | 22.3 | 19.6 ms | 8,156 |
| feed join v4 | any of the last 16 copies | **~2,750** | **~1.75 ms** | 11.1–11.8 | 21.6–22.3 | 18.4–19.0 ms | 7,550 |

- **The calls fell by about 70%**, and the submission thread's recording by about 4 ms a frame.
- **fps barely moved.** The copy recording is no longer on the critical path; the CPU as a whole is (8 recording threads, the submission thread and 12 DirectStorage workers on 12 logical cores).
- No visual problems were reported with any join version.

### Next: DirectStorage's zlib in the decoded-result store

The store kept only BCPack results. `LARP_DSTORAGE_CACHE_ZLIB=1` stores zlib-only results of 64 KiB and up as well, so a second read of the same request is a file read and a CRC check, not an inflate. `LARP_DSTORAGE_STATS=1` prints the store's hits and misses at info in release builds. The cap is set to 40 GB (`LARP_DSTORAGE_CACHE_GB`); the default of 256 GB is more than the laptop's free disk.

| Session | fps median | p10 | Shown | Frame ms | Store traffic |
|---|---|---|---|---|---|
| feed join v4 (zlib not stored) | 11.1–11.8 | 9.1–10.3 | 21.6–22.3 | 85–89 | — |
| zlib cache, first run (filling) | 11.8 | 10.2 | 23.5 | 84.5 | ~10 GB written |
| zlib cache, second run | **10.8** | **8.8** | 21.2 | **98.9** | 28.5 GB served in 6.7 min (peaks ~490 MB/s), 89k zlib hits |

- **Worse, so turned off.** The decoded results are several times the compressed source. On 16 GB of single-channel DDR5, reading them back costs more memory bandwidth than the inflate costs CPU. The store's original note was right for this machine too.

### Fewer DirectStorage workers (`LARP_DSTORAGE_WORKERS`, 2026-12-10)

The default is one worker per logical core (12), on top of 8 recording threads.

| Session | fps median | p10 | Shown | Frame ms | Preparing | Draws |
|---|---|---|---|---|---|---|
| feed join v4 (12 workers) | 11.1–11.8 | 9.1–10.3 | 21.6–22.3 | 85–89 | 18.4–19.0 | 7,550 |
| 6 workers | **12.0** | **10.6** | **23.8** | **83.1** | **16.5** | **8,080** |
| 4 workers | **12.7** | **10.8** | **24.9** | **78.2** | **16.2** | 7,192 |
| 4 workers + `LARP_PIPELINE_BACKGROUND_THREADS=1` | 12.4 | 10.5 | 24.3 | 80.5 | 17.1 | 7,502 |

- **6 was better on every measure in a heavier scene**, and with the decoded-result store emptied before it (its BCPack results were being made again).
- **4 was better again**, in a somewhat lighter scene and a shorter session (3.2 min in the world). Kept. `LARP_PIPELINE_BACKGROUND_THREADS=1` (default 2) is tested next: the background compiles after the hold cost ~2 fps while they run.
- **One background compile thread was even** (a slightly heavier scene). Kept.

### The feed's lock (`LARP_COPY_STATS`, 2026-12-11)

Measured on the title's threads, per frame, over a 5.5 min session:

| Announcements | Time in them | Waiting for the lock | Holding it |
|---|---|---|---|
| ~10,000 | ~57 ms | **~40 ms** | ~15 ms |

- Holding is ~1.5 µs a section, waiting ~4 µs: eight threads queue on one lock, and a waiter that sleeps pays for being woken.
- **`LARP_FEED_LANES=8`** deals the heap's 64 KiB blocks to 8 lanes, each with its own lock, queue and 4 MiB upload arenas. All copies of a byte stay in one lane and keep their order; the first fill goes up before every lane.

| Session | Time in announcements | Waiting | Holding | Copy calls | fps median | p10 | Shown | Draws |
|---|---|---|---|---|---|---|---|---|
| one lock (background compile 1) | ~57 ms | ~40 ms | ~15 ms | ~2,750 | 12.4 | 10.5 | 24.3 | 7,502 |
| 8 lanes | **~31 ms** | **~16 ms** | ~13.5 ms | ~4,400 | 12.2 | **11.0** | 23.5 | **8,359** |

- **The time in announcements nearly halved.** The fps held in the heaviest scene of the recent runs (11% more draws), with the best p10 so far; no visual problems were seen. Kept.
- Copies rose (joins stop at a block's end, and each lane joins only its own copies): ~1 ms more of recording on the submission thread.
- Half the waiting is left. Some blocks are written by several threads at once, and a thread preempted while holding a lane's lock (the CPU is oversubscribed) holds up the others. 16 lanes are tested next.

## Expectations

25–30 fps needs a 33–40 ms frame; today it is 70 ms, and about 45 ms of that is the title's own CPU work.
- **Settings alone** are unlikely to give more than 10–20%.
- **Dual-channel RAM** is the most likely single step up.
- **The Tier 3 code items** attack the layer's ~45–50 ms. They can close the rest of the gap only if the profile shows that time is on the critical path, not overlapped.
