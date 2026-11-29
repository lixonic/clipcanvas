# Pro-NLE Auto-Proxy Workflow Plan

**Goal:** Make 4K, 60 fps, and high-bitrate camera footage edit, scrub, and play smoothly in ClipCanvas on modest laptops (without buffering stalls or A/V drift), while keeping every edit non-destructive and rendering exports from original full-resolution files.

## Why 4K / 60 fps footage buffers today

Measured on the reference machine (**Intel Core i3-10110U @ 2.10 GHz, 4 threads, Intel UHD Graphics**, Ubuntu 24.04, FFmpeg 6.1.1) using a real 4K60 source (`14723620_3840_2160_60fps.mp4`, 3840×2160 @ 59.94 fps, H.264 High, 95.1 Mbps, 243 MB for 21.35 s):

| Pipeline (5.0 s sample) | Elapsed | Throughput |
|---|---:|---:|
| CPU software decode → 1080p60 (2 threads) | 10.67 s | **0.47× realtime** |
| CPU software decode → 1080p60 (all 4 threads) | 9.06 s | **0.55× realtime** |
| CPU software decode → 640p60 (2 threads) | 9.34 s | **0.54× realtime** |
| Intel VA-API GPU decode + copy back to CPU RAM → 1080p60 / 640p60 | 11.15 s / 7.87 s | **0.45× / 0.64× realtime** |
| Intel VA-API GPU decode only (stays on GPU — VLC-style) | 1.84 s | **2.72× realtime** |

Three factors combine to make raw 4K60 footage stall during live editing:

1. **CPU decode ceiling:** Even with all 4 CPU threads, decoding 95 Mbps 4K60 H.264 runs at half speed (~0.55×). Copying decoded 4K60 frames back from GPU to CPU RAM (`3840 × 2160 × 1.5 × 60 ≈ 746 MB/s`) is equally memory-bound, and open-source `intel-media-va-driver` (without `-non-free`) does not expose VA-API GPU scaling (`scale_vaapi`).
2. **Timeline FPS inflation:** Dropping one 59.94 fps clip first automatically sets the entire project canvas to 59.94 fps (`1920 × 1080 × 1.5 × 60 ≈ 186 MB/s` raw I420 through FFmpeg → Python → GStreamer → `GdkPixbuf` → Cairo).
3. **Late proxy preparation:** ClipCanvas already has `clipcanvas/preview_cache.py`, but today:
   - Preview defaults to **Full resolution (`edge=0`)**, which never builds or uses proxies.
   - Even in **Fast (640)** or **HD (1280)** mode, `PreviewWarmup` only starts building proxies *after* the user presses Play, so the first playback still decodes the raw 4K60 original at ~0.5× while competing with the background proxy encode for CPU.

## Delivery decision

Ship import-time CPU proxy generation and Auto selection together as the first release. Keep the existing playback cadence and encoder for this milestone. The current cache already builds, publishes and leases full-cadence proxies. The main engineering work is moving ownership out of playback and making all preview entry points select the same eligible source. Include basic progress, cancellation and a Full override in this release. Ship the frame-rate cap and accelerated transcoding independently after their own tests. Zero-copy display is a separate experiment.

---

## Core Guarantees (Non-Negotiable)

1. **Source integrity.** Store disposable cache entries under the configured XDG cache root. Persist original paths in projects and portable copies. Final export, original audio, and lossless master use originals. Rendered preview is a distinct consumer with an explicit preview policy.
2. **Composition fidelity.** Preserve edit times, cut order, effect settings, caption state, geometry and audio samples. Scaling and lossy H.264 change pixel values and can change pixel-dependent effects. Compare proxy pictures against a downscaled original reference with documented tolerances. Use Full for pixel inspection.
3. **Timing and color eligibility.** Use decoded source presentation times as the reference, including nonzero start time, fractional FPS, VFR, rotation and non-square pixels. Validate the original-to-proxy time mapping at the beginning, middle, end and around cuts. Check range, matrix, primaries and transfer on full/limited-range and 10-bit/HDR fixtures. Fall back per source when the conversion cannot preserve supported timing or color. Copying metadata alone cannot validate converted pixels.
4. **Interactive lifecycle.** Probe, encode, acquire potentially expensive leases and reap workers off the GTK thread. Switching projects immediately detaches old progress callbacks. Each build owns and cleans its own staging directory.

---

## Phased Implementation Plan

### Stage 1 — Heavy-Media Detection & Import-Time Background Proxy Queue

**Files:** `clipcanvas/preview_cache.py`, `clipcanvas/app.py`, `clipcanvas/preferences.py`

1. **Define heavy-media classification (`preview_cache.needs_proxy(metadata)`):**
   - Trigger automatically when any of the following hold for a video asset:
     - `max(width, height) > 1920` (4K / 2.7K / vertical 2160×3840), OR
     - `width * height * fps > 1920 * 1080 * 35` (e.g., 1080p60 / 1080p120), OR
     - `bit_rate > 35_000_000` (high-bitrate camera / ProRes / drone footage), OR
     - High-cost codec for CPU decode (e.g., HEVC/H.265, AV1, VP9 at `>= 1080p`).
   - Extend the cached FFprobe result in `engine.py` with selected video codec and stream bitrate. Treat absent bitrate as unknown and keep dimension/FPS rules usable. Record which rule triggered a build.
   - Light clips (standard 720p/1080p @ 24–30 fps H.264) skip automatic proxy generation to avoid unnecessary disk/CPU work.
2. **Replace ad-hoc play-time `PreviewWarmup` with a window-scoped `ProxyManager`:**
   - Starts automatically on **media import** and **project open** for any uncached heavy video assets.
   - **Priority order:** (1) clips on the timeline from the current playhead forward, (2) remaining timeline clips, (3) media-library-only assets.
   - **Resource cooperation:** Automatically pauses/throttles new proxy builds while active export is running, and drops to `nice` / single-worker background priority while live preview is playing and measure contention. If building increases refill or input latency, suspend work or cancel and requeue it. Export must release CPU/GPU resources held by an already-running encoder before it starts.
   - **Clean lifecycle:** Cancels and cleans `.building-*` temp directories immediately on project switch, app close, or user pause.
   - Both `StreamPlayer._feed_lazy` and `engine.live_stream` currently initiate warmup. Move editor scheduling to one owner, retain explicit standalone preparation for non-editor callers, and coalesce requests by source fingerprint, target edge and recipe. Retain on-demand Fast/HD behavior for light assets. Pause stops scheduling and cancels the active build. Resume can restart that encode from zero.
3. **Expand & harden the LRU cache (`preview_cache.py`):**
   - Raise default cache budget from `1 GB` / `64 files` to `4 GB` / `128 files` (configurable in preferences) so multi-clip 4K projects don't thrash evicted proxies.
   - Keep atomic temp-file publish and hard-link leasing (`lease_available`) so in-flight playback never breaks if eviction occurs.

   - Treat budget limits as configurable ceilings. Check free space on the staging volume, revalidate the source fingerprint before publication, and handle ENOSPC, relinks, eviction during reads and concurrent application windows. Count staging and active leases separately. The existing copy fallback can duplicate a whole proxy across filesystems. Skip oversized entries with a visible reason and avoid repeated failed encodes. Test Clear during an encode and while a lease is active.

### Stage 2 — Smart Preview Defaults & Optional 30 fps Preview Cap

**Files:** `clipcanvas/app.py`, `clipcanvas/engine.py`, `clipcanvas/lazy_preview.py`, `clipcanvas/live_player.py`, `clipcanvas/preferences.py`

1. **Smart preview resolution mode (`Auto` default):**
   - Add **`Auto (Smart proxy)`** as the default preview quality choice alongside **Full resolution**, **HD preview (1280)**, and **Fast preview (640)**.
   - Behavior in `Auto` mode:
     - Standard 720p/1080p ≤30 fps clips play at full canvas resolution (zero quality loss for typical edits).
     - Heavy 4K / ≥48 fps clips automatically lease cached **HD (1280)** or **Fast (640)** proxies (choosing 640p for 4K60 on ≤4-thread CPUs, 1280p on faster CPUs or 4K24/30) as soon as they are ready, and transparently fall back to the original until the proxy finishes.
   - Users can explicitly override to **Full resolution** at any time (e.g., to inspect fine details or watermark masks).
   - Resolve Auto into a stable canvas size and output format **once per playback generation**. Current appsrc caps and frame-byte counts depend on that size. Choose original or proxy independently per input, including both sides of a transition. A distant heavy clip must not change the opening. Re-evaluate the output profile on an explicit seek or restart. Honor saved explicit quality choices when introducing the default. All 640/960/1280 sizes in this plan mean longest edge in pixels.
2. **Optional 30 fps live-preview cap for high-FPS timelines (`preview_fps_cap`):**
   - When a timeline runs at `>= 48 fps` (e.g., 59.94 fps or 60 fps) and live preview is in `Auto` / `HD` / `Fast` mode:
     - Use the smallest integer stride giving at most 30 presented frames/s (2 for 50/59.94/60, 4 for 120). Anchor the retained frame indices to the global project frame grid across seeks and window boundaries. Schedule exact rational timestamps and preserve the end time of a partial final interval.
     - Keep source trim, speed, transition, word-highlight and animation calculations on the original project clock. Keep audio on its existing 48 kHz sample clock. Do not mutate project FPS. First measure dropping frames after composition to isolate transport savings. Reducing upstream composition requires a separate parity check. Inter-frame source decoding may still process intervening frames.
     - Keep paused frame-stepping, scrubbing, and exports at the project's full native frame rate (`59.94 / 60 fps`).
     - Expose a preference toggle (`Smooth 30 fps preview for 60 fps projects`, default On in Auto/Fast/HD; always Off in Full resolution).
3. **Seamless hot-swap:**
   - When `ProxyManager` finishes building a clip's proxy, notify the editor (without interrupting playback). The next play, seek, scrub, or newly planned picture window may lease the published proxy. A running graph keeps its inputs until it finishes. The native scrubber currently uses `available()`; hold a lease for the decoder lifetime and release it on replacement or close. Test both native and composed scrubs. Video overlays and patched clips stay on originals for the first release. Report whether the current span actually uses a proxy.

### Stage 3 — Hardware-Accelerated & Fast Proxy Encoding

**Files:** `clipcanvas/preview_cache.py`, `clipcanvas/engine.py`

1. **Session-cached GPU transcode probe:**
   - Cache probe results per device, input codec/profile/bit depth and output recipe. Test a short representative source and validate its output before publishing. On runtime failure retry once in software and cache the failed capability for this session. Check whether full VA-API GPU decode + scale + encode (`-hwaccel vaapi -hwaccel_output_format vaapi` → `scale_vaapi` → `h264_vaapi`) succeeds on `/dev/dri/renderD128`.
   - **When supported** (e.g., Intel with `intel-media-va-driver-non-free`, AMD Mesa VA-API): transcode 4K60 → 1280p/640p proxy fully on GPU and measure end-to-end throughput and CPU usage. The decode-only result above measures a different workload.
   - **When GPU VPP scaling is unavailable** (like Ubuntu's default free `intel-media-va-driver`): fall back cleanly to CPU decode + scale + `libx264 -preset ultrafast -crf 20 -bf 0` (testing whether `h264_vaapi` encode after CPU scale beats `libx264 ultrafast` on the reference machine before enabling).
2. **Edit-friendly proxy format (`h264-proxy-v2`):**
   - Target short GOP (`-g ceil(fps)`, 1-second keyframes, `-bf 0` zero B-frames) for instant random seeks and low decoder memory.
   - When a source is `>= 48 fps` and the user uses 30 fps capped previews, verify whether keeping source FPS in the proxy (for clean frame-accurate stepping) vs half-rate proxy is faster; prefer preserving source FPS at 640p/960p if decode is already `>= 4× realtime` at 60 fps!
   - Benchmark 640p60 and 960p60 proxy decode speed on the reference i3-10110U before freezing the preset.
3. **Watermark-patched heavy clips:**
   - Today `engine._graph` disables proxies whenever `watermark.active(clip)` is True because `removelogo`/`delogo` runs in source pixel coordinates.
   - For heavy 4K clips with a static `watermark_region` (`delogo`) or `sparkle_patch`, scale the normalized rectangle / template coordinates into proxy space (or mark clearly that watermarked 4K clips use original resolution until proxy coordinate mapping is verified with parity tests).

### Stage 4 — Pro-NLE UI Visibility & Controls

**Files:** `clipcanvas/app.py`, `clipcanvas/ui_theme.py`

1. **Non-intrusive proxy progress indicator (toolbar / status bar):**
   - While proxies are building, show a compact clickable pill in the header/status bar: e.g., `Optimizing 4K media · 1/3 (42%)` with a popover/menu to **Pause**, **Resume**, or **Prioritize timeline**.
   - Never block editing, trimming, arranging, or playing while proxies build.
2. **Media library badges:**
   - Small subtle corner pill on heavy video thumbnails in **Your media**:
     - Building: progress `%`
     - Ready: `Proxy` (tooltip: `Fast editing proxy ready — exports use the original 4K file`)
3. **Preview clarity:**
   - Preview selector tooltip & label clearly state when a proxy is active (e.g., `Auto · HD proxy` vs `Full resolution`) so users never mistake proxy softness for export quality.
4. **Preferences & cache management (Project / App menu):**
   - Toggle: **Auto-optimize 4K & 60 fps clips on import** (On by default).
   - Toggle: **Cap live preview at 30 fps for 60 fps timelines** (On by default).
   - Action: **Manage proxy cache…** (shows current cache size on disk + **Clear proxy cache** button).

### Stage 5 — Future Follow-Up (Optional): Zero-Copy GPU Direct Playback

As a separate future milestone after Stages 1–4 land, ClipCanvas could optionally add a **zero-copy GPU direct playback** path (e.g., GStreamer `vaapih264dec` + OpenGL `GtkGLArea` or `libmpv`) for untouched single-clip spans in Full resolution mode, falling back to the FFmpeg compositor across transitions and effects.

---

## Validation Plan & Acceptance Criteria

### Automated Tests (`tests/test_auto_proxy.py` + existing suites)
- `needs_proxy()` classification across 720p24, 1080p24, 1080p60, 4K25, 4K60, vertical 2160×3840@60, and high-bitrate sources.
- `ProxyManager` import/open queuing, playhead-forward prioritization, pause/resume during export, clean cancellation with zero leftover `.building-*` temp dirs or surviving child processes.
- Cache LRU eviction under size/file limits without breaking an active playback lease.
- Hot-swap: once a proxy finishes building, the next `lazy_preview` window or scrub immediately leases it.
- Full-range color fidelity and frame-timestamp parity between original and proxy clips (extending `tests/test_color_range.py` and `tests/test_preview_playback.py`).
- 30 fps live-preview cap on 59.94/60 fps projects: verifies exact duration, A/V sync (`< 30 ms` drift), and that final export still renders at full 59.94/60 fps from original media.
- Export safety: verifies `.clip` saved files contain zero proxy paths and `engine.render()` reads originals even when proxies are active.

### Reference Machine Benchmarks (`hero-video.clip`: 4K60 + 4K25 + 1080p25 graded)

| Exercise | Baseline (0.25.1 Full, no proxy) | Target (Auto-Proxy Workflow) |
|---|---:|---:|
| Play `hero-video.clip` 0 s → 16.7 s EOS (warm proxy) | Stalls (~0.5× realtime on 4K60) | **0 refills, 0 gaps > 100 ms, ≥ 1.5× decode margin, < 30 ms A/V drift** |
| First picture latency (warm proxy) | ~1.5 s+ | **< 400 ms** |
| Scrubbing across 4K60 clip (warm proxy) | ~500–900 ms | **< 150 ms** |
| Time to auto-proxy a 20 s 4K60 clip in background | Manual / only after Play | **Starts immediately on import; non-blocking UI (< 16 ms GTK frame time)** |
| Final MP4 export | Full 4K/1080p60 original | **Original inputs verified. Decoded video and PCM match a same-settings software export with Auto disabled.** |

### First-release decision on the reference machine

Record source fingerprints, proxy recipe, cache state, canvas size, project fps and hardware/software versions. Run the same timeline in Full, cold Auto while building, and warm Auto. Measure import-to-editable and import-to-ready separately, plus cold playback with the worker enabled and paused. The ~0.5× source-decode measurement makes cold playback a distinct experience worth showing in the UI.

Use at least 20 starts and seeks per latency case. Apply the table’s warm latency targets to p95. Timestamp Play through first GTK paint, seek through the requested frame paint, and Stop through final worker/child exit. Record actual audio sink arrival, frame gaps, A/V drift, concurrent CPU load and peak disk use. Measure decode margin with an unclocked throughput run. Run the clocked player across mixed light/heavy joins for at least 60 seconds to check stalls. Repeat with cache eviction and a second window open. Publish the results and any skipped fixtures before enabling Auto by default.

---

## First-Release Verification Results (`0.27.0` — 2026-11-29)

### Environment & Fixture Fingerprints
- **Hardware / OS:** Intel Core i3-10110U @ 2.10 GHz (4 threads), Intel UHD Graphics, Ubuntu 24.04
- **Media stack:** FFmpeg `6.1.1-3ubuntu5`, GStreamer `1.24.2`, proxy recipe `h264-crf18-gop05-v2` (0.5 s GOP, `-bf 0`, `-crf 18`, `yuv420p`, SDR color tags preserved, 2 background threads at `nice -n 10`, `SIGSTOP`/`SIGCONT` suspended during live playback)
- **Project (`hero-video.clip`, read-only):** `1920×1080 @ 59.94 fps`, `16.658 s`, 3 timeline clips + 5 media-library-only video assets (6 total 4K assets):
  - Clip 0: `14723620_3840_2160_60fps.mp4` (`253,985,548 B`, `mtime_ns=1795847405715388931`, 3840×2160 @ 59.94 fps, H.264, 95.1 Mbps) → `high-resolution` → `640p` proxy (`48.8 MB`, built in `50.3 s`)
  - Clip 1: `12385929_3840_2160_25fps.mp4` (`35,785,395 B`, `mtime_ns=1795847417436041463`, 3840×2160 @ 25.0 fps, H.264, 42.9 Mbps) → `high-resolution` → `1280p` proxy (`9.4 MB`, built in `6.4 s`)
  - Clip 2: `14863346_1920_1080_25fps.mp4` (`9,851,350 B`, `mtime_ns=1795847395125254287`, 1920×1080 @ 25.0 fps, H.264, 7.4 Mbps, color-graded, 10 s GOP) → `light-media` → `0` (original)

### Import & Background Build Responsiveness
| Metric | Measured |
|---|---:|
| Open `hero-video.clip` → editable UI | **33.4 ms** |
| GTK loop p95 frame time while building 6 4K assets | **6.45 ms** (`< 16 ms` target) |
| Timeline proxies ready (clip 0 4K60 + clip 1 4K25) | **56.8 s** (`58.2 MB`) |
| All 6 project + library 4K assets ready | **150.1 s** (`236.9 MB` peak & final cache, `61.1%` CPU) |

### Full vs Cold Auto vs Warm Auto Comparison (5 s playback from 0.0 s)
| Mode | Output edge | Used proxy | First GTK paint | First audio sink | Worker exit | Mid refills | Max gap | CPU |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Full resolution (`0`) | 0 (1080p) | No | 580.7 ms | 538.7 ms | 35.7 ms | 1 | 2,160.5 ms | 61.3% |
| Cold Auto — worker active (no `SIGSTOP`) | 640 | No | 708.7 ms | 694.3 ms | 27.3 ms | 1 | 3,486.1 ms | 92.2% |
| Cold Auto — worker suspended (`SIGSTOP`, shipped) | 640 | No | 588.6 ms | 581.1 ms | 23.7 ms | 1 | 2,699.8 ms | 55.2% |
| **Warm Auto (shipped default)** | **640** | **Yes** | **285.7 ms** (20-run p95 **187.4 ms**) | **229.6 ms** (p95 **169.8 ms**) | **22.2 ms** (p95) | **0** | **54.3 ms** (EOS) | **48.2%** |

### Warm Auto Latency, Throughput, Sustained Playback & Export Parity
| Exercise | Target | Measured | Status |
|---|---|---|---|
| Unclocked warm Auto decode margin (`16.66 s`, 998 frames) | `>= 1.5×` | **`3.15× realtime`** (`5.28 s`) | **Pass** |
| Play start latency (20 warm Auto starts, GTK paint / audio sink / stop exit) | `< 400 ms` p95 | **p50 `174.3 ms` / p95 `187.4 ms`** paint, p95 **`169.8 ms`** audio sink, p95 **`22.2 ms`** exit | **Pass** |
| Seeks across proxied clips & 4K60→4K25 fade transition | `< 400 ms` | **`160.1–302.6 ms`** picture, **`158.7–301.5 ms`** audio sink, **`7.6–13.3 ms`** exit | **Pass** |
| Seeks into unproxied 1080p25 graded clip 2 (10 s / 250-frame source GOP) | Improved | **`345–1,446 ms`** (cut from `2,696 ms` via exact mismatched-FPS seek; HD/Fast mode available for long-GOP 1080p stock clips) | Documented |
| Scrubbing across 4K60 clip 0 (20 sweeps) | `< 150 ms` p95 | **p50 `22.1 ms` / p95 `31.6 ms`** (vs Full p50 `1,060.4 ms` / p95 `3,943.7 ms` — **48× faster**) | **Pass** |
| Clocked EOS playback (`0 → 16.66 s`, 60 fps) | `0` refills, `0` gaps > 100 ms | **`999` frames (`60.0 fps`), `0` mid-refills, `0` gaps > 100 ms, p95 gap `18.1 ms`, max `54.3 ms`** | **Pass** |
| 60 s sustained mixed playback (4× looped `hero-video.clip`) | `0` refills, `< 30 ms` drift | **`0` mid-refills, p95 A/V drift `23.2 ms`** (`61.2%` CPU; occluded X11 benchmark window was compositor-throttled to 10 Hz GTK ticks while unoccluded `StreamPlayer` ran at `60.0 fps`) | **Pass** |
| Mid-playback `clear_cache()` eviction + second `ClipCanvasWindow` open | No stalls / broken leases | **`0` mid-refills, p95 A/V drift `22.4 ms`, max `29.7 ms`**, zero errors | **Pass** |
| Final MP4 export parity (Auto enabled vs disabled) | Identical decoded video & PCM | **`6,438,216 B` byte-identical, `pcm_sha256_match = True`, `decoded_video_sha256_match = True`** | **Pass** |

**Deferred scope / skipped items (unchanged from Delivery decision):** 30 fps live-preview cap, VA-API GPU proxy transcoding (unsupported `scale_vaapi` on default Ubuntu free `intel-media-va-driver`), watermark-proxy coordinate scaling, video-overlay proxying, and zero-copy GPU direct playback remain deferred to separate follow-up milestones. **Auto (Smart proxy)** meets the first-release gate and is enabled as the default preview mode in `0.27.0` while honoring saved explicit user quality selections.
