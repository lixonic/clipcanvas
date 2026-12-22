"""Native layer and caption tools attached to the main editor."""
import copy
import re
import threading
from pathlib import Path
import gi
gi.require_version('Gtk','3.0')
from gi.repository import Gtk,Gdk,GLib,Pango,GdkPixbuf
from . import audio_effects,model,engine,ui_theme
from .effect_ui import AnimationEditor,SoundEditor,page_tabs


def row_box(vertical=True,spacing=8):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,spacing=spacing)


def action(title,callback):
    widget=Gtk.Button(label=title);widget.connect('clicked',lambda _:callback());return widget


def caption(text):
    widget=Gtk.Label(label=text,xalign=0);widget.set_line_wrap(True);widget.set_max_width_chars(27);return widget


def empty_placeholder(icon_name, message):
    holder=row_box(True,6)
    holder.get_style_context().add_class('empty-state')
    holder.set_valign(Gtk.Align.CENTER);holder.set_halign(Gtk.Align.CENTER)
    holder.pack_start(ui_theme.icon(icon_name,Gtk.IconSize.LARGE_TOOLBAR),False,False,0)
    lbl=Gtk.Label(label=message,xalign=.5)
    lbl.set_justify(Gtk.Justification.CENTER);lbl.set_line_wrap(True);lbl.set_max_width_chars(46)
    holder.pack_start(lbl,False,False,0)
    holder.show_all()
    return holder


class LayerTools:
    def __init__(self,owner):
        self.owner=owner;self.assets={};self.drag=None;self.controls={};self._portrait=False
        self.layers_panel=self.make_layers_panel();self.captions_panel=self.make_captions_panel()

    def make_layers_panel(self):
        panel=row_box(True,0)
        self.layers_toolbar=row_box(True,8)
        self.layers_toolbar.get_style_context().add_class('media-toolbar')
        self.layers_actions=row_box(True,6)
        self.add_text_button=ui_theme.icon_button('insert-text-symbolic',self.add_text,'Add a text title layer',label='Add text',style='suggested-action')
        self.layers_actions.pack_start(self.add_text_button,False,False,0)
        self.layers_media_group=row_box(False,6)
        self.add_image_layer_button=ui_theme.icon_button('image-x-generic-symbolic',lambda:self.import_visual('image'),'Add an image or logo layer',label='Image / logo')
        self.add_video_layer_button=ui_theme.icon_button('video-x-generic-symbolic',lambda:self.import_visual('video'),'Add an overlay video layer',label='Overlay video')
        self.layers_media_group.pack_start(self.add_image_layer_button,True,True,0)
        self.layers_media_group.pack_start(self.add_video_layer_button,True,True,0)
        self.layers_actions.pack_start(self.layers_media_group,False,False,0)
        self.layers_toolbar.pack_start(self.layers_actions,False,False,0)
        self.layers_hint=caption('Drag a layer on the canvas to position it. Drag its timeline edges to set when it appears.')
        self.layers_hint.get_style_context().add_class('dim-label')
        self.layers_toolbar.pack_start(self.layers_hint,False,False,0)
        panel.pack_start(self.layers_toolbar,False,False,0)
        self.overlay_controls=row_box(True,6)
        self.overlay_controls.get_style_context().add_class('layer-selection-bar')
        self.overlay_controls.set_no_show_all(True)
        self.overlay_opacity_label=Gtk.Label(label='Selected layer opacity',xalign=0)
        self.overlay_controls.pack_start(self.overlay_opacity_label,False,False,0)
        self.opacity=Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL,0,100,1)
        self.opacity.set_digits(0);self.opacity.set_value_pos(Gtk.PositionType.RIGHT)
        self.opacity.set_size_request(140,-1)
        self.opacity.connect('format-value',lambda _,value:f'{value:.0f}%')
        self.opacity.get_accessible().set_name('Selected layer opacity')
        self.opacity_dragging=False;self.opacity_checkpointed=False;self.syncing_opacity=False
        self.opacity.connect('button-press-event',self.opacity_begin)
        self.opacity.connect('button-release-event',self.opacity_end)
        self.opacity.connect('value-changed',self.opacity_changed)
        self.overlay_controls.pack_start(self.opacity,True,True,0)
        self.overlay_quick=row_box(False,6)
        self.full_video_button=action('Fit to full video',self.overlay_full_video)
        self.full_video_button.set_tooltip_text('Show the selected layer from the beginning to the end of the video')
        self.overlay_quick.pack_start(self.full_video_button,True,True,0)
        self.size_position_button=action('Size / position',lambda:self.owner.open_properties('Picture'))
        self.overlay_quick.pack_start(self.size_position_button,True,True,0)
        self.overlay_controls.pack_start(self.overlay_quick,False,False,0)
        panel.pack_start(self.overlay_controls,False,False,0)
        self.layers_list=Gtk.ListBox();self.layers_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.layers_list.get_style_context().add_class('panel-list')
        self.layers_list.set_placeholder(empty_placeholder('insert-text-symbolic','No layers yet — add text, a logo, or an overlay video above.'))
        scroll=Gtk.ScrolledWindow();scroll.set_policy(Gtk.PolicyType.NEVER,Gtk.PolicyType.AUTOMATIC);scroll.add(self.layers_list)
        panel.pack_start(scroll,True,True,0);return panel

    def make_captions_panel(self):
        panel=row_box(True,0)
        self.captions_toolbar=row_box(True,6)
        self.captions_toolbar.get_style_context().add_class('media-toolbar')
        self.caption_gen_row=row_box(True,6)
        self.caption_language=Gtk.ComboBoxText()
        self.caption_language.set_popup_fixed_width(False)
        self.caption_model_hint=caption('')
        self.caption_language.get_accessible().set_name('Caption language')
        self.caption_language.set_tooltip_text('Language spoken in the video. Malayalam creates Malayalam text, ready to edit or export as SRT.')
        self.sync_caption_language()
        self.caption_language_handler=self.caption_language.connect('changed',self.caption_language_changed)
        self.caption_gen_row.pack_start(self.caption_language,False,False,0)
        self.caption_gen_actions=row_box(False,4)
        self.generate_button=ui_theme.icon_button('audio-input-microphone-symbolic',self.generate,'Generate editable captions with the selected language and speech model.',label='Generate captions',style='suggested-action')
        self.caption_gen_actions.pack_start(self.generate_button,True,True,0)
        self.caption_settings_button=ui_theme.icon_button('preferences-system-symbolic',self.configure_generation,'Caption settings',style='quiet')
        self.caption_gen_actions.pack_start(self.caption_settings_button,False,False,0)
        self.caption_gen_row.pack_start(self.caption_gen_actions,False,False,0)
        self.caption_model_hint.get_style_context().add_class('dim-label')
        self.caption_model_hint.get_style_context().add_class('small')
        self.caption_gen_row.pack_start(self.caption_model_hint,True,True,0)
        self.captions_toolbar.pack_start(self.caption_gen_row,False,False,0)
        self.show_captions=Gtk.CheckButton(label='Show captions on video')
        self.show_captions.set_active(True)
        self.show_captions.connect('toggled',self.visibility_changed)
        self.captions_toolbar.pack_start(self.show_captions,False,False,0)
        self.caption_tools_row=row_box(True,6)
        self.caption_edit_group=row_box(False,6)
        self.add_caption_button=ui_theme.icon_button('list-add-symbolic',self.add_caption,'Add a caption at the playhead',label='Add caption')
        self.caption_style_button=ui_theme.icon_button('applications-graphics-symbolic',self.edit_caption_style,'Customize caption font, colors, placement and spoken-word highlight',label='Caption style')
        self.caption_edit_group.pack_start(self.add_caption_button,True,True,0)
        self.caption_edit_group.pack_start(self.caption_style_button,True,True,0)
        self.caption_tools_row.pack_start(self.caption_edit_group,False,False,0)
        self.caption_srt_group=row_box(False,6)
        self.import_srt_button=ui_theme.icon_button('document-open-symbolic',self.import_srt,'Import captions from an SRT file',label='Import SRT')
        self.export_srt_button=ui_theme.icon_button('document-save-symbolic',self.export_srt,'Export captions as an SRT subtitle file',label='Export SRT')
        self.caption_srt_group.pack_start(self.import_srt_button,True,True,0)
        self.caption_srt_group.pack_start(self.export_srt_button,True,True,0)
        self.caption_tools_row.pack_end(self.caption_srt_group,False,False,0)
        self.captions_toolbar.pack_start(self.caption_tools_row,False,False,0)
        self.captions_hint=caption('Select a caption to edit its words or timing.')
        self.captions_hint.get_style_context().add_class('dim-label')
        self.captions_toolbar.pack_start(self.captions_hint,False,False,0)
        panel.pack_start(self.captions_toolbar,False,False,0)
        self.captions_list=Gtk.ListBox();self.captions_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.captions_list.get_style_context().add_class('panel-list')
        self.captions_list.set_placeholder(empty_placeholder('audio-input-microphone-symbolic','No captions yet — generate captions, add one manually, or import SRT.'))
        scroll=Gtk.ScrolledWindow();scroll.set_policy(Gtk.PolicyType.NEVER,Gtk.PolicyType.AUTOMATIC);scroll.add(self.captions_list)
        panel.pack_start(scroll,True,True,0);return panel

    def set_workspace_mode(self,portrait):
        self._portrait=bool(portrait)
        # Layers toolbar
        self.layers_actions.set_orientation(Gtk.Orientation.HORIZONTAL if portrait else Gtk.Orientation.VERTICAL)
        for btn in (self.add_image_layer_button,self.add_video_layer_button):
            self.layers_media_group.set_child_packing(btn,not portrait,not portrait,0,Gtk.PackType.START)
        self.layers_hint.set_visible(not portrait)
        self.overlay_controls.set_orientation(Gtk.Orientation.HORIZONTAL if portrait else Gtk.Orientation.VERTICAL)
        self.overlay_opacity_label.set_text('Opacity' if portrait else 'Selected layer opacity')
        for btn in (self.full_video_button,self.size_position_button):
            self.overlay_quick.set_child_packing(btn,not portrait,not portrait,0,Gtk.PackType.START)
        # Captions toolbar
        self.caption_gen_row.set_orientation(Gtk.Orientation.HORIZONTAL if portrait else Gtk.Orientation.VERTICAL)
        self.caption_gen_actions.set_child_packing(self.generate_button,not portrait,not portrait,0,Gtk.PackType.START)
        if portrait:
            self.caption_model_hint.set_line_wrap(False)
            self.caption_model_hint.set_ellipsize(Pango.EllipsizeMode.END)
            self.caption_model_hint.set_xalign(1)
            self.caption_model_hint.set_max_width_chars(38)
        else:
            self.caption_model_hint.set_ellipsize(Pango.EllipsizeMode.NONE)
            self.caption_model_hint.set_line_wrap(True)
            self.caption_model_hint.set_xalign(0)
            self.caption_model_hint.set_max_width_chars(27)
        self.caption_tools_row.set_orientation(Gtk.Orientation.HORIZONTAL if portrait else Gtk.Orientation.VERTICAL)
        for group,btns in ((self.caption_edit_group,(self.add_caption_button,self.caption_style_button)),
                           (self.caption_srt_group,(self.import_srt_button,self.export_srt_button))):
            for btn in btns:
                group.set_child_packing(btn,not portrait,not portrait,0,Gtk.PackType.START)
        self.captions_hint.set_visible(not portrait)
        self.refresh()

    def visibility_changed(self,button):
        w=self.owner
        if button.get_active()==w.project.get('show_captions',True):return
        if w.busy:
            button.set_active(w.project.get('show_captions',True))
            return
        at=w.playhead
        w.checkpoint()
        w.project['show_captions']=button.get_active()
        w.changed()
        w.seek(at)

    def refresh(self):
        self.show_captions.set_active(self.owner.project.get('show_captions',True))
        portrait=self._portrait
        for kind,listing in [('layers',self.layers_list),('captions',self.captions_list)]:
            for child in listing.get_children():listing.remove(child)
            for index,item in enumerate(self.owner.project.get(kind,[])):
                text=item.get('text') or Path(item.get('path','')).name
                time_lbl=Gtk.Label(label=f'{item["start"]:.2f} – {item["end"]:.2f} s',xalign=0)
                time_lbl.get_style_context().add_class('time-pill')
                name=Gtk.Label(label=text.replace('\n',' '),xalign=0)
                name.set_ellipsize(Pango.EllipsizeMode.END)
                name.set_max_width_chars(64 if portrait else 24)
                if portrait:
                    content=row_box(False,8)
                    if kind=='layers':
                        badge=Gtk.Label(label={'text':'Text','image':'Image','video':'Video'}.get(item.get('kind','text'),'Layer'))
                        badge.get_style_context().add_class('kind-badge')
                        content.pack_start(badge,False,False,0)
                    else:
                        content.pack_start(time_lbl,False,False,0)
                    content.pack_start(name,True,True,0)
                    if kind=='layers':
                        content.pack_end(time_lbl,False,False,0)
                else:
                    content=row_box(True,3)
                    content.pack_start(name,False,False,0)
                    content.pack_start(time_lbl,False,False,0)
                widget=Gtk.Button();widget.get_style_context().add_class('panel-row-card')
                widget.add(content);widget.set_tooltip_text(text)
                widget.connect('clicked',lambda _,k=kind,i=index:self.select(k,i,edit=True))
                if kind=='captions':
                    # Keep space for the hover action so words do not jump.
                    content.set_margin_end(32)
                    row=Gtk.ListBoxRow();row.get_style_context().add_class('caption-row')
                    remove=ui_theme.icon_button('edit-delete-symbolic',lambda key=item['id']:self.remove_caption(key),'Delete this caption',style='quiet')
                    remove.get_style_context().add_class('caption-delete')
                    remove.set_halign(Gtk.Align.END);remove.set_valign(Gtk.Align.CENTER);remove.set_margin_end(6)
                    remove.get_accessible().set_name('Delete caption: '+text.replace('\n',' '))
                    overlay=Gtk.Overlay();overlay.add(widget);overlay.add_overlay(remove);row.add(overlay)
                    row.caption_id=item['id'];row.edit_button=widget;row.remove_button=remove
                    listing.add(row)
                else:listing.add(widget)
            listing.show_all()
        self.update_overlay_controls()
        if hasattr(self.owner,'update_library_summary'):
            self.owner.update_library_summary()

    def remove_caption(self,caption_id):
        w=self.owner
        if w.busy:return False
        index=next((i for i,item in enumerate(w.project['captions']) if item['id']==caption_id),None)
        if index is None:return False
        at=w.playhead;w.checkpoint();w.project['captions'].pop(index)
        w.selection.discard(('captions',caption_id))
        if w.selected and w.selected[0]=='captions':
            if w.selected[1]>index:w.selected=('captions',w.selected[1]-1)
            elif w.selected[1]==index:
                w.selected=None;remaining=w.selection_items()
                if remaining:w.selected=remaining[0][:2]
        w.changed();w.seek(at)
        rows=self.captions_list.get_children()
        if rows:rows[min(index,len(rows)-1)].edit_button.grab_focus()
        else:self.generate_button.grab_focus()
        w.set_status('Deleted caption. Ctrl+Z to undo.')
        return True

    def update_overlay_controls(self):
        w=self.owner
        item=w.selected_item()
        visible=bool(w.selected and w.selected[0]=='layers' and item)
        if visible:
            self.full_video_button.set_sensitive(not w.busy and model.project_duration(w.project)>0)
            self.syncing_opacity=True;self.opacity.set_value(item.get('opacity',1)*100);self.syncing_opacity=False
            for child in self.overlay_controls.get_children():child.show_all()
            self.overlay_controls.show()
        else:self.overlay_controls.hide()

    def opacity_begin(self,*_):
        self.opacity_dragging=True;self.opacity_checkpointed=False;return False

    def opacity_end(self,*_):
        self.opacity_dragging=False;self.opacity_checkpointed=False;return False

    def opacity_changed(self,widget):
        w=self.owner
        if self.syncing_opacity or w.busy:return
        item=w.selected_item()
        if not item or not w.selected or w.selected[0]!='layers':return
        value=widget.get_value()/100
        if abs(value-item.get('opacity',1))<.0001:return
        if not self.opacity_dragging or not self.opacity_checkpointed:
            w.checkpoint();self.opacity_checkpointed=True
        at=w.playhead;item['opacity']=value;w.changed();w.seek(at)

    def overlay_full_video(self):
        w=self.owner;item=w.selected_item();duration=model.project_duration(w.project)
        if w.busy or not duration or not item or not w.selected or w.selected[0]!='layers':return
        if item['start']==0 and item['end']==duration:return
        at=w.playhead;w.checkpoint();item['start']=0;item['end']=duration;w.changed();w.seek(at)
        w.set_status('Layer now covers the full video. Use the opacity slider to make it more subtle.')

    def interval(self):
        duration=model.project_duration(self.owner.project);start=min(self.owner.playhead,max(0,duration-.04))
        return start,min(start+3,duration) if duration>0 else start+3

    def select(self,kind,index,edit=False):
        w=self.owner;w.select(kind,index,seek=False);w.media_stack.set_visible_child_name('Layers' if kind=='layers' else 'Captions')
        item=w.project[kind][index]
        if not item['start']<=w.playhead<item['end']:w.seek(item['start'])
        if edit:w.open_properties('Text' if kind=='captions' or item.get('kind')=='text' else 'Picture')

    def append(self,kind,item):
        w=self.owner;w.checkpoint();w.project[kind].append(item);w.selected=(kind,len(w.project[kind])-1);w.selection={(kind,item['id'])}
        if item.get('kind') in ('image','video') and not any(a['path']==item['path'] and a['kind']==item['kind'] for a in w.project['assets']):
            asset=model.new_asset(item,item['kind'])
            if item['kind']=='video':asset['source_fps']=engine.probe(item['path'])['fps']
            w.project['assets'].append(asset)
        if kind=='layers' and item.get('kind')=='video':w.load_asset(item,'clips')
        w.changed();w.seek(item['start']);w.media_stack.set_visible_child_name('Layers' if kind=='layers' else 'Captions')
        w.reveal_timeline_selection()
        w.open_properties('Text' if kind=='captions' or item.get('kind')=='text' else 'Picture')

    def add_text(self):
        if self.owner.busy:return
        start,end=self.interval();self.append('layers',model.new_text('Your title',start,end))

    def add_caption(self):
        if self.owner.busy:return
        start,end=self.interval();self.append('captions',model.new_caption('Your caption',start,end))

    def import_visual(self,kind):
        from .app import file_chooser
        w=self.owner
        if w.busy:return
        dialog=file_chooser(w,'Add image or logo' if kind=='image' else 'Add overlay video',Gtk.FileChooserAction.OPEN,'Add layer')
        filt=Gtk.FileFilter();filt.set_name('Images' if kind=='image' else 'Videos');filt.add_mime_type('image/*' if kind=='image' else 'video/*');dialog.add_filter(filt)
        path=dialog.get_filename() if dialog.run()==Gtk.ResponseType.ACCEPT else None;dialog.destroy()
        if not path:return
        try:
            start,end=self.interval()
            if kind=='image':
                image=GdkPixbuf.Pixbuf.new_from_file(path)
                metadata={'width':image.get_width(),'height':image.get_height()}
            else:metadata=engine.probe(path)
            if kind=='video':end=min(end,start+metadata['duration'])
            item=model.new_visual(path,kind,start,end,metadata)
            ratio=metadata.get('width',1)/max(1,metadata.get('height',1))
            item['height']=min(.8,item['width']*w.project['width']/w.project['height']/ratio)
            self.load_asset(item);self.append('layers',item)
        except Exception as e:w.error(str(e))

    def load_asset(self,item):
        if item.get('kind') not in ('image','video'):return
        path=item['path']
        key=item['id'] if item['kind']=='video' else path
        if key in self.assets:return
        w=self.owner
        def finish(target,error):
            if w.closed:return False
            if not error:
                try:self.assets[key]=GdkPixbuf.Pixbuf.new_from_file(target);w.canvas.queue_draw()
                except Exception:pass
            return False
        def work():
            try:
                if item['kind']=='image':target=path
                else:
                    target=str(w.temp/('layer-'+item['id']+'.png'));engine.thumbnail(path,target,at=item.get('in',0),width=640,height=640)
                error=None
            except Exception as e:target=None;error=e
            GLib.idle_add(finish,target,error)
        w.pool.submit(work)

    def show_properties(self):
        self.stop_sound_preview()
        w=self.owner;item=w.selected_item();kind=w.selected[0];self.controls={};w.fields={};w.property_pages={}
        w.context_title.set_text(item.get('text','').replace('\n',' ')[:45] or Path(item.get('path','')).name)
        for button in (w.edit_button,w.apply_button,w.duplicate_button,w.remove_button):button.set_sensitive(True)
        w.picture_button.set_sensitive(kind=='layers');w.sound_button.set_sensitive(True);w.split_button.set_sensitive(kind=='layers')
        w.color_button.set_sensitive(kind=='layers' and item.get('kind')=='video')
        title=Gtk.Label(label='Caption' if kind=='captions' else 'Text' if item['kind']=='text' else 'Visual layer',xalign=0)
        title.get_style_context().add_class('section');w.inspector.pack_start(title,False,False,0)
        stack=Gtk.Stack();stack.set_hhomogeneous(False);stack.set_vhomogeneous(False);w.properties_stack=stack
        tab_slot=row_box();w.inspector.pack_start(tab_slot,False,False,0);w.inspector.pack_start(stack,True,True,0)
        def page(name,title=None):
            box=row_box();box.set_border_width(12);stack.add_titled(box,name,title or name);w.property_pages[name]=len(w.property_pages);return box
        timing=page('Timing');self.spin(timing,'start','Appears at (s)',item.get('start',0),0,86400,.05);self.spin(timing,'end','Disappears at (s)',item.get('end',3),.04,86400,.05)
        if kind=='layers':
            full_video=action('Fit to full video',self.overlay_full_video)
            full_video.set_sensitive(model.project_duration(w.project)>0)
            timing.pack_start(full_video,False,False,0)
        if kind=='layers' and item['kind']=='video':
            self.spin(timing,'in','Source start (s)',item.get('in',0),0,max(0,item['duration']-.001),.05)
            self.spin(timing,'speed','Playback speed (×)',item.get('speed',1),.25,4,.05)
            timing.pack_start(caption('The last frame holds if the layer lasts longer than the source. Its sound is separate from the clips above it.'),False,False,0)
        if kind=='captions' or item['kind']=='text':
            text_page=page('Text');self.text=Gtk.TextView();self.text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR);self.text.get_buffer().set_text(item['text'])
            scroll=Gtk.ScrolledWindow();scroll.set_size_request(320,110);scroll.add(self.text);text_page.pack_start(scroll,False,False,0)
            editor=self.style_controls(text_page,item if kind=='layers' else w.project['caption_style'], is_caption=kind=='captions')
            editor.set_sample(item['text'])
            self.text.get_buffer().connect('changed',lambda buffer:editor.set_sample(buffer.get_text(buffer.get_start_iter(),buffer.get_end_iter(),True)))
            if kind=='captions':text_page.pack_start(caption('Appearance applies to all captions. Words and timing change only for this caption.'),False,False,0)
        if kind=='layers':
            picture=page('Picture')
            if item['kind'] in ('image','video'):
                self.fit=Gtk.ComboBoxText();self.fit.append('fit','Fit inside the layer');self.fit.append('fill','Fill and crop to the layer');self.fit.set_active_id(item.get('fit','fit'));picture.pack_start(self.fit,False,False,0)
            for key,title,value,low,high,step,mult in [('x','Horizontal (%)',item['x'],0,100,1,100),('y','Vertical (%)',item['y'],0,100,1,100),('width','Width (%)',item['width'],.1,200,1,100),('height','Height (%)',item['height'],.1,200,1,100),('rotation','Rotation (°)',item.get('rotation',0),-360,360,1,1),('opacity','Opacity (%)',item.get('opacity',1),0,100,1,100)]:
                self.spin(picture,key,title,value*mult,low,high,step,mult)
            if item['kind']=='video':
                self.spin(picture,'saturation','Saturation (%)',item.get('saturation',1)*100,0,200,1,100)
                picture.pack_start(action('Color grading…',w.edit_color_grading),False,False,0)
                picture.pack_start(caption('Color and saturation change this overlay the same way they change a timeline clip.'),False,False,0)
            ordering=row_box(False);ordering.pack_start(action('Send backward',lambda:self.reorder(-1)),True,True,0);ordering.pack_start(action('Bring forward',lambda:self.reorder(1)),True,True,0);picture.pack_start(ordering,False,False,0)
        if kind=='layers' and item['kind']=='video':
            soundtrack=page('Audio')
            self.spin(soundtrack,'volume','Volume (%)',item.get('volume',1)*100,0,200,1,100)
            span=max(.04,item['end']-item['start'])
            fade_max=max(span,span/float(item.get('speed',1) or 1),float(item.get('fade_in',0)),float(item.get('fade_out',0)))
            self.spin(soundtrack,'fade_in','Fade audio in (s)',item.get('fade_in',0),0,fade_max,.05)
            self.spin(soundtrack,'fade_out','Fade audio out (s)',item.get('fade_out',0),0,fade_max,.05)
            soundtrack.pack_start(caption(audio_effects.summary(item)),False,False,0)
            soundtrack.pack_start(action('Voice effects…',w.edit_voice_effects),False,False,0)
            soundtrack.pack_start(caption('This is the overlay’s own soundtrack. Muting the video row above does not mute it. Voice effects match a timeline clip: Amplify, Tone, Echo and Compressor.'),False,False,0)
        animate=page('Animate')
        self.animation_editor=AnimationEditor(item.get('animation'),text=kind=='captions' or item.get('kind')=='text',
                                             match_id=item.get('match_id','') if kind=='layers' and item.get('kind') in ('text','image') else None)
        animate.pack_start(self.animation_editor,False,False,0)
        self.all_caption_animation=None
        if kind=='captions':
            self.all_caption_animation=Gtk.CheckButton(label='Apply animation to all captions')
            animate.pack_start(self.all_caption_animation,False,False,0)
        sound=page('Sound','Sound FX' if kind=='layers' and item['kind']=='video' else 'Sound');self.sound_editor=SoundEditor(w,item.get('sound_effect'));sound.pack_start(self.sound_editor,False,False,0)
        tab_slot.pack_start(page_tabs(stack),False,False,0)
        w.inspector.show_all();stack.set_visible_child_name('Timing')

    def stop_sound_preview(self):
        if hasattr(self,'sound_editor'):self.sound_editor.stop_preview()

    def spin(self,parent,key,title,value,low,high,step=.1,mult=1):
        line=row_box(False);label=Gtk.Label(label=title,xalign=0);line.pack_start(label,True,True,0)
        spin=Gtk.SpinButton.new_with_range(low,high,step);spin.set_digits(2 if step<1 else 0);spin.set_width_chars(5);spin.set_value(value)
        line.pack_end(spin,False,False,0);parent.pack_start(line,False,False,0);self.owner.fields[key]=(spin,mult);return spin

    def style_controls(self,parent,style,is_caption=False,wide=False):
        from .text_style_ui import TextStyleEditor, CaptionStyleEditor
        self.style_editor=(CaptionStyleEditor(parent,style,self.owner.preferences,wide=wide) if is_caption
                           else TextStyleEditor(parent,style,wide=wide))
        # Keep these aliases for the existing editor controls and native checks.
        for key in ('font','bold','italic','colors','outline','align'):
            setattr(self,key,getattr(self.style_editor,key))
        return self.style_editor

    def read_style(self,item):
        return self.style_editor.read_into(item)

    def apply(self):
        w=self.owner;kind,index=w.selected;item=copy.deepcopy(w.project[kind][index])
        for key,(spin,mult) in w.fields.items():item[key]=spin.get_value()/mult
        if kind=='layers' and item['kind'] in ('image','video'):item['fit']=self.fit.get_active_id()
        if kind=='captions' or item['kind']=='text':
            buffer=self.text.get_buffer();item['text']=buffer.get_text(buffer.get_start_iter(),buffer.get_end_iter(),True)
            if kind=='layers':self.read_style(item)
        item['animation']=self.animation_editor.read();item['sound_effect']=self.sound_editor.read()
        if self.animation_editor.match_id is not None:item['match_id']=self.animation_editor.match_id.get_text().strip()
        candidate=copy.deepcopy(w.project);candidate[kind][index]=item
        if kind=='captions':self.read_style(candidate['caption_style'])
        if kind=='captions' and self.all_caption_animation.get_active():
            candidate['caption_style']['animation']=copy.deepcopy(item['animation'])
            for cue in candidate['captions']:cue['animation']=copy.deepcopy(item['animation'])
        try:model.validate_project(candidate,check_files=False)
        except ValueError as e:w.error(str(e));return
        self.sound_editor.stop_preview();w.checkpoint();w.project=candidate;w.properties_popover.popdown()
        if item.get('kind')=='video':self.assets.pop(item['id'],None);self.load_asset(item)
        w.changed();w.seek(item['start'])

    def reorder(self,direction):
        w=self.owner
        if not w.selected or w.selected[0]!='layers':return
        index=w.selected[1];target=index+direction
        if not 0<=target<len(w.project['layers']):return
        w.checkpoint();layer=w.project['layers'].pop(index);w.project['layers'].insert(target,layer);w.selected=('layers',target);w.changed()

    def edit_caption_style(self):
        w=self.owner
        if w.busy:return
        saved_fields=w.fields;dialog=Gtk.Dialog(title='Caption appearance',transient_for=w,modal=True)
        dialog.get_style_context().add_class('clipcanvas')
        dialog.set_resizable(True)
        win_w, win_h = w.get_allocated_width(), w.get_allocated_height()
        dialog.set_default_size(
            min(1040, max(920, win_w - 60)) if win_w > 400 else 1020,
            min(780, max(640, win_h - 40)) if win_h > 400 else 760,
        )
        dialog.add_buttons('Cancel',Gtk.ResponseType.CANCEL,'Apply',Gtk.ResponseType.OK)
        apply_btn=dialog.get_widget_for_response(Gtk.ResponseType.OK)
        if apply_btn is not None:
            apply_btn.get_style_context().add_class('suggested-action')
        content=dialog.get_content_area();content.set_border_width(16);content.set_spacing(12)
        body=row_box(True,0)
        content.pack_start(body,True,True,0)
        style=copy.deepcopy(w.project['caption_style']);editor=self.style_controls(body,style,is_caption=True,wide=True)
        if w.project.get('captions'):editor.set_sample(w.project['captions'][0]['text'])
        dialog.show_all();response=dialog.run()
        if response==Gtk.ResponseType.OK:
            editor.read_into(style)
            candidate=copy.deepcopy(w.project);candidate['caption_style']=style
            try:
                model.validate_project(candidate,check_files=False)
                at = w.playhead
                w.checkpoint();w.project=candidate;w.changed();w.seek(at)
            except ValueError as e:w.error(str(e))
        dialog.destroy();w.fields=saved_fields;w.show_inspector()

    def import_srt(self):
        from .app import file_chooser
        from . import captions
        w=self.owner
        if w.busy:return
        dialog=file_chooser(w,'Import subtitles',Gtk.FileChooserAction.OPEN,'Import SRT')
        filt=Gtk.FileFilter();filt.set_name('SubRip subtitles');filt.add_pattern('*.srt');filt.add_pattern('*.SRT');dialog.add_filter(filt)
        path=dialog.get_filename() if dialog.run()==Gtk.ResponseType.ACCEPT else None;dialog.destroy()
        if not path:return
        try:items=captions.load_srt(path)
        except Exception as e:w.error(str(e));return
        self.replace_captions(items)

    def replace_captions(self,items,language=None):
        from . import bundled_fonts, caption_styles
        w=self.owner
        if w.project['captions']:
            dialog=Gtk.MessageDialog(transient_for=w,modal=True,message_type=Gtk.MessageType.QUESTION,buttons=Gtk.ButtonsType.OK_CANCEL,text='Replace existing captions?')
            dialog.format_secondary_text('You can undo this replacement.');answer=dialog.run();dialog.destroy()
            if answer!=Gtk.ResponseType.OK:return False
        w.checkpoint()
        if language and items and not w.project['captions'] and w.project['caption_style'] == model.caption_style():
            w.project['caption_style'] = caption_styles.spoken_word(w.project['caption_style'])
        w.project['captions']=items
        if items and (language=='ml' or any(bundled_fonts.has_malayalam(item['text']) for item in items)):
            if w.project['caption_style']['font_family'] in ('Sans','Serif','Sans Serif'):
                w.project['caption_style']['font_family']='Noto Sans Malayalam'
        w.selected=('captions',0) if items else None;w.selection={('captions',items[0]['id'])} if items else set();w.changed();w.media_stack.set_visible_child_name('Captions')
        w.reveal_timeline_selection()
        w.set_status(f'Added {len(items)} editable captions.')
        return True

    def export_srt(self):
        from .app import file_chooser
        from . import captions
        w=self.owner
        if not w.project['captions']:w.set_status('Add or generate captions first.');return
        dialog=file_chooser(w,'Export subtitles',Gtk.FileChooserAction.SAVE,'Export SRT');dialog.set_current_name('Captions.srt');dialog.set_do_overwrite_confirmation(True)
        path=dialog.get_filename() if dialog.run()==Gtk.ResponseType.ACCEPT else None;dialog.destroy()
        if not path:return
        if not path.lower().endswith('.srt'):
            path+='.srt'
            if Path(path).exists() and not w.confirm_replace(path):return
        try:
            snapshot=copy.deepcopy(w.project)
            if w.project_path:snapshot['_project_path']=w.project_path
            captions.save_srt(snapshot,path);w.set_status(f'Subtitles exported: {path}')
        except Exception as e:w.error(str(e))

    def generation_settings(self):
        from . import captions
        saved=self.owner.preferences.get('caption_generation',{})
        if not isinstance(saved,dict):saved={}
        language=saved.get('language')
        language=language.strip().lower() if isinstance(language,str) else None
        language=language if language and re.fullmatch(r'[a-z]{2,3}',language) else None
        name=saved.get('model_name') if saved.get('model_name') in ('tiny','small','large-v3-turbo',captions.MALAYALAM_MODEL) else 'small'
        return {'source':saved.get('source') if saved.get('source') in ('video','mix') else 'video',
                'model_name':captions.model_for_language(name,language),'language':language}

    def sync_caption_language(self):
        from . import captions
        handler=getattr(self,'caption_language_handler',None)
        if handler:self.caption_language.handler_block(handler)
        try:
            language=self.generation_settings()['language'] or ''
            self.caption_language.remove_all()
            for code,title in captions.LANGUAGES:self.caption_language.append(code,title)
            if language not in dict(captions.LANGUAGES):self.caption_language.append(language,'Language · '+language)
            self.caption_language.set_active_id(language)
            name=self.generation_settings()['model_name']
            if name==captions.MALAYALAM_MODEL:text='Malayalam speech model · about 1.5 GB on first use.'
            elif name=='large-v3-turbo':text='Turbo multilingual · about 1.6 GB on first use.'
            else:text=name.title()+' speech model · change in Caption settings.'
            self.caption_model_hint.set_text(text)
        finally:
            if handler:self.caption_language.handler_unblock(handler)

    def caption_language_changed(self,combo):
        from . import captions
        w=self.owner
        if w.busy:self.sync_caption_language();return
        settings=self.generation_settings();settings['language']=combo.get_active_id() or None
        settings['model_name']=captions.model_for_language(settings['model_name'],settings['language'])
        try:w.preferences.set('caption_generation',settings)
        except OSError as error:
            self.sync_caption_language();w.error('Could not save caption language: '+str(error));return
        title=combo.get_active_text()
        self.sync_caption_language()
        w.set_status(title+' selected. Click Generate captions to regenerate existing captions.')

    def configure_generation(self):
        from . import captions
        w=self.owner
        if w.busy:return
        settings=self.generation_settings()
        dialog=Gtk.Dialog(title='Caption settings',transient_for=w,modal=True);dialog.add_buttons('Cancel',Gtk.ResponseType.CANCEL,'Apply',Gtk.ResponseType.OK)
        content=dialog.get_content_area();content.set_border_width(18);content.set_spacing(12)
        content.pack_start(caption('The first use downloads a speech model and supporting libraries.'),False,False,0)
        source=Gtk.ComboBoxText();source.append('video','Speech in the original video clips');source.append('mix','Full mix · include soundtracks');source.set_active_id(settings['source']);content.pack_start(source,False,False,0)
        choice=Gtk.ComboBoxText();choice.append(captions.MALAYALAM_MODEL,'Malayalam · trained for Malayalam speech');choice.append('large-v3-turbo','Turbo · multilingual');choice.append('small','Small · smaller download');choice.append('tiny','Tiny · quick, lower accuracy');choice.set_active_id(settings['model_name']);content.pack_start(choice,False,False,0)
        download=caption('')
        def model_status(*_):
            status=captions.runtime_status(model=choice.get_active_id())
            download.set_text('Model installed and ready.' if status['ready'] else f'First download: about {status["download_mb"]} MB for the model, plus speech libraries.')
        choice.connect('changed',model_status);model_status();content.pack_start(download,False,False,0)
        language=Gtk.Entry();language.set_placeholder_text('Language code · leave empty to detect');language.set_tooltip_text('Examples: en, hi, ml, ta, ar. Empty detects the language.');language.set_text(settings['language'] or '');content.pack_start(language,False,False,0)
        clear=Gtk.CheckButton(label='Clear saved transcripts on Apply (keep captions)')
        clear.set_sensitive(bool(w.project.get('transcripts')))
        content.pack_start(clear,False,False,0)
        message=caption('Malayalam uses its dedicated speech model. Apply saves settings for the next Generate; existing captions need regeneration.');content.pack_start(message,False,False,0)
        dialog.show_all()
        while dialog.run()==Gtk.ResponseType.OK:
            value=language.get_text().strip().lower() or None
            if value and not re.fullmatch(r'[a-z]{2,3}',value):
                message.set_text('Use a language code such as en, hi or ml, or leave it empty to detect.');language.grab_focus();continue
            settings={'source':source.get_active_id(),'model_name':captions.model_for_language(choice.get_active_id(),value),'language':value}
            try:w.preferences.set('caption_generation',settings)
            except OSError as error:message.set_text('Could not save caption settings: '+str(error));continue
            if clear.get_active():
                w.checkpoint()
                w.project.pop('transcripts',None)
                w.update_title()
            self.sync_caption_language()
            w.set_status('Caption settings saved. Click Generate captions to start.');break
        dialog.destroy()

    def generate(self):
        self.generate_job(**self.generation_settings())

    def generate_job(self,source='video',model_name='small',language=None,runtime_dir=None,on_result=None,clip_index=None,force=False):
        from . import captions
        w=self.owner
        if w.busy:return
        if getattr(self,'speech_cancel',None) is not None:
            self.speech_dialog.present()
            return
        if not w.project['clips']:w.set_status('Add videos before generating captions.');return
        model_name=captions.model_for_language(model_name,language)
        snapshot=copy.deepcopy(w.project);w.canvas.pause();w.set_busy(True);w.cancel_event=threading.Event()
        from . import transcript_cache
        indices = [clip_index] if clip_index is not None else [
            i for i,c in enumerate(snapshot['clips']) if not model.is_still(c)]
        reusable = source=='video' and indices and (clip_index is not None or
                   not any(row['overlap'] for row in model.timeline(snapshot)))
        if w.project_path:snapshot['_project_path']=w.project_path
        progress_dialog=Gtk.Dialog(title='Generating captions',transient_for=w,modal=True);progress_dialog.add_button('Cancel',Gtk.ResponseType.CANCEL)
        model_title='Turbo' if model_name=='large-v3-turbo' else model_name.title()
        content=progress_dialog.get_content_area();content.set_border_width(18);info=caption('Preparing speech recognition with '+model_title+'…');content.pack_start(info,False,False,0)
        bar=Gtk.ProgressBar();content.pack_start(bar,False,False,12)
        self.speech_dialog=progress_dialog
        self.speech_cancel=cancel=w.cancel_event
        audio=w.temp/'speech-input.wav'
        active={'value':True,'background':False}
        if reusable:
            background=Gtk.Button(label='Continue in background')
            background.set_tooltip_text('Keep editing. When ready, reopen the transcript or generate captions to use saved speech.')
            def detach(button):
                active['background']=True
                button.hide()
                progress_dialog.set_modal(False)
                progress_dialog.set_title('Saving source transcripts')
                w.cancel_event=None
                w.set_busy(False)
            background.connect('clicked',detach)
            content.pack_start(background,False,False,0)
        progress_dialog.connect('response',lambda *_:cancel.set())
        progress_dialog.connect('delete-event',lambda *_:(cancel.set() or True))
        progress_dialog.show_all()
        def update(value,message):
            if not active['value']:return False
            info.set_text(message);bar.set_fraction(max(0,min(1,value)));return False
        def progress(value,message):GLib.idle_add(update,value,message)
        def finish(result,error):
            active['value']=False
            progress_dialog.destroy()
            self.speech_cancel=self.speech_dialog=None
            audio.unlink(missing_ok=True)
            if w.closed:return False
            if not active['background']:
                w.set_busy(False)
                w.cancel_event=None
            elif not {snapshot['clips'][i]['id'] for i in indices}.intersection(c['id'] for c in w.project['clips']):
                w.set_status('Original clips are no longer in this project. Transcript discarded.')
                return False
            if error or cancel.is_set():
                if cancel.is_set():w.set_status('Caption generation cancelled. Existing captions are unchanged.')
                else:w.error(str(error))
            else:
                updates=result.pop('updates',{})
                if updates:
                    w.project.setdefault('transcripts',{}).update(updates)
                    w.update_title()
                if active['background']:
                    w.set_status('Transcript ready. Save the project to keep it. Open Edit via Transcript or Generate captions to use it.' if updates or result['captions'] else 'No speech found.')
                    return False
                if on_result is not None:
                    on_result(result)
                    return False
                if self.replace_captions(result['captions'],language=result.get('language')):
                    w.set_status(f'Generated {len(result["captions"])} captions · language {result.get("language","auto")}. Select a caption to correct it.' if result['captions'] else 'No speech was detected. Try the full mix or another language/model.')
            return False
        def work():
            try:
                def recognize(data,n,total):
                    def report(fraction,message):
                        progress((n+fraction)/total,message)
                    captions.setup_transcription(runtime_dir=runtime_dir,model=model_name,progress=lambda v,m:report(v*.35,m),cancel=cancel)
                    engine.render_audio(data,audio,source=source,progress=lambda v,m:report(.35+v*.15,m),cancel=cancel)
                    return captions.generate_from_audio(audio,runtime_dir=runtime_dir,model=model_name,language=language,progress=lambda v,m:report(.5+v*.5,m),cancel=cancel)
                if reusable:
                    result=transcript_cache.generate(snapshot,indices,language,model_name,recognize,cancel,force)
                else:
                    result=recognize(snapshot,0,1)
                error=None
            except Exception as e:result=None;error=e
            GLib.idle_add(finish,result,error)
        w.pool.submit(work)

    def canvas_press(self,event):
        from . import visuals
        w=self.owner
        if w.busy or event.button!=1:return False
        rect=w.canvas._view_rect()
        # Cropped layers cannot be selected through the surrounding workspace.
        # Check before replacing a composed preview with an editing frame.
        for x,y,width,height in (w.canvas.viewport_rect,rect):
            if not x<=event.x<x+width or not y<=event.y<y+height:return False
        for index in range(len(w.project.get('layers',[]))-1,-1,-1):
            item=w.project['layers'][index]
            if not item['start']<=w.playhead<item['end']:continue
            x,y,width,height=visuals.bounds(w.project,item,rect)
            import math
            angle=-math.radians(item.get('rotation',0));dx=event.x-x-width/2;dy=event.y-y-height/2
            px=dx*math.cos(angle)-dy*math.sin(angle);py=dx*math.sin(angle)+dy*math.cos(angle)
            if abs(px)<=width/2 and abs(py)<=height/2:
                w.cancel_scrub()
                use_realtime=bool(w.canvas.realtime and not w.preview_key)
                if use_realtime:
                    w.canvas.pause();w.update_play_button(False)
                elif w.canvas.composited:
                    at=w.playhead;w.canvas.stop();w.preview_key=None;w.canvas.composited=False;w.seek(at,source=True)
                else:
                    w.canvas.pause()
                w.select('layers',index,seek=False);w.media_stack.set_visible_child_name('Layers')
                self.drag={'index':index,'x':event.x,'y':event.y,'start_x':item['x'],'start_y':item['y'],'width':rect[2],'height':rect[3],'saved':False,'realtime':use_realtime}
                w.canvas.queue_draw();return True
        return False

    def canvas_motion(self,event):
        if not self.drag:return False
        w=self.owner;d=self.drag
        if not d['saved']:w.checkpoint();d['saved']=True
        item=w.project['layers'][d['index']];item['x']=max(0,min(1,d['start_x']+(event.x-d['x'])/d['width']));item['y']=max(0,min(1,d['start_y']+(event.y-d['y'])/d['height']))
        w.preview_key=None
        if d.get('realtime') and w.canvas.realtime:
            w.canvas.update_live_project(w.project)
        else:
            w.canvas.composited=False;w.canvas.queue_draw()
        return True

    def canvas_release(self,event):
        if not self.drag:return False
        w=self.owner;d=self.drag;self.drag=None
        if d['saved']:
            if d.get('realtime') and w.canvas.realtime:
                w.preview_key=None;w.refresh();w.canvas.update_live_project(w.project)
            else:
                at=w.playhead;w.changed();w.seek(at)
        else:
            w.canvas.queue_draw()
        return True
