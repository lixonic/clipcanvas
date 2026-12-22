"""Non-destructive silence review for the selected video."""
import threading

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib

from . import model, smart_cut
from .player import VideoCanvas


def review(editor, index):
    if editor.busy:
        return
    project = editor.project
    clip = project['clips'][index]
    if editor.canvas.playing:
        editor.toggle_play()
    dialog = Gtk.Dialog(title='Remove pauses', transient_for=editor, modal=True,
                        destroy_with_parent=True)
    dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
    apply = dialog.add_button('Apply cuts', Gtk.ResponseType.OK)
    apply.set_sensitive(False)
    box = dialog.get_content_area()
    box.set_spacing(8)
    box.set_border_width(12)
    bar = Gtk.Box(spacing=8)
    preset = Gtk.ComboBoxText()
    for name in smart_cut.PRESETS:
        preset.append_text(name)
    preset.set_active(0)
    threshold = Gtk.SpinButton.new_with_range(-70, -15, 1)
    threshold.set_value(-35)
    scan = Gtk.Button(label='Scan audio')
    for widget in (Gtk.Label(label='Pacing'), preset, Gtk.Label(label='Silence below (dB)'), threshold, scan):
        bar.pack_start(widget, False, False, 0)
    box.pack_start(bar, False, False, 0)
    summary = Gtk.Label(xalign=0)
    box.pack_start(summary, False, False, 0)
    if any(project.get(key) for key in ('audio', 'layers', 'captions')):
        warning = Gtk.Label(label='Captions, layers and soundtracks stay at their current times.\nThey may go out of sync or extend past the new ending.', xalign=0)
        box.pack_start(warning, False, False, 0)
    canvas = VideoCanvas()
    canvas.set_size_request(440, 220)
    canvas.on_error = lambda message: summary.set_text(str(message))
    box.pack_start(canvas, True, True, 0)
    strip = Gtk.DrawingArea()
    strip.set_size_request(-1, 18)
    box.pack_start(strip, False, False, 0)
    scroll = Gtk.ScrolledWindow()
    scroll.set_size_request(-1, 145)
    rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    scroll.add(rows)
    box.pack_start(scroll, True, True, 0)
    checks = []
    spans = []
    cancel = threading.Event()
    timing = model.timeline(project)[index]

    def selected():
        return [span for span, check in checks if check.get_active()]

    def draw(widget, cr):
        scale = widget.get_allocated_width()/timing['duration']
        cr.set_source_rgb(.18, .48, .49)
        cr.paint()
        cr.set_source_rgb(.95, .42, .27)
        for a, b in selected():
            cr.rectangle((a-timing['start'])*scale, 0, max(1, (b-a)*scale), 18)
        cr.fill()
    strip.connect('draw', draw)

    def update(*_):
        canvas.stop()
        cuts = selected()
        apply.set_sensitive(bool(cuts))
        strip.queue_draw()
        saved = sum(b-a for a, b in cuts)
        summary.set_text(f'{len(cuts)} of {len(checks)} pauses selected  ·  {saved:.2f} s shorter' if checks
                         else 'No safe pauses found. Try a different pacing or threshold.')

    def preview(button, at):
        cuts = selected()
        try:
            candidate = smart_cut.cut_intervals(project, index, cuts) if cuts else project
            position = at - sum(b-a for a, b in cuts if b <= at)
            canvas.load_project(candidate, max(0, position-1.5))
        except ValueError as error:
            summary.set_text(str(error))

    def populate(*_):
        for child in rows.get_children():
            child.destroy()
        checks.clear()
        for a, b in smart_cut.proposals(project, index, spans, preset.get_active_text()):
            line = Gtk.Box(spacing=8)
            check = Gtk.CheckButton(label=f'{int(a//60):02}:{a%60:05.2f}   ·   Remove {b-a:.2f} s')
            check.set_active(True)
            checks.append(((a, b), check))
            check.connect('toggled', update)
            play = Gtk.Button(label='Preview here')
            play.connect('clicked', preview, a)
            line.pack_start(check, True, True, 0)
            line.pack_end(play, False, False, 0)
            rows.pack_start(line, False, False, 0)
        rows.show_all()
        update()

    def invalidate(*_):
        spans.clear()
        populate()
        summary.set_text('Scan audio to use this threshold.')

    def analyze(*_):
        invalidate()
        bar.set_sensitive(False)
        summary.set_text('Scanning source audio…')
        level = threshold.get_value()
        def finish(found, error):
            if cancel.is_set():
                return
            bar.set_sensitive(True)
            spans.extend(found)
            populate()
            if error:
                summary.set_text(error)
        def worker():
            try:
                found = smart_cut.detect(clip, level, cancel)
            except Exception as error:
                GLib.idle_add(finish, [], str(error))
            else:
                GLib.idle_add(finish, found, None)
        threading.Thread(target=worker, daemon=True).start()

    preset.connect('changed', populate)
    threshold.connect('value-changed', invalidate)
    scan.connect('clicked', analyze)
    stop = Gtk.Button(label='Stop preview')
    stop.connect('clicked', lambda *_: canvas.stop())
    box.pack_start(stop, False, False, 0)
    dialog.show_all()
    analyze()
    try:
        while dialog.run() == Gtk.ResponseType.OK:
            if editor.project is not project or editor.busy:
                editor.set_status('Project changed. Scan again.')
                return
            cuts = selected()
            try:
                candidate = smart_cut.cut_intervals(project, index, cuts)
            except ValueError as error:
                summary.set_text(str(error))
                continue
            canvas.stop()
            editor.checkpoint()
            editor.project = candidate
            editor.selected = ('clips', index)
            editor.selection = {('clips', clip['id'])}
            editor.changed()
            editor.seek(max(0, cuts[0][0]-1))
            editor.set_status(f'Removed {len(cuts)} pauses. Ctrl+Z restores all of them.')
            break
    finally:
        cancel.set()
        dialog.destroy()
