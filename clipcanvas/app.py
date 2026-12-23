"""ClipCanvas: a small, local-first desktop video maker."""
import bisect
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('PangoCairo', '1.0')
from gi.repository import Gtk, Gdk, GdkPixbuf, GLib, Pango, PangoCairo
import cairo

from . import watermark
from . import model, engine, preview_cache, storage, track_layout, audio_effects, workflow, transitions, visuals, color_grading, platform_compat, realtime_player, scrub_cache
from .preferences import Preferences
from . import __version__
from .player import VideoCanvas
from .crop_ui import CropTools, is_crop_change

from . import ui_theme
from .layer_ui import LayerTools
from .effect_ui import TransitionEditor
from .color_grading_ui import ColorGradingDialog

# Kept as an import for third-party launchers and the native integration checks.
CSS = ui_theme.CSS

FORMATS = [
    ('YouTube video', 'Landscape · 16:9', 1920, 1080),
    ('Instagram Reel', 'Portrait · 9:16', 1080, 1920),
    ('Classic video', 'Landscape · 4:3', 1440, 1080),
    ('YouTube 4K', 'Landscape · 16:9', 3840, 2160),
    ('Vertical 4K', 'Portrait · 9:16', 2160, 3840),
]
TRANSITIONS = [(spec['key'], spec['label']) for spec in transitions.CATALOG]

def file_chooser(parent,title,action,accept):
    """Use the desktop file chooser and its native ACCEPT response."""
    chooser=Gtk.FileChooserNative.new(title,parent,action,accept,'Cancel')
    prefs=getattr(parent,'preferences',None)
    if prefs:
        purpose='project' if 'project' in title.lower() else 'export' if action==Gtk.FileChooserAction.SAVE else 'media'
        chooser.set_current_folder(prefs.folder(purpose))
        def remember(dialog,response):
            if response==Gtk.ResponseType.ACCEPT:
                try:prefs.remember_folder(purpose,dialog.get_current_folder())
                except OSError as error:parent.set_status('Could not remember folder: '+str(error))
        chooser.connect('response',remember)
    return chooser

def media_filters(kind):
    """Keep WAV files visible even when their MIME type is not recognized."""
    primary = Gtk.FileFilter()
    primary.set_name({'clips':'Videos and images', 'image':'Images (PNG, JPEG, WebP, BMP, TIFF, SVG)',
                      'audio':'Audio files (WAV, MP3, FLAC, and more)'}[kind])
    primary.add_mime_type({'clips':'video/*', 'image':'image/*', 'audio':'audio/*'}[kind])
    if kind == 'clips':primary.add_mime_type('image/*')
    filters = [primary]
    if kind == 'audio':
        wav = Gtk.FileFilter()
        wav.set_name('WAV audio (*.wav, *.wave)')
        # GTK patterns are case-sensitive; cover mixed-case extensions as well.
        from itertools import product
        for extension in ('wav', 'wave'):
            for letters in product(*[(c.lower(), c.upper()) for c in extension]):
                pattern = '*.' + ''.join(letters)
                primary.add_pattern(pattern)
                wav.add_pattern(pattern)
        filters.append(wav)
    all_files = Gtk.FileFilter()
    all_files.set_name('All files')
    all_files.add_pattern('*')
    return filters + [all_files]

def label(text, style=None, xalign=0):
    w = Gtk.Label(label=text, xalign=xalign)
    if style:
        w.get_style_context().add_class(style)
    return w

def button(text, callback, style=None, tooltip=None):
    w = Gtk.Button(label=text)
    w.connect('clicked', lambda _: callback())
    if style:
        w.get_style_context().add_class(style)
    if tooltip:
        w.set_tooltip_text(tooltip)
    return w

def box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=0):
    w = Gtk.Box(orientation=orientation, spacing=spacing)
    if margin:
        for side in ('top', 'bottom', 'start', 'end'):
            getattr(w, 'set_margin_' + side)(margin)
    return w

def scrolled(child):
    w = Gtk.ScrolledWindow()
    w.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    w.add(child)
    return w

def time_text(seconds):
    seconds = max(0, seconds)
    return f'{int(seconds // 60)}:{seconds % 60:04.1f}'

def rgb(cr, color, alpha=1):
    color = color.lstrip('#')
    cr.set_source_rgba(*(int(color[i:i+2], 16)/255 for i in (0, 2, 4)), alpha)

def rounded(cr, x, y, w, h, radius=8):
    radius = max(0, min(radius, w/2, h/2))
    cr.new_sub_path()
    for cx, cy, angle in [(x+w-radius,y+radius,-90), (x+w-radius,y+h-radius,0),
                          (x+radius,y+h-radius,90), (x+radius,y+radius,180)]:
        cr.arc(cx, cy, radius, math.radians(angle), math.radians(angle+90))
    cr.close_path()

def draw_text(cr, text, x, y, color='#51485f', size=12, bold=False):
    rgb(cr, color)
    font=Pango.FontDescription(Gtk.Settings.get_default().get_property('gtk-font-name'))
    font.set_absolute_size(size*Pango.SCALE)
    if bold:font.set_weight(Pango.Weight.BOLD)
    layout=PangoCairo.create_layout(cr);layout.set_font_description(font);layout.set_text(text,-1)
    cr.move_to(x,y-size);PangoCairo.show_layout(cr,layout)


def _cover_pixbuf(source, width, height):
    """Scale and center-crop a pixbuf so it fills ``width x height`` cleanly."""
    sw, sh = source.get_width(), source.get_height()
    if sw <= 0 or sh <= 0 or width <= 0 or height <= 0:
        return source
    scale = max(width / sw, height / sh)
    nw = max(width, round(sw * scale))
    nh = max(height, round(sh * scale))
    scaled = source.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)
    x = max(0, (nw - width) // 2)
    y = max(0, (nh - height) // 2)
    return scaled.new_subpixbuf(x, y, width, height).copy()

class FormatArt(Gtk.DrawingArea):
    def __init__(self, width, height):
        super().__init__()
        self.ratio = width/height
        self.set_size_request(180, 145)
        self.connect('draw', self.draw)

    def draw(self, widget, cr):
        a = self.get_allocation()
        w, h = (148, 148/self.ratio) if self.ratio >= 1 else (112*self.ratio, 112)
        x, y = (a.width-w)/2, (a.height-h)/2
        rounded(cr,x+5,y+6,w,h,9); rgb(cr,'#ded4ee'); cr.fill()
        rounded(cr,x,y,w,h,9)
        grad=cairo.LinearGradient(x,y,x+w,y+h)
        grad.add_color_stop_rgb(0,.02,.70,.73); grad.add_color_stop_rgb(1,.54,.22,.86)
        cr.set_source(grad); cr.fill()
        cr.arc(x+w*.75,y+h*.3,min(w,h)*.15,0,math.tau); rgb(cr,'#ffffff',.18); cr.fill()
        cr.move_to(x+w*.15,y+h*.83); cr.line_to(x+w*.45,y+h*.36); cr.line_to(x+w*.78,y+h*.83)
        cr.close_path(); rgb(cr,'#ffffff',.22); cr.fill()
        cr.move_to(x+w*.45,y+h*.36); cr.line_to(x+w*.45,y+h*.64); cr.line_to(x+w*.62,y+h*.50)
        cr.close_path(); rgb(cr,'#ffffff'); cr.fill()

def _range_indices(starts, max_ends, lo, hi):
    """Return index range of x-sorted intervals intersecting ``[lo, hi]``."""
    end = bisect.bisect_right(starts, hi)
    start = bisect.bisect_left(max_ends, lo, 0, end)
    return range(start, end)


class Timeline(Gtk.DrawingArea):
    def __init__(self, owner):
        super().__init__()
        self.owner=owner; self.scale=28.; self.hit=[]; self.join_hits=[];self.fade_hits=[];self.add_hit=None;self.drag=None;self.drag_scroll_timer=0;self.hover_join=None
        self.saturation_thumbs={}
        self._layout=None; self._layout_key=None; self._layout_revision=0
        self.connect('destroy',lambda _:self.stop_drag_scroll())
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.POINTER_MOTION_MASK)
        self.connect('draw',self.draw)
        self.connect('button-press-event',self.press)
        self.connect('button-release-event',self.release)
        self.connect('motion-notify-event',self.motion)
        self.add_events(Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.connect('leave-notify-event',lambda *_:self.set_hover_join(None))
        self.set_can_focus(True);self.add_events(Gdk.EventMask.SCROLL_MASK|Gdk.EventMask.SMOOTH_SCROLL_MASK)
        self.connect('scroll-event',self.scroll)
        self.set_has_tooltip(True);self.connect('query-tooltip',self.query_tooltip)
        self.connect('style-updated',lambda _:self.queue_draw())

    def invalidate_layout(self):
        self._layout_revision += 1
        self._layout = None
        self._layout_key = None

    def refresh(self):
        self.saturation_thumbs.clear()
        self.invalidate_layout()
        p=self.owner.project
        duration=max([model.project_duration(p)]+[a['start']+model.clip_duration(a) for a in p['audio']])
        visuals=p.get('layers',[]);captions=p.get('captions',[])
        duration=max([duration]+[i['end'] for i in visuals+captions])
        height=max(y+h+18 for _,_,_,y,h in track_layout.rows(p))
        if p['audio']:height+=60
        self.set_size_request(max(800,int(duration*self.scale+170)),max(220,height))
        self.queue_draw()

    def _selection_key(self):
        selection = getattr(self.owner, 'selection', None)
        if selection is not None:
            return (self.owner.selected, frozenset(selection))
        return (self.owner.selected, None)

    def _ensure_layout(self):
        """Cache static timeline geometry and x-sorted search indices by edit revision."""
        p = self.owner.project
        key = (
            self._layout_revision, id(p), len(p['clips']), len(p['audio']),
            len(p.get('layers', [])), len(p.get('captions', [])),
            self.scale, self._selection_key(),
        )
        if self._layout is not None and self._layout_key == key:
            return self._layout

        scale = self.scale
        timings = model.timeline(p)
        duration = timings[-1]['start'] + timings[-1]['duration'] if timings else 0.0
        rows = track_layout.rows(p)
        positions = {(kind, index): (y, h) for _, kind, index, y, h in rows}
        audio_positions = {rkey: (y, h) for rkey, kind, _, y, h in rows if kind == 'audio'}
        for i, item in enumerate(p['audio']):
            positions[('audio', i)] = audio_positions[track_layout.key_for('audio', item)]
        video_y, video_h = positions[('clips', None)]
        new_audio_y = max(y + h + 12 for _, _, _, y, h in rows)

        hit = []
        clip_items = []
        clip_starts = []
        clip_max_ends = []
        running_max = -1e18
        for i, timing in enumerate(timings):
            x = 100.0 + timing['start'] * scale
            w = max(12.0, timing['duration'] * scale - 3.0)
            entry = ('clips', i, x, video_y, w, video_h)
            hit.append(entry)
            clip_items.append(entry)
            clip_starts.append(x)
            running_max = max(running_max, x + w)
            clip_max_ends.append(running_max)

        audio_raw = []
        fade_hits = []
        for i, audio in enumerate(p['audio']):
            y, _ = positions[('audio', i)]
            x = 100.0 + audio['start'] * scale
            visible = model.clip_duration(audio)
            w = max(12.0, visible * scale)
            audible = max(0.0, min(visible, duration - audio['start']))
            fade_end = x + audible * scale
            entry = ('audio', i, x, y, w, 42)
            hit.append(entry)
            audio_raw.append((x, i, y, w, visible, audible, fade_end, entry))
            if self.owner.is_selected('audio', i) and audible > 0:
                for fkey, edge in (('fade_in', 'in'), ('fade_out', 'out')):
                    fade = min(audio.get(fkey, 0), audible) * scale
                    hx = x + fade if edge == 'in' else fade_end - fade
                    fade_hits.append((i, edge, hx, y + 4, 7))
        audio_raw.sort(key=lambda item: item[0])
        audio_starts = [item[0] for item in audio_raw]
        audio_max_ends = []
        running_max = -1e18
        for item in audio_raw:
            running_max = max(running_max, item[0] + item[3])
            audio_max_ends.append(running_max)

        group_indices = {}
        for group in ('layers', 'captions'):
            raw = []
            for index, item in enumerate(p.get(group, [])):
                y, h = positions[(group, index if group == 'layers' else None)]
                x = 100.0 + item['start'] * scale
                w = max(12.0, (item['end'] - item['start']) * scale)
                entry = (group, index, x, y, w, h)
                hit.append(entry)
                raw.append((x, index, y, w, h, entry))
            raw.sort(key=lambda item: item[0])
            starts = [item[0] for item in raw]
            max_ends = []
            running_max = -1e18
            for item in raw:
                running_max = max(running_max, item[0] + item[3])
                max_ends.append(running_max)
            group_indices[group] = (raw, starts, max_ends)

        join_hits = []
        join_xs = []
        for i, row in enumerate(timings[:-1]):
            cx = 100.0 + (row['start'] + row['duration'] - row['overlap'] / 2.0) * scale
            cy = video_y + 40
            join_hits.append((i, cx, cy, 15))
            join_xs.append(cx)

        add_hit = None
        if p['clips']:
            end = 100.0 + duration * scale
            add_hit = (end + 12.0, video_y + 15, 44, 44)

        snap_marks = []
        for row in timings:
            snap_marks.append((row['start'], 'clips', -1))
            snap_marks.append((row['start'] + row['duration'], 'clips', -1))
        for i, item in enumerate(p['audio']):
            snap_marks.append((item['start'], 'audio', i))
            snap_marks.append((item['start'] + model.clip_duration(item), 'audio', i))
        for group in ('layers', 'captions'):
            for i, item in enumerate(p.get(group, [])):
                snap_marks.append((item['start'], group, i))
                snap_marks.append((item['end'], group, i))
        snap_marks.sort(key=lambda item: item[0])
        snap_times = [item[0] for item in snap_marks]

        cached = {
            'duration': duration,
            'rows': rows,
            'positions': positions,
            'video_y': video_y,
            'video_h': video_h,
            'new_audio_y': new_audio_y,
            'timings': timings,
            'hit': hit,
            'clip_items': clip_items,
            'clip_starts': clip_starts,
            'clip_max_ends': clip_max_ends,
            'audio_raw': audio_raw,
            'audio_starts': audio_starts,
            'audio_max_ends': audio_max_ends,
            'group_indices': group_indices,
            'join_hits': join_hits,
            'join_xs': join_xs,
            'fade_hits': fade_hits,
            'add_hit': add_hit,
            'snap_marks': snap_marks,
            'snap_times': snap_times,
        }
        self._layout = cached
        self._layout_key = key
        return cached

    def redraw_playhead(self,old,new):
        """Invalidate only the old/new line, retaining native GTK clipping.

        Cached geometry and bisect viewport queries keep playhead redraws O(log N).
        Active item drags retain their full overlay repaint.
        """
        if self.drag and self.drag.get('mode')!='seek':
            self.queue_draw();return
        height=self.get_allocated_height()
        for at in (old,new):
            x=100+at*self.scale
            self.queue_draw_area(math.floor(x)-8,0,17,height)

    def set_hover_join(self,index):
        if index==self.hover_join:return False
        old=self.hover_join;self.hover_join=index
        for item,cx,cy,_ in self.join_hits:
            if item in (old,index):self.queue_draw_area(int(cx)-17,int(cy)-17,34,34)
        return False

    def draw(self, widget, cr):
        a=self.get_allocation(); p=self.owner.project
        cached=self._ensure_layout()
        left,top,right,bottom=cr.clip_extents()
        def intersects(x,y,width,height,padding=3):
            return x+width+padding>=left and x-padding<=right and y+height+padding>=top and y-padding<=bottom
        colors=ui_theme.palette(self)
        rgb(cr,colors['background']); cr.paint()
        duration=cached['duration']
        layout=cached['rows']
        positions=cached['positions']
        video_y,video_h=cached['video_y'],cached['video_h']
        timings=cached['timings']
        moving=bool(self.drag and self.drag.get('active') and self.drag.get('kind')=='clips' and not self.drag.get('edge'))
        audio_moving=bool(self.drag and self.drag.get('active') and self.drag.get('kind')=='audio' and not self.drag.get('edge'))
        layer_dragging=bool(self.drag and self.drag.get('active') and self.drag.get('kind') in ('layers','captions'))
        fade_dragging=bool(self.drag and self.drag.get('mode')=='fade')

        if not (moving or audio_moving or layer_dragging or fade_dragging):
            self.hit=cached['hit']
            self.join_hits=cached['join_hits']
            self.fade_hits=cached['fade_hits']
            self.add_hit=cached['add_hit']
        else:
            self.hit=[];self.join_hits=[];self.fade_hits=[];self.add_hit=None

        step=1 if self.scale>65 else 5 if self.scale>15 else 10
        first=max(0,math.floor((left-170)/self.scale/step)*step)
        last=min(int(max(duration,(a.width-100)/self.scale))+step,math.ceil((right-100)/self.scale/step)*step+step)
        for sec in range(first,last,step):
            x=100+sec*self.scale
            rgb(cr,colors['border']); cr.set_line_width(1); cr.move_to(x,30);cr.line_to(x,a.height);cr.stroke()
            draw_text(cr,f'{sec}s',x+3,21,colors['muted'],size=10)
        if intersects(12,video_y+15,82,20):draw_text(cr,'VIDEO',12,video_y+28,colors['muted'],size=10,bold=True)
        if not p['clips']:
            rounded(cr,105,video_y+2,max(300,a.width-130),75); rgb(cr,colors['surface']);cr.fill()
            draw_text(cr,'Import clips to start your story',128,video_y+45,colors['muted'],14)
        if moving:
            order=list(range(len(p['clips'])))
            index=order.pop(self.drag['index']);order.insert(self.drag['target'],index)
            candidate={**p,'clips':[p['clips'][i] for i in order]}
            display_timings=model.timeline(candidate)
            for i,timing in zip(order,display_timings):
                clip=p['clips'][i]
                x=100+timing['start']*self.scale; y=video_y; w=max(12,timing['duration']*self.scale-3);h=video_h
                self.hit.append(('clips',i,x,y,w,h))
                if not intersects(x,y,w,h,24):continue
                if i==self.drag['index']:
                    rounded(cr,x,y,w,h);rgb(cr,colors['accent'],.12);cr.fill_preserve()
                    cr.set_dash([5,4]);rgb(cr,colors['accent']);cr.set_line_width(2);cr.stroke();cr.set_dash([])
                    rgb(cr,colors['accent']);cr.set_line_width(3);cr.move_to(x,y-5);cr.line_to(x,y+h+5);cr.stroke()
                    draw_text(cr,'Drop here',x+8,y-7,colors['accent'],11,True)
                else:self.paint_clip(cr,clip,i,x,y,w,h,self.owner.is_selected('clips',i))
        else:
            if audio_moving or layer_dragging or fade_dragging:
                self.hit.extend(cached['clip_items'])
            for idx in _range_indices(cached['clip_starts'], cached['clip_max_ends'], left - 24, right + 24):
                _,i,x,y,w,h=cached['clip_items'][idx]
                if not intersects(x,y,w,h,24):continue
                self.paint_clip(cr,p['clips'][i],i,x,y,w,h,self.owner.is_selected('clips',i))

        for number,(rkey,_,_,y,h) in enumerate((row for row in layout if row[1]=='audio'),1):
            if intersects(12,y+13,82,20):draw_text(cr,f'AUDIO {number}',12,y+26,colors['muted'],size=10,bold=True)
        if p['audio']:
            new_y=cached['new_audio_y']
            if intersects(100,new_y,max(300,a.width-115),42,6):
                rounded(cr,100,new_y,max(300,a.width-115),42,7);rgb(cr,colors['surface'],.5);cr.fill_preserve()
                rgb(cr,colors['border']);cr.set_dash([5,4]);cr.set_line_width(1);cr.stroke();cr.set_dash([])
                draw_text(cr,'Drag audio here for a new lane',112,new_y+26,colors['muted'],11)
        if audio_moving:
            d=self.drag;item=p['audio'][d['index']];drop_y=d.get('drop_y')
            if drop_y is not None:
                drop_x=100+self.audio_drag_start(d)*self.scale;drop_w=max(12,model.clip_duration(item)*self.scale)
                color=colors['accent'] if d.get('drop_valid') else '#e45b5b'
                rounded(cr,100,drop_y,max(300,a.width-115),42,7);rgb(cr,color,.09);cr.fill()
                rounded(cr,drop_x,drop_y,drop_w,42,7);rgb(cr,color,.2);cr.fill_preserve()
                cr.set_dash([5,4]);cr.set_line_width(2);rgb(cr,color);cr.stroke();cr.set_dash([])
                draw_text(cr,'Drop here' if d.get('drop_valid') else 'Overlap · choose a gap',drop_x+7,drop_y-6,color,11,True)

        def paint_audio_item(i, x, y, w, audible, fade_end, lifted):
            audio=p['audio'][i]
            if lifted:rounded(cr,x+4,y+6,w,42,7);rgb(cr,'#000000',.35);cr.fill()
            cr.save();rounded(cr,x,y,w,42,7);cr.clip()
            rgb(cr,'#8150c6');cr.paint()
            values=self.owner.waves.get(audio['path'],[])
            if values:
                first_bar=max(0,math.floor((left-x-2)/3)*3)
                last_bar=min(int(w),math.ceil(right-x))
                for xx in range(first_bar,last_bar,3):
                    # Each bar covers an interval of source time, not a single
                    # cached point. Keep narrow pulses when zooming out.
                    source_start=audio['in']+xx/self.scale*audio.get('speed',1)
                    source_end=min(audio['out'],source_start+3/self.scale*audio.get('speed',1))
                    first_pt=max(0,math.floor(source_start/audio['duration']*len(values)))
                    last_pt=min(len(values),math.ceil(source_end/audio['duration']*len(values)))
                    amp=max(values[first_pt:last_pt],default=0)
                    hh=max(1,amp*22);rgb(cr,'#c5a7f0',.8);cr.rectangle(x+xx,y+30-hh/2,2,hh);cr.fill()
            rgb(cr,'#592899',.7);cr.rectangle(x,y,w,18);cr.fill();draw_text(cr,('FX · ' if audio_effects.active(audio) else '')+Path(audio['path']).name,x+7,y+13,'#ffffff',10)
            for fkey,edge in (('fade_in','in'),('fade_out','out')):
                value=audio.get(fkey,0)
                if fade_dragging and self.drag['index']==i and self.drag['edge']==edge:
                    value=self.drag.get('preview',self.drag['value'])
                fade=min(value,audible)*self.scale
                if fade>0:
                    cr.move_to(x,y+42) if edge=='in' else cr.move_to(fade_end-fade,y)
                    cr.line_to(x+fade,y) if edge=='in' else cr.line_to(fade_end,y+42)
                    cr.line_to(x,y) if edge=='in' else cr.line_to(fade_end,y)
                    cr.close_path();rgb(cr,'#ffffff',.22);cr.fill()
                if self.owner.is_selected('audio',i) and audible>0 and not lifted:
                    hx=x+fade if edge=='in' else fade_end-fade
                    cr.arc(hx,y+4,4,0,math.tau);rgb(cr,'#ffffff');cr.fill()
            cutoff=max(x,100+duration*self.scale)
            if cutoff<x+w:
                rgb(cr,colors['background'],.7);cr.rectangle(cutoff,y,x+w-cutoff,42);cr.fill()
            cr.restore()
            if self.owner.is_selected('audio',i):
                rounded(cr,x,y,w,42,7);rgb(cr,'#e45b5b' if lifted and not self.drag.get('drop_valid') else colors['accent']);cr.set_line_width(3);cr.stroke()
            if self.owner.is_selected('audio',i) and w >= 24:
                for edge in (x+3,x+w-5):
                    rgb(cr,'#ffffff');cr.rectangle(edge,y+10,2,22);cr.fill()

        if audio_moving or fade_dragging:
            audio_order=list(range(len(p['audio'])))
            if audio_moving:audio_order.remove(self.drag['index']);audio_order.append(self.drag['index'])
            for i in audio_order:
                audio=p['audio'][i]
                y,_=positions[('audio',i)];x=100+audio['start']*self.scale
                lifted=audio_moving and self.drag['index']==i
                if lifted:
                    x=100+self.audio_drag_start(self.drag)*self.scale
                    y=self.drag['pointer_y']-self.drag['grab_y']-5
                visible=model.clip_duration(audio)
                w=max(12,visible*self.scale)
                audible=max(0,min(visible,duration-(self.audio_drag_start(self.drag) if lifted else audio['start'])))
                fade_end=x+audible*self.scale
                if self.owner.is_selected('audio',i) and audible>0 and not lifted:
                    for fkey,edge in (('fade_in','in'),('fade_out','out')):
                        value=audio.get(fkey,0)
                        if fade_dragging and self.drag['index']==i and self.drag['edge']==edge:
                            value=self.drag.get('preview',self.drag['value'])
                        fade=min(value,audible)*self.scale
                        hx=x+fade if edge=='in' else fade_end-fade
                        self.fade_hits.append((i,edge,hx,y+4,7))
                self.hit.append(('audio',i,x,y,w,42))
                if intersects(x,y,w,42,12):
                    paint_audio_item(i,x,y,w,audible,fade_end,lifted)
        else:
            if moving or layer_dragging:
                self.hit.extend(item[7] for item in cached['audio_raw'])
                self.fade_hits=list(cached['fade_hits'])
            for idx in _range_indices(cached['audio_starts'], cached['audio_max_ends'], left - 12, right + 12):
                x,i,y,w,_,audible,fade_end,_=cached['audio_raw'][idx]
                if not intersects(x,y,w,42,12):continue
                paint_audio_item(i,x,y,w,audible,fade_end,False)

        for group in ('layers','captions'):
            items=p.get(group,[])
            if group=='captions' and items:
                cy,ch=positions[('captions',None)]
                if intersects(12,cy+9,82,20):draw_text(cr,'CAPTIONS',12,cy+22,colors['muted'],10,True)
            elif group=='layers':
                for index in range(len(items)):
                    ly,lh=positions[('layers',index)]
                    row_name='OVERLAY' if items[index].get('kind')=='video' else f'LAYER {index+1}'
                    if intersects(12,ly+9,82,20):draw_text(cr,row_name,12,ly+22,colors['muted'],10,True)
            if layer_dragging and self.drag.get('kind')==group:
                for index,item in enumerate(items):
                    if self.drag['index']==index:item=self.dragged_layer(item)
                    y,h=positions[(group,index if group=='layers' else None)];x=100+item['start']*self.scale;w=max(12,(item['end']-item['start'])*self.scale)
                    self.hit.append((group,index,x,y,w,h))
                    if not intersects(x,y,w,h):continue
                    if group=='layers' and item.get('kind')=='video':
                        self.paint_overlay(cr,item,x,y,w,h,self.owner.is_selected(group,index))
                    else:
                        cr.save();rounded(cr,x,y,w,h,6);cr.clip();rgb(cr,'#267aab' if group=='layers' else '#33864b');cr.paint()
                        title=item.get('text') or Path(item.get('path','')).name
                        draw_text(cr,title.replace('\n',' '),x+7,y+22,'#ffffff',11);cr.restore()
                        if self.owner.is_selected(group,index):
                            rounded(cr,x,y,w,h,6);rgb(cr,colors['accent']);cr.set_line_width(3);cr.stroke()
                            for edge in (x+3,x+w-5):rgb(cr,'#ffffff');cr.rectangle(edge,y+8,2,18);cr.fill()
            else:
                raw,starts,max_ends=cached['group_indices'][group]
                if moving or audio_moving or layer_dragging or fade_dragging:
                    self.hit.extend(item[5] for item in raw)
                for idx in _range_indices(starts, max_ends, left - 4, right + 4):
                    x,index,y,w,h,_=raw[idx]
                    if not intersects(x,y,w,h):continue
                    item=items[index]
                    if group=='layers' and item.get('kind')=='video':
                        self.paint_overlay(cr,item,x,y,w,h,self.owner.is_selected(group,index))
                    else:
                        cr.save();rounded(cr,x,y,w,h,6);cr.clip();rgb(cr,'#267aab' if group=='layers' else '#33864b');cr.paint()
                        title=item.get('text') or Path(item.get('path','')).name
                        draw_text(cr,title.replace('\n',' '),x+7,y+22,'#ffffff',11);cr.restore()
                        if self.owner.is_selected(group,index):
                            rounded(cr,x,y,w,h,6);rgb(cr,colors['accent']);cr.set_line_width(3);cr.stroke()
                            for edge in (x+3,x+w-5):rgb(cr,'#ffffff');cr.rectangle(edge,y+8,2,18);cr.fill()

        # Paint joins after every thumbnail so their hit targets remain visible
        # even when transition overlaps make the clip rectangles overlap.
        if not moving:
            if audio_moving or layer_dragging or fade_dragging:
                self.join_hits=list(cached['join_hits'])
            j_lo=bisect.bisect_left(cached['join_xs'], left - 18)
            j_hi=bisect.bisect_right(cached['join_xs'], right + 18)
            for idx in range(j_lo, j_hi):
                i,cx,cy,_=cached['join_hits'][idx]
                if not intersects(cx-15,cy-15,30,30):continue
                applied=p['clips'][i]['transition']!='none'
                if not applied and self.hover_join!=i:continue
                cr.new_sub_path()
                cr.arc(cx,cy,14,0,math.tau);rgb(cr,'#ffffff');cr.fill()
                rgb(cr,'#242424');cr.set_line_width(1.5)
                if applied:
                    for sign in (-1,1):
                        cr.move_to(cx,cy);cr.line_to(cx+sign*6,cy-4);cr.line_to(cx+sign*6,cy+4);cr.close_path();cr.stroke()
                else:
                    cr.move_to(cx-6,cy);cr.line_to(cx+6,cy);cr.move_to(cx,cy-6);cr.line_to(cx,cy+6);cr.stroke()
        if p['clips'] and not moving:
            if audio_moving or layer_dragging or fade_dragging:
                self.add_hit=cached['add_hit']
            end=100+duration*self.scale
            if intersects(end-4,30,120,a.height):
                rgb(cr,colors['border']);cr.set_dash([4,4]);cr.move_to(end,30);cr.line_to(end,a.height);cr.stroke();cr.set_dash([])
                draw_text(cr,'Video ends',end+6,36,colors['muted'],10)
                x=end+12;y=video_y+15;size=44
                rounded(cr,x,y,size,size,9);rgb(cr,colors['surface']);cr.fill_preserve();rgb(cr,colors['border']);cr.set_line_width(1);cr.stroke()
                rgb(cr,colors['text']);cr.set_line_width(2);cr.move_to(x+12,y+22);cr.line_to(x+32,y+22);cr.move_to(x+22,y+12);cr.line_to(x+22,y+32);cr.stroke()
        px=100+self.owner.playhead*self.scale
        rgb(cr,colors['text']);cr.set_line_width(2);cr.move_to(px,27);cr.line_to(px,a.height);cr.stroke()
        cr.move_to(px-5,27);cr.line_to(px+5,27);cr.line_to(px,34);cr.close_path();cr.fill()
        if moving:
            d=self.drag;clip=p['clips'][d['index']]
            x=max(100,d['pointer_x']-d['grab_x']);y=video_y-7+max(-10,min(10,d['pointer_y']-d['y']))
            w=max(12,model.clip_duration(clip)*self.scale-3)
            cr.save();rounded(cr,x+4,y+6,w,video_h);rgb(cr,'#000000',.3);cr.fill()
            cr.push_group();self.paint_clip(cr,clip,d['index'],x,y,w,video_h,True);cr.pop_group_to_source();cr.paint_with_alpha(.9);cr.restore()
        if self.drag and self.drag.get('mode')=='edit' and self.drag.get('edge'):
            gx=self.drag['boundary']+self.drag.get('delta',0)*self.scale
            rgb(cr,colors['accent']);cr.set_line_width(2);cr.move_to(gx,28);cr.line_to(gx,a.height);cr.stroke()

    def item_edge(self,hit,x,y):
        kind,_,left,top,width,height=hit
        if not (left<=x<=left+width and top<=y<=top+height):return None
        if kind not in ('layers','captions') and width<24:return None
        # Even the minimum-width layer needs two edges and a movable middle.
        handle=min(8,width/3)
        if x-left<handle:return 'left'
        if left+width-x<handle:return 'right'
        return None

    def item_at(self,x,y):
        if self._layout is not None and self.hit is self._layout['hit']:
            cached=self._layout
            candidates=[]
            for group in ('captions','layers'):
                raw,starts,max_ends=cached['group_indices'][group]
                for idx in reversed(_range_indices(starts, max_ends, x, x)):
                    hit=raw[idx][5]
                    if hit[2]<=x<=hit[2]+hit[4] and hit[3]<=y<=hit[3]+hit[5]:
                        candidates.append(hit)
            for idx in reversed(_range_indices(cached['audio_starts'], cached['audio_max_ends'], x, x)):
                hit=cached['audio_raw'][idx][7]
                if hit[2]<=x<=hit[2]+hit[4] and hit[3]<=y<=hit[3]+hit[5]:
                    candidates.append(hit)
            for idx in reversed(_range_indices(cached['clip_starts'], cached['clip_max_ends'], x, x)):
                hit=cached['clip_items'][idx]
                if hit[2]<=x<=hit[2]+hit[4] and hit[3]<=y<=hit[3]+hit[5]:
                    candidates.append(hit)
            selected=next((hit for hit in candidates if hit[:2]==self.owner.selected and self.item_edge(hit,x,y)),None)
            if selected:return selected
            return candidates[0] if candidates else None
        hits=list(reversed(self.hit))
        # Keep a selected outgoing edge reachable when clips overlap.
        selected=next((hit for hit in hits if hit[:2]==self.owner.selected and self.item_edge(hit,x,y)),None)
        if selected:return selected
        return next((hit for hit in hits if hit[2]<=x<=hit[2]+hit[4] and hit[3]<=y<=hit[3]+hit[5]),None)

    def dragged_layer(self,item):
        """Use the same timing for the drag preview and committed edit."""
        d=self.drag;edited=dict(item);delta=d['delta']
        if d['edge']=='left':
            low=max(0,item['start']-item.get('in',0)/item.get('speed',1)) if item.get('kind')=='video' else 0
            high=min(item['end']-.04,item['start']+(item['duration']-item.get('in',0)-.001)/item.get('speed',1)) if item.get('kind')=='video' else item['end']-.04
            edited['start']=max(low,min(high,item['start']+delta))
            if item.get('kind')=='video':edited['in']=item.get('in',0)+(edited['start']-item['start'])*item.get('speed',1)
        elif d['edge']=='right':edited['end']=max(item['start']+.04,item['end']+delta)
        else:
            edited['start']=max(0,item['start']+delta);edited['end']=edited['start']+item['end']-item['start']
        if edited.get('kind')=='video':
            span=max(0.0,float(edited['end'])-float(edited['start']))
            limit=max(span,span/float(edited.get('speed',1) or 1))
            for key in ('fade_in','fade_out'):
                if key in edited:edited[key]=min(float(edited[key]),limit)
        return edited

    def paint_clip(self,cr,clip,index,x,y,width,height,selected=False):
        colors=ui_theme.palette(self)
        cr.save();rounded(cr,x,y,width,height);cr.clip()
        pix=self.owner.thumbs.get(clip.get('path'))
        if model.is_card(clip):cr.set_source_rgb(*visuals.graded_rgb(clip));cr.paint()
        elif pix:
            if color_grading.active(clip):
                key=(pix,color_grading.signature(clip))
                if key not in self.saturation_thumbs:
                    if len(self.saturation_thumbs)>=64:self.saturation_thumbs.pop(next(iter(self.saturation_thumbs)))
                    self.saturation_thumbs[key]=visuals.graded_picture(pix,clip)
                pix=self.saturation_thumbs[key]
            factor=height/pix.get_height();pw=pix.get_width()*factor
            left,_,right,_=cr.clip_extents();stride=max(1,int(pw));base=int(x)
            first=max(0,math.floor((left-base-pw)/stride)+1)
            stop=min(int(x+width)+int(pw)+1,math.ceil(right)+1)
            for tx in range(base+first*stride,stop,stride):
                cr.save();cr.translate(tx,y);cr.scale(factor,factor);Gdk.cairo_set_source_pixbuf(cr,pix,0,0);cr.paint();cr.restore()
        else:rgb(cr,'#b5a0d4');cr.paint()
        if model.is_image(clip) and width>=60:
            duration_text=f'{model.clip_duration(clip):.2f} s'
            rounded(cr,x+7,y+6,min(width-14,14+len(duration_text)*6),20,4);rgb(cr,'#21172c',.75);cr.fill()
            draw_text(cr,duration_text,x+13,y+20,'#ffffff',10,True)
        rgb(cr,'#21172c',.70);cr.rectangle(x,y+height-27,width,27);cr.fill()
        draw_text(cr,f'{index+1}  '+('COLOR · ' if color_grading.active(clip) else '')+('FX · ' if audio_effects.active(clip) else '')+model.item_name(clip),x+8,y+height-9,'#ffffff',11,True)
        cr.restore();rounded(cr,x,y,width,height);rgb(cr,colors['accent'] if selected else '#ffffff');cr.set_line_width(3 if selected else 1);cr.stroke()
        if selected and width>=24:
            for edge in (x+3,x+width-5):rgb(cr,'#ffffff');cr.rectangle(edge,y+25,2,27);cr.fill()

    def paint_overlay(self,cr,item,x,y,width,height,selected=False):
        """Draw an overlay video with the same filmstrip as a timeline clip."""
        colors=ui_theme.palette(self)
        cr.save();rounded(cr,x,y,width,height);cr.clip()
        pix=self.owner.thumbs.get(item.get('path'))
        if pix:
            if color_grading.active(item):
                key=(pix,color_grading.signature(item))
                if key not in self.saturation_thumbs:
                    if len(self.saturation_thumbs)>=64:self.saturation_thumbs.pop(next(iter(self.saturation_thumbs)))
                    self.saturation_thumbs[key]=visuals.graded_picture(pix,item)
                pix=self.saturation_thumbs[key]
            factor=height/pix.get_height();pw=pix.get_width()*factor
            left,_,right,_=cr.clip_extents();stride=max(1,int(pw));base=int(x)
            first=max(0,math.floor((left-base-pw)/stride)+1)
            stop=min(int(x+width)+int(pw)+1,math.ceil(right)+1)
            for tx in range(base+first*stride,stop,stride):
                cr.save();cr.translate(tx,y);cr.scale(factor,factor);Gdk.cairo_set_source_pixbuf(cr,pix,0,0);cr.paint();cr.restore()
        else:rgb(cr,'#267aab');cr.paint()
        rgb(cr,'#21172c',.70);cr.rectangle(x,y+height-27,width,27);cr.fill()
        title=('MUTE · ' if item.get('volume',1)==0 else '')+('COLOR · ' if color_grading.active(item) else '')+('FX · ' if audio_effects.active(item) else '')+Path(item.get('path','')).name
        draw_text(cr,title,x+8,y+height-9,'#ffffff',11,True)
        cr.restore();rounded(cr,x,y,width,height);rgb(cr,colors['accent'] if selected else '#ffffff');cr.set_line_width(3 if selected else 1);cr.stroke()
        if selected and width>=24:
            for edge in (x+3,x+width-5):rgb(cr,'#ffffff');cr.rectangle(edge,y+height/2-13,2,27);cr.fill()

    def reorder_target(self,x):
        d=self.drag
        return sum(x>100+(row['start']+row['duration']/2)*self.scale for i,row in enumerate(model.timeline(self.owner.project)) if i!=d['index'])

    def new_audio_row_y(self):
        return max(y+h+12 for _,_,_,y,h in track_layout.rows(self.owner.project))

    def audio_drag_start(self,d):
        if abs(d['delta'])<1e-9:return d['start']
        return max(0,min(max(0,model.project_duration(self.owner.project)-.04),d['start']+d['delta']))

    def audio_drop_target(self,y):
        for key,kind,_,top,height in track_layout.rows(self.owner.project):
            if kind=='audio' and top-6<=y<=top+height+6:return key[6:],top
        top=self.new_audio_row_y()
        if top-6<=y<=top+48:return self.drag['new_lane_id'],top
        return None,None

    def update_audio_drop(self):
        d=self.drag;lane,y=self.audio_drop_target(d['pointer_y'])
        item=self.owner.project['audio'][d['index']]
        d.update(lane_id=lane,drop_y=y,drop_valid=lane is not None and track_layout.audio_fits(self.owner.project,item,self.audio_drag_start(d),lane))

    def stop_drag_scroll(self):
        if self.drag_scroll_timer:GLib.source_remove(self.drag_scroll_timer);self.drag_scroll_timer=0

    def drag_scroll(self):
        if not self.drag or not self.drag.get('active'):
            self.drag_scroll_timer=0;return False
        d=self.drag;adjustment=self.owner.timeline_scroll.get_hadjustment();old=adjustment.get_value()
        viewport_x=d['pointer_x']-old;page=adjustment.get_page_size()
        step=-18 if viewport_x<40 else 18 if viewport_x>page-40 else 0
        adjustment.set_value(max(0,min(adjustment.get_upper()-page,old+step)))
        change=adjustment.get_value()-old
        if change:
            d['pointer_x']+=change;d['delta']=self.drag_delta(d['pointer_x'])
            if d['kind']=='clips' and not d['edge']:d['target']=self.reorder_target(d['pointer_x'])
            if d['kind']=='audio' and not d['edge']:self.update_audio_drop()
            self.queue_draw()
        if d['kind']=='audio' and not d['edge']:
            vertical=self.owner.timeline_scroll.get_vadjustment();old_y=vertical.get_value();page_y=vertical.get_page_size()
            viewport_y=d['pointer_y']-old_y
            step_y=-12 if viewport_y<40 else 12 if viewport_y>page_y-25 else 0
            vertical.set_value(max(0,min(vertical.get_upper()-page_y,old_y+step_y)))
            if vertical.get_value()!=old_y:
                d['pointer_y']+=vertical.get_value()-old_y;self.update_audio_drop();self.queue_draw()
        return True

    def query_tooltip(self,widget,x,y,keyboard,tooltip):
        if self.add_hit:
            ax,ay,width,height=self.add_hit
            if ax<=x<=ax+width and ay<=y<=ay+height:tooltip.set_text('Add videos or images');return True
        for index,cx,cy,r in self.join_hits:
            if abs(x-cx)<=r and abs(y-cy)<=r:
                effect=self.owner.project['clips'][index]['transition']
                tooltip.set_text('Add transition' if effect=='none' else 'Change transition · '+transitions.get_spec(effect)['label']);return True
        for index,edge,cx,cy,r in self.fade_hits:
            if abs(x-cx)<=r and abs(y-cy)<=r:
                tooltip.set_text('Drag to adjust audio fade '+edge);return True
        hit=self.item_at(x,y)
        if hit and hit[0] in ('layers','captions'):
            edge=self.item_edge(hit,x,y)
            tooltip.set_text('Drag to change when this layer '+('starts' if edge=='left' else 'ends') if edge else 'Drag to move this layer; drag its edges to change its duration')
            return True
        if y>=27 and abs(x-(100+self.owner.playhead*self.scale))<=6:
            tooltip.set_text('Drag the playhead to preview a time');return True
        return False

    def scroll(self,widget,event):
        if not event.state&Gdk.ModifierType.CONTROL_MASK:return False
        if event.direction==Gdk.ScrollDirection.SMOOTH:
            _,_,delta=event.get_scroll_deltas()
        else:delta=-1 if event.direction==Gdk.ScrollDirection.UP else 1
        if not delta:return True
        adjustment=self.owner.timeline_scroll.get_hadjustment();old_scale=self.scale
        viewport_x=event.x-adjustment.get_value();time=(event.x-100)/old_scale
        self.owner.zoom_control.set_value(max(6,min(140,old_scale*(1.2**(-delta)))))
        new_value=100+time*self.scale-viewport_x
        def anchor():
            adjustment.set_value(max(0,min(adjustment.get_upper()-adjustment.get_page_size(),new_value)))
            return False
        GLib.idle_add(anchor);return True

    def press(self, w, event):
        if self.owner.busy:return
        self.grab_focus()
        if event.button==3:
            for kind,index,x,y,width,height in reversed(self.hit):
                if x<=event.x<=x+width and y<=event.y<=y+height:
                    self.owner.context_menu(kind,index,event);return True
            return
        if event.button!=1:return
        if self.add_hit:
            x,y,width,height=self.add_hit
            if x<=event.x<=x+width and y<=event.y<=y+height:self.owner.import_dialog('clips');return True
        for index,cx,cy,r in self.join_hits:
            if abs(event.x-cx)<=r and abs(event.y-cy)<=r:
                rect=Gdk.Rectangle();rect.x=int(cx-r);rect.y=int(cy-r);rect.width=rect.height=2*r
                self.owner.show_transition(index,rect);return True
        for index,edge,cx,cy,r in self.fade_hits:
            if abs(event.x-cx)<=r and abs(event.y-cy)<=r:
                self.owner.select('audio',index,seek=False,reveal=False)
                self.drag={'mode':'fade','index':index,'edge':edge,'x':event.x,
                           'value':self.owner.project['audio'][index].get('fade_'+edge,0)}
                return True
        hit=self.item_at(event.x,event.y)
        edge=self.item_edge(hit,event.x,event.y) if hit else None
        if event.y<34 or (event.y>=27 and abs(event.x-(100+self.owner.playhead*self.scale))<=6 and not edge):
            self.drag={'mode':'seek'}
            self.owner.begin_scrub()
            self.owner.seek(max(0,(event.x-100)/self.scale));return True
        if hit:
            kind,i,x,y,width,height=hit
            state=getattr(event,'state',0)
            self.owner.select_modified(kind,i,state,reveal=False,seek=kind not in ('clips','audio'))
            if state&(Gdk.ModifierType.SHIFT_MASK|Gdk.ModifierType.CONTROL_MASK):return True
            # Media selection must not seek to the item's beginning. Use the
            # same timeline coordinates as the ruler, including while scrolled.
            if kind in ('clips','audio') and not edge:
                self.owner.seek(max(0,(event.x-100)/self.scale))
            boundary=x if edge=='left' else x+width+(3 if kind=='clips' else 0)
            if edge=='right' and kind in ('layers','captions'):
                boundary=100+self.owner.project[kind][i]['end']*self.scale
            self.drag={'mode':'edit','kind':kind,'index':i,'x':event.x,'y':event.y,'edge':edge,
                       'grab_x':event.x-x,'grab_y':event.y-y,'pointer_x':event.x,'pointer_y':event.y,'target':i,'active':False,
                       'new_lane_id':uuid.uuid4().hex,'boundary':boundary,
                       'start':self.owner.project[kind][i].get('start',0),'delta':0}
            if kind=='audio' and not edge:self.update_audio_drop()
            return True

    def motion(self,w,event):
        if self.drag:
            if self.drag['mode']=='seek':
                self.owner.seek(max(0,(event.x-100)/self.scale));return True
            if self.drag['mode']=='fade':
                value=self.fade_value(event.x);self.drag['preview']=value;self.queue_draw()
                self.owner.set_status(f'Audio fade {self.drag["edge"]}: {value:.2f} s');return True
            self.drag['delta']=self.drag_delta(event.x)
            self.drag.update(pointer_x=event.x,pointer_y=event.y)
            if abs(event.x-self.drag['x'])>=4 or (self.drag['kind']=='audio' and not self.drag['edge'] and abs(event.y-self.drag['y'])>=4):self.drag['active']=True
            if self.drag['kind']=='clips' and not self.drag['edge']:self.drag['target']=self.reorder_target(event.x)
            if self.drag['kind']=='audio' and not self.drag['edge']:self.update_audio_drop()
            if self.drag['active'] and not self.drag_scroll_timer:self.drag_scroll_timer=GLib.timeout_add(50,self.drag_scroll)
            self.get_window().set_cursor(Gdk.Cursor.new_from_name(self.get_display(),'ew-resize' if self.drag['edge'] else 'grabbing'))
            self.queue_draw()
        elif self.get_window():
            hovered=None
            if self._layout is not None and self.join_hits is self._layout['join_hits']:
                j_xs=self._layout['join_xs']
                j_lo=bisect.bisect_left(j_xs, event.x - 16)
                j_hi=bisect.bisect_right(j_xs, event.x + 16)
                for idx in range(j_lo, j_hi):
                    index,cx,cy,r=self.join_hits[idx]
                    if abs(event.x-cx)<=r and abs(event.y-cy)<=r:
                        hovered=index;break
            else:
                hovered=next((index for index,cx,cy,r in self.join_hits if abs(event.x-cx)<=r and abs(event.y-cy)<=r),None)
            self.set_hover_join(hovered)
            near=event.y>=27 and abs(event.x-(100+self.owner.playhead*self.scale))<=6
            hit=self.item_at(event.x,event.y);edge=self.item_edge(hit,event.x,event.y) if hit else None
            name='pointer' if hovered is not None else 'ew-resize' if edge or near else 'grab' if hit and hit[0] in ('layers','captions') else None
            self.get_window().set_cursor(Gdk.Cursor.new_from_name(self.get_display(),name) if name else None)

    def fade_value(self,x):
        d=self.drag;item=self.owner.project['audio'][d['index']]
        sign=1 if d['edge']=='in' else -1
        cached=self._ensure_layout()
        audible=max(0,min(model.clip_duration(item),cached['duration']-item['start']))
        return max(0,min(audible,d['value']+sign*(x-d['x'])/self.scale))

    def drag_delta(self,x):
        d=self.drag
        if d['kind']=='audio' and not d['edge'] and abs(x-d['x'])<3:return 0
        delta=(x-d['x'])/self.scale
        if d['edge']:at=(d['boundary']-100)/self.scale
        elif d['kind'] in ('audio','layers','captions'):at=d['start']
        else:return delta
        value=at+delta
        if self.owner.snap_check.get_active():
            cached=self._ensure_layout()
            window=8.0/self.scale+1e-6
            times=cached['snap_times'];marks_all=cached['snap_marks']
            lo=bisect.bisect_left(times, value-window)
            hi=bisect.bisect_right(times, value+window)
            candidates=[m for m in (0,self.owner.playhead) if abs(m-at)>1e-6 and abs(m-value)<=window]
            for idx in range(lo, hi):
                mark,kind,index=marks_all[idx]
                if kind==d['kind'] and index==d['index']:continue
                if abs(mark-at)>1e-6:candidates.append(mark)
            if candidates:
                nearest=min(candidates,key=lambda m:abs(m-value))
                if abs(nearest-value)*self.scale<=8:
                    value=nearest
                    # Keep exact soundtrack joins and layer endpoints even
                    # when the target time falls between video frames.
                    if d['kind'] in ('audio','layers','captions'):return value-at
        return round(value*self.owner.project['fps'])/self.owner.project['fps']-at

    def release(self,w,event):
        self.stop_drag_scroll()
        if self.get_window():self.get_window().set_cursor(None)
        if not self.drag:return
        d=self.drag
        if d['mode']=='seek':
            self.drag=None
            self.owner.end_scrub(max(0,(event.x-100)/self.scale));return True
        if d['mode']=='fade':
            value=self.fade_value(event.x);self.drag=None
            self.owner.checkpoint();self.owner.project['audio'][d['index']]['fade_'+d['edge']]=round(value,2)
            self.owner.changed();return True
        release_x=event.x
        if d['kind']=='clips' and not d['edge']:d['target']=self.reorder_target(release_x)
        delta=self.drag_delta(release_x)
        d['delta']=delta
        if d['kind']=='audio' and not d['edge']:
            d.update(delta=delta,pointer_y=getattr(event,'y',d['pointer_y']));self.update_audio_drop()
        edited=self.dragged_layer(self.owner.project[d['kind']][d['index']]) if d['kind'] in ('layers','captions') else None
        self.drag=None;self.queue_draw()
        if abs(event.x-d['x'])<3 and not (d['kind']=='audio' and not d['edge'] and abs(d['pointer_y']-d['y'])>=3):return
        kind,i=d['kind'],d['index']
        if kind in ('layers','captions'):
            candidate=copy.deepcopy(self.owner.project);candidate[kind][i]=edited
            if candidate==self.owner.project:return True
            try:model.validate_project(candidate,check_files=False)
            except ValueError as e:self.owner.set_status(str(e));return True
            self.owner.checkpoint();self.owner.project=candidate;self.owner.changed();return True
        if d['edge']:
            try:project=model.trim_item(self.owner.project,kind,i,d['edge'],delta)
            except ValueError as e:self.owner.set_status(str(e));return
            if project==self.owner.project:return
            self.owner.checkpoint();self.owner.project=project
        elif kind=='audio':
            if not d['drop_valid']:
                self.owner.set_status('Choose an audio lane with enough space, or drop into the new-lane area. Overlapping sounds need separate lanes.');return True
            try:project=workflow.with_audio_placement(self.owner.project,i,self.audio_drag_start(d),d['lane_id'])
            except ValueError as error:self.owner.set_status(str(error));return True
            if project==self.owner.project:return True
            self.owner.checkpoint();self.owner.project=project
        else:
            target=d['target']
            if target==i:return True
            self.owner.checkpoint()
            clips=self.owner.project['clips'];clip=clips.pop(i);clips.insert(target,clip);self.owner.selected=(kind,target)
        self.owner.changed()
        if kind=='audio' and not d['edge']:
            self.owner.reveal_timeline_selection(horizontal=False);self.owner.set_status('Audio placed in the lane. Its trim, volume, fades and voice effects are preserved.')

class ClipCanvasWindow(Gtk.Window):
    def __init__(self,recovery_dir=None,preferences_dir=None):
        super().__init__(title='ClipCanvas')
        if os.name != 'nt':
            self.set_wmclass('clipcanvas','ClipCanvas')
        icon_path = platform_compat.app_icon_path()
        if icon_path is not None:
            try:
                self.set_icon_from_file(str(icon_path))
            except Exception:
                pass
        self.set_default_size(1380,900);self.set_position(Gtk.WindowPosition.CENTER)
        self.get_style_context().add_class('clipcanvas')
        self.project=model.new_project();self.project_path=None;self.saved=json.dumps(self.project,sort_keys=True)
        self.selected=None;self.selection=set();self.history=[];self.future=[];self.thumbs={};self.waves={};self.playhead=0.;self.preview_key=None
        self.preferences=Preferences(preferences_dir or (Path(recovery_dir)/'preferences' if recovery_dir else None))
        self._auto_proxy=bool(self.preferences.get('auto_proxy',True))
        saved_quality=self.preferences.get('preview_quality',None)
        self._initial_preview_quality=str(saved_quality) if str(saved_quality) in ('auto','0','1280','640') else 'auto'
        self._proxy_snapshot=None;self._proxy_ui_generation=-1;self._asset_badges={}
        self.proxy_manager=preview_cache.ProxyManager(on_change=self._on_proxy_change,enabled=self._auto_proxy)
        self.workspace_mode = 'standard'
        self._expanded_view = None
        self._workspace_restore_id = 0
        self.media_metadata={};self.mute_volumes={}
        self._wave_pending=set();self._asset_cancel=threading.Event()
        self.temp=Path(tempfile.mkdtemp(prefix='clipcanvas-'));self.pool=ThreadPoolExecutor(max_workers=2)
        self.frame_pool=ThreadPoolExecutor(max_workers=1)
        from .scrubber import ScrubSession
        self.scrub_session=ScrubSession()
        self.scrub_session.auto_proxy=self._auto_proxy
        self._drag_scrubbing=False;self._scrub_settling=False;self._scrub_resume=False;self._position_target=None
        self._drag_frame_busy=False;self._drag_frame_cancel=None;self._drag_frame_pending=None;self._drag_frame_serial=0
        self.closed=False;self.busy=False;self.cancel_event=None;self.name_lock=False
        self.recovery=storage.Recovery(recovery_dir);self.autosave_timer=0;self.scrub_timer=0;self.scrub_serial=0;self.scrub_active=False
        self.connect('delete-event',self.close_request)
        self.connect('key-press-event',self.keypress)
        self.root=box(spacing=0);self.add(self.root)
        self.make_header()
        self.stack=Gtk.Stack();self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.connect('notify::visible-child-name',
                           lambda stack, _: self.workspace_entry.set_sensitive(stack.get_visible_child_name() == 'editor'))
        self.root.pack_start(self.stack,True,True,0)
        self.make_welcome();self.make_editor()
        self.status=label('Ready. Your original files stay untouched.','dim-label');self.status.get_style_context().add_class('status')
        self.status.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.root.pack_start(self.status,False,False,0)
        self.stack.set_visible_child_name('welcome')
        self.drag_dest_set(Gtk.DestDefaults.ALL,[Gtk.TargetEntry.new('text/uri-list',0,0)],Gdk.DragAction.COPY)
        self.connect('drag-data-received',self.drop_files)
        self.show_all();self.properties_popover.hide();self.update_title()
        self.autosave_timer=GLib.timeout_add_seconds(30,self.autosave)
        if self.recovery.available():self.set_status('An unsaved project is available in Project → Recover unsaved project.')

    def make_header(self):
        self.header=Gtk.HeaderBar();self.header.set_show_close_button(True)
        self.header.set_title('ClipCanvas');self.set_titlebar(self.header)
        files=box(Gtk.Orientation.HORIZONTAL,0);files.get_style_context().add_class('linked')
        for icon,title,callback in [('document-new-symbolic','New project',self.new),
                                    ('document-open-symbolic','Open project',self.open_project),
                                    ('document-save-symbolic','Save project',self.save)]:
            files.pack_start(ui_theme.icon_button(icon,callback,title,label=title if title!='New project' else None),False,False,0)
        self.header.pack_start(files)
        self.name=Gtk.Entry();self.name.set_text(self.project['name']);self.name.set_max_length(100)
        self.name.set_width_chars(24);self.name.set_tooltip_text('Project name')
        self.name.get_style_context().add_class('project-name')
        self.name.connect('changed',self.name_changed);self.header.set_custom_title(self.name)
        menu=Gtk.Menu()
        for title,callback in [('New project',self.new),('Open project…',self.open_project),('Save project',self.save),
                               ('Save project as…',self.save_as),('Save portable copy…',self.collect_media),('Relink missing media…',self.relink_media),
                               ('Recover unsaved project…',self.recover_project),
                               ('Render smooth preview…',self.render_preview),('Help',self.help)]:
            entry=Gtk.MenuItem(label=title);entry.connect('activate',lambda _,fn=callback:fn());menu.append(entry)
        self.workspace_entry = Gtk.MenuItem(label='Workspace')
        self.workspace_entry.set_sensitive(False)
        workspace_menu = Gtk.Menu()
        self.workspace_entry.set_submenu(workspace_menu)
        menu.append(self.workspace_entry)
        self.workspace_items = {}
        group = None
        for mode, title in (('standard', 'Standard'), ('portrait', 'Portrait')):
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, title)
            item.connect('toggled', self.workspace_selected, mode)
            workspace_menu.append(item)
            self.workspace_items[mode] = item
            group = item
        menu.append(Gtk.SeparatorMenuItem())
        self.auto_proxy_item = Gtk.CheckMenuItem(label='Auto-optimize 4K & 60 fps media (CPU fallback)')
        self.auto_proxy_item.set_active(self._auto_proxy)
        self.auto_proxy_item.connect('toggled', self.toggle_auto_proxy)
        menu.append(self.auto_proxy_item)
        self.manage_proxy_cache_item = Gtk.MenuItem(label='Manage preview cache…')
        self.manage_proxy_cache_item.connect('activate', lambda _: self.manage_proxy_cache())
        menu.append(self.manage_proxy_cache_item)
        menu.show_all();project_menu=Gtk.MenuButton();project_menu.set_image(ui_theme.icon('open-menu-symbolic'))
        project_menu.set_tooltip_text('Project menu');project_menu.set_popup(menu)
        self.header.pack_end(project_menu)
        self.export_button=ui_theme.icon_button('document-send-symbolic',self.export,'Export finished video',label='Export',style='suggested-action')
        self.header.pack_end(self.export_button)
        self.preview_button=ui_theme.icon_button('media-playback-start-symbolic',self.preview,'Play your video immediately',label='Preview')
        self.header.pack_end(self.preview_button)
        self.proxy_pill=Gtk.MenuButton()
        self.proxy_pill.get_style_context().add_class('proxy-pill')
        self.proxy_pill.set_no_show_all(True)
        self.proxy_pill_label=label('Optimizing media…','small')
        self.proxy_pill.add(self.proxy_pill_label)
        self.proxy_pill.set_tooltip_text('Background editing proxies for smooth 4K and 60 fps playback. Exports always use originals.')
        self.proxy_popover=Gtk.Popover.new(self.proxy_pill)
        self.proxy_popover.set_position(Gtk.PositionType.BOTTOM)
        pop=box(spacing=8,margin=12);pop.set_size_request(300,-1)
        self.proxy_popover_title=label('Optimizing media for smooth preview','section')
        pop.pack_start(self.proxy_popover_title,False,False,0)
        self.proxy_popover_detail=label('Idle','muted');self.proxy_popover_detail.set_line_wrap(True);self.proxy_popover_detail.set_max_width_chars(38)
        pop.pack_start(self.proxy_popover_detail,False,False,0)
        self.proxy_progress_bar=Gtk.ProgressBar();self.proxy_progress_bar.set_show_text(True)
        pop.pack_start(self.proxy_progress_bar,False,False,0)
        self.proxy_cache_label=label('Cache: 0 MB','small');self.proxy_cache_label.get_style_context().add_class('muted')
        pop.pack_start(self.proxy_cache_label,False,False,0)
        actions=box(Gtk.Orientation.HORIZONTAL,6)
        self.proxy_pause_button=button('Pause',self.toggle_proxy_pause)
        self.proxy_prioritize_button=button('Prioritize timeline',self.prioritize_proxies)
        self.proxy_clear_button=button('Clear cache',self.clear_proxy_cache)
        for item in (self.proxy_pause_button,self.proxy_prioritize_button,self.proxy_clear_button):
            actions.pack_start(item,True,True,0)
        pop.pack_start(actions,False,False,2)
        pop.pack_start(label('Audio and exports always use your original files.','small'),False,False,0)
        pop.show_all();self.proxy_popover.add(pop)
        self.proxy_pill.set_popover(self.proxy_popover)
        self.proxy_pill.hide()
        self.header.pack_end(self.proxy_pill)

    def make_welcome(self):
        outer=box(margin=40);outer.set_valign(Gtk.Align.CENTER)
        outer.pack_start(label('Create something worth watching.','hero',.5),False,False,0)
        outer.pack_start(label('Choose a canvas. Add your clips. Make it yours.','muted',.5),False,False,6)
        cards=box(Gtk.Orientation.HORIZONTAL,16);cards.set_halign(Gtk.Align.CENTER)
        for title,description,width,height in FORMATS[:3]:
            b=Gtk.Button();b.get_style_context().add_class('card');b.set_size_request(260,265)
            content=box(spacing=8);content.pack_start(FormatArt(width,height),True,True,0)
            content.pack_start(label(title,'section',.5),False,False,0)
            content.pack_start(label(description,'muted',.5),False,False,0)
            content.pack_start(label(f'{width} × {height} px','small',.5),False,False,0)
            b.add(content);b.connect('clicked',lambda _,w=width,h=height:self.start_project(w,h));cards.pack_start(b,False,False,0)
        outer.pack_start(cards,False,False,26)
        open_b=button('Open an existing project',self.open_project);open_b.set_halign(Gtk.Align.CENTER);outer.pack_start(open_b,False,False,10)
        self.stack.add_named(outer,'welcome')

    def make_editor(self):
        self.editor=box(spacing=0)
        self.workspace=Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        self.editor.pack_start(self.workspace,True,True,0)
        self.body=Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.portrait_split = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.portrait_split.set_no_show_all(True)
        self.editor.pack_start(self.portrait_split, True, True, 0)
        self.portrait_left = box(spacing=0)
        self.portrait_body = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        self.portrait_left.pack_end(self.portrait_body, True, True, 0)
        self.portrait_library = box(spacing=0)
        self.portrait_library.set_size_request(-1, 160)
        self.portrait_body.pack1(self.portrait_library, True, False)
        self.portrait_split.pack1(self.portrait_left, True, False)
        self.portrait_split.connect_after('size-allocate', self.size_portrait_workspace)
        self._workspace_positions = {self.workspace: 600, self.body: 280}
        library=box(spacing=0);self.library=library;library.set_size_request(260,-1);library.get_style_context().add_class('library')
        self.layer_tools=LayerTools(self)
        self.media_stack=Gtk.Stack();self.media_stack.set_hhomogeneous(False);self.media_stack.set_vhomogeneous(False)
        self.library_header=box(Gtk.Orientation.HORIZONTAL,8)
        self.library_header.get_style_context().add_class('library-header')
        self.library_switcher=Gtk.StackSwitcher();self.library_switcher.set_stack(self.media_stack)
        self.library_switcher.set_halign(Gtk.Align.CENTER)
        self.library_header.pack_start(self.library_switcher,True,True,0)
        self.library_count_label=label('','dim-label',xalign=1)
        self.library_count_label.get_style_context().add_class('small')
        self.library_count_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.library_count_label.set_no_show_all(True);self.library_count_label.hide()
        self.library_header.pack_end(self.library_count_label,True,True,0)
        self.media_stack.connect('notify::visible-child-name',lambda *_:self.update_library_summary())
        library.pack_start(self.library_header,False,False,0)
        media_page=box(spacing=0)
        self.media_controls=box(Gtk.Orientation.VERTICAL,8)
        self.media_controls.get_style_context().add_class('media-toolbar')
        self.media_heading=label('Your media','section')
        self.media_controls.pack_start(self.media_heading,False,False,0)
        self.media_imports=Gtk.FlowBox();self.media_imports.set_selection_mode(Gtk.SelectionMode.NONE)
        self.media_imports.set_homogeneous(True);self.media_imports.set_min_children_per_line(1);self.media_imports.set_max_children_per_line(4)
        self.media_imports.set_row_spacing(6);self.media_imports.set_column_spacing(6)
        self.media_imports.get_style_context().add_class('media-imports')
        for control in (
            ui_theme.icon_button('document-open-symbolic',lambda:self.import_dialog('clips'),'Add videos',label='Add videos',style='suggested-action'),
            ui_theme.icon_button('image-x-generic-symbolic',lambda:self.import_dialog('image'),'Add photos as scenes with optional slow zoom',label='Add images'),
            ui_theme.icon_button('audio-x-generic-symbolic',lambda:self.import_dialog('audio'),'Add WAV, MP3, FLAC and other soundtracks',label='Add audio')):
            self.media_imports.add(control);control.get_parent().set_can_focus(False)
        self.media_controls.pack_start(self.media_imports,False,False,0)
        self.media_filter_row=box(Gtk.Orientation.HORIZONTAL,6)
        self.media_search=Gtk.SearchEntry();self.media_search.set_placeholder_text('Search your media')
        self.media_search.set_width_chars(10)
        self.media_search.connect('search-changed',lambda _:self.refresh_assets())
        from .download_ui import show_download
        self.download_button=ui_theme.icon_button('folder-download-symbolic',lambda:show_download(self),
            'Download video or audio from a URL',label='Download media',style='download-media')
        self.media_imports.add(self.download_button)
        self.download_button.get_parent().set_can_focus(False)
        self.media_imports.connect('size-allocate', self.fit_media_buttons)
        self.media_filter_row.pack_start(self.media_search,True,True,0)
        self.media_tabs=Gtk.ComboBoxText()
        for key,title in [('all','All media'),('clips','Videos'),('audio','Audio'),('image','Images')]:self.media_tabs.append(key,title)
        self.media_tabs.set_active_id('all')
        self.media_tabs.connect('changed',lambda _:self.refresh_assets())
        self.media_filter_row.pack_start(self.media_tabs,False,False,0)
        self.media_controls.pack_start(self.media_filter_row,True,True,0)
        self.media_hint=label('Click a thumbnail to add it to the timeline','dim-label');self.media_hint.set_line_wrap(True)
        self.media_controls.pack_start(self.media_hint,False,False,0)
        media_page.pack_start(self.media_controls,False,False,0)
        self.assets=Gtk.FlowBox();self.assets.set_selection_mode(Gtk.SelectionMode.NONE)
        self.assets.set_homogeneous(True);self.assets.set_min_children_per_line(1);self.assets.set_max_children_per_line(20)
        self.assets.set_row_spacing(10);self.assets.set_column_spacing(10);self.assets.set_valign(Gtk.Align.START)
        for side,amount in (('top',10),('bottom',12),('start',12),('end',12)):getattr(self.assets,'set_margin_'+side)(amount)
        self.assets.get_accessible().set_name('Media thumbnails')
        media_page.pack_start(scrolled(self.assets),True,True,0)
        self.media_stack.add_titled(media_page,'Media','Media')
        self.media_stack.add_titled(self.layer_tools.layers_panel,'Layers','Layers')
        self.media_stack.add_titled(self.layer_tools.captions_panel,'Captions','Captions')
        library.pack_start(self.media_stack,True,True,0)
        self.body.pack1(library,False,False)
        self.standard_center = box(spacing=0)
        self.edit_tools = box(spacing=0)
        self.standard_center.pack_start(self.edit_tools, False, False, 0)
        self.canvas_toolbar=box(Gtk.Orientation.HORIZONTAL,8)
        self.canvas_toolbar.get_style_context().add_class('editor-toolbar')
        self.canvas_toolbar.pack_start(ui_theme.icon_button('folder-symbolic',self.toggle_library,'Show or hide your media'),False,False,0)
        self.canvas_toolbar.pack_start(label('Canvas','dim-label'),False,False,0)
        self.format_combo=Gtk.ComboBoxText()
        # Allow the selected format to elide on small windows while showing
        # full format names when the combo is opened.
        self.format_combo.set_popup_fixed_width(False)
        for cell in self.format_combo.get_cells():
            cell.set_property('ellipsize', Pango.EllipsizeMode.END)
            cell.set_property('width-chars', 12)
        for title,desc,w,h in FORMATS:
            divisor=math.gcd(w,h)
            ratio=f'{w//divisor}:{h//divisor}'
            self.format_combo.append(f'{w}x{h}',f'{ratio} · {title} · {w} × {h}')
        self.format_combo.set_active(0);self.format_combo.connect('changed',self.format_changed)
        self.canvas_toolbar.pack_start(self.format_combo,False,False,0)
        self.edit_tools.pack_start(self.canvas_toolbar,False,False,0)
        self.context_toolbar=box(Gtk.Orientation.HORIZONTAL,8)
        self.context_toolbar.get_style_context().add_class('context-toolbar')
        self.context_title=label('Select a clip to edit','dim-label');self.context_title.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self.context_title.set_max_width_chars(28);self.context_toolbar.pack_start(self.context_title,True,True,0)
        self.edit_button=ui_theme.icon_button('document-properties-symbolic',lambda:self.open_properties('Timing'),'Timing, image duration and motion, or playback speed',label='Edit')
        self.picture_button=ui_theme.icon_button('image-x-generic-symbolic',lambda:self.open_properties('Picture'),'Crop, zoom, saturation, rotate, flip and picture fades',label='Picture')
        self.color_button=ui_theme.icon_button('applications-graphics-symbolic',self.edit_color_grading,'Grade clip color with before/after preview',label='Color')
        self.sound_button=ui_theme.icon_button('audio-volume-high-symbolic',lambda:self.open_properties('Audio' if 'Audio' in self.property_pages else 'Sound'),'Volume and audio fade in/out',label='Audio')
        self.context_actions=box(Gtk.Orientation.HORIZONTAL,4)
        for item in (self.edit_button,self.picture_button,self.color_button,self.sound_button):self.context_actions.pack_start(item,False,False,0)
        self.context_toolbar.pack_start(self.context_actions,False,False,0)
        self.edit_tools.pack_start(self.context_toolbar,False,False,0)
        self.canvas=VideoCanvas();self.canvas.set_size_request(320,200)
        self.crop_tools=CropTools(self)
        self.crop_done_button=button('Done cropping',lambda:self.crop_tools.finish(),tooltip='Finish positioning the clip · Enter')
        self.crop_done_button.set_no_show_all(True);self.crop_done_button.hide()
        self.context_toolbar.pack_start(self.crop_done_button,False,False,0)
        self.canvas.on_position=self.on_position;self.canvas.on_error=self.playback_error
        self.canvas.on_end=lambda:self.update_play_button(False)
        self.canvas.on_loading=self.playback_loading
        self.canvas.on_overlay_draw=self.draw_layers
        self.canvas.manage_proxies=True
        self.canvas.auto_proxy=self._auto_proxy
        self.canvas.preview_edge=preview_cache.normalize_quality(self._initial_preview_quality)
        self.view_lock=False
        self.preview_zoom_combo=Gtk.ComboBoxText()
        for factor,title in [('1','Fit'),('.25','25%'),('.5','50%'),('.75','75%'),('1.25','125%'),('1.5','150%'),('2','200%'),('3','300%'),('4','400%')]:
            self.preview_zoom_combo.append(factor,title)
        self.preview_zoom_combo.set_active_id('1')
        self.preview_zoom_combo.set_tooltip_text('View magnification relative to Fit. Scroll to move vertically when zoomed; Shift+scroll moves horizontally. Ctrl+scroll zooms; Shift+drag also pans. Use Picture → Crop and zoom to change the exported framing.')
        self.preview_zoom_combo.connect('changed',self.preview_zoom_changed)
        self.canvas.on_view_changed=self.preview_view_changed
        self.view_controls=box(Gtk.Orientation.HORIZONTAL,0);self.view_controls.get_style_context().add_class('linked')
        self.preview_zoom_out=ui_theme.icon_button('zoom-out-symbolic',lambda:self.canvas.zoom_step(-1),'Zoom preview out')
        self.preview_zoom_in=ui_theme.icon_button('zoom-in-symbolic',lambda:self.canvas.zoom_step(1),'Zoom preview in')
        self.expand_preview_button = ui_theme.icon_button('view-fullscreen-symbolic', self.toggle_expanded_preview, 'Expand preview')
        for control in (self.preview_zoom_out,self.preview_zoom_combo,self.preview_zoom_in,self.expand_preview_button):
            self.view_controls.pack_start(control,False,False,0)
        self.canvas_toolbar.pack_end(self.view_controls,False,False,0)
        self.preview_quality=Gtk.ComboBoxText()
        for edge,title in [('auto','Auto (GPU)'),('0','Full resolution'),('1280','HD preview'),('640','Fast preview')]:
            self.preview_quality.append(edge,title)
        self.preview_quality.set_active_id(self._initial_preview_quality)
        self.preview_quality.set_tooltip_text('Auto plays original files directly on the GPU in realtime without proxies (automatically falling back to CPU preview for specialty filters). Full uses original footage at the project canvas. HD (1280) and Fast (640) lower preview resolution for slower systems. Audio and final export always use originals.')
        self.preview_quality.connect('changed',self.preview_quality_changed)
        self.canvas_toolbar.pack_end(self.preview_quality,False,False,0)
        self.canvas.add_events(Gdk.EventMask.BUTTON_PRESS_MASK|Gdk.EventMask.BUTTON_RELEASE_MASK|Gdk.EventMask.POINTER_MOTION_MASK)
        self.canvas.connect('button-press-event',lambda _,event:self.canvas_press(event))
        self.canvas.connect('motion-notify-event',lambda _,event:self.crop_tools.motion(event) or self.layer_tools.canvas_motion(event))
        self.canvas.connect('button-release-event',lambda _,event:self.crop_tools.release(event) or self.layer_tools.canvas_release(event))
        self.canvas.set_tooltip_text('Left-click the picture to crop and position it. Drag a corner to zoom. Enter finishes; Escape cancels the current drag.')
        self.viewer = box(spacing=0)
        self.viewer_toolbar = box(Gtk.Orientation.HORIZONTAL, spacing=6)
        self.viewer_toolbar.get_style_context().add_class('viewer-bar')
        self.viewer_toolbar.set_no_show_all(True)
        self.viewer_aspect_badge = label('9:16', 'aspect-pill')
        self.viewer_aspect_badge.show()
        self.viewer_toolbar.pack_start(self.viewer_aspect_badge, False, False, 0)
        self.viewer.pack_start(self.viewer_toolbar, False, False, 0)
        self.viewer.pack_start(self.canvas,True,True,0)
        self.playback_bar = box(Gtk.Orientation.HORIZONTAL, 0)
        self.playback_bar.get_style_context().add_class('viewer-transport')
        self.playback=box(Gtk.Orientation.HORIZONTAL,8);self.playback.set_halign(Gtk.Align.CENTER)
        self.play_button=ui_theme.icon_button('media-playback-start-symbolic',self.toggle_play,'Play / pause · Space',label='Play',style='suggested-action')
        self.play_button.set_size_request(112,52)
        self.play_button.get_style_context().add_class('preview-play')
        self.play_button.set_image(ui_theme.icon('media-playback-start-symbolic',Gtk.IconSize.LARGE_TOOLBAR))
        self.playback.pack_start(self.play_button,False,False,0)
        self.clock_label=label('0:00.0 / 0:00.0','timecode');self.playback.pack_start(self.clock_label,False,False,0)
        self.preview_seek = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 0.04)
        self.preview_seek.set_draw_value(False)
        self.preview_seek.set_no_show_all(True)
        self.preview_seek.get_accessible().set_name('Preview position')
        self._preview_seek_sync = False
        self._preview_seek_drag = False
        # Gtk.Range owns a pointer grab while dragging, including releases
        # outside the scale. Handle both signals without consuming the event.
        self.preview_seek.connect('button-press-event', self.preview_seek_begin)
        self.preview_seek.connect('button-release-event', self.preview_seek_end)
        self.preview_seek.connect('grab-broken-event', self.preview_seek_end)
        self.preview_seek.connect('value-changed', self.preview_seek_changed)
        self.playback.pack_start(self.preview_seek, True, True, 0)
        self.preview_label=label('Press play to preview','dim-label')
        self.preview_label.set_tooltip_text('Preview resolution is selected above the canvas. Exports always use original media.')
        self.preview_label.set_ellipsize(Pango.EllipsizeMode.END);self.preview_label.set_max_width_chars(28)
        self.playback.pack_start(self.preview_label,False,False,4)
        self.restore_layout_button = button('Restore layout', self.toggle_expanded_preview, tooltip='Restore layout · Esc')
        self.restore_layout_button.set_no_show_all(True)
        self.playback.pack_end(self.restore_layout_button, False, False, 0)
        self.playback_bar.pack_start(self.playback, True, True, 0)
        self.viewer.pack_start(self.playback_bar,False,False,0)
        self.standard_center.pack_start(self.viewer, True, True, 0)
        self.body.pack2(self.standard_center,True,False);self.body.set_position(280)
        self.workspace.pack1(self.body,True,False)
        self.timeline_area=box(spacing=0)
        # Properties appear on demand. No permanent panel consumes preview space.
        self.properties_popover=Gtk.Popover.new(self.edit_button)
        self.properties_popover.set_position(Gtk.PositionType.BOTTOM)
        self.properties_popover.connect('closed',lambda _:self.layer_tools.stop_sound_preview())
        properties=box(spacing=8,margin=12)
        self.inspector=box(spacing=8);self.inspector.set_size_request(350,-1)
        self.properties_scroll=Gtk.ScrolledWindow()
        self.properties_scroll.set_policy(Gtk.PolicyType.NEVER,Gtk.PolicyType.AUTOMATIC)
        self.properties_scroll.set_propagate_natural_height(False)
        self.properties_scroll.set_max_content_height(530)
        self.properties_scroll.add(self.inspector)
        properties.pack_start(self.properties_scroll,True,True,0)
        self.apply_button=button('Apply changes',self.apply_fields,'suggested-action')
        properties.pack_start(self.apply_button,False,False,0)
        self.apply_all_transitions_button=button('Apply transition to all clips',self.apply_all_transitions)
        self.apply_all_transitions_button.set_tooltip_text('Copy this transition, duration, direction and color to every clip join. Other clip settings are kept. Undo restores the previous transitions.')
        self.apply_all_transitions_button.set_no_show_all(True)
        properties.pack_start(self.apply_all_transitions_button,False,False,0)
        self.properties_popover.add(properties)
        self.timeline_toolbar = box(Gtk.Orientation.HORIZONTAL, 4)
        self.timeline_toolbar.get_style_context().add_class('timeline-toolbar')
        tlbar = box(Gtk.Orientation.HORIZONTAL, 6)
        self.timeline_toolbar.pack_start(tlbar, False, False, 0)
        tlbar.pack_start(label('Timeline','section'),False,False,4)
        self.undo_button=ui_theme.icon_button('edit-undo-symbolic',self.undo,'Undo · Ctrl+Z')
        self.redo_button=ui_theme.icon_button('edit-redo-symbolic',self.redo,'Redo · Ctrl+Shift+Z')
        for item in (self.undo_button,self.redo_button):tlbar.pack_start(item,False,False,0)
        self.split_button=ui_theme.icon_button('edit-cut-symbolic',self.split_selected,'Split selected item at playhead · S',label='Split')
        tlbar.pack_start(self.split_button,False,False,0)
        self.duplicate_button=ui_theme.icon_button('edit-copy-symbolic',self.duplicate,'Duplicate selected item')
        self.remove_button=ui_theme.icon_button('edit-delete-symbolic',self.remove,'Remove selected item')
        for item in (self.duplicate_button,self.remove_button):tlbar.pack_start(item,False,False,0)
        self.row_up_button=ui_theme.icon_button('go-up-symbolic',lambda:self.move_timeline_row(-1),'Move selected timeline lane up',label='Up')
        self.row_down_button=ui_theme.icon_button('go-down-symbolic',lambda:self.move_timeline_row(1),'Move selected timeline lane down',label='Down')
        for item in (self.row_up_button,self.row_down_button):tlbar.pack_start(item,False,False,0)
        self.card_button=ui_theme.icon_button('list-add-symbolic',self.add_card,'Insert a color card after the selected clip, or at the playhead',label='Card')
        tlbar.pack_start(self.card_button,False,False,0)
        self.snap_check=Gtk.CheckButton(label='Snap');self.snap_check.set_active(True);tlbar.pack_start(self.snap_check,False,False,8)
        timeline_view_tools = box(Gtk.Orientation.HORIZONTAL, 6)
        self.timeline_toolbar.pack_start(timeline_view_tools, True, True, 0)
        self.timeline_hint=label('Drag audio between lanes · Shift+right-click selects all · Ctrl+C/V copies/pastes','dim-label');self.timeline_hint.set_ellipsize(Pango.EllipsizeMode.END);timeline_view_tools.pack_start(self.timeline_hint,True,True,8)
        self.zoom_control=Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL,6,140,1)
        self.zoom_control.set_value(28);self.zoom_control.set_draw_value(False);self.zoom_control.set_size_request(120,-1)
        self.zoom_control.connect('value-changed',lambda s:self.zoom(s.get_value()))
        timeline_view_tools.pack_end(self.zoom_control,False,False,0);timeline_view_tools.pack_end(label('Zoom','dim-label'),False,False,0)
        self.timeline_area.pack_start(self.timeline_toolbar,False,False,0)
        self.timeline=Timeline(self);self.timeline.refresh()
        self.timeline_scroll=Gtk.ScrolledWindow();self.timeline_scroll.set_policy(Gtk.PolicyType.AUTOMATIC,Gtk.PolicyType.AUTOMATIC)
        self.timeline_scroll.set_size_request(-1,180);self.timeline_scroll.add(self.timeline)
        # The drawing area spans the entire timeline. GTK's default focus
        # adjustments try to reveal its origin whenever it regains focus.
        # Keep focus scrolling separate; item navigation reveals clips below.
        viewport=self.timeline.get_parent()
        viewport.set_focus_hadjustment(Gtk.Adjustment());viewport.set_focus_vadjustment(Gtk.Adjustment())
        self.timeline_area.pack_start(self.timeline_scroll,True,True,0)
        self.workspace.pack2(self.timeline_area,False,False);self.workspace.set_position(600)
        self.stack.add_named(self.editor,'editor');self.show_inspector()

    def draw_layers(self,cr,rect):
        from . import visuals
        selected=self.selected_item() if self.selected and self.selected[0]=='layers' else None
        if not self.canvas.composited:
            visuals.draw(cr,self.project,self.playhead,rect,selected=selected,assets=self.layer_tools.assets)
        elif selected and (self.layer_tools.drag or not self.canvas.playing):
            if float(selected.get('start',0))<=self.playhead<float(selected.get('end',0)):
                visuals.draw_selection(cr,self.project,selected,rect)
        self.crop_tools.draw(cr)

    def canvas_press(self,event):
        if self._expanded_view is not None:return False
        if self.crop_tools.active:return self.crop_tools.press(event)
        if self.layer_tools.canvas_press(event):return True
        return self.crop_tools.press(event)

    def preview_quality_changed(self,combo):
        active_id=combo.get_active_id()
        if active_id is None:return
        edge=preview_cache.normalize_quality(active_id)
        if self.canvas.preview_edge==edge:return
        at=self.playhead;playing=self.canvas.playing
        self.cancel_scrub();self.canvas.stop();self.canvas.preview_edge=edge;self.preview_key=None
        try:self.preferences.set('preview_quality',str(edge))
        except OSError:pass
        self.schedule_proxies()
        if self.project['clips']:
            if playing:
                self.canvas.load_project(self.project,at,autoplay=True);self.update_play_button(True)
            else:self.begin_scrub();self.end_scrub(at)
        self.set_status('Preview: '+combo.get_active_text()+'. Export resolution is unchanged.')

    @staticmethod
    def _format_bytes(size):
        size=max(0,int(size))
        if size>=1024*1024*1024:return f'{size/(1024*1024*1024):.2f} GB'
        if size>=1024*1024:return f'{size/(1024*1024):.1f} MB'
        if size>=1024:return f'{size/1024:.0f} KB'
        return f'{size} B'

    def schedule_proxies(self):
        if self.closed or not hasattr(self,'proxy_manager'):return
        # Always index lightweight mmap scrub strips in background for instant 4K scrubbing.
        cache=scrub_cache.shared()
        for clip in self.project.get('clips',()):
            if not model.is_still(clip) and clip.get('path'):
                cache.schedule(clip['path'])
        for layer in self.project.get('layers',()):
            if layer.get('kind')=='video' and layer.get('path'):
                cache.schedule(layer['path'])
        # Realtime GPU playback reads original 4K files directly — no MP4 proxies needed.
        if self.canvas.gl_ready and realtime_player.supports(self.project):
            return
        self.proxy_manager.schedule(
            self.project,self.playhead,
            preview_mode=self.canvas.preview_edge,
            metadata_map=self.media_metadata,
        )

    def _on_proxy_change(self,snapshot):
        GLib.idle_add(self._apply_proxy_snapshot,snapshot)

    def _apply_asset_badge(self,button_widget,path,info):
        base_tip='Add to timeline: '+path
        if not info or info.get('state') in ('original',None):
            button_widget.set_tooltip_text(base_tip)
            return
        state=info.get('state')
        if state=='ready':
            edge=info.get('edge') or 0
            button_widget.set_tooltip_text(f'{base_tip}\nFast {edge}p editing proxy ready — exports use the original file.')
        elif state=='building':
            pct=int(max(0.0,min(1.0,float(info.get('progress',0.0))))*100)
            button_widget.set_tooltip_text(f'{base_tip}\nOptimizing fast editing proxy in background ({pct}%)…')
        elif state=='queued':
            button_widget.set_tooltip_text(f'{base_tip}\nQueued for background editing proxy optimization.')
        else:
            reason=info.get('reason','')
            button_widget.set_tooltip_text(f'{base_tip}\nUsing original file ({reason}).' if reason else base_tip)

    def _apply_proxy_snapshot(self,snapshot):
        if self.closed:return False
        if snapshot['generation']<self._proxy_ui_generation:return False
        self._proxy_ui_generation=snapshot['generation']
        self._proxy_snapshot=snapshot
        active=snapshot['active'];queued=snapshot['queued'];completed=snapshot['completed'];total=snapshot['total']
        remaining=queued+(1 if active is not None else 0)
        paused=snapshot['paused'];playback_paused=snapshot['playback_paused']
        if remaining>0:
            idx=min(total,completed+1) if total else 1
            if paused:
                self.proxy_pill_label.set_text(f'Proxy paused · {completed}/{total}')
                self.proxy_popover_title.set_text('Proxy optimization paused')
                self.proxy_popover_detail.set_text(f'{remaining} clip(s) waiting to optimize.')
                self.proxy_progress_bar.set_fraction(completed/max(1,total))
                self.proxy_progress_bar.set_text(f'{completed}/{total}')
                self.proxy_pause_button.set_label('Resume')
            elif playback_paused:
                self.proxy_pill_label.set_text('Optimizing paused (playing)')
                self.proxy_popover_title.set_text('Paused during playback')
                name=active['name'] if active else f'{remaining} clip(s) queued'
                pct=int((active['progress'] if active else 0.0)*100)
                self.proxy_popover_detail.set_text(f'{name} ({pct}%) — resumes automatically when playback pauses.')
                self.proxy_progress_bar.set_fraction(active['progress'] if active else completed/max(1,total))
                self.proxy_progress_bar.set_text(f'{pct}%' if active else f'{completed}/{total}')
                self.proxy_pause_button.set_label('Pause')
            elif active is not None:
                pct=int(active['progress']*100)
                self.proxy_pill_label.set_text(f'Optimizing media · {idx}/{total} ({pct}%)')
                self.proxy_popover_title.set_text('Optimizing media for smooth preview')
                self.proxy_popover_detail.set_text(f"{active['name']} · {active['edge']}p editing proxy")
                self.proxy_progress_bar.set_fraction(active['progress'])
                self.proxy_progress_bar.set_text(f'{pct}%')
                self.proxy_pause_button.set_label('Pause')
            else:
                self.proxy_pill_label.set_text(f'Optimizing media · {idx}/{total}')
                self.proxy_popover_title.set_text('Optimizing media for smooth preview')
                self.proxy_popover_detail.set_text(f'{remaining} clip(s) queued.')
                self.proxy_progress_bar.set_fraction(completed/max(1,total))
                self.proxy_progress_bar.set_text(f'{completed}/{total}')
                self.proxy_pause_button.set_label('Pause')
            self.proxy_pill.show();self.proxy_pill_label.show()
        else:
            if self.proxy_popover.get_visible():self.proxy_popover.popdown()
            self.proxy_pill.hide()
            self.proxy_pause_button.set_label('Resume' if paused else 'Pause')
        self.proxy_cache_label.set_text(
            f"Cache: {self._format_bytes(snapshot['cache_bytes'])} ({snapshot['cache_files']} file(s)) · limit {self._format_bytes(preview_cache.MAX_BYTES)}"
        )
        statuses=snapshot['statuses']
        for resolved,(btn,raw_path) in list(self._asset_badges.items()):
            self._apply_asset_badge(btn,raw_path,statuses.get(resolved))
        if self.canvas.live and not self.canvas.loading:
            self.playback_loading(False)
        return False

    def _active_clip_optimizing(self):
        snap=self._proxy_snapshot
        if not snap or not self.project.get('clips'):return False
        rows=model.timeline(self.project)
        for clip,row in zip(self.project['clips'],rows):
            if row['start']<=self.playhead<row['start']+row['duration'] and not model.is_still(clip):
                info=self.proxy_manager.status_for(clip['path'])
                if info and info.get('state') in ('building','queued'):return True
        return False

    def _preview_status_text(self,playing=False,scrubbing=False,used_proxy=None):
        mode=self.canvas.preview_edge
        if self.canvas.realtime:
            if scrubbing:
                return 'Realtime GPU · Scrubbing'
            return 'Realtime GPU' if playing else 'Realtime GPU · Paused'
        if scrubbing:
            return 'Scrubbing · Proxy' if used_proxy else 'Scrubbing'
        if self.canvas.live and self.canvas._live is not None:
            proxy_active=getattr(self.canvas._live,'used_proxy',False) if used_proxy is None else bool(used_proxy)
            edge=getattr(self.canvas._live,'preview_edge',0)
            if proxy_active:
                tag='Fast proxy' if edge and edge<=640 else ('HD proxy' if edge else 'Proxy')
                prefix='Auto' if mode=='auto' else ('Live' if playing else 'Paused')
                return f'{prefix} · {tag}'
            if mode=='auto' and self._active_clip_optimizing():
                return 'Auto · Original (optimizing…)'
            if mode==0:
                return 'Live · Full resolution' if playing else 'Paused · Full resolution'
            return 'Live preview' if playing else 'Paused preview'
        if used_proxy:
            return 'Paused · Proxy'
        return 'Paused preview'

    def toggle_proxy_pause(self):
        snap=self.proxy_manager.snapshot()
        if snap['paused']:
            self.proxy_manager.resume()
            self.set_status('Resumed background proxy optimization.')
        else:
            self.proxy_manager.pause()
            self.set_status('Paused background proxy optimization.')

    def prioritize_proxies(self):
        self.proxy_manager.prioritize(
            self.project,self.playhead,
            preview_mode=self.canvas.preview_edge,
            metadata_map=self.media_metadata,
        )
        self.set_status('Prioritized proxies from the current playhead forward.')

    def clear_proxy_cache(self):
        result=self.proxy_manager.clear_cache()
        self.set_status(
            f"Cleared {result['removed_files']} cached proxy file(s) ({self._format_bytes(result['removed_bytes'])}). Originals are untouched."
        )

    def toggle_auto_proxy(self,item):
        enabled=bool(item.get_active())
        if enabled==self._auto_proxy:return
        self._auto_proxy=enabled
        self.canvas.auto_proxy=enabled
        self.scrub_session.auto_proxy=enabled
        try:self.preferences.set('auto_proxy',enabled)
        except OSError:pass
        self.proxy_manager.set_enabled(enabled)
        self.schedule_proxies()
        self.set_status(
            'CPU fallback auto-optimize enabled for non-GPU playback.'
            if enabled else 'CPU fallback auto-optimize disabled: fallback preview uses original files.'
        )

    def manage_proxy_cache(self):
        stats=preview_cache.cache_stats()
        dialog=Gtk.Dialog(title='Manage preview cache',transient_for=self,modal=True)
        dialog.add_buttons('Close',Gtk.ResponseType.CLOSE)
        content=dialog.get_content_area();content.set_border_width(20);content.set_spacing(10)
        content.pack_start(label('Disposable CPU-fallback proxy cache','section'),False,False,0)
        summary=label('','muted');summary.set_line_wrap(True);summary.set_max_width_chars(56)
        def refresh_summary():
            st=preview_cache.cache_stats()
            extra=f" (+ {self._format_bytes(st['building_bytes'])} currently building)" if st['building_bytes'] else ''
            summary.set_text(
                f"Stored: {self._format_bytes(st['bytes'])} across {st['files']} file(s){extra}\n"
                f"Budget: up to {self._format_bytes(st['max_bytes'])} / {st['max_files']} files\n"
                f"Location: {st['directory']}\n\n"
                "Realtime GPU playback reads originals directly without proxies. This cache is only used for CPU fallback playback; your originals, projects, audio, and exports never depend on it."
            )
        refresh_summary();content.pack_start(summary,False,False,0)
        clear_btn=button('Clear cache',lambda:(self.clear_proxy_cache(),refresh_summary()))
        content.pack_start(clear_btn,False,False,4)
        dialog.show_all();dialog.run();dialog.destroy()

    def add_card(self,index=None):
        if self.busy:return
        if index is None:
            index=self.selected[1]+1 if self.selected and self.selected[0]=='clips' else next((i for i,row in enumerate(model.timeline(self.project)) if row['start']>=self.playhead),len(self.project['clips']))
        dialog=Gtk.Dialog(title='Insert color card',transient_for=self,modal=True)
        dialog.add_buttons('Cancel',Gtk.ResponseType.CANCEL,'Insert card',Gtk.ResponseType.OK)
        content=dialog.get_content_area();content.set_border_width(20);content.set_spacing(12)
        content.pack_start(label('A solid-color scene between your clips. Add text or a logo using Layers.'),False,False,0)
        self.new_card_color=Gtk.ColorButton();color=Gdk.RGBA();color.parse('#ffffff');self.new_card_color.set_rgba(color)
        self.new_card_color.set_title('Card color');content.pack_start(self.new_card_color,False,False,0)
        content.pack_start(label('Duration (seconds)'),False,False,0)
        self.new_card_duration=Gtk.SpinButton.new_with_range(.04,3600,.1);self.new_card_duration.set_digits(2);self.new_card_duration.set_value(3)
        content.pack_start(self.new_card_duration,False,False,0)
        dialog.show_all();response=dialog.run()
        color=self.color_hex(self.new_card_color);duration=self.new_card_duration.get_value();dialog.destroy()
        if response!=Gtk.ResponseType.OK:return
        candidate=copy.deepcopy(self.project);candidate['clips'].insert(index,model.new_card(color,duration))
        try:model.validate_project(candidate,check_files=False)
        except ValueError as error:self.error(str(error));return
        self.checkpoint();self.project=candidate;self.selected=('clips',index);self.selection={('clips',candidate['clips'][index]['id'])};self.changed()
        self.playhead=model.timeline(self.project)[index]['start'];self.cancel_scrub();self.show_selected_still()
        self.set_status('Color card inserted. Edit its color/duration, drag to move, or add text in Layers.')

    @staticmethod
    def color_hex(control):
        color=control.get_rgba()
        return '#'+''.join(f'{round(channel*255):02x}' for channel in (color.red,color.green,color.blue))

    def show_card_properties(self,item):
        self.inspector.pack_start(label('Color card','section'),False,False,0)
        pages=Gtk.Stack();pages.set_hhomogeneous(False);pages.set_vhomogeneous(False)
        self.properties_stack=pages
        pages.connect('notify::visible-child-name',self.update_apply_label)
        switcher=Gtk.StackSwitcher();switcher.set_stack(pages)
        self.inspector.pack_start(switcher,False,False,0);self.inspector.pack_start(pages,False,False,0)
        timing=box(spacing=8);picture=box(spacing=8);transition=box(spacing=8)
        pages.add_titled(timing,'Timing','Card');pages.add_titled(picture,'Picture','Picture');pages.add_titled(transition,'Transition','Transition')
        self.property_pages={'Timing':0,'Picture':1,'Transition':2}
        self.add_saturation_control(picture,item)
        self.card_color=Gtk.ColorButton();color=Gdk.RGBA();color.parse(item['color']);self.card_color.set_rgba(color);self.card_color.set_title('Card color')
        timing.pack_start(self.card_color,False,False,0)
        timing.pack_start(label('Duration (seconds)'),False,False,0)
        self.card_duration=Gtk.SpinButton.new_with_range(.04,model.MAX_TIMELINE_SECONDS,.1);self.card_duration.set_digits(2);self.card_duration.set_value(model.clip_duration(item))
        timing.pack_start(self.card_duration,False,False,0)
        self.card_transition_editor=TransitionEditor(item)
        self.card_transition=self.card_transition_editor.tiles;self.card_transition_duration=self.card_transition_editor.duration
        transition.pack_start(self.card_transition_editor,False,False,0)
        self.card_transition_editor.set_sensitive(len(self.project['clips'])>1)
        if self.selected[1]+1==len(self.project['clips']):
            transition.pack_start(label('No join follows this last clip. Apply to all clips changes the existing joins.' if len(self.project['clips'])>1 else 'Add another clip to create a transition.'),False,False,0)
        self.inspector.show_all()
        self.update_apply_label()

    def apply_card_fields(self):
        original=self.selected_item();at=self.playhead
        candidate=copy.deepcopy(self.project);item=candidate['clips'][self.selected[1]]
        item.update(color=self.color_hex(self.card_color),duration=self.card_duration.get_value(),out=self.card_duration.get_value(),**{'in':0.0})
        item['saturation']=self.fields['saturation'][0].get_value()/100
        self.card_transition_editor.read_into(item)
        try:model.validate_project(candidate,check_files=False)
        except ValueError as error:self.error(str(error));return
        self.checkpoint();self.project=candidate;self.properties_popover.popdown();self.changed()
        if item['saturation']!=original.get('saturation',1):self.seek(at)

    def preview_zoom_changed(self,combo):
        if not self.view_lock and combo.get_active_id():
            factor=float(combo.get_active_id())
            self.canvas.set_preview_zoom(factor,reset_pan=factor==1)

    def preview_view_changed(self,factor):
        self.view_lock=True
        key={.25:'.25',.5:'.5',.75:'.75'}.get(factor,f'{factor:g}')
        self.preview_zoom_combo.set_active_id(key)
        self.preview_zoom_out.set_sensitive(factor>.25)
        self.preview_zoom_in.set_sensitive(factor<4)
        self.view_lock=False

    def update_play_button(self,playing):
        self.play_button.set_label('Pause' if playing else 'Play')
        icon_size = Gtk.IconSize.BUTTON if self.workspace_mode == 'portrait' else Gtk.IconSize.LARGE_TOOLBAR
        self.play_button.set_image(ui_theme.icon('media-playback-pause-symbolic' if playing else 'media-playback-start-symbolic', icon_size))
        if hasattr(self,'proxy_manager'):self.proxy_manager.set_playback_active(bool(playing))
        if self.canvas.live:self.playback_loading(self.canvas.loading)

    def workspace_selected(self, item, mode):
        if (item.get_active() and mode != self.workspace_mode
                and self.stack.get_visible_child_name() == 'editor'):
            self.set_workspace(mode)
            if self.project['height'] > self.project['width']:
                try:
                    self.preferences.set('portrait_workspace', mode)
                except OSError as error:
                    self.set_status(f'Could not remember workspace: {error}')

    def _update_aspect_badge(self):
        w, h = self.project['width'], self.project['height']
        g = math.gcd(max(1, w), max(1, h))
        self.viewer_aspect_badge.set_text(f'{w // g}:{h // g}')

    def _place_preview_label(self, in_viewer_bar):
        target = self.viewer_toolbar if in_viewer_bar else self.playback
        parent = self.preview_label.get_parent()
        if parent is target:
            return
        if parent is not None:
            parent.remove(self.preview_label)
        if in_viewer_bar:
            self.preview_label.set_xalign(0)
            self.preview_label.set_max_width_chars(24)
            self.preview_label.get_style_context().add_class('viewer-status')
            self.viewer_toolbar.pack_start(self.preview_label, True, True, 0)
        else:
            self.preview_label.set_xalign(0)
            self.preview_label.set_max_width_chars(28)
            self.preview_label.get_style_context().remove_class('viewer-status')
            self.playback.pack_start(self.preview_label, False, False, 4)
            children = self.playback.get_children()
            if self.restore_layout_button in children:
                self.playback.reorder_child(self.preview_label, children.index(self.restore_layout_button))
        self.preview_label.show()

    def update_library_summary(self, shown=None, total=None):
        if not hasattr(self, 'library_count_label'):
            return
        page = self.media_stack.get_visible_child_name() or 'Media'
        if page == 'Media':
            if total is None:
                total = len(self.project.get('assets', []))
            if shown is None:
                shown = len(self.assets.get_children())
            if total == 0:
                text = 'Drop files or add media to get started'
            elif shown == total:
                text = f'{total} item{"s" if total != 1 else ""} · Click a tile to add to timeline'
            else:
                text = f'Showing {shown} of {total} · Click a tile to add'
        elif page == 'Layers':
            count = len(self.project.get('layers', []))
            text = f'{count} layer{"s" if count != 1 else ""} · Drag on preview to position' if count else 'Add titles, logos, or overlay video'
        else:
            count = len(self.project.get('captions', []))
            text = f'{count} caption{"s" if count != 1 else ""} · Click any line to edit' if count else 'Generate captions from speech or import SRT'
        self.library_count_label.set_text(text)

    def size_portrait_workspace(self, pane, allocation):
        if pane in self._workspace_positions or not pane.get_mapped():
            return
        controls = (max(38, self.viewer_toolbar.get_allocated_height())
                    + max(52, self.playback_bar.get_allocated_height()))
        padding = 56  # VideoCanvas adds up to 28 px of padding at each edge.
        height = max(0, allocation.height - controls - padding)
        w, h = self.project['width'], self.project['height']
        ratio = (w / h) if h > 0 and w < h else (9 / 16)
        viewer_width = max(290, round(height * ratio + padding))
        viewer_width = min(viewer_width, round(allocation.width * 0.44))
        self._workspace_positions[pane] = max(0, allocation.width - viewer_width)
        body_height = self.portrait_body.get_allocated_height()
        if body_height <= 1:
            body_height = max(0, allocation.height - max(74, self.edit_tools.get_allocated_height()))
        self._workspace_positions[self.portrait_body] = round(body_height * .56)

        def place():
            if not self.closed and self.workspace_mode == 'portrait' and self._expanded_view is None:
                self.apply_workspace_positions()
            return GLib.SOURCE_REMOVE

        # Applying a new position during size-allocate can leave the pane's
        # stored position and its child sizes out of sync.
        GLib.idle_add(place)

    def remember_workspace_positions(self):
        for pane in (self.workspace, self.body, self.portrait_split, self.portrait_body):
            if (pane.get_mapped() and pane.get_allocated_width() > 1 and pane.get_allocated_height() > 1
                    and all(child and child.get_visible() for child in (pane.get_child1(), pane.get_child2()))):
                self._workspace_positions[pane] = pane.get_position()

    def apply_workspace_positions(self):
        for pane, position in self._workspace_positions.items():
            if pane.get_mapped():
                pane.set_position(position)

    def workspace_scroll(self):
        return (self.timeline_scroll.get_hadjustment(), self.timeline_scroll.get_vadjustment())

    def restore_workspace_view(self, scroll, focus=None, pan=None):
        # GtkPaned can shift its position during the first size negotiation
        # after a child is shown. Reapply the position against the new size
        # before restoring the adjustment offsets and pan.
        self.cancel_workspace_restore()

        def restore_positions():
            self.apply_workspace_positions()
            self._workspace_restore_id = GLib.idle_add(restore)
            return GLib.SOURCE_REMOVE

        def restore():
            self._workspace_restore_id = 0
            for adjustment, value in zip(self.workspace_scroll(), scroll):
                adjustment.set_value(min(value, max(adjustment.get_lower(),
                                                    adjustment.get_upper() - adjustment.get_page_size())))
            if pan is not None:
                self.canvas.pan_x, self.canvas.pan_y = pan
                self.canvas._view_rect()
                self.canvas.queue_draw()
            if focus is not None and focus.get_mapped() and focus.is_sensitive():
                focus.grab_focus()
            return GLib.SOURCE_REMOVE

        self._workspace_restore_id = GLib.idle_add(restore_positions)

    def cancel_workspace_restore(self):
        if self._workspace_restore_id:
            GLib.source_remove(self._workspace_restore_id)
            self._workspace_restore_id = 0

    def fit_media_buttons(self, buttons, allocation):
        # Keep the four actions balanced when the landscape sidebar narrows.
        if not buttons.get_homogeneous():
            return
        width = max(child.get_preferred_width().natural_width for child in buttons.get_children())
        columns = 4 if allocation.width >= 4 * width + 3 * buttons.get_column_spacing() else 2
        if buttons.get_max_children_per_line() != columns:
            buttons.set_max_children_per_line(columns)
            GLib.idle_add(buttons.queue_resize)

    def set_workspace(self, mode):
        if mode == self.workspace_mode:
            self.workspace_items[mode].set_active(True)
            return
        expanded = self._expanded_view
        if expanded is not None:
            self.toggle_expanded_preview()
        self.remember_workspace_positions()
        scroll = tuple(adj.get_value() for adj in self.workspace_scroll())
        focus = self.get_focus()
        self.properties_popover.popdown()
        portrait = mode == 'portrait'
        # Reparent the existing controls, canvas container and timeline.
        # Their models, GStreamer stream and signal connections stay attached.
        for widget in (self.edit_tools, self.view_controls, self.library, self.timeline_area, self.viewer):
            widget.get_parent().remove(widget)
        if portrait:
            self.portrait_left.pack_start(self.edit_tools, False, False, 0)
            self.viewer_toolbar.pack_end(self.view_controls, False, False, 0)
            self.portrait_library.pack_start(self.library, True, True, 0)
            self.portrait_library.set_visible(self.library.get_visible())
            self.portrait_body.pack2(self.timeline_area, True, False)
            self.portrait_split.pack2(self.viewer, False, False)
            self.portrait_body.show()
            self.portrait_left.show()
        else:
            self.standard_center.pack_start(self.edit_tools, False, False, 0)
            self.canvas_toolbar.pack_end(self.view_controls, False, False, 0)
            self.body.pack1(self.library, False, False)
            self.workspace.pack2(self.timeline_area, False, False)
            self.standard_center.pack_end(self.viewer, True, True, 0)
        self.library_switcher.set_halign(Gtk.Align.START if portrait else Gtk.Align.CENTER)
        self.library_header.set_child_packing(self.library_switcher, not portrait, not portrait, 0, Gtk.PackType.START)
        self.library_count_label.set_visible(portrait)
        self.media_heading.set_visible(not portrait)
        self.media_hint.set_visible(not portrait)
        self.media_controls.set_orientation(Gtk.Orientation.HORIZONTAL if portrait else Gtk.Orientation.VERTICAL)
        self.media_imports.set_homogeneous(not portrait)
        self.media_imports.set_max_children_per_line(4)
        self.media_imports.set_min_children_per_line(4 if portrait else 1)
        self.media_imports.set_hexpand(not portrait)
        self.canvas.set_size_request(220 if portrait else 320, 200)
        viewer_ctx = self.viewer.get_style_context()
        play_ctx = self.play_button.get_style_context()
        if portrait:
            viewer_ctx.add_class('portrait-viewer')
            play_ctx.remove_class('preview-play')
            play_ctx.add_class('preview-play-compact')
            self.play_button.set_size_request(96, 38)
            self.play_button.set_image(ui_theme.icon('media-playback-pause-symbolic' if self.canvas.playing else 'media-playback-start-symbolic', Gtk.IconSize.BUTTON))
        else:
            viewer_ctx.remove_class('portrait-viewer')
            play_ctx.remove_class('preview-play-compact')
            play_ctx.add_class('preview-play')
            self.play_button.set_size_request(112, 52)
            self.play_button.set_image(ui_theme.icon('media-playback-pause-symbolic' if self.canvas.playing else 'media-playback-start-symbolic', Gtk.IconSize.LARGE_TOOLBAR))
        self._place_preview_label(portrait)
        self._update_aspect_badge()
        self.timeline_toolbar.set_orientation(Gtk.Orientation.VERTICAL if portrait else Gtk.Orientation.HORIZONTAL)
        self.timeline_scroll.set_size_request(-1, 108 if portrait else 180)
        self.viewer_toolbar.set_visible(portrait)
        self.workspace.set_visible(not portrait)
        self.portrait_split.set_visible(portrait)
        self.workspace_mode = mode
        self.workspace_items[mode].set_active(True)
        self.layer_tools.set_workspace_mode(portrait)
        self.refresh_assets()
        self.apply_workspace_positions()
        if expanded is not None:
            scroll, focus = expanded['scroll'], expanded['focus']
        self.restore_workspace_view(scroll, focus, expanded['pan'] if expanded is not None else None)

    def use_project_workspace(self):
        width, height = self.project['width'], self.project['height']
        mode = self.preferences.get('portrait_workspace') if height > width else None
        if mode not in ('standard', 'portrait'):
            mode = 'portrait' if width * 16 == height * 9 else 'standard'
        self.set_workspace(mode)
        self.cancel_workspace_restore()

    def toggle_expanded_preview(self):
        if self.busy:
            return
        saved = self._expanded_view
        expanded = saved is None
        portrait = self.workspace_mode == 'portrait'
        if expanded:
            self.remember_workspace_positions()
            self._expanded_view = {
                'zoom': self.canvas.preview_zoom,
                'pan': (self.canvas.pan_x, self.canvas.pan_y),
                'library': self.library.get_visible(),
                'scroll': tuple(adj.get_value() for adj in self.workspace_scroll()),
                'focus': self.get_focus(),
            }
            self.properties_popover.popdown()
            self.canvas.reset_view()
        else:
            if self._preview_seek_drag:
                self.preview_seek_end(self.preview_seek, None)
            self._expanded_view = None
            self.canvas.set_preview_zoom(saved['zoom'])
        if portrait:
            self.portrait_left.set_visible(not expanded)
            self.viewer_toolbar.set_visible(not expanded)
            self._place_preview_label(not expanded)
        else:
            self.edit_tools.set_visible(not expanded)
            self.timeline_area.set_visible(not expanded)
            self.library.set_visible(not expanded and saved['library'])
        self.playback.set_halign(Gtk.Align.FILL if expanded else Gtk.Align.CENTER)
        self.preview_seek.set_visible(expanded)
        self.restore_layout_button.set_visible(expanded)
        if expanded:
            self.update_preview_seek()
            self.restore_layout_button.grab_focus()
        else:
            self.apply_workspace_positions()
            self.restore_workspace_view(saved['scroll'], saved['focus'] or self.expand_preview_button, saved['pan'])

    def update_preview_seek(self, duration=None):
        if self._expanded_view is None:
            return
        if duration is None:
            duration = self.timeline._ensure_layout()['duration']
        self._preview_seek_sync = True
        try:
            adjustment = self.preview_seek.get_adjustment()
            if adjustment.get_upper() != duration:
                adjustment.set_upper(duration)
            adjustment.set_step_increment(1 / self.project['fps'])
            self.preview_seek.set_sensitive(duration > 0)
            self.preview_seek.set_value(self.playhead)
        finally:
            self._preview_seek_sync = False

    def preview_seek_begin(self, scale, event):
        if event.button == 1 and not self._preview_seek_drag:
            self._preview_seek_drag = True
            self.begin_scrub()
        return False

    def preview_seek_changed(self, scale):
        if not self._preview_seek_sync:
            self.seek(scale.get_value())

    def preview_seek_end(self, scale, event):
        if self._preview_seek_drag:
            self._preview_seek_drag = False
            self.end_scrub(scale.get_value())
        return False

    def toggle_library(self):
        shown = self.library.get_visible()
        if shown:
            self.remember_workspace_positions()
        self.library.set_visible(not shown)
        if self.workspace_mode == 'portrait':
            self.portrait_library.set_visible(not shown)
        if not shown:
            self.apply_workspace_positions()

    def start_project(self,width,height):
        if self._expanded_view is not None:
            self.toggle_expanded_preview()
        self.recovery.clear()
        self.cancel_scrub()
        self.scrub_session.close()
        self.proxy_manager.reset()
        self.canvas.set_still(None)
        self.canvas.reset_view()
        self.project=model.new_project(width,height);self.project_path=None;self.saved=json.dumps(self.project,sort_keys=True)
        self.selected=None;self.selection=set();self.history=[];self.future=[];self.preview_key=None;self.playhead=0
        self.sync_project_widgets();self.stack.set_visible_child_name('editor');self.use_project_workspace();self.refresh()

    def new(self):
        if self.busy or not self.confirm_discard():return
        if self._expanded_view is not None:
            self.toggle_expanded_preview()
            self.cancel_workspace_restore()
        self.proxy_manager.reset()
        self.canvas.stop();self.stack.set_visible_child_name('welcome')

    def name_changed(self,w):
        if self.name_lock:return
        self.project['name']=w.get_text().strip() or 'Untitled video';self.update_title()

    def sync_project_widgets(self):
        self.name_lock=True
        self.name.set_text(self.project.get('name','Untitled video'))
        key=f'{self.project["width"]}x{self.project["height"]}'
        if key not in [f'{x[2]}x{x[3]}' for x in FORMATS]:self.format_combo.append(key,key)
        self.format_combo.set_active_id(key)
        self.name_lock=False
        self.canvas.set_aspect(self.project['width'],self.project['height'])
        self._update_aspect_badge()

    def format_changed(self,w):
        w.set_tooltip_text(w.get_active_text())
        if self.name_lock or not w.get_active_id():return
        self.checkpoint();self.project['width'],self.project['height']=map(int,w.get_active_id().split('x'))
        self.canvas.set_aspect(self.project['width'],self.project['height']);self._update_aspect_badge();self.changed()

    def checkpoint(self):
        self.history.append(copy.deepcopy(self.project));self.history=self.history[-60:];self.future=[]

    def changed(self):
        self.cancel_scrub()
        self.scrub_session.close()
        self.adapt_frame_rate()
        self.canvas.stop();self.canvas.composited=False;self.preview_key=None;self.playhead=0;self.update_play_button(False)
        self.preview_label.set_text('Press play to preview');self.refresh();self.show_selected_still();self.schedule_proxies()

    def adapt_frame_rate(self):
        for clip in self.project['clips']:
            metadata=self.media_metadata.get(clip.get('path'))
            if metadata and not model.is_still(clip):clip['source_fps']=metadata['fps']
        model.adapt_frame_rate(self.project)

    def refresh(self):
        self.update_title();self.refresh_assets();self.layer_tools.refresh();self.show_inspector();self.timeline.refresh()
        self.canvas.hide_placeholder=bool(self.project.get('layers'))
        self.canvas.queue_draw()
        duration = model.project_duration(self.project)
        self.clock_label.set_text(f'{time_text(self.playhead)} / {time_text(duration)}')
        self.update_preview_seek(duration)
        self.undo_button.set_sensitive(bool(self.history));self.redo_button.set_sensitive(bool(self.future))
        self.update_row_buttons()

    def update_title(self):
        dirty=json.dumps(self.project,sort_keys=True)!=self.saved
        self.set_title(f'{"• " if dirty else ""}{self.project["name"]} — ClipCanvas')
        ready=bool(self.project['clips']) and not self.busy
        self.preview_button.set_sensitive(ready);self.export_button.set_sensitive(ready)

    def undo(self):
        if not self.history or self.busy:return
        at=self.playhead;keep_time=is_crop_change(self.project,self.history[-1])
        self.future.append(copy.deepcopy(self.project));self.project=self.history.pop();self.selected=None;self.selection.clear()
        self.sync_project_widgets();self.changed()
        if keep_time:self.seek(at)

    def redo(self):
        if not self.future or self.busy:return
        at=self.playhead;keep_time=is_crop_change(self.project,self.future[-1])
        self.history.append(copy.deepcopy(self.project));self.project=self.future.pop();self.selected=None;self.selection.clear()
        self.sync_project_widgets();self.changed()
        if keep_time:self.seek(at)

    def refresh_assets(self):
        for child in self.assets.get_children():self.assets.remove(child)
        self._asset_badges={}
        portrait=self.workspace_mode=='portrait'
        thumb_w,thumb_h=(100,150) if portrait else (116,68)
        self.assets.set_homogeneous(not portrait)
        query=self.media_search.get_text().casefold();category=self.media_tabs.get_active_id()
        all_assets=self.project.get('assets',[])
        shown=0
        for item in all_assets:
            kind={'video':'clips','audio':'audio','image':'image'}[item['kind']]
            if category not in ('all',kind):continue
            if query and query not in Path(item['path']).name.casefold():continue
            shown+=1
            row=Gtk.FlowBoxChild();row.get_style_context().add_class('media-tile-slot')
            if portrait:
                row.set_halign(Gtk.Align.START);row.set_hexpand(False)
            b=Gtk.Button();b.get_style_context().add_class('media-add');content=box(spacing=5)
            if kind in ('clips','image') and item['path'] in self.thumbs:
                pix=_cover_pixbuf(self.thumbs[item['path']],thumb_w,thumb_h)
                image=Gtk.Image.new_from_pixbuf(pix)
            else:
                image=ui_theme.icon({'clips':'video-x-generic-symbolic','audio':'audio-x-generic-symbolic','image':'image-x-generic-symbolic'}[kind],Gtk.IconSize.DIALOG)
            image.set_size_request(thumb_w,thumb_h)
            preview=Gtk.Overlay();preview.get_style_context().add_class('media-preview')
            preview.set_halign(Gtk.Align.CENTER);preview.set_size_request(thumb_w,thumb_h)
            preview.add(image)
            if kind!='image':
                duration=label(time_text(item['duration']),'media-duration');duration.set_halign(Gtk.Align.END);duration.set_valign(Gtk.Align.END)
                duration.set_margin_end(4);duration.set_margin_bottom(4);preview.add_overlay(duration)
                preview.set_overlay_pass_through(duration,True)
            content.pack_start(preview,False,False,0)
            name=label(Path(item['path']).name,'media-name');name.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            name.set_width_chars(10 if portrait else 12);name.set_max_width_chars(10 if portrait else 12)
            name.set_margin_start(2);name.set_margin_end(2)
            content.pack_start(name,False,False,0)
            b.add(content);b.set_tooltip_text('Add to timeline: '+item['path'])
            if kind=='clips':
                resolved=preview_cache.ProxyManager._resolve(item['path'])
                self._asset_badges[resolved]=(b,item['path'])
                self._apply_asset_badge(b,item['path'],self.proxy_manager.status_for(item['path']))
            b.get_accessible().set_name('Add '+Path(item['path']).name+' to timeline')
            asset_id=item['id'];b.media_asset_id=asset_id
            b.connect('clicked',lambda _,key=asset_id:self.add_library_asset(key))
            b.connect('button-press-event',lambda widget,event,key=asset_id:self.media_button_press(widget,event,key))
            b.connect('popup-menu',lambda widget,key=asset_id:bool(self.media_menu(key,widget)))
            remove=ui_theme.icon_button('edit-delete-symbolic',lambda key=asset_id:self.remove_asset(key),
                                        'Remove from Your media. Original file and timeline copies are kept.',style='quiet')
            remove.media_asset_id=asset_id
            remove.get_accessible().set_name('Remove '+Path(item['path']).name+' from media library')
            footer=box(Gtk.Orientation.HORIZONTAL,4);footer.get_style_context().add_class('media-tile-footer')
            media_type=label({'clips':'Video','audio':'Audio','image':'Image'}[kind],'small');media_type.get_style_context().add_class('muted')
            footer.pack_start(media_type,True,True,0)
            footer.pack_end(remove,False,False,0)
            tile=box(spacing=0);tile.get_style_context().add_class('media-tile')
            tile.set_size_request(thumb_w+12,-1)
            tile.pack_start(b,False,False,0);tile.pack_start(footer,False,False,0)
            row.add_button=b;row.remove_button=remove;row.media_asset_id=asset_id
            row.add(tile);self.assets.add(row)
        self.assets.show_all()
        self.update_library_summary(shown=shown,total=len(all_assets))

    def asset_index(self,asset_id):
        return next((i for i,item in enumerate(self.project['assets']) if item['id']==asset_id),None)

    def add_library_asset(self,asset_id):
        index=self.asset_index(asset_id)
        if index is not None:self.add_asset(index)

    def focused_asset(self):
        focus=self.get_focus()
        if focus is None or not focus.is_ancestor(self.assets):return None
        while focus is not None:
            if getattr(focus,'media_asset_id',None):return focus.media_asset_id
            if focus==self.assets:break
            focus=focus.get_parent()
        return None

    def remove_asset(self,asset_id):
        if self.busy:return False
        index=self.asset_index(asset_id)
        if index is None:return False
        slot=next((i for i,row in enumerate(self.assets.get_children()) if row.media_asset_id==asset_id),0)
        self.checkpoint();self.project['assets'].pop(index)
        # This changes the library only. Keep the current decoder, picture,
        # time and timeline selection instead of restarting the edit preview.
        self.refresh_assets();self.update_title()
        self.undo_button.set_sensitive(bool(self.history));self.redo_button.set_sensitive(False)
        rows=self.assets.get_children()
        if rows:rows[min(slot,len(rows)-1)].add_button.grab_focus()
        else:self.media_search.grab_focus()
        self.set_status('Removed from Your media. Original file and timeline copies are kept. Ctrl+Z to undo.')
        return True

    def media_button_press(self,widget,event,asset_id):
        if event.button!=3:return False
        widget.grab_focus();self.media_menu(asset_id,widget,event);return True

    def media_menu(self,asset_id,anchor,event=None):
        if self.asset_index(asset_id) is None:return None
        menu=Gtk.Menu();menu.attach_to_widget(anchor,None)
        for title,callback in (('Add to timeline',lambda:self.add_library_asset(asset_id)),
                               ('Remove from media library',lambda:self.remove_asset(asset_id))):
            action=Gtk.MenuItem(label=title);action.set_sensitive(not self.busy)
            action.connect('activate',lambda _,run=callback:run());menu.append(action)
        def menu_key(widget,event):
            if Gdk.keyval_name(event.keyval).lower() not in ('delete','kp_delete'):return False
            widget.popdown();self.remove_asset(asset_id);return True
        menu.connect('key-press-event',menu_key)
        menu.show_all();self.active_media_menu=menu
        if isinstance(event,(Gdk.Event,Gdk.EventButton)):menu.popup_at_pointer(event)
        else:menu.popup_at_widget(anchor,Gdk.Gravity.NORTH_WEST,Gdk.Gravity.SOUTH_WEST,None)
        return menu

    def add_asset(self,index):
        if self.busy:return
        asset=self.project['assets'][index];kind=asset['kind'];path=asset['path']
        try:
            metadata=self.media_metadata.get(path)
            if kind=='image':
                item=model.new_image(path,metadata=metadata);group='clips'
            else:
                metadata=metadata or engine.probe(path)
                item=model.new_clip(path,metadata) if kind=='video' else model.new_audio(path,metadata)
                group='clips' if kind=='video' else 'audio'
                if group=='audio':
                    item['start']=self.playhead
                    if self.selected and self.selected[0]=='audio' and self.selected_item():
                        lane=self.selected_item().get('lane_id',self.selected_item()['id'])
                        if track_layout.audio_fits(self.project,item,lane_id=lane):item['lane_id']=lane
            candidate=copy.deepcopy(self.project);candidate[group].append(item);model.validate_project(candidate,check_files=False)
        except Exception as error:self.error(str(error));return
        self.checkpoint();self.project=candidate;self.selected=(group,len(candidate[group])-1);self.selection={(group,item['id'])}
        if group=='layers':self.layer_tools.load_asset(item)
        else:self.load_asset(item,group)
        self.changed();self.select(group,len(candidate[group])-1)
        self.set_status('Added a timeline copy. The original asset stays in your media library.')

    def selection_items(self):
        selection=set(self.selection)
        if self.selected_item():selection.add((self.selected[0],self.selected_item()['id']))
        return workflow.selected_items(self.project,selection)

    def selected_sound_items(self):
        result=[]
        for kind,index,item in self.selection_items():
            if kind in ('clips','audio') and not model.is_still(item):result.append((kind,index,item))
            elif kind=='layers' and item.get('kind')=='video':result.append((kind,index,item))
        return result

    def selected_picture_items(self):
        return [(kind,index,item) for kind,index,item in self.selection_items() if kind=='clips']

    def update_apply_label(self,*_):
        count=len(self.selected_sound_items())
        item=self.selected_item()
        bulk=item and self.selected[0] in ('clips','audio') and not model.is_still(item) and count>1 and getattr(self,'properties_stack',None) and self.properties_stack.get_visible_child_name()=='Sound'
        self.apply_button.set_label(f'Apply volume to {count} items' if bulk else 'Apply changes')
        transition_page=bool(item and self.selected[0]=='clips' and getattr(self,'properties_stack',None)
                             and self.properties_stack.get_visible_child_name()=='Transition')
        self.apply_all_transitions_button.set_no_show_all(not transition_page)
        self.apply_all_transitions_button.set_visible(transition_page)
        self.apply_all_transitions_button.set_sensitive(len(self.project['clips'])>1)

    def is_selected(self,kind,index):
        return self.selected==(kind,index) or (kind,self.project[kind][index]['id']) in self.selection

    def select_all(self,kind=None):
        self.selection={(group,item['id']) for group in workflow.GROUPS if kind is None or group==kind for item in self.project[group]}
        items=workflow.selected_items(self.project,self.selection)
        self.selected=items[0][:2] if items else None
        self.timeline.queue_draw();self.show_inspector();self.update_row_buttons()
        self.set_status(f'{len(self.selection)} timeline items selected. Copy, Delete and Audio volume act on the selection.')

    def select_modified(self,kind,index,state,reveal=True,seek=True):
        shift=state&Gdk.ModifierType.SHIFT_MASK;ctrl=state&Gdk.ModifierType.CONTROL_MASK
        previous=self.selected
        if shift and previous and previous[0]==kind:
            self.selection.update((kind,self.project[kind][i]['id']) for i in range(min(index,previous[1]),max(index,previous[1])+1))
            self.selected=(kind,index)
        elif ctrl:
            if previous and not self.selection:self.selection.add((previous[0],self.selected_item()['id']))
            key=(kind,self.project[kind][index]['id'])
            if key in self.selection:self.selection.remove(key)
            else:self.selection.add(key)
            remaining=workflow.selected_items(self.project,self.selection)
            self.selected=(kind,index) if key in self.selection else remaining[-1][:2] if remaining else None
        else:self.select(kind,index,seek=seek,reveal=reveal);return
        self.show_inspector();self.timeline.queue_draw();self.update_row_buttons()

    def copy_selection(self,cut=False):
        text=workflow.copy_items(self.project,{(kind,item['id']) for kind,_,item in self.selection_items()})
        if text:
            clipboard=Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD);clipboard.set_text(text,-1)
            self.set_status(f'Copied {len(self.selection_items())} timeline items. Paste at the playhead.')
            if cut:self.remove()

    def paste_selection(self):
        if self.busy:return
        text=Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_for_text()
        rows=model.timeline(self.project)
        index=next((i for i,row in enumerate(rows) if row['start']>=self.playhead-1e-6),len(rows))
        try:candidate,selection=workflow.paste_items(self.project,text,self.playhead,index)
        except ValueError as error:self.set_status(str(error));return
        at=self.playhead;self.checkpoint();self.project=candidate;self.selection=selection
        self.selected=workflow.selected_items(candidate,selection)[0][:2]
        for group,_,item in self.selection_items():
            if group=='layers':
                self.layer_tools.load_asset(item)
                if item.get('kind')=='video':self.load_asset(item,'clips')
            elif group in ('clips','audio'):self.load_asset(item,group)
        self.changed();self.seek(at);self.set_status('Timeline selection pasted. Undo restores the previous timeline.')

    def select(self,kind,index,seek=True,reveal=True):
        if self.crop_tools.active and (kind,index)!=self.selected:self.crop_tools.close()
        self.selected=(kind,index);self.selection={(kind,self.project[kind][index]['id'])};self.show_inspector();self.timeline.queue_draw();self.canvas.queue_draw()
        self.layer_tools.update_overlay_controls()
        self.update_row_buttons()
        if kind in ('layers','captions'):self.media_stack.set_visible_child_name('Layers' if kind=='layers' else 'Captions')
        if reveal:self.reveal_timeline_selection()
        if kind in ('layers','captions') and seek:self.seek(self.project[kind][index]['start'])
        if kind=='clips' and seek:
            self.canvas.pause();self.update_play_button(False)
            if self.preview_key or self.canvas.live:self.seek(model.timeline(self.project)[index]['start'])
            else:
                self.cancel_scrub();self.playhead=model.timeline(self.project)[index]['start'];self.show_selected_still()
                self.clock_label.set_text(f'{time_text(self.playhead)} / {time_text(model.project_duration(self.project))}')

    def selected_row_key(self):
        item=self.selected_item()
        return track_layout.key_for(self.selected[0],item) if item and self.selected else None

    def update_row_buttons(self):
        key=self.selected_row_key()
        for direction,button in ((-1,self.row_up_button),(1,self.row_down_button)):
            button.set_sensitive(not self.busy and track_layout.moved_order(self.project,key,direction) is not None)

    def move_timeline_row(self,direction):
        if self.busy:return
        order=track_layout.moved_order(self.project,self.selected_row_key(),direction)
        if order is None:return
        self.checkpoint();self.project['timeline_order']=order
        self.refresh();self.reveal_timeline_selection()
        self.set_status('Timeline lane moved. All clips in the lane move together; playback timing is unchanged.')

    def reveal_timeline_selection(self,horizontal=True):
        selected=self.selected
        def reveal():
            if self.closed or self.selected!=selected or self.timeline.drag:return False
            row=next((r for r in track_layout.rows(self.project) if r[0]==self.selected_row_key()),None)
            if row:
                vertical=self.timeline_scroll.get_vadjustment();vertical.clamp_page(row[3]-5,row[3]+row[4]+5)
            hit=next((h for h in self.timeline.hit if h[:2]==selected),None)
            if hit and horizontal:
                _,_,x,y,width,height=hit
                adjustment=self.timeline_scroll.get_hadjustment()
                adjustment.clamp_page(x-5,x+min(width,adjustment.get_page_size()-10)+5)
            return False
        GLib.idle_add(reveal)

    def selected_item(self):
        if not self.selected:return None
        kind,i=self.selected
        if i>=len(self.project[kind]):self.selected=None;return None
        return self.project[kind][i]

    def show_selected_still(self):
        if self.crop_tools.active:return
        if self.preview_key or self.canvas.live or self.scrub_timer or self.scrub_active:return
        item=self.selected_item()
        if self.selected and self.selected[0] in ('audio','layers','captions'):
            item=None
        if not item:item=next(iter(self.project['clips']),None)
        if item and self.project['clips']:
            self.begin_scrub();self.end_scrub(self.playhead)
        else:self.canvas.set_still(None)

    def display_still(self,pix,item):
        pix=visuals.graded_picture(pix,item)
        rotation={90:GdkPixbuf.PixbufRotation.CLOCKWISE,180:GdkPixbuf.PixbufRotation.UPSIDEDOWN,
                  270:GdkPixbuf.PixbufRotation.COUNTERCLOCKWISE}.get(item.get('rotation',0))
        if rotation is not None:pix=pix.rotate_simple(rotation)
        if item.get('flip_x'):pix=pix.flip(True)
        if item.get('flip_y'):pix=pix.flip(False)
        self.canvas.set_still(pix,item['fit'],item.get('position_x',.5),item.get('position_y',.5),item.get('zoom',1),item.get('offset_x',0),item.get('offset_y',0))

    def show_inspector(self):
        self.layer_tools.stop_sound_preview()
        old_page=getattr(self,'properties_page','Timing')
        self.apply_button.set_label('Apply changes')
        # Dispose the old editor on the GTK thread. Merely unparenting it
        # lets a later Python collection on a render worker tear down a live
        # GtkStack/TextView while the main loop is validating its text layout.
        self.properties_stack = None
        for child in self.inspector.get_children():
            child.destroy()
        item=self.selected_item();self.fields={};self.property_pages={}
        self.apply_all_transitions_button.set_no_show_all(True);self.apply_all_transitions_button.hide()
        self.color_button.set_sensitive(item is not None and self.selected[0]=='clips')
        title_ctx=self.context_title.get_style_context()
        if item:
            title_ctx.remove_class('dim-label');title_ctx.add_class('context-title')
        else:
            title_ctx.add_class('dim-label');title_ctx.remove_class('context-title')
        if item and self.selected[0] in ('layers','captions'):
            self.layer_tools.show_properties();return
        ready=item is not None
        for widget in (self.apply_button,self.edit_button,self.sound_button,self.split_button,self.duplicate_button,self.remove_button):widget.set_sensitive(ready)
        self.picture_button.set_sensitive(ready and self.selected[0]=='clips')
        if not item:
            self.context_title.set_text('Select a clip to edit')
            self.properties_popover.popdown();return
        kind,i=self.selected
        self.context_title.set_text(model.item_name(item))
        if model.is_card(item):
            self.sound_button.set_sensitive(False)
            self.show_card_properties(item);return
        image=model.is_image(item)
        self.sound_button.set_sensitive(not image)
        heading=box(Gtk.Orientation.HORIZONTAL,8)
        title=label(f'{"Image" if image else "Video" if kind=="clips" else "Audio"} {i+1}','section')
        heading.pack_start(title,True,True,0)
        heading.pack_end(ui_theme.icon_button('window-close-symbolic',self.properties_popover.popdown,'Close properties'),False,False,0)
        self.inspector.pack_start(heading,False,False,0)
        pages=Gtk.Stack();pages.set_hhomogeneous(False);pages.set_vhomogeneous(False)
        self.properties_stack=pages
        pages.connect('notify::visible-child-name',self.update_apply_label)
        switcher=Gtk.StackSwitcher();switcher.set_stack(pages);switcher.set_halign(Gtk.Align.CENTER)
        self.inspector.pack_start(switcher,False,False,0);self.inspector.pack_start(pages,True,True,0)
        def page(name):
            content=box(spacing=12,margin=16)
            pages.add_titled(content,name,name);self.property_pages[name]=len(self.property_pages)
            return content
        def hint(parent,text):
            caption=label(text,'dim-label');caption.set_line_wrap(True);caption.set_max_width_chars(30)
            parent.pack_start(caption,False,False,4);return caption
        def spin(parent,key,title,lo,hi,step=.1,mult=1,default=0):
            row=box(Gtk.Orientation.HORIZONTAL,12)
            caption=label(title);caption.set_line_wrap(True);caption.set_max_width_chars(20)
            row.pack_start(caption,True,True,0)
            control=Gtk.SpinButton.new_with_range(lo,max(hi,lo+.01),step)
            control.set_digits(2 if step<1 else 0);control.set_width_chars(5)
            control.set_value(item.get(key,default)*mult)
            row.pack_start(control,False,False,0);parent.pack_start(row,False,False,0)
            self.fields[key]=(control,mult)
        timing=page('Timing')
        if image:
            spin(timing,'image_duration','Duration (s)',.04,model.MAX_TIMELINE_SECONDS,default=model.clip_duration(item))
        else:
            spin(timing,'in','Source start (s)',0,item['duration'])
            spin(timing,'out','Source end (s)',.04,item['duration'])
        if kind=='audio':spin(timing,'start','Start in video (s)',0,max(0,model.project_duration(self.project)-.04))
        if not image:spin(timing,'speed','Playback speed (×)',.25,4,.05,default=1)
        hint(timing,'Drag edges to change how long the image appears.' if image else 'Drag edges to trim. Speed preserves audio pitch.')
        if image:
            motion=page('Motion')
            self.image_motion=Gtk.ComboBoxText()
            for key,title in (('none','Still image'),('zoom_in','Slow zoom in'),('zoom_out','Slow zoom out')):
                self.image_motion.append(key,title)
            self.image_motion.set_active_id(item.get('motion','none'))
            motion.pack_start(self.image_motion,False,False,0)
            spin(motion,'zoom_amount','Zoom amount (%)',0,100,1,100,default=.15)
            def motion_changed(*_):self.fields['zoom_amount'][0].set_sensitive(self.image_motion.get_active_id()!='none')
            self.image_motion.connect('changed',motion_changed);motion_changed()
            hint(motion,'Zoom moves slowly across the image’s duration. A longer duration makes the move slower.')
        if kind=='clips':
            picture=page('Picture')
            self.add_saturation_control(picture,item)
            self.fit=Gtk.ComboBoxText();self.fit.append('fill','Fill canvas · crop edges');self.fit.append('fit','Fit whole picture · borders')
            self.fit.set_active_id(item['fit']);picture.pack_start(self.fit,False,False,0)
            crop=Gtk.Expander(label='Crop and zoom');crop.set_expanded(True)
            crop_box=box(spacing=10,margin=8);crop.add(crop_box)
            spin(crop_box,'zoom','Zoom (%)',100,400,1,100,default=1)
            spin(crop_box,'position_x','Horizontal (%)',0,100,1,100,default=.5)
            spin(crop_box,'position_y','Vertical (%)',0,100,1,100,default=.5)
            position=Gtk.Expander(label='Position within canvas');position_box=box(spacing=10,margin=8);position.add(position_box)
            spin(position_box,'offset_x','Horizontal offset (%)',-100,100,1,100,default=0)
            spin(position_box,'offset_y','Vertical offset (%)',-100,100,1,100,default=0)
            crop_box.pack_start(position,False,False,0)
            hint(crop_box,'Zoom into the clip, then choose the visible area. 0% shows the left/top edge; 100% shows the right/bottom edge. The canvas crops the picture in preview and export.')
            def reset_crop():
                for key,value in (('zoom',100),('position_x',50),('position_y',50),('offset_x',0),('offset_y',0)):
                    self.fields[key][0].set_value(value)
            crop_box.pack_start(button('Reset crop',reset_crop),False,False,0)
            picture.pack_start(crop,False,False,0)
            self.rotation=Gtk.ComboBoxText()
            for value in (0,90,180,270):self.rotation.append(str(value),f'Rotate {value}° clockwise')
            self.rotation.set_active_id(str(item.get('rotation',0)));picture.pack_start(self.rotation,False,False,0)
            self.flip_x=Gtk.CheckButton(label='Flip horizontally');self.flip_x.set_active(item.get('flip_x',False))
            self.flip_y=Gtk.CheckButton(label='Flip vertically');self.flip_y.set_active(item.get('flip_y',False))
            picture.pack_start(self.flip_x,False,False,0);picture.pack_start(self.flip_y,False,False,0)
            spin(picture,'video_fade_in','Fade picture in (s)',0,model.clip_duration(item))
            spin(picture,'video_fade_out','Fade picture out (s)',0,model.clip_duration(item))
        if not image:
            sound=page('Sound')
            count=len(self.selected_sound_items());bulk=count>1
            spin(sound,'volume',f'Volume · {count} selected (%)' if bulk else 'Volume (%)',0,200,1,100,default=1)
            if bulk:
                levels={selected.get('volume',1) for _,_,selected in self.selected_sound_items()}
                hint(sound,f'Applies volume to all {count} selected videos/audio tracks. Trims, fades, speed and voice effects stay unchanged.')
                if len(levels)>1:hint(sound,'Volumes differ. The control starts at this clip’s level; Apply sets the same level for the selection.')
                sound.pack_start(button('Mute selected items',lambda:self.apply_selected_volume(0)),False,False,0)
                if self.preferences.get('last_audio_settings'):
                    sound.pack_start(button('Use last volume setting',self.use_last_audio_settings),False,False,0)
            else:
                spin(sound,'fade_in','Fade audio in (s)',0,model.clip_duration(item))
                spin(sound,'fade_out','Fade audio out (s)',0,model.clip_duration(item))
                if self.preferences.get('last_audio_settings'):
                    sound.pack_start(button('Use last volume and fade settings',self.use_last_audio_settings),False,False,0)
                hint(sound,'Fades soften the beginning and end of the sound.')
                hint(sound,audio_effects.summary(item))
            sound.pack_start(button('Voice effects…',self.edit_voice_effects),False,False,0)
            if kind=='clips':
                self.extract_button=ui_theme.icon_button('audio-x-generic-symbolic',self.extract_audio,'Separate this clip’s audio into its own track',label='Extract audio')
                self.extract_button.set_sensitive(self.extraction_available(item))
                if not bulk:sound.pack_start(self.extract_button,False,False,4)
        if kind=='clips':
            transition=page('Transition')
            self.transition_editor=TransitionEditor(item)
            self.transition=self.transition_editor.tiles
            self.fields['transition_duration']=(self.transition_editor.duration,1)
            transition.pack_start(self.transition_editor,False,False,0)
            if i+1>=len(self.project['clips']):
                self.transition_editor.set_sensitive(len(self.project['clips'])>1)
                hint(transition,'No join follows this last clip. Apply to all clips changes the existing joins.' if len(self.project['clips'])>1 else 'Add another clip to create a transition.')
            else:
                overlap_hint=hint(transition,'')
                def update_overlap(*args):
                    candidate=copy.deepcopy(self.project)
                    edited=candidate['clips'][i]
                    if image:edited['out']=edited['in']+self.fields['image_duration'][0].get_value()
                    for key in (('transition_duration',) if image else ('in','out','speed','transition_duration')):
                        edited[key]=self.fields[key][0].get_value()
                    edited['transition']=self.transition.get_active_id()
                    actual=model.timeline(candidate)[i]['overlap']
                    overlap_hint.set_text(f'Actual overlap: {actual:.2f} s. Limited to half of either adjacent clip.')
                self.transition.connect('changed',update_overlap)
                for key in (('image_duration','transition_duration') if image else ('in','out','speed','transition_duration')):
                    self.fields[key][0].connect('value-changed',update_overlap)
                update_overlap()
        self.inspector.show_all()
        if old_page in self.property_pages:pages.set_visible_child_name(old_page)
        self.update_apply_label()

    def add_saturation_control(self,parent,item):
        parent.pack_start(label('Saturation (%)'),False,False,0)
        row=box(Gtk.Orientation.HORIZONTAL,8)
        adjustment=Gtk.Adjustment(value=item.get('saturation',1)*100,lower=0,upper=200,step_increment=1,page_increment=10)
        scale=Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL,adjustment=adjustment)
        scale.set_draw_value(False);scale.set_hexpand(True);scale.set_size_request(140,-1)
        control=Gtk.SpinButton(adjustment=adjustment,climb_rate=1,digits=0);control.set_width_chars(3)
        row.pack_start(scale,True,True,0);row.pack_start(control,False,False,0)
        parent.pack_start(row,False,False,0);self.fields['saturation']=(control,100)
        hint=label('0% is black & white · 100% is original · 200% boosts color. More controls in Color.','dim-label')
        hint.set_line_wrap(True);hint.set_max_width_chars(30);parent.pack_start(hint,False,False,0)

    def open_properties(self,page='Timing',anchor=None,rectangle=None):
        self.crop_tools.finish()
        if not self.selected_item() or self.busy:return
        height=min(480,max(240,self.get_allocated_height()-400))
        self.properties_scroll.set_size_request(-1,height)
        self.properties_scroll.set_max_content_height(height)
        self.properties_page=page
        self.properties_popover.set_relative_to(anchor or self.edit_button)
        if rectangle:self.properties_popover.set_pointing_to(rectangle)
        else:
            allocation=(anchor or self.edit_button).get_allocation()
            rect=Gdk.Rectangle();rect.x=0;rect.y=0;rect.width=allocation.width;rect.height=allocation.height
            self.properties_popover.set_pointing_to(rect)
        if page in self.property_pages:self.properties_stack.set_visible_child_name(page)
        self.update_apply_label()
        self.properties_popover.show_all();self.properties_popover.popup()

    def show_transition(self,index,rectangle=None):
        if not 0<=index<len(self.project['clips'])-1:return
        self.select('clips',index,seek=False,reveal=False)
        self.open_properties('Transition',self.timeline,rectangle)

    def context_menu(self,kind,index,event=None):
        if self.busy:return
        if getattr(event,'state',0)&Gdk.ModifierType.SHIFT_MASK:
            self.selected=(kind,index);self.select_all(kind);self.selected=(kind,index)
        elif not self.is_selected(kind,index):self.select(kind,index,seek=False,reveal=False)
        else:self.selected=(kind,index)
        self.show_inspector()
        menu=Gtk.Menu()
        def action(parent,title,callback,enabled=True):
            item=Gtk.MenuItem(label=title);item.set_sensitive(enabled)
            item.connect('activate',lambda _:callback());parent.append(item)
        def group(title,parent=menu):
            child=Gtk.Menu();entry=Gtk.MenuItem(label=title)
            entry.set_submenu(child);parent.append(entry);return child

        edit=group('Edit')
        action(edit,'Edit card…' if model.is_card(self.selected_item()) else 'Edit…',lambda:self.open_properties('Timing'))
        if kind=='layers':action(edit,'Fit to full video',self.layer_tools.overlay_full_video,model.project_duration(self.project)>0)
        action(edit,'Split at playhead',self.split_selected,kind!='captions')
        action(edit,'Duplicate',self.duplicate)
        edit.append(Gtk.SeparatorMenuItem())
        action(edit,'Copy · Ctrl+C',self.copy_selection)
        action(edit,'Paste at playhead · Ctrl+V',self.paste_selection)

        still=model.is_still(self.selected_item())
        sound_items=self.selected_sound_items();count=len(sound_items)
        if kind=='clips':
            videos=[clip for _,_,clip in self.selected_picture_items() if not model.is_still(clip)]
            if videos or not still:tools=group('Tools')
            if not still:
                from .smart_cut_ui import review
                from .transcript_ui import edit_transcript
                action(tools,'Edit via Transcript…',lambda:edit_transcript(self,index))
                action(tools,'Regenerate transcript…',lambda:edit_transcript(self,index,force=True))
                action(tools,'Remove pauses…',lambda:review(self,index))
            if videos:
                if not still:tools.append(Gtk.SeparatorMenuItem())
                title='Remove watermark' if len(videos)==1 else f'Remove watermark from selected clips ({len(videos)})'
                action(tools,title,self.remove_watermarks)
            if not still:
                from .watermark_ui import edit_region
                action(tools,'Mark watermark region…',lambda:edit_region(self,index))
            picture=group('Picture')
            picture_items=self.selected_picture_items();picture_count=len(picture_items)
            action(picture,'Picture…',lambda:self.open_properties('Picture'))
            action(picture,'Color grading…',self.edit_color_grading)
            picture.append(Gtk.SeparatorMenuItem())
            action(picture,f'Desaturate selected clips ({picture_count})' if picture_count>1 else 'Desaturate',lambda:self.apply_selected_saturation(0),any(item.get('saturation',1)>0 for _,_,item in picture_items))
            action(picture,f'Restore selected clips’ color ({picture_count})' if picture_count>1 else 'Restore original color',lambda:self.apply_selected_saturation(1),any(item.get('saturation',1)!=1 for _,_,item in picture_items))

        if kind in ('layers','captions'):
            if kind=='layers' and self.selected_item().get('kind')=='video':
                picture=group('Picture')
                action(picture,'Picture…',lambda:self.open_properties('Picture'))
                action(picture,'Color grading…',self.edit_color_grading)
            audio=group('Audio')
            if kind=='layers' and self.selected_item().get('kind')=='video':
                action(audio,'Volume and fades…',lambda:self.open_properties('Audio'))
                action(audio,'Voice effects…',self.edit_voice_effects)
                targets = [item for _, _, item in sound_items
                           if self.media_metadata.get(item['path'], {}).get('has_audio') is not False]
                noise = Gtk.CheckMenuItem(label='Remove noise')
                enabled_count = sum(bool(item.get('remove_noise')) for item in targets)
                noise.set_sensitive(bool(targets))
                noise.set_active(bool(targets) and enabled_count == len(targets))
                noise.set_inconsistent(0 < enabled_count < len(targets))
                noise.connect('toggled', lambda entry: self.set_noise_removal(targets, entry.get_active()))
                audio.append(noise)
                audio.append(Gtk.SeparatorMenuItem())
                if count>1:
                    target='videos' if all(k=='clips' for k,_,_ in sound_items) else 'audio tracks' if all(k=='audio' for k,_,_ in sound_items) else 'items'
                    action(audio,f'Mute selected {target} ({count})',lambda:self.apply_selected_volume(0),any(item.get('volume',1)>0 for _,_,item in sound_items))
                    action(audio,f'Unmute selected {target} ({count})',self.unmute_selection,any(item.get('volume',1)==0 for _,_,item in sound_items))
                else:action(audio,'Unmute' if self.selected_item().get('volume',1)==0 else 'Mute',self.toggle_mute)
                audio.append(Gtk.SeparatorMenuItem())
            action(audio,'Layer sound…' if kind=='layers' else 'Caption sound…',lambda:self.open_properties('Sound'))
        elif kind in ('clips','audio') and not still:
            audio=group('Audio')
            action(audio,f'Volume for {count} selected items…' if count>1 else 'Volume and fades…',lambda:self.open_properties('Sound'))
            action(audio,'Voice effects…',self.edit_voice_effects)
            targets = [item for _, _, item in sound_items
                       if self.media_metadata.get(item['path'], {}).get('has_audio') is not False]
            noise = Gtk.CheckMenuItem(label='Remove noise')
            enabled_count = sum(bool(item.get('remove_noise')) for item in targets)
            noise.set_sensitive(bool(targets))
            noise.set_active(bool(targets) and enabled_count == len(targets))
            noise.set_inconsistent(0 < enabled_count < len(targets))
            noise.connect('toggled', lambda entry: self.set_noise_removal(targets, entry.get_active()))
            audio.append(noise)
            audio.append(Gtk.SeparatorMenuItem())
            if count>1:
                target='videos' if all(k=='clips' for k,_,_ in sound_items) else 'audio tracks' if all(k=='audio' for k,_,_ in sound_items) else 'items'
                action(audio,f'Mute selected {target} ({count})',lambda:self.apply_selected_volume(0),any(item.get('volume',1)>0 for _,_,item in sound_items))
                action(audio,f'Unmute selected {target} ({count})',self.unmute_selection,any(item.get('volume',1)==0 for _,_,item in sound_items))
            else:action(audio,'Unmute' if self.selected_item().get('volume',1)==0 else 'Mute',self.toggle_mute)
            if kind=='clips':action(audio,'Extract audio',self.extract_audio,self.extraction_available(self.selected_item()))

        if kind in ('clips','layers','captions'):
            motion=group('Motion')
            if kind=='clips':
                if model.is_image(self.selected_item()):action(motion,'Image motion…',lambda:self.open_properties('Motion'))
                action(motion,'Transition to next clip…',lambda:self.open_properties('Transition'),index+1<len(self.project['clips']))
            else:action(motion,'Animation…',lambda:self.open_properties('Animate'))

        if kind in ('clips','layers','audio'):
            arrange=group('Arrange')
            if kind=='clips':
                action(arrange,'Move left',lambda:self.move(-1),index>0)
                action(arrange,'Move right',lambda:self.move(1),index+1<len(self.project['clips']))
            elif kind=='layers':
                action(arrange,'Bring forward',lambda:self.layer_tools.reorder(1),index+1<len(self.project['layers']))
                action(arrange,'Send backward',lambda:self.layer_tools.reorder(-1),index>0)
            else:
                lane_menu=group('Move to audio lane',arrange)
                audio=self.selected_item();current=track_layout.key_for('audio',audio)
                for number,(key,_,_,_,_) in enumerate((row for row in track_layout.rows(self.project) if row[1]=='audio'),1):
                    if key==current:continue
                    lane=key[6:];start=audio['start']
                    fits=track_layout.audio_fits(self.project,audio,lane_id=lane)
                    if not fits:
                        start=max(item['start']+model.clip_duration(item) for item in self.project['audio'] if track_layout.key_for('audio',item)==key)
                    title=f'Audio {number} · keep time' if fits else f'Audio {number} · after last clip ({time_text(start)})'
                    action(lane_menu,title,lambda l=lane,s=start:self.move_audio_to_lane(l,s))
                action(lane_menu,'New audio lane · keep time',lambda:self.move_audio_to_lane(uuid.uuid4().hex,audio['start']))

        if kind=='clips':
            insert=group('Insert')
            action(insert,'Insert color card before…',lambda:self.add_card(index))
            action(insert,'Insert color card after…',lambda:self.add_card(index+1))
        menu.append(Gtk.SeparatorMenuItem())
        action(menu,'Select all '+('videos' if kind=='clips' else 'audio' if kind=='audio' else kind),lambda:self.select_all(kind))
        action(menu,f'Delete ({len(self.selection_items())}) · Delete',self.remove)
        def menu_key(widget,event):
            name=Gdk.keyval_name(event.keyval).lower()
            editing=name in ('delete','kp_delete') or (event.state&Gdk.ModifierType.CONTROL_MASK and name in ('c','v','x','a'))
            if editing:
                menu.popdown();self.timeline.grab_focus();return self.keypress(self,event)
            return False
        def connect_shortcuts(parent):
            parent.connect('key-press-event',menu_key)
            for entry in parent.get_children():
                child=entry.get_submenu()
                if child is not None:connect_shortcuts(child)
        connect_shortcuts(menu)
        menu.show_all();self.active_context_menu=menu
        if isinstance(event,(Gdk.Event,Gdk.EventButton)):menu.popup_at_pointer(event)
        else:menu.popup_at_widget(self.timeline,Gdk.Gravity.NORTH_WEST,Gdk.Gravity.SOUTH_WEST,None)
        return menu

    def move_audio_to_lane(self,lane_id,start):
        if self.busy or not self.selected or self.selected[0]!='audio':return
        try:candidate=workflow.with_audio_placement(self.project,self.selected[1],start,lane_id)
        except ValueError as error:self.set_status(str(error));return
        if candidate==self.project:return
        self.checkpoint();self.project=candidate;self.changed();self.reveal_timeline_selection()
        self.set_status(f'Audio placed in the lane at {time_text(start)}. Undo restores its previous placement.')

    def set_noise_removal(self, items, enabled):
        if self.busy or not items:
            return
        at = self.playhead
        self.checkpoint()
        for item in items:
            if enabled:
                item['remove_noise'] = True
            else:
                item.pop('remove_noise', None)
        self.changed()
        self.seek(at)
        self.set_status('Noise removal ' + ('enabled.' if enabled else 'disabled.'))

    def edit_voice_effects(self):
        if self.selected_item() and model.is_still(self.selected_item()):return
        from .audio_effects_ui import edit_voice_effects
        edit_voice_effects(self)

    def extraction_available(self,item):
        return (not model.is_still(item) and self.media_metadata.get(item['path'],{}).get('has_audio') is not False
                and not any(a.get('source_clip_id')==item['id'] for a in self.project['audio']))

    def edit_color_grading(self):
        item=self.selected_item()
        kind=self.selected[0] if self.selected else None
        overlay=kind=='layers' and item and item.get('kind')=='video'
        if self.busy or not item or (kind!='clips' and not overlay):return
        index=self.selected[1];at=self.playhead
        if overlay:
            items=[('layers',index,item)];selection={('layers',item['id'])}
        else:
            items=self.selected_picture_items()
            selection={(group,clip['id']) for group,_,clip in items}
        self.properties_popover.popdown();self.cancel_scrub();self.canvas.pause();self.update_play_button(False)
        dialog=ColorGradingDialog(self,self.project,index,at,len(items),selection,'layers' if overlay else 'clips')
        try:
            if dialog.run()!=Gtk.ResponseType.OK:return
            grade,saturation=dialog.read()
            if not dialog.apply_selection.get_active():selection={(kind,item['id'])}
            # Opening and applying untouched controls must not create an undo step.
            if all(color_grading.settings(clip)==grade and clip.get('saturation',1)==saturation
                   for kind,_,clip in workflow.selected_items(self.project,selection)):return
            candidate=workflow.with_color_grade(self.project,selection,grade,saturation)
        finally:dialog.destroy()
        self.checkpoint();self.project=candidate;self.changed();self.seek(at)
        self.set_status(f'Color grade applied to {len(selection)} item(s). Undo restores their previous settings.')

    def remove_watermarks(self):
        from . import watermark
        if self.busy:return
        clips=[clip for _,_,clip in self.selected_picture_items() if not model.is_still(clip)]
        if not clips:return
        self.canvas.pause();self.update_play_button(False)
        self.set_busy(True)
        cancelled=threading.Event()
        dialog=Gtk.Dialog(title='Remove watermark',transient_for=self,modal=True)
        dialog.add_button('Cancel',Gtk.ResponseType.CANCEL)
        info=label('Looking for the Gemini sparkle…')
        content=dialog.get_content_area();content.set_border_width(18);content.add(info)
        def cancel(*_):
            cancelled.set();info.set_text('Cancelling…')
            return True
        dialog.connect('response',cancel);dialog.connect('delete-event',cancel);dialog.show_all()
        def progress(message):
            if not cancelled.is_set():info.set_text(message)
            return False
        def finish(matches,failed):
            dialog.destroy()
            if self.closed:return False
            self.set_busy(False)
            if cancelled.is_set():
                self.set_status('Watermark removal cancelled.');return False
            if matches:
                at=self.playhead
                self.checkpoint()
                for clip,patch in matches:
                    clip['sparkle_patch']=watermark.merge_patches(clip.get('sparkle_patch'),patch)
                self.changed();self.seek(at)
            skipped=len(clips)-len(matches)-len(failed)
            parts=[]
            if matches:parts.append(f'Watermark removed from {len(matches)} clip(s).')
            if skipped:parts.append(f'No matching Gemini sparkle on {skipped} clip(s).')
            if failed:parts.append('Could not scan: '+', '.join(failed))
            self.set_status(' '.join(parts))
            return False
        def work():
            matches=[];failed=[]
            for index,clip in enumerate(clips,1):
                if cancelled.is_set():break
                GLib.idle_add(progress,f'Scanning {index} of {len(clips)} · {model.item_name(clip)}')
                try:patch=watermark.detect(clip)
                except (OSError,ValueError,subprocess.SubprocessError,engine.RenderError):
                    failed.append(model.item_name(clip));continue
                if patch:matches.append((clip,patch))
            GLib.idle_add(finish,matches,failed)
        self.pool.submit(work)

    def apply_selected_saturation(self,saturation):
        if self.busy:return
        items=self.selected_picture_items()
        if not items:return
        selection={(kind,item['id']) for kind,_,item in items}
        try:candidate=workflow.with_saturation(self.project,selection,saturation)
        except ValueError as error:self.error(str(error));return
        if candidate==self.project:return
        at=self.playhead
        self.checkpoint();self.project=candidate;self.properties_popover.popdown();self.changed();self.seek(at)
        self.set_status(f'Saturation set to {saturation*100:g}% for {len(items)} selected clip(s). Undo restores their previous color.')

    def apply_selected_volume(self,volume):
        if self.busy:return
        items=self.selected_sound_items()
        if not items:return
        selection={(kind,item['id']) for kind,_,item in items}
        try:candidate=workflow.with_volume(self.project,selection,volume)
        except ValueError as error:self.error(str(error));return
        if volume==0:
            for _,_,item in items:
                level=item.get('volume',1)
                if level>0:self.mute_volumes[item['id']]=level
        if candidate!=self.project:
            self.checkpoint();self.project=candidate;self.properties_popover.popdown();self.changed()
        try:
            remembered=self.preferences.get('last_audio_settings',{})
            if not isinstance(remembered,dict):remembered={}
            self.preferences.set('last_audio_settings',{**remembered,'volume':volume})
        except OSError as error:self.set_status('Could not remember volume: '+str(error))
        self.set_status(f'Volume set to {volume*100:g}% for {len(items)} selected item(s). Undo restores their previous levels.')

    def unmute_selection(self):
        if self.busy:return
        items=self.selected_sound_items()
        if not items:return
        candidate=copy.deepcopy(self.project)
        for kind,index,item in items:
            if item.get('volume',1)==0:
                candidate[kind][index]['volume']=self.mute_volumes.get(item['id'],1)
        if candidate==self.project:return
        try:model.validate_project(candidate,check_files=False)
        except ValueError as error:self.error(str(error));return
        self.checkpoint();self.project=candidate;self.properties_popover.popdown();self.changed()
        self.set_status(f'Selected items unmuted. Previously remembered levels are restored.')

    def toggle_mute(self):
        items=self.selected_sound_items()
        if any(item.get('volume',1)>0 for _,_,item in items):self.apply_selected_volume(0)
        else:self.unmute_selection()

    def extract_audio(self):
        if self.busy or not self.selected or self.selected[0]!='clips':return
        index=self.selected[1];snapshot=copy.deepcopy(self.project)
        self.properties_popover.popdown();self.canvas.pause();self.set_busy(True);self.set_status('Separating audio from the original clip…')
        def finish(project,error):
            if self.closed:return False
            self.set_busy(False)
            if error:self.error(str(error));return False
            self.checkpoint();self.project=project;self.selected=('audio',len(project['audio'])-1);self.selection={('audio',project['audio'][-1]['id'])}
            self.changed();self.load_asset(project['audio'][-1],'audio')
            self.set_status('Audio extracted into its own track. The video’s sound is muted to avoid doubling.');return False
        def work():
            try:project=model.detach_audio(snapshot,index);error=None
            except Exception as e:project=None;error=e
            GLib.idle_add(finish,project,error)
        self.pool.submit(work)

    def apply_all_transitions(self):
        item=self.selected_item()
        if self.busy or not item or self.selected[0]!='clips' or len(self.project['clips'])<2:return
        editor=self.card_transition_editor if model.is_card(item) else self.transition_editor
        try:candidate=workflow.with_all_transitions(self.project,editor.read_into({}))
        except ValueError as error:self.error(str(error));return
        self.properties_popover.popdown()
        if candidate==self.project:return
        at=self.playhead;joins=len(candidate['clips'])-1
        self.checkpoint();self.project=candidate;self.changed();self.seek(at)
        self.set_status(f'Transition applied to all {joins} clip join(s). Short clips limit the overlap. Undo restores the previous transitions.')

    def apply_fields(self):
        original=self.selected_item()
        if not original:return
        if self.selected[0] in ('clips','audio') and not model.is_still(original) and len(self.selected_sound_items())>1 and self.properties_stack.get_visible_child_name()=='Sound':
            control,mult=self.fields['volume'];self.apply_selected_volume(control.get_value()/mult);return
        if model.is_card(original):self.apply_card_fields();return
        if self.selected[0] in ('layers','captions'):self.layer_tools.apply();return
        item=copy.deepcopy(original)
        for key,(w,mult) in self.fields.items():
            if key!='image_duration':item[key]=w.get_value()/mult
        if model.is_image(item):
            duration=self.fields['image_duration'][0].get_value()
            if abs(duration-model.clip_duration(original))>1e-7:
                item['out']=item['in']+duration;item['duration']=item['out']
            item['motion']=self.image_motion.get_active_id()
        if item['out']-item['in']<.04:
            self.error('The source end must be after the source start.');return
        if self.selected[0]=='clips':
            item['fit']=self.fit.get_active_id();self.transition_editor.read_into(item)
            item['rotation']=int(self.rotation.get_active_id());item['flip_x']=self.flip_x.get_active();item['flip_y']=self.flip_y.get_active()
        candidate=copy.deepcopy(self.project);kind,i=self.selected;candidate[kind][i]=item
        try:model.validate_project(candidate,check_files=False)
        except ValueError as e:self.error(str(e));return
        if not model.is_image(item):self.remember_audio_settings(item)
        at=self.playhead
        picture_changed=any(item.get(key,default)!=original.get(key,default)
            for key,default in (('saturation',1),('zoom',1),('position_x',.5),('position_y',.5),('offset_x',0),('offset_y',0),('fit','fill'),('rotation',0),('flip_x',False),('flip_y',False)))
        self.checkpoint();self.project=candidate;self.properties_popover.popdown();self.changed()
        if picture_changed:self.seek(at)
        self.set_status('Changes applied. Press Preview to see and hear the full video.')

    def remember_audio_settings(self,item):
        try:self.preferences.set('last_audio_settings',{key:item.get(key,0) for key in ('volume','fade_in','fade_out')})
        except OSError as error:self.set_status('Could not remember audio settings: '+str(error))

    def use_last_audio_settings(self):
        values=self.preferences.get('last_audio_settings',{})
        if not isinstance(values,dict):return
        for key,value in values.items():
            if key in ('volume','fade_in','fade_out') and key in self.fields and isinstance(value,(int,float)) and math.isfinite(value):
                self.fields[key][0].set_value(value*self.fields[key][1])

    def move(self,amount):
        if not self.selected or self.selected[0]!='clips':return
        _,i=self.selected;j=i+amount
        if not 0<=j<len(self.project['clips']):return
        self.checkpoint();clips=self.project['clips'];clips[i],clips[j]=clips[j],clips[i];self.selected=('clips',j);self.changed()

    def duplicate(self):
        item=self.selected_item()
        if not item:return
        self.checkpoint();kind,i=self.selected;clone=copy.deepcopy(item);clone['id']=str(uuid.uuid4())
        if kind=='audio':clone['lane_id']=clone['id']
        self.project[kind].insert(i+1,clone);self.selected=(kind,i+1);self.selection={(kind,clone['id'])};self.changed()

    def remove(self):
        items=self.selection_items()
        if not items or self.busy:return
        self.checkpoint()
        for kind,i,_ in reversed(items):self.project[kind].pop(i)
        self.selected=None;self.selection.clear();self.changed()

    def split_selected(self):
        if self.busy or not self.selected_item():return
        kind,i=self.selected;at=self.playhead
        if kind in ('layers','captions'):
            item=self.selected_item()
            if not item['start']+.04<at<item['end']-.04:self.set_status('Place the playhead inside the selected layer.');return
            candidate=copy.deepcopy(self.project)
            left=candidate[kind][i];clone=copy.deepcopy(left);clone['id']=uuid.uuid4().hex;clone['start']=at;left['end']=at
            if left.get('kind')=='video':
                speed=float(left.get('speed',1) or 1)
                next_in=float(left.get('in',0))+(at-float(left['start']))*speed
                clone['in']=min(next_in,max(0.0,float(left['duration'])-.001))
                left['fade_out']=0.0;clone['fade_in']=0.0
                left_span=max(0.0,float(left['end'])-float(left['start']))
                right_span=max(0.0,float(clone['end'])-float(clone['start']))
                if 'fade_in' in left:left['fade_in']=min(float(left['fade_in']),max(left_span,left_span/speed))
                if 'fade_out' in clone:clone['fade_out']=min(float(clone['fade_out']),max(right_span,right_span/speed))
            candidate[kind].insert(i+1,clone)
            try:model.validate_project(candidate,check_files=False)
            except ValueError as e:self.set_status(str(e));return
            self.checkpoint();self.project=candidate;self.selected=(kind,i+1);self.selection={(kind,clone['id'])};self.changed();self.seek(at);return
        try:project=model.split_item(self.project,kind,i,at)
        except ValueError as e:self.set_status(str(e));return
        self.checkpoint();self.project=project;self.selected=(kind,i+1);self.selection={(kind,project[kind][i+1]['id'])};self.changed()
        self.playhead=at;self.refresh();self.set_status('Split at the playhead. Each part can be edited independently.')

    def zoom(self,value):
        self.timeline.scale=value;self.timeline.refresh()

    def import_dialog(self,kind):
        dialog=file_chooser(self,{'clips':'Import videos or images','image':'Import images','audio':'Add soundtracks'}[kind],Gtk.FileChooserAction.OPEN,'Add files')
        dialog.set_select_multiple(True)
        for filt in media_filters(kind):dialog.add_filter(filt)
        paths=dialog.get_filenames() if dialog.run()==Gtk.ResponseType.ACCEPT else [];dialog.destroy()
        if paths:self.import_paths(paths,kind)

    def drop_files(self,w,context,x,y,data,info,timestamp):
        if self.busy:Gtk.drag_finish(context,False,False,timestamp);return
        paths=[path for uri in data.get_uris() if (path := platform_compat.uri_to_path(uri))]
        Gtk.drag_finish(context,bool(paths),False,timestamp)
        if paths:self.import_paths(paths,None)

    def import_paths(self,paths,kind=None,add_to_timeline=False):
        if self.busy:return
        self.set_busy(True);self.set_status('Importing media…')
        def work():
            items=[];errors=[]
            for path in paths:
                try:
                    if kind=='image' or (kind!='audio' and Path(path).suffix.lower() in ('.png','.jpg','.jpeg','.webp','.svg','.bmp','.tiff','.tif')):
                        metadata=engine.probe_image(path)
                        items.append(('clips',model.new_image(path,metadata=metadata),metadata));continue
                    metadata=engine.probe(path)
                    if metadata['duration']<.04:raise ValueError('Choose a file at least 0.04 seconds long.')
                    actual=kind or ('clips' if metadata['has_video'] else 'audio')
                    if actual=='clips' and not metadata['has_video']:raise ValueError('This file has no video track.')
                    if actual=='audio' and not metadata['has_audio']:raise ValueError('This file has no audio track.')
                    item=model.new_clip(path,metadata) if actual=='clips' else model.new_audio(path,metadata)
                    items.append((actual,item,metadata))
                except Exception as e:errors.append(f'{Path(path).name}: {e}')
            GLib.idle_add(self.finish_import,items,errors,add_to_timeline)
        self.pool.submit(work)

    def finish_import(self,items,errors,add_to_timeline=False):
        if self.closed:return False
        self.set_busy(False)
        if items:
            self.checkpoint()
            for kind,item,metadata in items:
                self.media_metadata[item['path']]=metadata
                asset_kind='image' if model.is_image(item) else {'clips':'video','audio':'audio','layers':'image'}[kind]
                if not any(a['path']==item['path'] and a['kind']==asset_kind for a in self.project['assets']):self.project['assets'].append(model.new_asset(item,asset_kind))
                if add_to_timeline:
                    self.project[kind].append(item);self.selected=(kind,len(self.project[kind])-1);self.selection={(kind,item['id'])}
                    if kind=='layers':self.layer_tools.load_asset(item)
                if kind!='layers':self.load_asset(item,kind)
            self.stack.set_visible_child_name('editor')
            self.changed() if add_to_timeline else self.refresh()
            self.schedule_proxies()
            self.set_status(f'Imported {len(items)} file(s). Click an asset in Your media to add it to the timeline.')
        if errors:self.error('\n'.join(errors))
        return False

    def load_asset(self,item,kind):
        if model.is_card(item):return
        path=item['path']
        if kind=='clips' and path in self.thumbs and path in self.media_metadata:
            self.adapt_frame_rate();return
        if kind=='audio':
            if path in self.waves or path in self._wave_pending:return
            self._wave_pending.add(path)
        def work():
            try:
                if kind=='clips':
                    if model.is_image(item):
                        if path not in self.media_metadata:GLib.idle_add(self.media_info_ready,path,engine.probe_image(path))
                        target=self.temp/(hashlib.sha256(path.encode()).hexdigest()+'.png')
                        pix=engine.image_picture(path);factor=min(1,480/pix.get_width(),480/pix.get_height())
                        pix=pix.scale_simple(max(1,round(pix.get_width()*factor)),max(1,round(pix.get_height()*factor)),GdkPixbuf.InterpType.BILINEAR)
                        pix.savev(str(target),'png',[],[])
                    else:
                        if path not in self.media_metadata:GLib.idle_add(self.media_info_ready,path,engine.probe(path))
                        target=self.temp/(hashlib.sha256(path.encode()).hexdigest()+'.jpg')
                        engine.thumbnail(path,str(target),at=item.get('in',0),width=480,height=480)
                    GLib.idle_add(self.asset_ready,path,kind,str(target))
                else:GLib.idle_add(self.asset_ready,path,kind,engine.waveform(path,cancel=self._asset_cancel))
            except Exception as error:
                if kind=='audio':GLib.idle_add(self.waveform_failed,path,str(error))
        self.pool.submit(work)

    def waveform_failed(self,path,message):
        self._wave_pending.discard(path)
        if not self.closed:self.set_status(f'Waveform unavailable for {Path(path).name}: {message}')
        return False

    def media_info_ready(self,path,metadata):
        if self.closed:return False
        self.media_metadata[path]=metadata
        old_fps=self.project['fps'];self.adapt_frame_rate()
        if self.project['fps']!=old_fps:
            self.changed()
        item=self.selected_item()
        if item and self.selected[0]=='clips' and item.get('path')==path and hasattr(self,'extract_button'):
            self.extract_button.set_sensitive(self.extraction_available(item))
        self.schedule_proxies()
        return False

    def asset_ready(self,path,kind,data):
        if self.closed:return False
        try:
            if kind=='clips':self.thumbs[path]=GdkPixbuf.Pixbuf.new_from_file(data)
            else:self._wave_pending.discard(path);self.waves[path]=data
            self.refresh_assets();self.timeline.queue_draw();self.show_selected_still()
        except Exception:pass
        return False

    def on_position(self,seconds,duration):
        if self.crop_tools.active:return
        if self._drag_scrubbing or self._scrub_settling or self.scrub_timer:return
        if self._position_target is not None:
            if abs(seconds-self._position_target)>.15 and GLib.get_monotonic_time()<self._position_target_until:return
            self._position_target=None
        before=self.playhead;self.playhead=seconds
        total=self.timeline._ensure_layout()['duration']
        text=f'{time_text(seconds)} / {time_text(total)}'
        if self.clock_label.get_text()!=text:self.clock_label.set_text(text)
        self.update_preview_seek(total)
        self.timeline.redraw_playhead(before,seconds)

    def playback_loading(self,loading):
        if loading and self.canvas.playing:
            message=getattr(self.canvas,'loading_message','Loading preview…')
            self.preview_label.set_text(message);self.preview_label.set_tooltip_text(message)
        elif self.canvas.live:
            text=self._preview_status_text(playing=self.canvas.playing)
            self.preview_label.set_text(text)
            self.preview_label.set_tooltip_text(text+' — exports always use original media.')
        elif self.preview_label.get_text() in ('Loading preview…','Live preview','Paused preview','Auto · Fast proxy','Auto · HD proxy','Auto · Proxy','Auto · Original (optimizing…)','Live · Full resolution','Paused · Full resolution','Realtime GPU','Realtime GPU · Paused','Realtime GPU · Scrubbing'):
            self.preview_label.set_text('Press play to preview')

    def playback_error(self,message):
        self.update_play_button(False);self.preview_label.set_text('Preview unavailable');self.set_status(message)

    def toggle_play(self):
        self.crop_tools.finish(render_frame=False)
        if self.busy or not self.project['clips']:return
        if not self.preview_key and not self.canvas.live:self.preview();return
        if self.canvas.playing:self.canvas.pause();self.update_play_button(False)
        else:
            if self.playhead>=model.project_duration(self.project)-.1:self.canvas.seek(0)
            self.canvas.play();self.update_play_button(True)

    def seek(self,seconds,source=False):
        self.crop_tools.close()
        if self.busy:return
        # A new seek supersedes a paused-frame request, including one started
        # by selection or a quality change. Its callback must not stop playback.
        if self._scrub_settling and not self._drag_scrubbing:self.cancel_scrub()
        total=self.timeline._ensure_layout()['duration']
        seconds=max(0,min(seconds,max(0,total-1/self.project['fps'])))
        before=self.playhead
        self.playhead=seconds;self.clock_label.set_text(f'{time_text(seconds)} / {time_text(total)}');self.timeline.redraw_playhead(before,seconds);self.canvas.queue_draw()
        if not self._preview_seek_drag:self.update_preview_seek(total)
        self._position_target=seconds
        self._position_target_until=GLib.get_monotonic_time()+1000000
        if not self.canvas.playing and not self.preview_key:self.preview_label.set_text('Seeking…')
        if self._drag_scrubbing and not self.preview_key:
            self._drag_frame_serial+=1
            self._drag_frame_pending=(self._drag_frame_serial,seconds)
            self.start_drag_frame();return
        if self.preview_key:self.canvas.seek(seconds);return
        self.scrub_serial+=1
        self.scrub_active=True
        if self.scrub_timer:GLib.source_remove(self.scrub_timer)
        self.scrub_timer=GLib.timeout_add(20,self.source_scrub_frame if source else self.scrub_frame,self.scrub_serial,seconds)

    def cancel_scrub(self):
        if hasattr(self,'crop_tools'):self.crop_tools.close()
        self.scrub_serial+=1;self.scrub_active=False
        self._drag_scrubbing=False;self._scrub_settling=False;self._position_target=None;self._drag_frame_pending=None
        if self._drag_frame_cancel:self._drag_frame_cancel.set()
        if self.scrub_timer:GLib.source_remove(self.scrub_timer);self.scrub_timer=0

    def begin_scrub(self):
        playing=self.canvas.playing
        self.cancel_scrub();self._drag_scrubbing=True;self.scrub_active=True;self._scrub_resume=playing
        self.canvas.pause();self.update_play_button(False)

    def end_scrub(self,seconds):
        resume=self._scrub_resume
        if not resume and not self.preview_key:
            self.seek(seconds)
            self._drag_scrubbing=False;self._scrub_settling=True
            return
        self.cancel_scrub()
        self.seek(seconds)
        if resume:
            if self.preview_key:self.canvas.play();self.update_play_button(True)
            else:self.preview()

    def start_drag_frame(self):
        if self.closed or not (self._drag_scrubbing or self._scrub_settling) or self._drag_frame_busy or not self._drag_frame_pending:return
        serial,seconds=self._drag_frame_pending;self._drag_frame_pending=None
        if self.canvas.gl_ready and realtime_player.supports(self.project):
            self._drag_frame_busy=True
            def run_gpu_scrub():
                self._drag_frame_busy=False
                if self.closed:return False
                current=serial==self._drag_frame_serial
                if (current or self._drag_scrubbing) and (self._drag_scrubbing or self._scrub_settling) and not self.layer_tools.drag:
                    fast=bool(self._drag_scrubbing)
                    if self.canvas.scrub_project(self.project,seconds,fast=fast):
                        text=self._preview_status_text(scrubbing=fast,used_proxy=False)
                        self.preview_label.set_text(text)
                        self.preview_label.set_tooltip_text(text+' — original media decoded directly on GPU.')
                    if self._scrub_settling and current:
                        self._scrub_settling=False;self._position_target=None
                self.start_drag_frame()
                return False
            GLib.idle_add(run_gpu_scrub)
            return
        self._drag_frame_busy=True;cancel=threading.Event();self._drag_frame_cancel=cancel
        snapshot=copy.deepcopy(self.project);duration=model.project_duration(snapshot);preview_edge=self.canvas.preview_edge
        def finish(picture,error):
            self._drag_frame_busy=False;self._drag_frame_cancel=None
            if self.closed:return False
            current=serial==self._drag_frame_serial
            # While the pointer is moving, show completed frames instead of
            # starving the preview whenever a newer request is already queued.
            # Once released, only the final target may replace the picture.
            if not cancel.is_set() and not self.layer_tools.drag and (current or self._drag_scrubbing) and (self._drag_scrubbing or self._scrub_settling):
                if picture:
                    self.canvas.set_composed_frame(picture,duration)
                    text=self._preview_status_text(scrubbing=self._drag_scrubbing,used_proxy=picture.get('used_proxy'))
                    self.preview_label.set_text(text)
                    self.preview_label.set_tooltip_text(text+' — exports always use original media.')
                elif error and not isinstance(error,engine.RenderCancelled):self.set_status(str(error))
                if self._scrub_settling and current:
                    self._scrub_settling=False;self._position_target=None
            # Finish the current frame before taking the newest pointer time.
            # This keeps continuous movement from starving the frame worker.
            self.start_drag_frame()
            return False
        def work():
            try:picture=self.scrub_session.frame(snapshot,seconds,cancel,preview_edge=preview_edge);error=None
            except Exception as problem:picture=None;error=problem
            GLib.idle_add(finish,picture,error)
        self.frame_pool.submit(work)

    def scrub_frame(self,serial,seconds):
        self.scrub_timer=0
        if self.closed or serial!=self.scrub_serial:return False
        if self.project['clips']:
            playing=self.canvas.playing
            if not playing:
                self._drag_frame_serial+=1
                self._drag_frame_pending=(self._drag_frame_serial,seconds)
                self._scrub_settling=True
                self.start_drag_frame()
                return False
            if self.canvas.realtime:
                self.canvas.seek(seconds)
            else:
                self.canvas.load_project(self.project,seconds,autoplay=playing)
            self._position_target=None
            self.update_play_button(playing)
        return False

    def source_scrub_frame(self,serial,seconds):
        self.scrub_timer=0
        if self.closed or serial!=self.scrub_serial:return False
        candidates=[(c,t) for c,t in zip(self.project['clips'],model.timeline(self.project)) if t['start']<=seconds<t['start']+t['duration']]
        if not candidates:return False
        item,timing=candidates[-1];item=copy.deepcopy(item)
        overlays=[copy.deepcopy(layer) for layer in self.project.get('layers',[]) if layer['kind']=='video' and layer['start']<=seconds<layer['end']]
        raw_edge=self.canvas.preview_edge
        overlay_frames=[];preview_edge=(raw_edge if isinstance(raw_edge,int) and raw_edge>0 else max(self.project['width'],self.project['height']))
        if model.is_card(item) and not overlays:
            pix=GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB,False,8,64,64)
            pix.fill(int(item['color'][1:]+'ff',16))
            self.display_still(pix,item);return False
        at=item.get('in',0)+(seconds-timing['start'])*item.get('speed',1)
        target=self.temp/f'scrub-{serial}.png'
        is_image=model.is_image(item)
        is_card=model.is_card(item)
        use_base_render=(not is_card and not is_image and watermark.active(item))
        base_snapshot=None
        if use_base_render:
            base_snapshot=copy.deepcopy(self.project)
            base_snapshot['layers']=[];base_snapshot['captions']=[]
        base_result={'pixbuf':None,'composed_base':False}
        def finish(error):
            if not self.closed and serial==self.scrub_serial and not self.preview_key and not self.canvas.live:
                if error:self.set_status(str(error))
                else:
                    for layer_id,path in overlay_frames:
                        self.layer_tools.assets[layer_id]=GdkPixbuf.Pixbuf.new_from_file(str(path))
                    if base_result['composed_base'] and base_result['pixbuf'] is not None:
                        self.canvas.set_still(base_result['pixbuf'],fit='fit')
                    elif base_result['pixbuf'] is not None:
                        self.display_still(base_result['pixbuf'],item)
                    elif target.is_file():
                        self.display_still(GdkPixbuf.Pixbuf.new_from_file(str(target)),item)
                    self.preview_label.set_text('Editing frame · press play for full mix')
            target.unlink(missing_ok=True)
            for _,path in overlay_frames:path.unlink(missing_ok=True)
            return False
        def work():
            if serial!=self.scrub_serial:return
            try:
                if is_card:
                    pix=GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB,False,8,64,64)
                    pix.fill(int(item['color'][1:]+'ff',16))
                    base_result['pixbuf']=pix
                elif is_image:
                    base_result['pixbuf']=GdkPixbuf.Pixbuf.new_from_file_at_scale(item['path'],preview_edge,preview_edge,True).apply_embedded_orientation()
                elif use_base_render:
                    pic=engine.preview_frame(base_snapshot,seconds,preview_edge=preview_edge,auto_proxy=self._auto_proxy)
                    base_result['pixbuf']=GdkPixbuf.Pixbuf.new_from_bytes(
                        GLib.Bytes.new(pic['pixels']),GdkPixbuf.Colorspace.RGB,False,8,
                        pic['width'],pic['height'],pic.get('stride',pic['width']*3))
                    base_result['composed_base']=True
                else:
                    engine.thumbnail(item['path'],target,at=at,width=preview_edge,height=preview_edge)
                for layer in overlays:
                    if serial!=self.scrub_serial:break
                    frame=self.temp/f'overlay-{layer["id"]}-{serial}.png'
                    position=min(layer['duration']-min(.04,layer['duration']/2),layer.get('in',0)+(seconds-layer['start'])*layer.get('speed',1))
                    engine.thumbnail(layer['path'],frame,at=max(0,position),width=preview_edge,height=preview_edge)
                    overlay_frames.append((layer['id'],frame))
                error=None
            except Exception as e:error=e
            GLib.idle_add(finish,error)
        self.pool.submit(work)
        return False

    def preview(self):
        self.crop_tools.finish(render_frame=False)
        if not self.project['clips'] or self.busy:return
        self.cancel_scrub();self.adapt_frame_rate();self.preview_key=None
        self.scrub_session.close()
        start=0 if self.playhead>=model.project_duration(self.project)-.1 else self.playhead
        self.canvas.load_project(self.project,start,autoplay=True)
        self.update_play_button(self.canvas.playing)
        if self.canvas.realtime:
            self.playback_loading(False)
            self.set_status('Realtime GPU playback — reading original media directly with no proxies or buffering.')
        else:
            self.set_status('Live playback. If your project stutters, use Project → Render smooth preview.')

    def render_preview(self):
        self.crop_tools.finish(render_frame=False)
        if not self.project['clips'] or self.busy:return
        self.adapt_frame_rate();self.cancel_scrub()
        render_project={k:v for k,v in self.project.items() if k!='timeline_order'}
        key=hashlib.sha256((json.dumps(render_project,sort_keys=True)+str(self.canvas.preview_edge)).encode()).hexdigest()
        target=self.temp/(key+'.mp4')
        if target.exists():self.preview_done(str(target),key);return
        self.render_job(str(target),True,lambda path:self.preview_done(path,key))

    def preview_done(self,path,key):
        self.preview_key=key;self.canvas.load(path,autoplay=True);self.canvas.composited=True;self.update_play_button(True)
        self.preview_label.set_text('Rendered preview');self.set_status('Preview ready. Click the timeline ruler to seek.')

    def export(self):
        if self.busy or not self.project['clips']:return
        self.adapt_frame_rate()
        dialog=Gtk.Dialog(title='Export your video',transient_for=self,modal=True)
        dialog.add_buttons('Cancel',Gtk.ResponseType.CANCEL,'Choose save location',Gtk.ResponseType.OK)
        content=dialog.get_content_area();content.set_spacing(12);content.set_border_width(22)
        content.pack_start(label(f'{self.project["width"]} × {self.project["height"]} · {self.project["fps"]:g} fps','section'),False,False,0)
        quality=Gtk.ComboBoxText()
        for key,text in [('master','Maximum quality · MP4'),('high','High quality · MP4'),('smaller','Smaller file · MP4'),('lossless','Lossless master · MKV · very large')]:quality.append(key,text)
        quality.set_active_id('master');self.export_quality_combo=quality;content.pack_start(quality,False,False,0)
        content.pack_start(label('Encoding','section'),False,False,0)
        encoding=Gtk.ComboBoxText()
        for key,text in [('auto','Automatic · graphics hardware when available'),('software','Software')]:encoding.append(key,text)
        remembered_encoding=self.preferences.get('export_encoding','software')
        encoding.set_active_id(remembered_encoding if remembered_encoding in engine.EXPORT_ENCODINGS else 'software')
        self.export_encoding_combo=encoding;content.pack_start(encoding,False,False,0)
        encoding_hint=label('','muted');encoding_hint.set_line_wrap(True);encoding_hint.set_max_width_chars(58)
        content.pack_start(encoding_hint,False,False,0)
        content.pack_start(label('Export speed','section'),False,False,0)
        speed=Gtk.ComboBoxText()
        for key,text in [('fast','Fast'),('balanced','Balanced'),('compact','Efficient compression · slower')]:speed.append(key,text)
        remembered=self.preferences.get('export_speed','fast')
        speed.set_active_id(remembered if isinstance(remembered,str) and remembered in engine.EXPORT_PRESETS else 'fast')
        self.export_speed_combo=speed;content.pack_start(speed,False,False,0)
        speed_hint=label('','muted');speed_hint.set_line_wrap(True);speed_hint.set_max_width_chars(58)
        content.pack_start(speed_hint,False,False,0)
        hint=label('','muted');hint.set_line_wrap(True);hint.set_max_width_chars(58);content.pack_start(hint,False,False,0)
        def update_quality_hint(*args):
            lossless=quality.get_active_id()=='lossless'
            encoding.set_sensitive(not lossless)
            encoding_hint.set_text('Lossless master uses its own software encoder.' if lossless else
                'Test graphics hardware before exporting; retry with software if needed. Quality and file size can differ from Software. Effects still use the CPU.' if encoding.get_active_id()=='auto' else
                'Use software compression with the same quality and speed controls as before.')
            speed.set_sensitive(not lossless)
            speed_hint.set_text('Export speed applies to MP4. Lossless master uses its own encoder.' if lossless else {
                'fast':'Spend less time compressing. File size and fine detail can differ from Balanced at the same quality setting.',
                'balanced':'Balance export time and compression efficiency.',
                'compact':'Spend more time compressing for better efficiency. A smaller file is not guaranteed at the same quality setting.'}[speed.get_active_id()])
            hint.set_text('Lossless FFV1 video and float PCM audio preserve the composed output. Canvas scaling, effects and 8-bit YUV color conversion still apply. Very large files; use MP4 for social uploads.' if lossless else 'Export reads your originals with saved clip crops at the selected canvas size. Maximum quality minimizes compression changes; MP4 is not lossless. View magnification and preview resolution do not affect export.')
        quality.connect('changed',update_quality_hint);speed.connect('changed',update_quality_hint);encoding.connect('changed',update_quality_hint);update_quality_hint()
        dialog.show_all();response=dialog.run();q=quality.get_active_id();export_speed=speed.get_active_id();export_encoding=encoding.get_active_id();dialog.destroy()
        if response!=Gtk.ResponseType.OK:return
        save=file_chooser(self,'Save finished video',Gtk.FileChooserAction.SAVE,'Export')
        save.set_do_overwrite_confirmation(True)
        safe_name=''.join(c for c in self.project['name'] if c.isalnum() or c in ' -_').strip() or 'My video'
        extension='.mkv' if q=='lossless' else '.mp4'
        save.set_current_name(safe_name+extension)
        path=save.get_filename() if save.run()==Gtk.ResponseType.ACCEPT else None;save.destroy()
        if not path:return
        if not path.lower().endswith(extension):
            path+=extension
            if Path(path).exists() and not self.confirm_replace(path):return
        if q!='lossless':
            try:self.preferences.set('export_speed',export_speed)
            except OSError:pass
            try:self.preferences.set('export_encoding',export_encoding)
            except OSError:pass
        self.render_job(path,False,self.export_done,quality=q,speed=export_speed,encoding=export_encoding)

    def render_job(self,path,preview,done,quality='high',speed='fast',encoding='software'):
        self.crop_tools.finish(render_frame=False)
        try:model.validate_project(self.project)
        except Exception as e:self.error(str(e));return
        # Pausing retains the decoder/filter graph and its queued frames. Stop
        # it before export, but leave the displayed picture and playhead intact.
        live=self.canvas._live
        self.cancel_scrub();self.canvas.stop();self.preview_key=None
        self.scrub_session.close()
        self.update_play_button(False);self.set_busy(True);snapshot=copy.deepcopy(self.project)
        if self.project_path:snapshot['_project_path']=str(Path(self.project_path).resolve())
        self.cancel_event=threading.Event();preview_edge=self.canvas.preview_edge
        dialog=Gtk.Dialog(title='Preparing preview' if preview else 'Exporting video',transient_for=self,modal=True)
        dialog.set_default_size(480,-1);dialog.add_button('Cancel',Gtk.ResponseType.CANCEL)
        content=dialog.get_content_area();content.set_border_width(22);content.set_spacing(12)
        content.pack_start(label('Bringing your story together','section'),False,False,0)
        info=label('Preparing clips…','muted');info.set_line_wrap(True);info.set_max_width_chars(60);content.pack_start(info,False,False,0)
        bar=Gtk.ProgressBar();bar.set_show_text(True);content.pack_start(bar,False,False,0)
        def cancel(*args):
            self.cancel_event.set();info.set_text('Cancelling…');dialog.set_response_sensitive(Gtk.ResponseType.CANCEL,False)
            return True
        dialog.connect('response',cancel);dialog.connect('delete-event',cancel);dialog.show_all()
        def progress_update(value,message):
            if not self.closed and self.busy:bar.set_fraction(min(1,max(0,value)));bar.set_text(f'{int(value*100)}%');info.set_text(message)
            return False
        def progress(value,message):GLib.idle_add(progress_update,value,message)
        def finish(error):
            dialog.destroy();self.set_busy(False);self.cancel_event=None
            if error:
                if isinstance(error,engine.RenderCancelled):self.set_status('Cancelled. Your original files are unchanged.')
                else:self.error(str(error))
            else:done(path)
            return False
        def work():
            proxy_suspended=False
            try:
                # Wait in the worker, not GTK, until the former live decoder,
                # any cancelled scrub frame, and any background proxy encoder
                # have released their FFmpeg processes before export starts.
                if live:
                    live.thread.join(timeout=8)
                    if live.thread.is_alive():raise engine.RenderError('The preview is still stopping. Please try exporting again.')
                try:self.frame_pool.submit(lambda:None).result(timeout=8)
                except TimeoutError:raise engine.RenderError('The preview frame is still stopping. Please try exporting again.') from None
                self.proxy_manager.suspend_for_export(timeout=8.0)
                proxy_suspended=True
                engine.render(snapshot,path,preview=preview,progress=progress,cancel=self.cancel_event,quality=quality,preview_edge=preview_edge,speed=speed,encoding=encoding);error=None
            except Exception as e:error=e
            finally:
                if proxy_suspended:self.proxy_manager.resume_after_export()
            GLib.idle_add(finish,error)
        self.pool.submit(work)

    def export_done(self,path):
        self.set_status(f'Video exported: {path}')
        dialog=Gtk.MessageDialog(transient_for=self,modal=True,message_type=Gtk.MessageType.INFO,buttons=Gtk.ButtonsType.NONE,text='Your video is ready')
        dialog.format_secondary_text(path);dialog.add_button('Close',Gtk.ResponseType.CLOSE);dialog.add_button('Open video',Gtk.ResponseType.OK)
        response=dialog.run();dialog.destroy()
        if response==Gtk.ResponseType.OK:platform_compat.open_path(path,self)

    def set_busy(self,busy):
        self.busy=busy;self.editor.set_sensitive(not busy);self.header.set_sensitive(not busy);self.update_title()

    def set_status(self,text):self.status.set_text(text)

    def save(self,save_as=False):
        self.crop_tools.finish()
        if self.busy:return False
        path=None if save_as else self.project_path
        if not path:
            dialog=file_chooser(self,'Save project',Gtk.FileChooserAction.SAVE,'Save')
            dialog.set_do_overwrite_confirmation(True);dialog.set_current_name('My story'+storage.PROJECT_EXTENSION)
            path=dialog.get_filename() if dialog.run()==Gtk.ResponseType.ACCEPT else None;dialog.destroy()
            if not path:return False
            if not path.lower().endswith(storage.PROJECT_EXTENSIONS):
                path+=storage.PROJECT_EXTENSION
                if Path(path).exists() and not self.confirm_replace(path):return False
        try:
            model.save_project(self.project,path);self.project_path=path;self.saved=json.dumps(self.project,sort_keys=True);self.update_title()
            self.recovery.clear();self.set_status(f'Project saved: {path}. Open project restores media, timeline, effects and captions.');return True
        except Exception as e:self.error(str(e));return False

    def save_as(self):
        return self.save(save_as=True)

    def open_project(self,path=None):
        if self.busy or not self.confirm_discard():return
        if not path:
            dialog=file_chooser(self,'Open project',Gtk.FileChooserAction.OPEN,'Open')
            filt=Gtk.FileFilter();filt.set_name('ClipCanvas projects (*.clip, *.clipcanvas, *.json)')
            filt.add_custom(Gtk.FileFilterFlags.FILENAME,
                lambda info: info.filename.lower().endswith((*storage.PROJECT_EXTENSIONS,'.json')))
            dialog.add_filter(filt)
            path=dialog.get_filename() if dialog.run()==Gtk.ResponseType.ACCEPT else None;dialog.destroy()
        if not path:return
        try:project=model.load_project(path)
        except Exception as e:self.error(str(e));return
        if self._expanded_view is not None:
            self.toggle_expanded_preview()
        self.proxy_manager.reset()
        self.canvas.set_still(None);self.canvas.reset_view();self.project=project;self.project_path=path;self.saved=json.dumps(project,sort_keys=True)
        self.recovery.clear();self.cancel_scrub()
        self.history=[];self.future=[];self.selected=None;self.selection.clear();self.preview_key=None;self.playhead=0
        self.sync_project_widgets();self.stack.set_visible_child_name('editor');self.use_project_workspace();self.refresh()
        for kind in ('clips','audio'):
            for item in project[kind]:self.load_asset(item,kind)
        for asset in project.get('assets',[]):
            self.load_asset({**asset,'in':0},'audio' if asset['kind']=='audio' else 'clips')
        for item in project.get('layers',[]):
            self.layer_tools.load_asset(item)
            if item.get('kind')=='video':self.load_asset(item,'clips')
        self.show_selected_still()
        self.adapt_frame_rate();self.schedule_proxies();self.set_status('Project opened. Press play to preview.')

    def autosave(self):
        if self.closed:return False
        try:
            if json.dumps(self.project,sort_keys=True)!=self.saved:
                self.recovery.write(self.project,self.project_path)
            else:self.recovery.clear()
        except Exception as e:self.set_status(f'Could not save recovery copy: {e}')
        return True

    def recover_project(self):
        if self.busy or not self.confirm_discard():return
        choices=[]
        for path in self.recovery.available()[:50]:
            try:
                project,original=self.recovery.read(path);choices.append((path,project,original))
            except (ValueError,OSError):continue
        if not choices:self.set_status('No recoverable unsaved projects were found.');return
        dialog=Gtk.Dialog(title='Recover an unsaved project',transient_for=self,modal=True)
        dialog.add_buttons('Cancel',Gtk.ResponseType.CANCEL,'Recover',Gtk.ResponseType.OK)
        content=dialog.get_content_area();content.set_border_width(20);content.set_spacing(10)
        content.pack_start(label('Recovery copies are saved every 30 seconds.','muted'),False,False,0)
        combo=Gtk.ComboBoxText()
        from datetime import datetime
        for i,(path,project,_) in enumerate(choices):
            date=datetime.fromtimestamp(path.stat().st_mtime).strftime('%d %b %H:%M')
            combo.append(str(i),f'{project["name"]} · {date}')
        combo.set_active(0);content.pack_start(combo,False,False,0);dialog.show_all()
        response=dialog.run();index=combo.get_active();dialog.destroy()
        if response!=Gtk.ResponseType.OK:return
        old,project,original=choices[index]
        if self._expanded_view is not None:
            self.toggle_expanded_preview()
        self.proxy_manager.reset()
        self.cancel_scrub();self.canvas.set_still(None);self.canvas.reset_view();self.project=project;self.project_path=original;self.saved=''
        self.selected=None;self.selection=set();self.history=[];self.future=[];self.preview_key=None;self.playhead=0
        self.sync_project_widgets();self.stack.set_visible_child_name('editor');self.use_project_workspace();self.refresh()
        for kind in ('clips','audio'):
            for item in project[kind]:self.load_asset(item,kind)
        # Preserve the previous snapshot until a new one has been saved successfully.
        for asset in project.get('assets',[]):
            self.load_asset({**asset,'in':0},'audio' if asset['kind']=='audio' else 'clips')
        for item in project.get('layers',[]):
            self.layer_tools.load_asset(item)
            if item.get('kind')=='video':self.load_asset(item,'clips')
        self.schedule_proxies()
        try:self.recovery.write(project,original);old.unlink()
        except OSError as e:self.set_status(f'Recovered; save your project now: {e}');return
        self.set_status('Unsaved project recovered. Save to keep it, or relink any missing media.')

    def collect_media(self):
        if self.busy:return
        dialog=file_chooser(self,'Save portable copy in a new folder',Gtk.FileChooserAction.SAVE,'Collect project and media')
        dialog.set_current_name('ClipCanvas portable project')
        path=dialog.get_filename() if dialog.run()==Gtk.ResponseType.ACCEPT else None;dialog.destroy()
        if not path:return
        snapshot=copy.deepcopy(self.project);self.set_busy(True);self.set_status('Copying original media into the portable project folder…')
        def finish(result,error):
            if self.closed:return False
            self.set_busy(False)
            if error:self.error(str(error))
            else:self.set_status(f'Portable copy ready: {result}. Move the entire folder to your other computer.')
            return False
        def work():
            try:result=storage.collect_project(snapshot,path);error=None
            except Exception as e:result=None;error=e
            GLib.idle_add(finish,result,error)
        self.pool.submit(work)

    def relink_media(self):
        if self.busy:return
        missing=sorted({item['path'] for item in model.media_items(self.project) if not Path(item['path']).is_file()})
        if not missing:self.set_status('All source media files are available.');return
        replacements={}
        for old in missing:
            dialog=file_chooser(self,f'Locate {Path(old).name}',Gtk.FileChooserAction.OPEN,'Use this file')
            path=dialog.get_filename() if dialog.run()==Gtk.ResponseType.ACCEPT else None;dialog.destroy()
            if not path:return
            replacements[old]=path
        snapshot=copy.deepcopy(self.project);self.set_busy(True);self.set_status('Checking replacement media…')
        def finish(project,error):
            self.set_busy(False)
            if error:self.error(str(error));return False
            self.checkpoint();self.project=project;self.changed()
            for kind in ('clips','audio'):
                for item in project[kind]:self.load_asset(item,kind)
            self.layer_tools.assets.clear()
            for asset in project.get('assets',[]):
                self.load_asset({**asset,'in':0},'audio' if asset['kind']=='audio' else 'clips')
            for item in project.get('layers',[]):
                self.layer_tools.load_asset(item)
                if item.get('kind')=='video':self.load_asset(item,'clips')
            self.set_status('Media relinked. Save the project to keep the new locations.');return False
        def work():
            try:
                image_paths={i['path'] for i in snapshot.get('clips',[])+snapshot.get('layers',[])+snapshot.get('assets',[]) if model.is_image(i)}
                sound_paths={item.get('sound_effect',{}).get('path') for item in snapshot.get('layers',[])+snapshot.get('captions',[])
                             if item.get('sound_effect',{}).get('preset')=='file'}
                metadata={old:engine.probe(new) for old,new in replacements.items() if old not in image_paths or old in sound_paths}
                for old in image_paths & replacements.keys():engine.probe_image(replacements[old])
                for kind in ('clips','audio'):
                    for item in snapshot[kind]:
                        if model.is_card(item):continue
                        old=item['path']
                        if old not in replacements:continue
                        if model.is_image(item):
                            item['path']=str(Path(replacements[old]).resolve());continue
                        meta=metadata[old]
                        if not meta['has_video' if kind=='clips' else 'has_audio'] or meta['duration']+.001<item['out']:
                            raise ValueError(f'{Path(replacements[old]).name} does not contain the required media or is too short for the saved trim points.')
                        item['path']=str(Path(replacements[old]).resolve());item['duration']=meta['duration']
                        if kind=='clips':item['source_fps']=meta['fps']
                for item in snapshot.get('layers',[]):
                    old=item.get('path')
                    if old not in replacements:continue
                    if item['kind']=='video':
                        meta=metadata[old]
                        if not meta['has_video'] or meta['duration']<=item.get('in',0):raise ValueError('The replacement overlay video is too short or has no video stream.')
                        item['duration']=meta['duration']
                    item['path']=str(Path(replacements[old]).resolve())
                for item in snapshot.get('layers',[])+snapshot.get('captions',[]):
                    sound=item.get('sound_effect',{});old=sound.get('path')
                    if sound.get('preset')!='file' or old not in replacements:continue
                    if not metadata[old]['has_audio']:raise ValueError('The replacement layer sound has no audio stream.')
                    sound['path']=str(Path(replacements[old]).resolve())
                for asset in snapshot.get('assets',[]):
                    old=asset['path']
                    if old in replacements:
                        asset['path']=str(Path(replacements[old]).resolve())
                        if asset['kind']!='image':
                            meta=metadata[old]
                            if not meta['has_video' if asset['kind']=='video' else 'has_audio']:raise ValueError('Replacement library media has the wrong type.')
                            asset['duration']=meta['duration'];asset['source_fps']=meta['fps']
                model.validate_project(snapshot);error=None
            except Exception as e:error=e
            GLib.idle_add(finish,snapshot,error)
        self.pool.submit(work)

    def confirm_discard(self):
        if json.dumps(self.project,sort_keys=True)==self.saved:return True
        dialog=Gtk.MessageDialog(transient_for=self,modal=True,message_type=Gtk.MessageType.QUESTION,buttons=Gtk.ButtonsType.NONE,text='Save your project first?')
        dialog.format_secondary_text('Your unsaved changes will be lost if you discard them.')
        dialog.add_buttons('Cancel',Gtk.ResponseType.CANCEL,'Discard',Gtk.ResponseType.REJECT,'Save',Gtk.ResponseType.ACCEPT)
        response=dialog.run();dialog.destroy()
        return self.save() if response==Gtk.ResponseType.ACCEPT else response==Gtk.ResponseType.REJECT

    def confirm_replace(self,path):
        dialog=Gtk.MessageDialog(transient_for=self,modal=True,message_type=Gtk.MessageType.QUESTION,buttons=Gtk.ButtonsType.NONE,text='Replace the existing file?')
        dialog.format_secondary_text(path);dialog.add_buttons('Cancel',Gtk.ResponseType.CANCEL,'Replace',Gtk.ResponseType.ACCEPT)
        response=dialog.run();dialog.destroy();return response==Gtk.ResponseType.ACCEPT

    def error(self,message):
        dialog=Gtk.MessageDialog(transient_for=self,modal=True,message_type=Gtk.MessageType.ERROR,buttons=Gtk.ButtonsType.CLOSE,text='Something needs attention')
        dialog.format_secondary_text(str(message)[-3500:]);dialog.run();dialog.destroy()

    def help(self):
        dialog=Gtk.MessageDialog(transient_for=self,modal=True,message_type=Gtk.MessageType.INFO,buttons=Gtk.ButtonsType.CLOSE,text='A simple way to make your video')
        dialog.format_secondary_text('1. Choose your canvas and import media. Click assets to add timeline copies; drag clips to reorder.\n2. Select a clip, then Edit, Picture or Audio for its settings.\n3. Click a round clip join to add or change a transition.\n4. Right-click a clip for grouped Edit, Picture, Audio, Motion, Arrange and Insert commands.\n5. Add WAV or other soundtracks; select and drag fade handles. Right-click → Audio → Voice effects for echo, gain, tone and compression; compare with/without effects before applying.\n6. In Layers, add text, images/logos, or overlay video. Text has four editable style presets. Select a logo for opacity and Full video; drag on the canvas to position.\n7. In Captions, Generate from speech, then select a cue to correct words/timing. Import/export SRT is also available.\n8. Select a timeline item and use Up / Down to arrange its row.\n9. Preview your complete mix, then Export.\n\nDrag edges to trim, the ruler to scrub, or the divider to resize the timeline.\nThe folder button shows or hides your media browser.\n\nCtrl+S Save · Ctrl+Shift+S Save as · Ctrl+O Open\nCtrl+C/V Copy/paste · Ctrl+X Cut · Delete Remove · Ctrl+A Select all\nShift+right-click Select all videos/audio · Ctrl+click Toggle · Shift+click Range\nCtrl+wheel Zoom timeline or preview under pointer · Ctrl+Z Undo · S Split\n\nProject menu: portable copy, relink media, recover unsaved edits.\nRecovery copies save every 30 seconds. Original media is not backed up.\nScrubbing shows composed frames; Preview includes effects and mixed sound.\nExports read originals. Soundtracks stop at the video end.\n\nClipCanvas '+__version__)
        dialog.run();dialog.destroy()

    def keypress(self,w,event):
        if self.busy:return False
        ctrl=event.state&Gdk.ModifierType.CONTROL_MASK;shift=event.state&Gdk.ModifierType.SHIFT_MASK
        name=Gdk.keyval_name(event.keyval).lower();focus=self.get_focus()
        typing=isinstance(focus,(Gtk.Entry,Gtk.SpinButton,Gtk.TextView))
        if name=='escape' and self.properties_popover.get_mapped():
            self.properties_popover.popdown();return True
        if self.crop_tools.active and not typing and name in ('return','kp_enter','escape'):
            self.crop_tools.finish(cancel_drag=name=='escape');return True
        if name=='escape' and self._expanded_view is not None:
            if self._preview_seek_drag:self.preview_seek_end(self.preview_seek,None)
            else:self.toggle_expanded_preview()
            return True
        if ctrl:
            if name=='s':self.save_as() if shift else self.save();return True
            if name=='o':self.open_project();return True
            if typing:return False
            if name=='z':self.redo() if shift else self.undo();return True
            if name=='c':self.copy_selection();return True
            if name=='x':self.copy_selection(cut=True);return True
            if name=='v':self.paste_selection();return True
            if name=='a':self.select_all();return True
        if not typing:
            if name in ('delete','kp_delete'):
                asset_id=self.focused_asset()
                if asset_id is not None:self.remove_asset(asset_id)
                elif focus is None or not (focus==self.assets or focus.is_ancestor(self.assets)):self.remove()
                return True
            if name=='space':self.toggle_play();return True
            if name=='s' and not ctrl:self.split_selected();return True
        return False

    def close_request(self,*args):
        if self.busy:self.set_status('Finish or cancel the current operation before closing.');return True
        if not self.confirm_discard():return True
        self.cleanup();Gtk.main_quit();return False

    def cleanup(self):
        if getattr(self.layer_tools,'speech_cancel',None) is not None:
            self.layer_tools.speech_cancel.set()
            self.layer_tools.speech_dialog.destroy()
        self.cancel_workspace_restore()
        self._asset_cancel.set()
        self.layer_tools.stop_sound_preview()
        for timer in (self.autosave_timer,self.scrub_timer):
            if timer:GLib.source_remove(timer)
        self.recovery.clear();self.cancel_scrub()
        self.scrub_session.close()
        self.closed=True;self.canvas.stop();self.proxy_manager.close(timeout=5.0)
        self.pool.shutdown(wait=False,cancel_futures=True)
        self.frame_pool.shutdown(wait=False,cancel_futures=True)
        # Workers may still be finishing thumbnails; remove their temp directory after they exit.
        def clean():self.pool.shutdown(wait=True);self.frame_pool.shutdown(wait=True);shutil.rmtree(self.temp,ignore_errors=True)
        threading.Thread(target=clean,daemon=True).start()

def main():
    if not Gdk.Screen.get_default():
        print('ClipCanvas needs a graphical desktop session.',file=sys.stderr);return 1
    platform_compat.configure_windows_desktop()
    provider=ui_theme.install()
    GLib.set_prgname('clipcanvas');GLib.set_application_name('ClipCanvas')
    window=ClipCanvasWindow()
    if len(sys.argv)>1 and Path(sys.argv[1]).is_file():window.open_project(sys.argv[1])
    Gtk.main();return 0

if __name__=='__main__':raise SystemExit(main())
