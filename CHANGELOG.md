# Changelog

## 0.32.1 — 2026-12-23

- Choose **Classic video (4:3)** at 1440 × 1080 from the welcome screen or canvas selector. Existing square projects keep their dimensions.

## 0.32.0 — 2026-12-22

- Right-click a video and choose **Tools → Remove pauses** to preview and adjust silence cuts with Natural, Tight or Aggressive pacing.
- Use **Tools → Edit via Transcript** to mark multiple passages, preview them together and update the video and captions with one Undo step.
- Save source transcripts with the project for reuse after splits, trims and speed changes. Run transcription in the background, regenerate on demand or hide captions in preview and export.

## 0.30.0 — 2026-12-21

- Download public video and audio into the media library using the bundled yt-dlp extractor. Choose a resolution when the source provides options.
- Keep all four media actions together as the workspace changes width.
- Use FFmpeg preview for AV1 clips when GStreamer has no AV1 decoder.

## 0.29.2 — 2026-12-17

- Fix dragging and moving overlay images, overlay videos, and text layers on the preview canvas:
  - Give `VideoCanvas` its own visible `GdkWindow` and route pointer/scroll events cleanly through its topmost transparent Cairo overlay so reparenting into the Portrait (`9:16`) workspace never leaves an intercepting `GdkWindow` above the `Gtk.EventBox` input window.
  - Keep the Realtime GPU engine warm during canvas overlay drags (`update_live_project` with a monotonic project revision in `frame_token` + live selection outline) for flash-free 60 fps dragging of video, image, and text overlays.
  - Fix CPU-fallback editing drags on watermark-repaired clips and image clips (`source_scrub_frame` now renders a clean base-only still instead of delegating to `scrub_frame` and flipping `composited = True` mid-drag, and cancels pending scrubs on press).

## 0.29.1 — 2026-12-16

- Rename the default preview mode dropdown label from **Auto (Smart proxy)** to **Auto (GPU)** and clarify the preview mode tooltip and Project menu cache labels so the UI accurately reflects proxy-free OpenGL realtime playback (with CPU-fallback proxy caching only for non-GPU/specialty-filter fallback).
- Refresh the landscape and portrait workspace screenshots in [README.md](README.md) to reflect the current `Auto (GPU)` UI.

## 0.29.0 — 2026-12-16

- Add the **Realtime 4K GPU Preview Engine** for Ubuntu Linux (`Gtk.GLArea` + OpenGL 3.3 / ES 3.0 via `libepoxy`):
  - Play 4K timelines directly from original files in realtime without generating MP4 proxies or waiting for `multiqueue` buffering stalls.
  - Run planar YUV (`I420`/`NV12`) → RGB colorimetry conversion, primary color grading, saturation, crop/zoom/rotation/flip, picture fades, clip transitions, video overlays, and cached Cairo captions/layers directly on the GPU.
  - Decode active clips and video overlays in-process with persistent GStreamer decoder pools, 0.85 s cut/overlay lookahead pre-roll, opaque occlusion culling, and a decoupled audio master clock with pause pre-priming.
  - Add a background memory-mapped indexed scrub cache (`clipcanvas/scrub_cache.py`) with playback priority gating for ~15 ms random-access 4K scrubbing.
  - Preserve automatic fallback to the FFmpeg composition pipeline for specialty CPU-only filters (Crayon, Match & Move, active watermark repair) and headless/no-GL environments.
- Refresh [README.md](README.md) with a focused Ubuntu Linux hero presentation and drop Windows packaging, CI, and test files (`build_windows.py`, `.github/workflows/windows.yml`, `packaging/windows/`, `tests/test_platform_windows.py`).

## 0.28.1 — 2026-12-16

- Overlay video now plays its own soundtrack in preview and export. Muting the clips on the video row does not mute the overlay. The layer can be muted, faded, and given the same voice effects as a timeline clip.
- Overlay video is drawn as a filmstrip on its own timeline row and accepts the same color grading and saturation controls as a timeline clip.

## 0.28.0 — 2026-11-30

- Add **Audio → Remove noise** for selected timeline clips and soundtracks. Preview and export apply local speech denoising and loudness adjustment. Projects save the reversible setting and extracted audio inherits it.

## 0.27.1 — 2026-11-29

- Eliminate mid-playback window-boundary stalls on timelines where video clips fade through short cards/stills (such as watermark-patched 1080×1920 sequences): advance steady and startup video window boundaries past still/card fade bridges so subsequent windows start cleanly on the zero-cost card instead of re-opening and deep-seeking the tail of the previous video clip.
- Avoid needlessly time-slicing short sparkle-patched clips that already fit within the window horizon, and raise the bounded video frame lookahead buffer to 128 MB / up to 96 frames.

## 0.27.0 — 2026-11-29

- Add the **Pro-NLE Auto-Proxy Workflow** for smooth 4K, 60 fps, and high-bitrate editing while keeping edits non-destructive and rendering audio and exports from original media:
  - Classify heavy media automatically (`> 1080p`, `> 1080p35` pixel rate, `> 35 Mbps`, or HEVC/AV1/VP9 at `>= 1080p`) while keeping light 720p/1080p ≤30 fps clips at full resolution and falling back to originals for ineligible 10-bit/HDR, wide-gamut, VFR, or nonzero-start-time sources.
  - Replace ad-hoc play-time warmup in the editor with a window-scoped `ProxyManager` that starts immediately on import/project open/relink, prioritizes timeline clips from the playhead forward, uses a 0.5-second GOP (`-bf 0`) for fast random seeks/scrubbing, suspends active builds via `SIGSTOP`/`SIGCONT` during live playback to prevent cold-playback CPU contention, and cancels/joins cleanly before export, project switch, or window close.
  - Default preview quality to **Auto (Smart proxy)** (honoring saved explicit preferences), decoupling the stable per-playback canvas size from per-clip proxy leasing so distant heavy clips never shrink a light opening while heavy clips still hot-swap seamlessly across newly planned windows and transitions.
  - Hold hard-linked proxy leases across the native `ScrubSession` decoder lifetime so concurrent cache eviction or clearing never interrupts scrubbing, and tighten proxy scrub stepping for instant 4K60 scrubbing.
  - Harden the preview proxy cache (4 GB / 128-file default budget, free-space guard, source fingerprint revalidation before atomic publish, session failure tracking, and non-destructive `clear_cache()`).
  - Add Pro-NLE proxy UI visibility: a non-intrusive header progress pill with Pause/Resume/Prioritize/Clear controls, media-library thumbnail `Proxy` / `%` badges, proxy-aware preview status labels, and Project menu **Auto-optimize 4K & 60 fps media** and **Manage proxy cache…** options.
- Fix slow seeking into mismatched-FPS clips (such as 25 fps clips on a 59.94 fps timeline) by seeking directly to exact project frame boundaries with first-frame PTS offset alignment instead of falling back to `skip = 0` over 40-second LCM periods.

## 0.26.1 — 2026-11-29

- Default new and reopened 9:16 projects to the **Portrait** workspace unless an explicit workspace preference was saved.
- Enable sample-accurate direct WAV seeking even when voice effects or speed changes are active, and in `engine._audio_input()` for trimmed late WAV segments (retaining the full-decode fallback for stale headers). Remove the leftover `fade_in_max` seek guard.
- Separate GTK frame handoff (`first_gtk_handoff_ms`) from actual Cairo paint (`first_gtk_paint_ms`), record true audio-sink arrival (`first_audio_sink_ms`) on both windowed and continuous routes, and defer worker-exit timing (`worker_exit_ms`) and `CLIPCANVAS_PERF_LOG` flushing until cleanup finishes.

## 0.26.0 — 2026-11-29

- Add **Expand preview** with a seek bar and a restore action, and a **Portrait** workspace with a full-height viewer and adjustable dividers.
- Preserve long audio fades across preview seeks and window boundaries. Seek directly in eligible PCM WAV soundtrack items.
- Accept up to 600 clips on the main timeline. Dense exports still use a single FFmpeg graph.

## 0.25.1 — 2026-11-28

- Fix sustained playback lag and audio/video drift on full-resolution timelines with effects (color grading, tracked watermark removal, and short faded cards):
  - Allow multi-threaded decoding and filtering (`video_threads <= 2`, `filter_complex_threads <= 4`) inside bounded video preview windows.
  - Pack steady-state video windows up to 10–16 s (up to 6 clips) instead of creating sub-second micro-windows around short faded cards.
  - Add a bounded asynchronous frame lookahead buffer between video windows and scale `multiqueue` byte capacity to hold the full 1.5 s buffer at 1080p+.
  - Pace `audio_source` within 80 ms of `video_source` so `multiqueue` waits for both streams before starting the clock and pauses both streams together if video ever falls behind.

## 0.25.0 — 2026-11-28

- Extend bounded picture windowing to composed timelines (transitions including dissolves, wipes, Flow and Match & Move, image clips with slow zoom, static/animated layers, and word-highlight captions) and time-slice long single clips when distant overlays or captions exist.
- Add bounded audio windowing and filter-aware deep-seek preroll (preserving echo, compressor, speed, fades and `acrossfade` continuity), skip no-op `atempo=1` processing on 1.0x tracks, and mix attached layer/caption sound effects only over the active playback interval instead of writing full-timeline WAV files.
- Add a bounded LRU caption sprite cache, optimize I420 row repacking and Cairo canvas frame surface reuse, and cache Timeline layout/hit/snap indices with binary-search viewport drawing so playhead updates stay sub-millisecond on dense multi-hour timelines.
- Add lightweight playback telemetry (`StreamPlayer.metrics` and optional `CLIPCANVAS_PERF_LOG` JSONL output) and extend `tools/benchmark_long_preview.py` for long-form composed fixtures.

## 0.24.0 — 2026-11-28

- Mark a stationary watermark directly on a source frame, compare the repair and apply it to preview and export. Reopen the tool to adjust or clear the region.

## 0.23.0 — 2026-11-26

- Detect and remove disappearing and drifting visible Gemini sparkles (common in image-to-video clips where the sparkle fades out partway through or moves with camera motion). Tracked patches generate time-bounded `removelogo` masks that follow the sparkle while visible, leave clean frames untouched once it vanishes, and stay aligned across seeks, trims and splits.
- Add the **Crayon drawing** color grading preset and adjustable **Crayon drawing** slider (0–100%), combining Pixar-inspired warm shading with edge-preserving wax smoothing, sketchy outlines and static textured paper across video, photo, card previews and exports.

## 0.22.1 — 2026-11-24

- Keep **Remove watermark** enabled on video clips after clearing a sparkle so clips with two visible Gemini sparkles can be scanned and patched again.
- Scan already-patched clips after applying their existing mask, detect shifted secondary sparkles in the bottom-right corner, and combine multiple patches into a single inpainting mask with per-pass Undo and `.clip` save/reopen support.

## 0.22.0 — 2026-11-24

- Apply voice effects and color grading to all eligible selected timeline items by default. Undo restores the whole batch.
- Add visible Gemini sparkle detection and removal to the timeline context menu for 720p and 1080p clips in either orientation.
- Use `.clip` for new projects, portable copies and recovery snapshots. Continue opening and saving existing `.clipcanvas` projects.

## 0.21.3 — 2026-11-12

- Dispose of replaced properties editors on the GTK main thread.
  This fixes a native text layout crash when a worker collects an old editor
  after applying caption edits and starting playback.
- Preserve the selected animation when applying it to all captions.
- Exercise repeated edits, save, reopen and live playback of generated Malayalam
  captions with a worker collection during playback.

## 0.21.2 — 2026-11-08

- Expand the visible canvas into the available preview pane as toolbar zoom
  increases. Pan only where the magnified canvas extends beyond the pane.
  Video, captions and layer hit testing share the same visible area.

## 0.21.1 — 2026-11-08

- Make the caption Highlight tile follow the spoken word and animate its sample.
  The first speech generation in a project with untouched caption settings now
  selects this style. Applying caption appearance retains the playhead.
- Replace numeric caption placement with horizontal and vertical alignment.
  Existing custom positions survive editing and preset round trips.
- Point the packaged desktop entry directly at the packaged executable.

## 0.21.0 — 2026-11-08

- Preserve recognized word timestamps and highlight the spoken word with a
  rounded yellow background and dark text, keeping other words white/outlined.
  Respect pauses and Malayalam shaping in native preview and exported video.
- Add caption position/size controls and Top/Middle/Bottom shortcuts, plus named
  style presets that retain placement and are available across projects.
- Keep word timing when moving cues and scale it when stretching their duration.
  Older/imported or reworded captions use evenly spaced timing until regenerated.
  Project files retain word timestamps; SRT retains cue text/timing only.
- Verify timing, persistence, preset save/load, native editor integration and
  real preview/export agreement, including silent gaps. Project format stays 8.

## 0.20.1 — 2026-11-07

- Fix dark paused/scrub previews of full-range video when native decoding
  reports limited-range levels. Correct color-range interpretation before RGB
  conversion, preserving the source matrix, transfer and primaries.
- Keep repeated seeks on the reusable native decoder. Read proxy range metadata
  independently so limited-range proxies are not expanded a second time.
  Fall back to the composition renderer if native range correction is unavailable.
- Verify original import color, full/limited-range sources, forward/backward
  seeking, proxies, live playback and lossless/MP4 exports with generated media.
  No automatic grade is added; saved edits and original files remain intact.

## 0.20.0 — 2026-11-06

- Add Automatic/Software MP4 encoding choices. Automatic tests Linux VAAPI with
  the selected canvas, frame rate, quality and speed before using the GPU, and
  retries the same composition in software if hardware rendering fails.
- Remember the last confirmed MP4 encoding choice; retain Software as the
  default. Hardware speedups depend on composition and load. Lossless masters
  and prepared previews retain their own software
  encoders. Source decoding, grading, crops, captions and audio processing stay
  on the shared composition path; saved project format remains 8.
- Bound each capability probe to four seconds, support prompt cancellation and
  process cleanup, and preserve original media/existing exports on failure or
  cancellation. Show the active encoding path and software retries in progress.
- Verify real Intel VAAPI exports at every quality/speed combination, including
  full frame counts, picture fidelity and exact soundtrack agreement. Extend the
  export benchmark with hardware/software comparisons and actual-path reporting.

## 0.19.0 — 2026-11-05

- Add Fast, Balanced and Efficient compression MP4 export speeds independently
  of the existing quality choices. Default to Fast and remember the last
  confirmed MP4 speed across launches; cancelling either dialog keeps it unchanged.
- Allow up to two export filter workers while retaining single-threaded input
  decoders, the encoder's four-thread cap and the existing preview budget.
- Keep original-source resolution, crops, grading, frame timing, audio effects,
  atomic output publication and cancellation. Lossless masters retain FFV1/PCM;
  their speed selector is disabled. Project format remains 8.
- Add a repeatable full-export time/memory benchmark and generated-media checks
  for speed choices, image quality, exact serial/parallel lossless output,
  soundtrack agreement, source safety and native dialog preferences.
- Measure 28–32% shorter Fast exports on generated 1080-pixel graded and layered
  timelines; Balanced retains the previous compression preset and takes about
  14–15% less time in those fixtures. The full suite passes with 238 successful
  tests and two optional speech-runtime checks skipped.

## 0.18.4 — 2026-11-05

- Start cut-only timelines with more than two clips using two-clip picture
  windows and a continuous audio mix on one native playback clock. Decoding
  runs ahead within bounded queues, loading subsequent windows during playback.
- Preserve grading, crops, clip speed/fades, independent audio and source files.
  Timelines with transitions or visual layers/captions retain the existing path.
- Verify exact frame/sample agreement across windows and seeks, and sub-second
  startup with continuous playback on the reported saved project.

## 0.18.3 — 2026-11-05

- Reduce startup waits on long color-graded timelines in Full, HD and Fast
  preview. Write reusable 256-entry RGB lookup files from the native grading
  tables instead of evaluating large FFmpeg expressions separately per clip.
- Give live clip audio its own video-disabled input, retaining trim and effect
  history while preventing audio reads from pulling future video frames through
  shared demuxers. Preserve original frame timing and soundtrack samples.
- Validate with the reported 21-clip, 4:58 graded project as well as generated
  media; add byte-level grading comparisons, a many-clip startup regression,
  and saved-project/graded-media benchmark options.

## 0.18.2 — 2026-11-04

- Start Fast/HD playback using available source proxies immediately. Prepare
  missing proxies in one background worker instead of converting every remaining
  source before the first picture. Later playback and seeks reuse completed files.
- Limit background encoding to one decoder/encoder thread at lower CPU priority.
  Cache failures leave original-source playback available; stop, seek, edit and
  export cancel and reap both preview and cache workers. Discarded live pipes
  stop directly instead of waiting for an unread output pipe to flush.
- Keep coordinated, bounded picture/audio buffering, source trims, effects,
  soundtrack samples, saved projects and export quality. Add a generated
  five-minute startup benchmark and regressions for playback during pending
  cache preparation, cache reuse, failure fallback and cancellation cleanup.

## 0.18.1 — 2026-11-04

- Group timeline right-click commands into Edit, Picture, Audio, Motion,
  Arrange and Insert submenus, showing only the groups relevant to the item.
  Keep Select all and Delete directly in the main menu.
- Preserve selection, disabled actions and Undo behavior. Delete and clipboard
  shortcuts work while a submenu is open.

## 0.18.0 — 2026-11-04

- Replace stacked media-library rows with a thumbnail grid that wraps to the
  sidebar width. Videos and images show larger previews with their original
  aspect ratio; audio and previews still loading show media-type icons.
- Arrange Add videos, Add images and Add audio on one line when the sidebar
  has enough room, wrapping the import buttons as it narrows.
- Keep filenames, duration/type labels, click-to-add, removal, keyboard menus,
  search and category filters available on the tiles. Library browsing changes
  no source files, timeline copies, saved project format or export settings.

## 0.17.1 — 2026-11-01

- Bound cropped photo-animation working images independently of saved zoom,
  keeping their phase through seeks and splits. Verify cropped source geometry
  with embedded rotation and non-square pixels.
- Reduce crop playback memory by discarding invisible source regions before
  enlarging the picture. Zoom and free positioning no longer require a complete
  zoom-sized frame before clipping it to the canvas. Keep the saved framing,
  selected preview resolution, export dimensions and original media.
- Skip the extra composed still request when leaving crop controls directly for
  playback or export. Bound the interactive photo source to the same 1920-pixel
  preview limit used for video crop controls, before color grading and rotation.
- Check memory with short generated cropped timelines under a process memory
  ceiling, alongside preview/export framing, source safety, audio and cancellation
  checks. Large projects still have decoder, transition and overlay costs.

## 0.17.0 — 2026-11-01

- Left-click a video or image in the preview to show a crop outline and corner
  handles. Drag the picture to position it inside the fixed canvas ratio; drag
  a corner to zoom from 100% to 400%. Done or Enter returns to the composed
  preview. Escape cancels the current drag. Each changed, released drag creates
  one Undo step.
- Save free picture offsets on both axes, including movement at 100% zoom.
  Placement is measured relative to canvas width/height and can move up to one
  canvas in either direction; exposed areas are black. Preview and export share
  the saved crop, zoom and placement. Older projects default to zero offsets.
- Keep numeric **Picture → Crop and zoom** controls, overlay selection and
  dragging, project timing and original media. Visible overlays receive clicks
  before the main picture. Direct cropping applies to video and image scenes;
  color cards retain their existing controls.

## 0.16.0 — 2026-11-01

- Add per-clip **Picture → Crop and zoom** with 100–400% zoom and horizontal/
  vertical crop position. Apply the saved framing to video and image scenes in
  editing frames, scrubbing, live/prepared preview and export. Older projects
  default to 100% zoom; clip zoom supports Undo/Redo and save/reopen.
- Keep the preview window at the selected landscape, portrait or square canvas
  ratio while zooming and panning. Clip pictures, editing overlays and composed
  playback to that fixed frame instead of revealing content in the workspace.
- Stop panning at the picture edges on both axes, refresh the frame after resizing
  or changing canvas format, and ignore clicks on hidden portions of layers.
  Preserve overlay placement coordinates and the smaller view below Fit.
- Keep the toolbar magnification and panning controls as separate preview-only
  settings. They inspect the composed crop without changing the saved framing
  or exported composition. Original media and project timing are preserved.

## 0.15.0 — 2026-10-31

- Add a second Transition-panel button, **Apply transition to all clips**, below
  Apply changes. Copy the chosen effect, duration, direction and color to every
  existing join in one undoable edit. Choose None to remove all transitions.
- Support videos, images and color cards, including opening the controls from
  the last clip. Keep the final clip's unused outgoing settings and all other
  picture, audio, grading and timing edits. Short clips limit each actual overlap
  independently. Disable the action when there is no join; unchanged settings
  do not add an Undo step.
- Verify native button visibility, mixed clips, ignored pending inspector edits,
  Undo/Redo, save/reopen, validation and matching preview/export frames at every join.

## 0.14.0 — 2026-10-31

- Add a Color grading editor for timeline videos, images and color cards, with
  Pixar-inspired animation, Horror, Adventure, Romantic and Mystery presets.
  Include Neutral, Warm, Cool, Soft and Punchy starting looks. Every preset is
  editable, with a 0–100% look strength, reset, bypass and original-color comparison.
- Adjust exposure, contrast, midtones/gamma, shadows, highlights, temperature,
  tint and saturation (now 0–200%). Show a cancellable asynchronous composition
  preview while editing; apply to one clip or selected clips in one undo step.
- Share primary grading between timeline thumbnails, native scrubbing, live and
  prepared playback, transitions and export. Preserve overlay colors, source
  files, audio, save/reopen, recovery, split and clipboard behavior. Older projects
  retain their original appearance. Project format remains 8.
- Validate cinematic looks, grading controls, bypass/strength, preview/export
  agreement, images/cards, transitions, overlays and native GTK workflows using
  generated media.
- Stabilize the existing buffering test by waiting for GStreamer's asynchronous
  pause transition; the timing failure also reproduces on unmodified 0.13.1.

## 0.13.1 — 2026-10-30

- Use a pinned Malayalam-specific speech model and offline tokenizer for Malayalam
  captions. Upgrade saved Malayalam Small/Tiny/Turbo choices automatically and
  keep the selected language explicit throughout generation.
- Decode Malayalam in short windows to prevent token-limit truncation, retaining
  aligned editable word timings. Reject wrong-language or predominantly
  non-Malayalam output before replacing existing captions.
- Check persisted settings, model setup, language/script validation, cancellation
  and caption preservation. Restore original bundled font license bytes to match
  the pinned Google Fonts checksums.

## 0.13.0 — 2026-10-30

- Add Picture → Saturation (0–100%) for video clips, images and color cards.
  Right-click Desaturate makes selected timeline clips black and white in one
  undoable edit; Restore original color returns them to 100%. Timeline thumbnails
  show the adjustment without changing library assets or original media.
- Keep desaturation in paused native scrubbing, live/prepared preview, transitions
  and export. Apply it before overlays so titles, captions and logos retain their
  own colors. Preserve settings through save/reopen, split, duplicate and paste;
  older projects open with their original color.
- Verify partial/full desaturation using generated media, preview/export pixel
  comparisons and native GTK selection, undo/redo and save/reopen workflows.

## 0.12.0 — 2026-10-29

- Add a visible, remembered Malayalam caption language choice alongside automatic
  detection, English, Hindi and Tamil. Choosing Malayalam selects the stronger
  multilingual Turbo model (about 1.6 GB first download). Small/Tiny remain
  available. Local recognition explicitly transcribes
  the source language; reject English-only models for non-English speech.
- Bundle Noto Sans Malayalam, Manjari and Anek Malayalam from Google Fonts, with
  original licenses and a pinned source/checksum manifest. Register app fonts
  locally for consistent preview, font selection and export without downloads.
- Add Malayalam family shortcuts and a Malayalam font-picker preview in the shared
  caption/title style editor. Generated/imported Malayalam uses Noto Sans Malayalam
  when replacing a generic default; an existing chosen family is preserved.
- Verify Unicode/SRT timing, glyph coverage, distinct font rendering, preview/export
  agreement, language persistence, editable generated cues and undo/save/reopen.

## 0.11.7 — 2026-10-29

- Fix silent right-hand WAV splits when a source header has an incorrect byte
  rate. Decode and trim WAVs by source samples instead of demuxer byte seeking,
  including moved pieces, auditions, live preview and export. Originals remain
  untouched. Add a generated malformed-header regression with independent cuts.
- Speed up paused composition seeks by preparing only active scenes and their
  immediate successor, retaining transition color negotiation. Use lightweight
  PNG compression for disposable lossless image inputs.
- Continue the existing decoder for forward seeks within two seconds, avoiding
  repeated long-GOP reconstruction. Show completed frames during continuous
  pointer movement, then settle only at the latest target after release.

## 0.11.6 — 2026-10-29

- Draw actual source-sample peaks at five-millisecond resolution instead of a
  600-point normalized RMS decoration. Preserve silence, relative levels,
  high-frequency pulses and opposite-phase stereo. Read the whole source,
  including beyond 30 minutes, using bounded buffers and cancellable workers.
  Aggregate peaks across each displayed bar and align them to source trim and
  speed at every zoom. Put the waveform below its filename label.
- Keep adjoining, unchanged audio splits continuous in live playback and export.
  Share their tempo/effect processing so a new cut cannot reset echo/compressor
  history or discard sound at the join. Keep saved pieces independently editable;
  gaps, moved pieces, changed settings and new fades retain separate processing.
  Place soundtracks at sample precision instead of rounding to milliseconds.
- Verify source levels, transient locations, long recordings, painted waveform
  positions after trim/speed/split, and sample-identical split/unsplit audio in
  exports and live playback, including seeking near the right end.

## 0.11.5 — 2026-10-28

- Move the playhead to the pointer's timeline time when clicking the body of a
  video or audio clip. Video selection no longer jumps to the clip's beginning,
  and audio selection now seeks the preview too. Keep trim/fade handles,
  modifier selection, clip dragging and the scrolled viewport available.
- Verify immediate playhead placement and decoded preview time for both media
  types, repeated clicks, nonzero starts, source trim/speed, rendered previews
  and a horizontally scrolled timeline. Preserve project data and undo history.

## 0.11.4 — 2026-10-25

- Keep text/overlay and caption resize handles usable at minimum timeline zoom,
  including narrow items. Let layer edges take precedence over the playhead,
  show resize cursors and tooltips, and stretch the timeline bar during dragging
  before committing a single undoable timing change. Preserve exact snapped
  endpoints when a video's length falls between frames.
- Make Fit to full video available for text watermarks as well as image/video
  overlays. Offer it in Layers, Edit → Timing and the layer's right-click menu;
  show the layer opacity slider for text too. Retain text, style, placement,
  effects and preview time, with Undo/Redo and saved project compatibility.
- Check short-layer stretching at 6 pixels/second, both edges, body movement,
  full-length fitting, no-op handling, save/reopen and actual watermark pixels
  near the beginning and end of preview and export.

## 0.11.3 — 2026-10-25

- Keep the zoomed timeline's horizontal and vertical viewport in place when
  focusing, selecting, dragging or right-clicking far along the sequence.
  Separate GTK's focus scrolling from the timeline's actual scroll adjustments;
  pointer selections no longer schedule a jump to the item's hidden beginning.
- Keep transition popovers and audio fade handles at the clicked position.
  Audio drops reveal their destination lane without recentering horizontally.
  Sidebar navigation still reveals items, and drag-edge autoscroll still works.
- Add native GTK events covering long clips, soundtracks, overlays, captions,
  modifier selection, context menus, focus return and deferred scroll handling.

## 0.11.2 — 2026-10-25

- Install SVG and WebP image loaders explicitly in Ubuntu CI and the Debian
  package. Minimal installs use `--no-install-recommends`, so GTK's recommended
  SVG loader was not guaranteed to be present for photo-scene tests or imports.
- Exercise actual WebP decoding/rendering alongside SVG, PNG, JPEG, BMP and TIFF
  in the generated-image regression. Document the source-install dependencies.
- Report failing test names in CI annotations and include tracebacks in the
  run summary, preserving the test command's failure exit status.

## 0.11.1 — 2026-10-25

- Keep preview narration/music intact when video decoding stalls at splits or
  transitions. Buffer picture and sound together, pause their shared clock when
  the buffer runs low, and resume after refilling. Keep a manual pause in effect
  and show buffering status. Send regular small PCM packets across joins.
- Make Fast/HD preview decode cached smaller main-sequence videos instead of
  decoding the full-size originals at every seek. Show first-use preparation
  progress, reuse the cache across launches, and invalidate changed sources.
  Limit cached files to 1 GB/64 entries and retain active playback leases.
- Keep audio, full-resolution preview, export settings, saved media paths and
  project format unchanged. Verify every audio sample survives a forced preview
  stall, and compare cached/full/export sound plus fractional-rate seeks.

## 0.11.0 — 2026-10-23

- Import photos through Add images, the main media chooser or drag/drop. Clicking
  an imported image creates an independent main timeline scene, initially five
  seconds long. Set each image's duration in Edit → Timing or drag its edges.
- Add Still, Slow zoom in and Slow zoom out with adjustable zoom amount. Preview,
  playback and export use the same motion; splitting preserves its phase.
  Images support picture controls, transitions, mixed sequences and soundtracks.
- Save image scenes and motion in project format 8, migrate formats 1–7, and
  retain image references in recovery, relinking and portable projects. Existing
  image/logo overlays remain available through Layers.

## 0.10.7 — 2026-10-21

- Show a native trash button when hovering a caption in the sidebar or focusing
  its delete button with the keyboard. Reserve its space so caption text does
  not shift on hover; clicking the caption body still opens the text editor.
- Delete only the chosen caption, including when multiple timeline items are
  selected. Keep other words, timings, media and selection identities intact;
  retain the preview time and support Undo/Redo and project save/reopen.

## 0.10.6 — 2026-10-21

- Start speech-caption generation directly from the sidebar button. Use the
  Small model and automatic language detection by default, including direct
  background-job calls. Keep progress, cancellation and editable caption results.
- Move source, model and language choices into a separate native gear button.
  Apply remembers settings across launches without starting recognition;
  Cancel keeps the previous settings. Validate language codes before saving.
  Original clip speech remains the default; full mix includes voice soundtracks.
- Discard a completed recognition result if Cancel was pressed before it was
  applied. Keep existing caption edits on cancellation, failure or a declined
  replacement, and keep successful replacements undoable.

## 0.10.5 — 2026-10-21

- Add a native remove icon and right-click menu to each imported media row.
  Delete removes the focused library entry; timeline Delete keeps its existing
  behavior. Filtered rows use stable asset IDs, and focus stays in the library
  after removal so repeated Delete cannot accidentally remove timeline clips.
- Removing an import preserves the original file, existing timeline copies,
  active preview and timeline selection. Support Undo/Redo and save/reopen
  without restoring removed imports. Verify video, audio and image entries,
  filtered context menus, keyboard focus, source hashes and playback continuity.

## 0.10.4 — 2026-10-21

- Scroll vertically through an enlarged preview with the mouse wheel. Support
  smooth two-axis trackpad scrolling, horizontal wheel events and Shift+scroll
  for horizontal movement. Clamp movement to the canvas edges; Ctrl+scroll
  continues to zoom and Fit recenters the picture.
- Keep scrolling independent of decoding, playback time, timeline zoom,
  caption/layer placement, project data and export settings. Add native GTK
  event checks for portrait and landscape canvases, scroll boundaries,
  trackpads, modifier keys and unchanged frames/history.

## 0.10.3 — 2026-10-12

- Fix live audio starvation when text/caption animations make full-resolution
  video rendering fall behind. Replace interpreted per-pixel RGBA animation
  processing with native opacity lookup tables, alpha clipping and blur
  blending. Evaluate animation timing once at relevant frame boundaries.
  Preserve easing, directions, word effects, placement and preview/export
  quality. Keep the original RGB under transparent wipe edges.
- Reset blur coefficients on each component when a later caption is sharp.
  Generate sparse commands for entry/exit and matching intervals, avoiding
  frame arrays for the whole timeline. Cancellation remains responsive.
- Verify all six general and three word animations retain byte-identical PCM
  audio, attached WAV files, echo effects and saved settings. Add native UI
  checks for animation-only edits and full-resolution video/audio delivery
  benchmarks. See [animation/audio validation](docs/ANIMATION-AUDIO.md).

## 0.10.2 — 2026-10-12

- Replace interpreted per-pixel transition expressions in Circle Wipe,
  Colour Wipe, Line Wipe and Flow with native compositing. Wipes use reusable,
  lossless geometry masks; Flow uses edge-preserving movement and native
  blending. Retain the selected preview resolution, export quality, timing,
  directions, colours and original audio processing.
- Bound the reusable mask cache to 64 MiB and 32 entries on disk. Generate
  masks by scanline with little resident memory; private hard links protect
  active renders during eviction. Route outgoing prefixes rather than queuing
  their preceding full-resolution frames. No GPU or new dependency is needed.
- Align fractional-rate mask timestamps and stop movement at the actual
  outgoing frame boundary. Keep opaque video backgrounds under overlays;
  the former custom Flow sampler could mistakenly use chroma as alpha.
- Add original-renderer frame/audio comparisons, cache/cancellation tests,
  isolated 1080p effect benchmarks and native preview frame-delivery
  measurements. See [transition performance](docs/TRANSITION-PERFORMANCE.md).

## 0.10.1 — 2026-10-12

- Seek the active video input close to the playhead when starting live playback.
  Previously Play after seeking decoded every earlier picture in that clip.
  Retain complete trimmed audio history for echo, compression, tempo and fades;
  an audible active clip uses a separate audio input. Keep future transitions,
  video fades, overlays and captions on the original composition frame grid.
- Show Loading preview until GTK commits the first picture for the current
  playback generation. Pause responds during startup; stale frames/errors cannot
  clear a newer loading state. Release startup resources on decoder failure.
- Add full-resolution startup benchmarks and regression checks comparing deep
  seeks with complete-stream pictures and PCM audio, including echo/compression,
  speed, source trim, fades and transitions. Preview resolution and export
  quality settings are unchanged. See [measurements and limits](docs/PLAYBACK-STARTUP.md).

## 0.10.0 — 2026-10-12

- Add illustrated transition tiles for None, Dissolve, Slide, Circle Wipe,
  Colour Wipe, Line Wipe, Match & Move, Flow and Stack. Direction and colour
  controls appear where applicable, alongside a shared duration slider/spin.
  Compact white join buttons use the bowtie symbol; inactive joins reveal a
  plus on hover. Existing project transition keys retain their old rendering.
- Add Rise, Pan, Fade, Pop, Wipe and Blur on entry and exit for text, images and
  overlay video. Editable titles/captions also support Reveal, Highlight and
  Snake word animations. Caption animation can be applied to every cue.
  Match & Move tweens explicitly paired identical editable elements across
  neighboring scenes; flattened video objects cannot be matched separately.
- Attach original procedural Pop, Crisp pop, Click and Whoosh sound cues or
  local WAV/MP3 audio to a layer's appearance/disappearance. Compose many cues
  into one float PCM input using bounded blocks, retaining headroom and
  avoiding a decoder/delay buffer per caption. Relinking and portable projects
  include custom sound files; original-video speech excludes element sounds.
- Reuse one native decoder for ordinary paused seeks and continuous dragging,
  with two buffered source frames for nearby forward movement. Timed text and
  images draw through the shared native renderer; transitions and overlay
  videos use the composed renderer. Suppress obsolete seek results, shorten
  click scheduling to 20 ms and release the seek decoder before export.
- Save format 7 with animation, transition and attached sound settings; migrate
  formats 1–6. Add real frame/audio, native editing, portability, resource and
  seek regression checks. See [effects](docs/EFFECTS.md) and
  [seek measurements](docs/SEEK-PERFORMANCE.md).

## 0.9.4 — 2026-10-12

- Present the newest decoded preview picture and its timeline position together
  in GTK’s frame-clock update phase, before widgets paint. Both live and prepared
  previews use picture timestamps; the file-preview query timer no longer moves
  the line independently. Pending frames remain bounded to one.
- Redraw only the old and new playhead strips during playback. Cull thumbnail
  tiles, waveform bars, clips, captions and joins outside the dirty area while
  preserving all interaction targets. Item drags keep their complete repaint.
- Avoid redundant canvas redraws and unchanged clock-label updates. Native tests
  compare preview/timeline paint frame counters, newest-frame coalescing, pause
  and generation guards. Project data and export quality stay unchanged.

## 0.9.3 — 2026-10-11

- Stop and release the live preview before export or prepared-preview rendering.
  Previously, a paused FFmpeg preview could retain its decoder/filter graph
  and buffered frames throughout export, adding to the renderer’s memory use.
- Cancel queued scrub requests and wait for their worker to exit before starting
  the renderer. Keep the displayed picture, playhead and project unchanged;
  Play recreates the preview after completion or cancellation.
- Retain all export resolution, frame rate, encoding and quality settings. A
  local 720p sample used 26% less combined FFmpeg memory and produced an
  identical MP4. See [measurement and limits](docs/EXPORT-MEMORY.md).

## 0.9.2 — 2026-10-11

- Place multiple sequential audio clips in one lane. Drag horizontally for
  timing and vertically between lanes, with a lifted waveform, destination
  marker, overlap feedback and viewport edge scrolling. Drop into the new-lane
  area to separate simultaneous sounds. Each move has one undo step.
- Right-click → Move to audio lane offers the current time when it fits, or
  appends after the target lane's last clip with the resulting time in its label.
- Audio splits retain their lane. Up/Down moves the complete lane. Deleting its
  first clip keeps its row identity/order for the remaining clips. New copies
  join the selected audio lane when the playhead has room; overlapping duplicates
  and pasted groups use separate lanes while preserving their timing.
- Format 6 saves lane membership and migrates formats 1–5 without changing
  existing audio timing, effects or row order. Lane placement alone leaves the
  rendered sound byte-identical.

## 0.9.1 — 2026-10-11

- Apply volume to every selected video/audio item from the Sound panel, with
  the target count shown in the control and Apply button. Group volume preserves
  each item's trim, timing, speed, fades, voice effects and picture properties.
- Add Mute/Unmute selected videos/audio context actions. Cards and visual/text
  layers are excluded; video-only selection leaves soundtracks alone. Changes
  have one undo step and persist in saved projects. Unmute restores remembered
  levels within the current app session, otherwise normal volume.
- Rebuild the inspector for the right-clicked item so a group panel opens with
  that item's current volume, including when it is not the first selected clip.

## 0.9.0 — 2026-10-11

- Imported video/audio/image assets live in a separate media library. Clicking
  creates an independent timeline copy; importing leaves the composition alone.
  Format 5 saves unused assets too and migrates formats 1–4.
- Shift+right-click selects all videos or audio; Shift+click selects a range,
  Ctrl+click toggles items and Ctrl+A selects the complete timeline. Delete and
  Ctrl+C/X/V operate on groups with one undo step and fresh pasted IDs. Text
  fields keep their native editing shortcuts.
- Ctrl+wheel zooms the timeline around the pointer independently of canvas zoom.
- Native file pickers remember accepted folders across restarts. Applied voice
  effects become initial settings for unconfigured tracks; configured tracks
  retain their own values. Volume/fades have a Use last settings button.
- Labelled Open/Save project controls, Save as/Ctrl+Shift+S, and a larger primary
  Play/Pause button make project and playback actions visible.
- Live playhead updates accompany presented video frames rather than a 100 ms
  query timer. Pause discards queued frames. Silent scrubbing input-seeks into
  the current clip with aligned source/composition frames and preserved fades
  and transitions; sound processing retains its full history.

## 0.8.0 — 2026-10-11

- Default native playback and paused pictures to the full project resolution.
  Add Full / HD (1280) / Fast (640) preview choices, independent of zoom/export.
  Prepared previews follow the chosen size and use CRF 18 instead of 28.
  On-canvas editing frames now use PNG rather than JPEG.
- Default the export dialog to Maximum quality MP4. Add a lossless FFV1 video /
  floating-point PCM audio master in MKV, preserving the composed output without
  lossy encoding. Scaling, effects and 8-bit YUV 4:2:0 conversion still apply.
- Add native color cards with per-card duration, toolbar and before/after context
  insertion, color/duration editing, trimming, split, duplicate, reorder and join
  transitions. Cards can form a video without source clips and carry no sound.
- Save format 4 projects for file-free scenes; migrate formats 1–3. Collection,
  recovery, relinking, source protection and automatic FPS skip card file paths.
- Lift a clip thumbnail under the pointer while dragging, make room at its target,
  show a drop marker, and scroll near viewport edges. Commit one undoable reorder
  on release. Audio and visual layer bodies also move visibly during dragging.
- Cancel obsolete paused-frame callbacks on a newer seek so they cannot stop a
  new playback generation. Keep source, timing and undo data unchanged by quality
  or view controls. Add rendering/native regression coverage for these workflows.

## 0.7.1 — 2026-10-11

- Drag the white playhead anywhere along its line, as well as the ruler, to
  update the composed preview while moving. Coalesce pointer positions without
  postponing every frame until dragging stops; ignore stale playback positions.
- Pause sound while scrubbing and resume at the chosen time if previously
  playing. Paused scrubbing reads one composed RGB frame without soundtrack
  processing or a prepared video file. Completed clips and inactive cues are
  skipped; deep seeks and complex pictures still depend on CPU decoding.
- Add native preview minus/plus and Fit/25–400% controls, Ctrl+wheel zoom, and
  Shift+drag or middle-button pan. Zoom follows the complete composition and
  layer editing coordinates. Fit resets the view; exports and project geometry
  are unchanged. New/open/recovered projects start at Fit.
- Validate continuous dragging, cross-clip frames, captions/transitions/overlays,
  paused release, playback resume, zoom/pan and layer placement.

## 0.7.0 — 2026-10-11

- Play the composition directly through a bounded raw video/PCM stream. No
  preview MP4, full-timeline render or encoding is required before playback.
- Live preview and scrubbing use the export composition graph: clip joins,
  picture/audio fades, speed, text/captions, image/video overlays and voice DSP.
  Pause, resume, end/replay and seek remain in the native canvas.
- Removed the FPS dropdown. The first main clip supplies the original frame
  rate, including fractional rates; mixed sources follow it. Reorder/remove,
  legacy metadata probing, save/reopen and final export retain this policy.
- Keep Project → Render smooth preview as an optional fallback for CPU-heavy
  projects. Live frames are at most 640 pixels; final exports use originals.
- Live playback is CPU-based and can stutter on complex projects. Seeking can
  require decoding part of the active clip and soundtrack effect history.
  Windows packaging and provider/API/MCP support remain pending.

## 0.6.0 — 2026-10-11

- Added right-click Voice effects for WAV/MP3 and other soundtracks, plus attached
  video sound: gain in dB, bass/treble, rumble/low-pass filters, echo and compressor.
- Added Neutral, Narration, Telephone and Echo starting presets, editable native
  tabs, bypass, and cancellable first-12-second listening with/without effects.
- Shared the effect chain across isolated audition, prepared preview and export.
  Echo repeats/decay use timeline milliseconds after speed conversion and stop
  at the trimmed item/video boundary. Original source files remain untouched.
- Saved validated optional voice settings in format 3 projects, with undo/redo,
  independent split/duplicate settings, effect retention on extraction and FX
  markers. Original-video caption recognition bypasses the applied voice effects.
- This is track-wide processing; waveform-selection edits, automatic loudness
  normalization, noise removal, pitch changing and external effect plugins remain
  separate work. Windows packaging and provider/API/MCP work remain pending.

## 0.5.0 — 2026-10-10

- Added four original shared text/caption presets: Clean, Outline, Shadow and
  Highlight. Words, font family/size, geometry, timing and opacity stay editable.
  Titles and generated/imported/manual captions use the same native controls.
- Added editable drop shadows and rounded backgrounds following each text line,
  with colors, padding, roundness, offsets and softness. Native preview and MP4
  export share the renderer. Existing format 3 projects keep their prior look.
- Added visible logo/image/video opacity controls in the Layers sidebar, a
  Full video action and direct Size / position access. One slider drag is one
  undoable edit; PNG alpha is multiplied by overall layer opacity.
- Added Up/Down arrows to arrange selected timeline rows, including Video,
  individual overlays/soundtracks and the shared Captions row. Save/reopen and
  undo/redo retain the order; row placement does not change timing, visual
  stacking or invalidate a prepared preview.
- Text and caption editing opens directly on words and style choices.
- Styles are static; animated/karaoke captions, Windows packaging and deferred
  provider/API/MCP integration remain pending.

## 0.4.0 — 2026-10-10

- Added timed text layers with Unicode shaping, installed fonts, bold/italic,
  alignment, text/background/outline colors, and shared native/export rendering.
- Added transparent images/logos and silent video overlays with position, size,
  rotation, opacity, fit/fill, source start, playback speed, and layer ordering.
  Drag on the canvas to position; drag timeline bodies/edges for timing.
- Added editable captions generated locally from original clip speech or the
  full mix. First setup downloads a private CPU runtime and a Tiny/Small model;
  later recognition is offline. Language detection, explicit language, progress,
  cancellation, and undoable replacement are supported.
- Added manual caption entry, word/timing correction, shared caption styling,
  burned-in MP4 captions, and Unicode SRT import/export.
- Added format 3 projects, migration from formats 1/2, and layer-aware media
  collection, recovery, relinking, and original-file protection.
- Pinned faster-whisper 1.2.1, Hugging Face Hub 0.36.0, and PyAV 16.1.0 in the
  isolated runtime after actual recognition exposed a PyAV 19 incompatibility.
- Animated titles/caption packs, translation, image-only slideshows, Windows
  packaging, and the previously deferred provider/API/MCP scope remain pending.

## 0.3.0 — 2026-10-10

- Rebuilt the editor around Ubuntu's GTK theme, system fonts, symbolic icons,
  native header bar, and native file choosers. Removed global widget color
  overrides that made dropdown text unreadable under Yaru Dark.
- Removed the permanent right inspector. Timing, Picture, Sound, and Transition
  controls now open in compact contextual popovers beside the selected item.
- Added media search/type filtering, sidebar collapse, and an adjustable divider
  between the canvas and timeline.
- Added clickable round transition controls at every adjacent clip join, with
  effective overlap feedback; the trailing plus action adds local videos.
- Added clip/audio context menus for editing, fades, split, duplicate, delete,
  clip movement, mute/unmute, and audio extraction.
- Extract audio into an independent local track while retaining source trim,
  timeline start, pitch-preserving speed, volume, fades, and existing transition
  audio envelopes. Mute the original clip; undo restores it. Reject clips without audio
  and repeated extraction while that clip's extracted track remains.
- Added audio fades to attached video sound as well as soundtracks. Selected
  soundtracks show draggable fade handles and waveform tapers at their audible
  composition boundaries.
- Added separately labeled picture fade in/out from/to black. These are distinct
  from audio fades and cross-dissolve joins.
- Added a detailed Canva UI study separating screenshot observations, verified
  official interactions, baseline gaps, implemented changes, and QA targets.
- Retained local WAV support and original-media rendering. Real-time mixed
  preview, titles/overlays, Windows packaging, and deferred AI/MCP work remain
  outside this release.

## 0.2.0 — 2026-10-10

- Split video and WAV/audio tracks at the playhead, with undo/redo. Splits near
  transitions or within fades are guarded to preserve their timing.
- Drag clip/audio edges to trim. Video edits ripple; audio left trims keep
  source sound aligned. Snap to clip edges, audio edges and the playhead.
- Scrub source frames without first rendering a complete composition. This
  frame preview does not simulate transitions or play mixed audio.
- Set constant video speed from 0.25× to 4×, preserving original audio pitch.
- Rotate by 90° increments and flip footage horizontally or vertically.
- Save recovery copies every 30 seconds; recover through the Project menu.
- Relink missing media and collect a portable project with copies of originals.
- Project format 2 uses relative media paths where possible and loads format 1.
  New projects cannot be opened in ClipCanvas 0.1.x.
- Replaced the Unix-only FFmpeg progress reader with a portable worker thread.
  Windows runtime and installer work remain pending.
- Recorded the full overhaul scope; C44–C49 and AI/API/MCP connections are
  deferred following the latest scope adjustment.

## 0.1.1 — 2026-10-10

- Made WAV files easier to select in the soundtrack importer, including uppercase
  `.WAV` filenames.
- Added regression checks for 16-bit PCM, 24-bit PCM, and 32-bit floating-point
  WAV files: import, waveforms, saved projects, trims, timing, layered volume,
  fades, and exported sound.
- Added an Ubuntu 24.04 workflow to test the native application and build Debian
  packages, with downloadable build artifacts. Releases are not published
  automatically.
- Added issue forms and repository baseline files. Windows support remains
  planned; this version does not include a Windows application or installer.

## 0.1.0 — 2026-09-24

- Initial native Ubuntu video creator with landscape, portrait, and square
  canvases.
- Local clip import, ordering, trimming, fit/fill, crop position, and transitions.
- Layered soundtracks with start times, source trims, volume, and fades.
- Local rendered preview and MP4 export from the original media.
- Project saving and reopening, undo/redo, and a Debian installer.
