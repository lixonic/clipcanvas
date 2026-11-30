"""Mark a stationary watermark on the original, uncropped source frame."""
import copy
import tempfile
import threading
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GdkPixbuf, GLib

from . import engine, model, watermark


class RegionDialog(Gtk.Dialog):
    def __init__(self, owner, clip, source_time):
        super().__init__(title='Mark watermark region', transient_for=owner,
                         modal=True, destroy_with_parent=True)
        self.owner = owner
        self.path = clip['path']
        self.clip_in = float(clip.get('in', 0.0))
        self.clip_out = float(clip['out'])
        self.source_time = source_time
        saved_magic = clip.get('watermark_magic')
        saved_region = clip.get('watermark_region')
        self.saved_magic = copy.deepcopy(saved_magic) if saved_magic else None
        self.saved_region = list(saved_region) if saved_region else None
        self.method = 'magic' if (saved_magic or not saved_region) else 'blur'
        self.region = list(saved_magic['region']) if saved_magic else (list(saved_region) if saved_region else None)
        self.magic = copy.deepcopy(saved_magic) if saved_magic else None
        self.original = self.repaired = self.anchor = None
        self.generation = 0
        self.solving_apply = False
        self.cancel_event = None

        self.add_button('Cancel', Gtk.ResponseType.CANCEL)
        if saved_magic or saved_region:
            self.remove_button = self.add_button('Remove repair', Gtk.ResponseType.REJECT)
        else:
            self.remove_button = None
        self.apply = self.add_button('Apply to clip', Gtk.ResponseType.OK)
        self.connect('response', self._on_response)

        self.info = Gtk.Label(label='Loading source frame…', xalign=0)
        self.info.set_line_wrap(True)

        method_row = Gtk.Box(spacing=12)
        method_row.pack_start(Gtk.Label(label='Repair method:'), False, False, 0)
        self.magic_radio = Gtk.RadioButton.new_with_label(None, 'Magic Fill (per-frame temporal)')
        self.blur_radio = Gtk.RadioButton.new_with_label_from_widget(self.magic_radio, 'Edge blur (delogo)')
        if self.method == 'blur':
            self.blur_radio.set_active(True)
        else:
            self.magic_radio.set_active(True)
        self.magic_radio.connect('toggled', self.method_changed)
        self.blur_radio.connect('toggled', self.method_changed)
        method_row.pack_start(self.magic_radio, False, False, 0)
        method_row.pack_start(self.blur_radio, False, False, 0)

        self.area = Gtk.DrawingArea()
        self.area.set_size_request(480, 270)
        self.set_default_size(780, 560)
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK |
                             Gdk.EventMask.BUTTON1_MOTION_MASK)
        self.area.connect('draw', self.draw_frame)
        self.area.connect('button-press-event', self.press)
        self.area.connect('button-release-event', self.release)
        self.area.connect('motion-notify-event', self.motion)

        self.compare = Gtk.CheckButton(label='Preview repair')
        self.compare.connect('toggled', self.toggle_preview)

        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress.set_no_show_all(True)

        content = self.get_content_area()
        content.set_border_width(10)
        content.set_spacing(6)
        content.pack_start(self.info, False, False, 0)
        content.pack_start(method_row, False, False, 0)
        content.pack_start(self.area, True, True, 0)
        content.pack_start(self.compare, False, False, 0)
        content.pack_start(self.progress, False, False, 0)
        self.connect('destroy', self.invalidate)
        self.controls()
        self.show_all()
        self.load(None)

    def _default_hint(self):
        if self.method == 'magic':
            return 'Drag a tight box around the watermark. Magic Fill tracks moving backgrounds frame-by-frame.'
        return 'Drag a tight box around the watermark. Edge blur interpolates from the box border.'

    def invalidate(self, *_):
        self.generation += 1
        self.solving_apply = False
        if self.cancel_event is not None:
            self.cancel_event.set()
            self.cancel_event = None

    def controls(self):
        ready = self.original is not None and self.region is not None and not self.solving_apply
        self.apply.set_sensitive(ready)
        self.compare.set_sensitive(ready)
        self.magic_radio.set_sensitive(not self.solving_apply)
        self.blur_radio.set_sensitive(not self.solving_apply)
        if self.remove_button is not None:
            self.remove_button.set_sensitive(not self.solving_apply)

    def method_changed(self, button):
        if not button.get_active():
            return
        next_method = 'magic' if button is self.magic_radio else 'blur'
        if next_method == self.method:
            return
        self.method = next_method
        self.repaired = None
        if self.compare.get_active() and self.region is not None:
            self.info.set_text('Previewing Magic Fill…' if self.method == 'magic' else 'Preparing repaired frame…')
            self.load(self.region)
        else:
            self.invalidate()
            self.info.set_text(self._default_hint())
        self.controls()
        self.area.queue_draw()

    def _on_response(self, _, response_id):
        if response_id != Gtk.ResponseType.OK:
            self.invalidate()
            return
        if self.method != 'magic' or self.region is None or self.magic is not None:
            return
        # Bake per-frame temporal Magic Fill on the background pool with live
        # progress and cancellation before closing the dialog.
        self.stop_emission_by_name('response')
        self.invalidate()
        self.solving_apply = True
        generation = self.generation
        region = list(self.region)
        cancel_event = threading.Event()
        self.cancel_event = cancel_event
        self.info.set_text('Baking per-frame Magic Fill… (click Cancel to stop)')
        self.progress.set_fraction(0.0)
        self.progress.set_text('Starting Magic Fill…')
        self.progress.show()
        self.controls()

        def on_progress(done, total):
            def update():
                if self.generation != generation:
                    return False
                frac = max(0.0, min(1.0, done / max(1, total)))
                self.progress.set_fraction(frac)
                self.progress.set_text(f'Baking Magic Fill: frame {done} / {total}')
                return False
            GLib.idle_add(update)

        def finish(magic, error):
            if self.generation != generation:
                return False
            self.solving_apply = False
            self.cancel_event = None
            self.progress.hide()
            if error:
                self.info.set_text(str(error))
                self.controls()
                return False
            self.magic = magic
            self.response(Gtk.ResponseType.OK)
            return False

        def work():
            try:
                magic = watermark.bake_magic_region(
                    self.path, region,
                    bake_start=self.clip_in, bake_end=self.clip_out,
                    progress=on_progress, cancel=cancel_event,
                )
                GLib.idle_add(finish, magic, None)
            except engine.RenderCancelled:
                pass
            except Exception as error:
                GLib.idle_add(finish, None, error)

        self.owner.pool.submit(work)

    def load(self, region):
        self.invalidate()
        generation = self.generation
        method = self.method
        cached_magic = copy.deepcopy(self.magic) if (region is not None and method == 'magic' and self.magic) else None

        def finish(picture, error):
            if self.generation != generation:
                return False
            if error:
                self.compare.set_active(False)
                self.info.set_text(str(error))
            else:
                if region is None:
                    self.original = picture
                else:
                    self.repaired = picture
                self.info.set_text(self._default_hint())
            self.controls()
            self.area.queue_draw()
            return False

        def work():
            try:
                with tempfile.TemporaryDirectory(prefix='clipcanvas-mark-') as folder:
                    path = Path(folder) / 'frame.png'
                    if region is None:
                        engine.thumbnail(self.path, path, self.source_time, 1200, 800)
                    elif method == 'magic' and cached_magic is not None:
                        engine.thumbnail(self.path, path, self.source_time, 1200, 800, watermark_magic=cached_magic)
                    elif method == 'magic':
                        engine.thumbnail(self.path, path, self.source_time, 1200, 800, watermark_magic_preview=region)
                    else:
                        engine.thumbnail(self.path, path, self.source_time, 1200, 800, watermark_region=region)
                    picture = GdkPixbuf.Pixbuf.new_from_file(str(path))
                GLib.idle_add(finish, picture, None)
            except Exception as error:
                GLib.idle_add(finish, None, error)
        self.owner.pool.submit(work)

    def bounds(self):
        width, height = self.area.get_allocated_width(), self.area.get_allocated_height()
        w, h = self.original.get_width(), self.original.get_height()
        scale = min(width / w, height / h)
        return (width-w*scale)/2, (height-h*scale)/2, w*scale, h*scale

    def draw_frame(self, _, cr):
        cr.set_source_rgb(.10, .10, .10)
        cr.paint()
        if self.original is None:
            return
        image = self.repaired if self.compare.get_active() and self.repaired else self.original
        x, y, w, h = self.bounds()
        cr.save()
        cr.translate(x, y)
        cr.scale(w/image.get_width(), h/image.get_height())
        Gdk.cairo_set_source_pixbuf(cr, image, 0, 0)
        cr.paint()
        cr.restore()
        if self.region and not self.compare.get_active():
            left, top, right, bottom = self.region
            cr.rectangle(x+left*w, y+top*h, (right-left)*w, (bottom-top)*h)
            cr.set_source_rgb(.08, .84, .82) if self.method == 'magic' else cr.set_source_rgb(1, .72, .12)
            cr.set_line_width(2)
            cr.stroke()

    def point(self, event):
        x, y, w, h = self.bounds()
        return (event.x-x)/w, (event.y-y)/h

    def press(self, _, event):
        if event.button != 1 or self.original is None or self.solving_apply:
            return False
        point = self.point(event)
        if all(0 <= v <= 1 for v in point):
            self.compare.set_active(False)
            self.anchor = point
            return True
        return False

    def motion(self, _, event):
        if self.anchor is None:
            return False
        x, y = (max(0, min(1, v)) for v in self.point(event))
        ax, ay = self.anchor
        if x != ax and y != ay:
            self.region = [min(x, ax), min(y, ay), max(x, ax), max(y, ay)]
            self.magic = None
            self.repaired = None
            self.controls()
            self.area.queue_draw()
        return True

    def release(self, widget, event):
        if event.button == 1:
            self.motion(widget, event)
            self.anchor = None

    def toggle_preview(self, button):
        if button.get_active() and self.repaired is None:
            self.info.set_text('Computing Magic Fill…' if self.method == 'magic' else 'Preparing repaired frame…')
            self.load(self.region)
        else:
            self.invalidate()
            self.info.set_text(self._default_hint())
        self.area.queue_draw()


def edit_region(owner, index):
    clip = owner.project['clips'][index]
    at = owner.playhead
    row = model.timeline(owner.project)[index]
    local = at-row['start']
    if not 0 <= local < row['duration']:
        local = row['duration']/2
    owner.canvas.pause()
    owner.update_play_button(False)
    dialog = RegionDialog(owner, clip, clip['in']+local*clip.get('speed', 1))
    try:
        response = dialog.run()
        if response not in (Gtk.ResponseType.OK, Gtk.ResponseType.REJECT):
            return
        if response == Gtk.ResponseType.REJECT:
            next_magic, next_region = None, None
        elif dialog.method == 'magic':
            next_magic, next_region = dialog.magic, None
        else:
            next_magic, next_region = None, dialog.region
        if next_magic == clip.get('watermark_magic') and next_region == clip.get('watermark_region'):
            return
        owner.checkpoint()
        if next_magic:
            clip['watermark_magic'] = next_magic
        else:
            clip.pop('watermark_magic', None)
        if next_region:
            clip['watermark_region'] = next_region
        else:
            clip.pop('watermark_region', None)
        owner.changed()
        owner.seek(row['start']+local)
    finally:
        dialog.destroy()
