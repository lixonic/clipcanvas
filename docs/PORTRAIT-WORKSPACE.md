# Portrait workspace and expanded preview

**Goal.** Let an editor see the entire 9:16 frame at a readable size while checking captions, faces and framing. At Fit, a 450 px-high canvas can show a portrait picture only 253 px wide. An 800 px-high canvas can show it 450 px wide if the pane has enough width. Give height back to the player in two independently shippable stages.

## Stage 1 — Expand preview for inspection

- Add a keyboard-accessible **Expand preview** toggle beside the existing Fit and zoom controls. Expand within the application window for any project aspect ratio. Give the canvas the editor area and retain a compact transport with Play/Pause, timecode, a seek bar and a visible **Restore layout** button.
- Enter expanded mode at Fit so all four edges are visible. Remember the prior view zoom and pan, divider positions, library visibility, timeline scroll and keyboard focus. On exit, restore this view around the current playhead. Playback may have advanced or the user may have sought while inspecting.
- Route the seek bar through the existing timeline scrub/seek handlers. Updating its displayed position during playback must not issue another seek. Space continues to control playback. Escape dismisses an active popup or interaction first, then exits expanded mode.
- Reuse the live canvas, player and transport callbacks. Entering or leaving this view should incur only layout and paint work. Check that it does not restart playback, create an undo entry or mark the project dirty.

## Stage 2 — Portrait workspace for editing

Offer **Workspace → Standard / Portrait** in the editor menu. New and reopened 9:16 projects default to Portrait. Other aspect ratios default to Standard. An explicit workspace choice on a portrait project takes precedence the next time a portrait project opens. Expanded preview remains temporary and restores whichever layout launched it.

```text
┌─────────────────────────────────┬──────────────────────┐
│ Media · Layers · Captions       │                      │
│ Library and clip edit controls  │    9:16 viewer       │
│                                 │    at Fit            │
├─────────────────────────────────┤                      │
│ Timeline tools, ruler and lanes │                      │
│                                 │                      │
│                                 ├──────────────────────┤
│                                 │ Play · time · Expand │
└─────────────────────────────────┴──────────────────────┘
```

- Use a horizontal outer divider. The right pane spans the full editor height. The left pane has a vertical divider between the library/edit controls and the timeline. Keep the current properties popovers anchored to their edit buttons.
- Size the right pane initially from the usable canvas height times 9/16, plus margins. Make both dividers draggable. Remember positions separately for Standard and Portrait and clamp them to the available space after resize. When the library is hidden in Portrait, let the timeline fill the left pane.
- Keep wide format and editing toolbars on the left. Keep Fit, Expand and transport controls compact on the right. Put lower-priority actions in an overflow menu if needed. Long labels and a long timeline must not force the window wider than the screen.

## GTK integration points

| Source | Developer task |
|---|---|
| [app.py](../clipcanvas/app.py), `make_editor` | The existing outer vertical pane contains the library/viewer row above a full-width timeline. Retain references to the local viewer, transport and timeline containers. Centralize pane arrangement and account for the fixed 280 px position currently restored by `toggle_library`. |
| [player.py](../clipcanvas/player.py), `VideoCanvas._view_rect` | Use the existing aspect-fit and pan calculations after allocation changes. Keep the same canvas instance and signal connections. Verify crop handles and layer hit targets after resizing. |
| [preferences.py](../clipcanvas/preferences.py) | Store workspace preference outside the project file. Handle missing or invalid settings with Standard. |
| [test_ui.py](../tests/test_ui.py) | Exercise both layout transitions with a GTK display. Test repeated switches to catch duplicate handlers, lost widget ownership or stale divider state. |

## Acceptance checks

1. **Whole-frame visibility.** Put markers in all four corners of a 1080×1920 fixture and a caption near the bottom. At 1366×768 and 1920×1080, compare the same window at Fit in Standard, Expanded and Portrait. Record the displayed picture dimensions. At their initial divider positions, both new views should increase picture height over Standard and keep every marker visible.
2. **Inspection round trip.** Start with the library hidden, a scrolled timeline, a selected clip and a zoomed/panned canvas. Expand, seek, play, pause and restore. Verify the new playhead, original selection, zoom/pan, dividers and scroll. Repeat while playing and confirm continuous audio and advancing picture through the switch.
3. **Edit in Portrait.** Drag a divider, select a late clip, trim it, adjust a caption and undo. Verify hit targets after each resize, the properties popup anchor and access to the timeline toolbar. Switch to Standard and confirm the edit history and timeline scale carry over.
4. **Keyboard and small windows.** Reach Expand and Restore using Tab and activate them with the keyboard. Check Escape with an open popover and a crop drag. Resize while expanded, then restore. All essential controls must remain reachable.
5. **Persistence and project integrity.** Restart with a saved portrait preference, open a 9:16 project, then open a landscape project. Verify layout defaults, project dirty state and export dimensions. Close and reopen from expanded mode to confirm normal editing controls are available.
