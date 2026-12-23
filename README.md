<p align="center"><img src="packaging/clipcanvas.svg" width="128" alt="ClipCanvas icon"></p>

# ClipCanvas

Fast and powerful video editing for Linux. Free, open source, and always yours.

ClipCanvas has the editing tools you need — color grading, transitions, multi-lane audio, speech noise removal, watermark Magic Fill, word-highlighted captions with Malayalam support, and an **automatic full-height Portrait (`9:16`) workspace** for Reels & Shorts — in a native GTK app that plays 4K in realtime on the GPU, with no proxies, buffering, or watermarks.

**New in 0.32.1** · [Remove pauses and edit video by selecting words](https://lixonic.github.io/clipcanvas/blog/edit-by-transcript.html). Right-click a video clip and open **Tools** to preview several cuts at once. Save the project to reuse local transcripts, including Malayalam, across sessions.

Because it's open source, you can clone the repository and add, remove, or modify any feature to fit your workflow.

![ClipCanvas landscape workspace on a 1920×1080 project, with Auto (GPU) preview, transitions, fades, an audio lane, and a highlighted caption](docs/images/workspace-landscape-0.29.1.png)

### Built for Vertical Video Too — Automatic Portrait (`9:16`) Workspace

Most desktop editors squeeze `9:16` footage into a narrow pillarboxed strip at the top of a widescreen layout. ClipCanvas automatically flips into a **full-height Portrait workspace** whenever you start or reopen a `9:16` Reel or Short — giving your vertical canvas the entire height of the window on the right while stacking the media library, controls, and timeline cleanly on the left (and switching back automatically for `16:9`).

![ClipCanvas portrait workspace on a 1080×1920 reel, with Auto (GPU) preview, the media library, a spoken-word caption, and the timeline](docs/images/workspace-portrait-0.29.1.png)

## Download media

In **Media**, click **Download media** and paste a public post, video page or direct file URL. Choose **Check resolutions** to see available sizes, keep **Best available**, or select **Audio only**. Choose a folder and click **Download and import**. Keep the saved file in place while the project uses it.

ClipCanvas bundles [yt-dlp](https://github.com/yt-dlp/yt-dlp) for public links from X, YouTube, Instagram, Facebook and other supported sites. Availability and quality vary by site. Some posts require login or restrict downloads.

## Installation

### Ubuntu, Debian, Linux Mint & Pop!_OS (`.deb`)

1. Download [`clipcanvas_0.32.1_all.deb`](installers/ubuntu/clipcanvas_0.32.1_all.deb) ([SHA-256 checksum](installers/ubuntu/SHA256SUMS.txt)) — on GitHub, click **Download raw file**.
   *(Recent CI builds are also available under [GitHub Actions artifacts](https://github.com/lixonic/clipcanvas/actions) for 14 days.)*
2. Double-click the `.deb` file in your software installer, or run:

   ```sh
   sudo apt install ./clipcanvas_0.32.1_all.deb
   ```

3. Launch **ClipCanvas** from your applications menu (or run `clipcanvas`).

First-time installation pulls standard system packages (GTK 3, GStreamer, FFmpeg). Speech noise removal ships built in; automatic captions perform a one-time speech model download.

To uninstall later, use your app manager or run `sudo apt remove clipcanvas`. Your media, projects, and exports remain untouched.

### Other Linux Distributions (Fedora, Arch, openSUSE, etc.)

ClipCanvas uses standard cross-distro Linux libraries (Python 3.10+, GTK 3, PyGObject, PyCairo, Pillow, GStreamer 1.0, and FFmpeg) and runs directly from the repository — see [Run or Build from Source](#run-or-build-from-source) below.

---

## Key Features

- **Adaptive landscape & Portrait (`9:16`) workspaces:** Edit `16:9`, `9:16`, and `4:3` projects with automatic source FPS. `9:16` Reels and Shorts automatically open in a dedicated full-height side-by-side Portrait layout (switchable anytime under **Workspace**). Mix videos, images (with optional slow zoom), and solid color cards; drag to reorder, trim edges, snap, split (`S`), and batch-edit multi-selected items.
- **Picture, crop & color grading:** Click the preview to pan and zoom/crop (`100–400%`) directly with the mouse, rotate/flip, add picture fades, desaturate, or apply cinematic color presets and exposure/tone/saturation adjustments. Includes multi-pass visible Gemini sparkle watermark removal for 720p/1080p footage.
- **Manual watermark repair:** Right-click a video clip and choose **Mark watermark region…**. Draw a box around a stationary mark, compare the repaired frame, then apply it to the clip. Split the clip first for a mark visible during only part of a shot.
- **Transitions & visual layers:** 9 illustrated transitions (including **Apply to all clips**), plus text titles, logos/images, and video overlays with entry/exit animations, opacity, stacking controls, and attached sound cues.
- **Multi-lane audio & voice effects:** Layer WAV (16/24-bit PCM, 32-bit float), MP3, and other audio across multiple lanes with draggable fades, group volume/mute, audio extraction, pitch-preserving speed (`0.25×–4×`), and built-in voice effects (Amplify, Tone/EQ, Echo, Compressor with A/B audition).
- **Speech captions:** Generate word-timed captions with automatic language detection or a dedicated **Malayalam** model (with bundled *Noto Sans Malayalam*, *Manjari*, and *Anek Malayalam* fonts). Includes spoken-word yellow highlights, reusable cross-project style presets, and SRT import/export.
- **Realtime 4K GPU preview & fast export:** Play and scrub 4K timelines directly from your original files in realtime via OpenGL GPU compositing (YUV→RGB, color grading, transitions, video overlays, and captions) with a lightweight memory-mapped scrub cache — no proxies or buffering stalls. Export to **Maximum quality MP4** (with Fast, Balanced, or Efficient speed presets and optional VAAPI hardware encoding) or **Lossless master MKV**.
- **Non-destructive projects:** Projects save as `.clip` files (existing `.clipcanvas` files still open and save in place). Originals are never modified. Includes 30-second crash recovery, missing-media relinking, and **Save portable copy** to bundle a project with its media.

---

## Quick Start

1. **Choose a canvas & import media**
   Select **16:9**, **9:16**, or **4:3** above the preview. Click **Add videos**, **Add images**, or **Add audio** in the sidebar, then click any thumbnail tile to append a copy to the timeline.
2. **Arrange & trim clips**
   Drag clips to reorder them, drag clip edges to trim, or move the playhead and press **S** to split. Use **+ Card** to insert solid color scenes, or **Edit → Motion** on image clips for slow zoom.
3. **Crop, color & clean up picture**
   Left-click the video in the preview to drag-position or corner-zoom your crop (**Enter** or **Done** to apply). Use **Picture** or **Color** for rotation, fades, desaturation, and cinematic grades. Right-click video clips and choose **Remove watermark** to patch detected Gemini sparkles.
4. **Add transitions, layers & captions**
   - **Transitions:** Click the round join button between two clips to choose an effect and duration (or apply it to all joins).
   - **Layers:** Open **Layers** in the sidebar to add text, logos, or overlay videos; drag them on the canvas to position.
   - **Captions:** Open **Captions → Generate captions** (select **Malayalam · മലയാളം** if needed), then edit wording, timing, or style presets—including spoken-word **Highlight**.
5. **Mix audio & voice effects**
   Drag audio clips across lanes or drag their waveform fade handles. Right-click any audio or video clip for **Audio → Volume and fades…**, **Extract audio**, or **Voice effects…**.
6. **Preview & export**
   Press **Space** to play/pause or drag the playhead to scrub. Switch the preview selector above the canvas between **Full resolution**, **HD preview**, and **Fast preview** as needed—exports always render from your original files at full canvas resolution. Click **Export** to save an **MP4** or **Lossless master MKV**.
   Choose **Expand preview** beside **Fit** to inspect the whole frame with a seek bar. Press **Esc** or choose **Restore layout** to return to editing. New and reopened 9:16 projects default to the full-height **Portrait** workspace. Change it under **Workspace** in the project menu.

---

## Keyboard & Mouse Shortcuts

| Action | Shortcut |
|---|---|
| Play / Pause | `Space` |
| Split selected clip or audio at playhead | `S` |
| Undo / Redo | `Ctrl+Z` / `Ctrl+Shift+Z` |
| Save / Save as / Open project | `Ctrl+S` / `Ctrl+Shift+S` / `Ctrl+O` |
| Select all / Range / Toggle item | `Ctrl+A` / `Shift+Click` / `Ctrl+Click` |
| Select all items of same type (video or audio) | `Shift+Right-Click` |
| Copy / Cut / Paste / Delete selection | `Ctrl+C` / `Ctrl+X` / `Ctrl+V` / `Delete` |
| Zoom timeline (over timeline) or preview (over canvas) | `Ctrl+Wheel` |
| Pan zoomed preview | `Shift+Drag`, middle-drag, or scroll/trackpad |

---

## Good to Know

- **Originals stay safe:** Edits are non-destructive; exports always read your original media at the project canvas size.
- **Overlay timing:** Layer, caption, and soundtrack timestamps stay fixed when you move or resize base clips—double-check their alignment after rearranging the main sequence.
- **GPU preview with automatic fallback:** Live preview and scrubbing run natively on OpenGL (`Gtk.GLArea`) without generating MP4 proxies. Specialty CPU-only filters (Crayon, Match & Move, or active watermark repair) automatically use the full FFmpeg composition stream, or you can use **Project → Render smooth preview…**.
- **Scope:** Focused on direct timeline editing—no stock library, templates, collaboration, caption translation, or animated GIF layers.

---

## Run or Build from Source

ClipCanvas uses your system Python (`/usr/bin/python3`) with GTK 3, PyGObject, PyCairo, Pillow, GStreamer 1.0, and FFmpeg (see [`CONTRIBUTING.md`](CONTRIBUTING.md) for the exact `apt` dependency list and test instructions).

```sh
# Run directly from the repository
/usr/bin/python3 -m clipcanvas

# Build a .deb installer and source archive (no sudo required)
/usr/bin/python3 build_deb.py --output-dir ./dist
```

Released under the MIT License ([`LICENSE`](LICENSE)).

---

## Documentation

- **Release history & roadmap:** [Changelog](CHANGELOG.md) · [Feature status](docs/CANVA-FEATURES.md) · [Development plan](docs/DEVELOPMENT-PLAN.md) · [Contributing](CONTRIBUTING.md)
- **Editing guides:** [Workflow & shortcuts](docs/EDITOR-WORKFLOW.md) · [Image clips](docs/IMAGE-CLIPS.md) · [Transitions & animations](docs/EFFECTS.md) · [Color grading](docs/COLOR-GRADING.md) · [Desaturation](docs/DESATURATION.md) · [Captions](docs/CAPTIONS.md) · [Audio lanes](docs/AUDIO-LANES.md) · [Voice effects](docs/VOICE-EFFECTS.md)
- **Preview & export details:** [Live preview & cropping](docs/LIVE-PREVIEW.md) · [Preview buffering & cache](docs/PREVIEW-BUFFERING.md) · [Quality & color cards](docs/QUALITY-CARDS.md) · [Export speed](docs/EXPORT-SPEED.md) · [Hardware encoding (VAAPI)](docs/HARDWARE-EXPORT.md) · [Export memory](docs/EXPORT-MEMORY.md) · [Source color range](docs/COLOR-RANGE.md)
