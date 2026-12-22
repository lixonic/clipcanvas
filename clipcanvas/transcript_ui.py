"""Review a transcript selection without modifying the editor until Apply."""
import copy

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Pango

from . import captions, model, transcript
from .player import VideoCanvas


def edit_transcript(editor, index, force=False):
    from . import transcript_cache
    if editor.busy:
        return
    original = editor.project
    if editor.canvas.playing:
        editor.toggle_play()
    clip = original['clips'][index]
    row = model.timeline(original)[index]
    start, stop = row['start'], row['start'] + row['duration']
    overlap = [c for c in original['captions'] if c['start'] < stop and c['end'] > start]
    settings = editor.layer_tools.generation_settings()

    def generated(result):
        if editor.project is not original:
            editor.set_status('Project changed. Open the transcript again.')
            return
        staged = copy.deepcopy(original)
        staged['captions'] = [c for c in staged['captions'] if c not in overlap]
        # Keep the parts of captions outside this clip when a split bisects a cue.
        for cue in overlap:
            for a, b in ((cue['start'], start), (stop, cue['end'])):
                if b <= a:
                    continue
                if not transcript.words(cue):
                    editor.error('Split the untimed caption at the clip boundary before replacing it.')
                    return
                fragment = transcript_cache.place({'captions':[cue]}, {'in':a, 'out':b}, a)
                staged['captions'].extend(fragment)
        staged['captions'].extend(result['captions'])
        staged['captions'].sort(key=lambda c: c['start'])
        if result['language'] == 'ml' and staged['caption_style']['font_family'] in ('Sans', 'Serif', 'Sans Serif'):
            staged['caption_style']['font_family'] = 'Noto Sans Malayalam'
        if not transcript.clip_words(staged, index):
            editor.error('No timed speech found. Try another language or clip.')
            return
        review(editor, index, staged)

    if not force:
        try:
            fingerprint = transcript_cache.key(clip, settings['language'], settings['model_name'])
        except OSError as error:
            editor.error(str(error))
            return
        cached = transcript_cache.lookup(original, fingerprint)
        if cached:
            items = transcript_cache.place(cached, clip, start)
            if items and overlap and [transcript.words(c) for c in overlap] == [transcript.words(c) for c in items]:
                review(editor, index, original)
                return
            generated(dict(captions=items, language=cached['language']))
            return
        if not original.get('transcripts') and overlap and all(transcript.words(c) for c in overlap) and transcript.clip_words(original,index):
            review(editor, index, original)
            return
    dialog = Gtk.Dialog(title='Edit via Transcript', transient_for=editor, modal=True)
    dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
    dialog.add_button('Regenerate transcript' if force else 'Generate transcript', Gtk.ResponseType.OK)
    box = dialog.get_content_area()
    box.set_border_width(16)
    box.set_spacing(10)
    language = Gtk.ComboBoxText()
    for code, name in captions.LANGUAGES:
        language.append(code, name)
    if not language.set_active_id(settings['language'] or ''):
        language.set_active(0)
    box.add(Gtk.Label(label='Transcribe the full source locally for reuse across edits.\nSave the project to keep it. First use may download a speech model.'))
    box.add(language)
    if overlap:
        box.add(Gtk.Label(label='Applying a cut will replace captions in this clip.'))
    dialog.show_all()
    answer = dialog.run()
    code = language.get_active_id() or None
    dialog.destroy()
    if answer != Gtk.ResponseType.OK:
        return
    if code != settings['language']:
        settings.update(language=code,model_name=captions.model_for_language(settings['model_name'],code))
        try:
            editor.preferences.set('caption_generation',settings)
        except OSError as error:
            editor.error(str(error))
            return
        editor.layer_tools.sync_caption_language()
    editor.layer_tools.generate_job(model_name=settings['model_name'], language=code,
                                    clip_index=index, on_result=generated, force=force)


def review(editor, index, project):
    original = editor.project
    dialog = Gtk.Dialog(title='Edit via Transcript', transient_for=editor, modal=True,
                        destroy_with_parent=True)
    monitor = editor.get_display().get_monitor_at_window(editor.get_window())
    area = monitor.get_workarea()
    width = min(1180, int(area.width*.92))
    dialog.set_default_size(width, min(820, int(area.height*.87)))
    dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
    apply = dialog.add_button('Apply cuts', Gtk.ResponseType.OK)
    box = dialog.get_content_area()
    box.set_border_width(12)
    box.set_spacing(10)
    panes = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
    box.pack_start(panes, True, True, 0)
    left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    panes.pack1(left, True, False)
    panes.pack2(right, True, False)
    panes.set_position(int(width*.45))
    left.pack_start(Gtk.Label(label='Click a word to seek. Select a passage, then click Add cut. Repeat for more cuts.',
                              xalign=0, wrap=True), False, False, 0)
    view = Gtk.TextView(editable=False, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                        left_margin=12, right_margin=12, pixels_above_lines=7)
    scroll = Gtk.ScrolledWindow()
    scroll.set_min_content_width(230)
    scroll.add(view)
    left.pack_start(scroll, True, True, 0)
    buf = view.get_buffer()
    spans, parts = [], []
    offset = 0
    previous = None
    for cue, text, a, b in transcript.clip_words(project, index):
        if previous is not None:
            parts.append(' ' if previous == cue else '\n')
            offset += 1
        spans.append((offset, offset+len(text), a, b))
        offset += len(text)
        parts.append(text)
        previous = cue
    text = ''.join(parts)
    buf.set_text(text)
    tag = buf.create_tag('cut', strikethrough=True, background='#803449', foreground='#ffffff')
    marked = []
    row = Gtk.Box(spacing=8)
    add = Gtk.Button(label='Add cut')
    add.get_style_context().add_class('suggested-action')
    row.add(add)
    hint = Gtk.Label(xalign=0, wrap=True)
    row.pack_start(hint, True, True, 0)
    left.pack_start(row, False, False, 0)
    canvas = VideoCanvas()
    canvas.set_size_request(300, 170)
    right.pack_start(canvas, True, True, 0)
    controls = Gtk.Box(spacing=8)
    preview = Gtk.Button(label='Preview all')
    stop = Gtk.Button(label='Stop')
    clear = Gtk.Button(label='Clear all')
    controls.add(preview)
    controls.add(stop)
    controls.pack_end(clear, False, False, 0)
    right.pack_start(controls, False, False, 0)
    info = Gtk.Label(xalign=0, wrap=True)
    info.set_max_width_chars(46)
    right.pack_start(info, False, False, 0)
    listing = Gtk.ScrolledWindow()
    listing.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    listing.set_min_content_height(110)
    rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
    listing.add(rows)
    right.pack_start(listing, True, True, 0)
    note = 'Later captions shift with the video.'
    if project is not original:
        note = 'Applying replaces captions in this clip. Save the project to keep the transcript.'
    if project['layers'] or project['audio']:
        note += '\nLayers and soundtracks stay at their current times.'
    box.pack_start(Gtk.Label(label=note, xalign=0, wrap=True), False, False, 0)
    canvas.on_error = lambda message: info.set_text(str(message))

    def selection():
        bounds = buf.get_selection_bounds()
        if not bounds:
            return []
        lo, hi = (it.get_offset() for it in bounds)
        return [(a, b) for i, j, a, b in spans if i < hi and j > lo]

    def active():
        if marked:
            return marked
        chosen = selection()
        return [(chosen[0][0], chosen[-1][1])] if chosen else []

    def update(*_):
        chosen = selection()
        add.set_sensitive(bool(chosen))
        clear.set_sensitive(bool(marked))
        preview.set_sensitive(bool(marked or chosen))
        apply.set_sensitive(bool(marked or chosen))
        preview.set_label('Preview all' if marked else 'Preview cut')
        apply.set_label(f'Apply {len(marked)} cuts' if len(marked)>1 else 'Apply cut')
        if chosen:
            duration = chosen[-1][1]-chosen[0][0]
            hint.set_text(f'{duration:.2f} s selected' + (' · Add to include' if marked else ''))
        else:
            hint.set_text('Marked passages are crossed out.')
        if marked:
            saved = sum(b-a for a,b in marked)
            info.set_text(f'{len(marked)} marked  ·  {saved:.2f} s removed  ·  Clip length {model.clip_duration(project["clips"][index])-saved:.2f} s')
        else:
            info.set_text('Preview the selection or add it to the cut list.')

    def seek(widget, event):
        if event.button == 1 and not buf.get_has_selection():
            pos = buf.get_iter_at_mark(buf.get_insert()).get_offset()
            for i, j, a, b in spans:
                if i <= pos <= j:
                    canvas.load_project(project, a, autoplay=False)
                    break
        return False

    def candidate(at=None):
        cuts = active()
        if not cuts:
            raise ValueError('Select words to remove.')
        edited = transcript.cut_many(project, index, cuts)
        start = cuts[0][0] if at is None else at
        position = start - sum(b-a for a,b in cuts if b <= start)
        return edited, max(0, position-1.5)

    def play(button, at=None):
        try:
            edited, position = candidate(at)
            canvas.load_project(edited, position)
        except ValueError as error:
            info.set_text(str(error))

    def refresh(intervals):
        canvas.stop()
        marked[:] = intervals
        buf.place_cursor(buf.get_iter_at_mark(buf.get_insert()))
        buf.remove_tag(tag, *buf.get_bounds())
        for child in rows.get_children():
            child.destroy()
        for a, b in marked:
            covered = [(i,j) for i,j,start,end in spans if start < b and end > a]
            lo, hi = covered[0][0], covered[-1][1]
            buf.apply_tag(tag, buf.get_iter_at_offset(lo), buf.get_iter_at_offset(hi))
            line = Gtk.Box(spacing=6)
            jump = Gtk.Button(label=f'▶  {int(a//60):02}:{a%60:05.2f}')
            jump.set_tooltip_text('Preview the combined edit from this cut')
            jump.connect('clicked', play, a)
            line.add(jump)
            phrase = text[lo:hi].replace('\n', ' ')
            label = Gtk.Label(label=phrase, xalign=0)
            label.set_ellipsize(Pango.EllipsizeMode.END)
            label.set_tooltip_text(phrase)
            line.pack_start(label, True, True, 0)
            remove = Gtk.Button(label='Restore')
            remove.connect('clicked', lambda _, span=(a,b): refresh([c for c in marked if c != span]))
            line.add(remove)
            rows.pack_start(line, False, False, 0)
        rows.show_all()
        update()

    def mark(*_):
        chosen = selection()
        if chosen:
            try:
                refresh(transcript.merged(marked + [(chosen[0][0], chosen[-1][1])]))
            except ValueError as error:
                info.set_text(str(error))

    buf.connect('mark-set', update)
    buf.connect('notify::has-selection', update)
    view.connect_after('button-release-event', seek)
    add.connect('clicked', mark)
    clear.connect('clicked', lambda *_: refresh([]))
    preview.connect('clicked', play)
    stop.connect('clicked', lambda *_: canvas.stop())
    update()
    dialog.show_all()
    try:
        canvas.load_project(project, spans[0][2], autoplay=False)
        while dialog.run() == Gtk.ResponseType.OK:
            if editor.project is not original or editor.busy:
                editor.set_status('Project changed. Open the transcript again.')
                return
            try:
                edited, at = candidate()
            except ValueError as error:
                info.set_text(str(error))
                continue
            canvas.stop()
            editor.checkpoint()
            editor.project = edited
            editor.selected = ('clips', index)
            editor.selection = {('clips', edited['clips'][index]['id'])}
            editor.changed()
            editor.seek(at)
            editor.set_status('Video and captions updated. Ctrl+Z restores all cuts.')
            break
    finally:
        dialog.destroy()
