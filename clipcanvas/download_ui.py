"""Media download dialog for ClipCanvas."""
import gi
gi.require_version("Gtk", "3.0")
from pathlib import Path
from threading import Event

from gi.repository import GLib, Gtk

from .download import download, resolutions


def show_download(owner):
    if owner.busy:
        return
    dialog = Gtk.Dialog(title='Download media', transient_for=owner, modal=True,
                        destroy_with_parent=True)
    close = dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
    start = dialog.add_button('Download and import', Gtk.ResponseType.OK)
    start.get_style_context().add_class('suggested-action')
    dialog.set_default_response(Gtk.ResponseType.OK)
    body = dialog.get_content_area()
    body.set_border_width(16)
    body.set_spacing(10)
    entry = Gtk.Entry(placeholder_text='https://…', width_chars=48, activates_default=True)
    kind = Gtk.ComboBoxText()
    kind.append('clips', 'Video with original sound')
    kind.append('audio', 'Audio only')
    kind.set_active(0)
    quality = Gtk.Box(spacing=8)
    sizes = Gtk.ComboBoxText()
    check = Gtk.Button(label='Check resolutions')
    quality.pack_start(sizes, True, True, 0)
    quality.add(check)
    folder = Gtk.FileChooserButton(title='Save in', action=Gtk.FileChooserAction.SELECT_FOLDER)
    default = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
    folder.set_current_folder(default if default and Path(default).is_dir() else str(Path.home()))
    status = Gtk.Label(xalign=0, wrap=True, max_width_chars=48)
    spinner = Gtk.Spinner()
    for widget in (Gtk.Label(label='Media URL', xalign=0), entry, kind, quality,
                   Gtk.Label(label='Save in', xalign=0), folder, status, spinner):
        body.pack_start(widget, False, False, 0)
    status.set_text('Paste a public post, video page or direct media link. Some sites restrict downloads.')
    cancel = Event()
    dialog.connect('destroy', lambda *_: cancel.set())

    def reset_sizes(*_):
        sizes.remove_all()
        sizes.append('best', 'Best available')
        sizes.set_active(0)
        status.set_text('Check resolutions for a public video page, or download directly.')

    reset_sizes()
    entry.connect('changed', reset_sizes)
    kind.connect('changed', lambda _: quality.set_sensitive(kind.get_active_id() == 'clips'))

    def set_running(running):
        for widget in (entry, kind, folder, start):
            widget.set_sensitive(not running)
        quality.set_sensitive(not running and kind.get_active_id() == 'clips')
        if running:
            spinner.start()
        else:
            spinner.stop()

    def inspect_link(_):
        set_running(True)
        status.set_text('Checking available resolutions…')
        future = owner.pool.submit(resolutions, entry.get_text().strip(), cancel)
        future.add_done_callback(lambda result: GLib.idle_add(finished, result, True))

    check.connect('clicked', inspect_link)

    def finished(future, inspecting=False):
        if not dialog.get_visible():
            return False
        spinner.stop()
        try:
            path = future.result()
            if inspecting and not cancel.is_set():
                reset_sizes()
                for width, height in path:
                    sizes.append(f'{width}x{height}', f'{width} × {height}')
                status.set_text('Choose a resolution from the list.' if path else
                                'No alternate sizes reported. Best available will use the original quality.')
                set_running(False)
                return False
        except Exception as error:
            status.set_text(str(error)[:300])
        else:
            if path and not inspecting:
                dialog.destroy()
                owner.media_search.set_text('')
                owner.media_tabs.set_active_id('all')
                owner.import_paths([path])
                return False
        if cancel.is_set():
            dialog.destroy()
            return False
        set_running(False)
        return False

    def respond(_, response):
        if response != Gtk.ResponseType.OK:
            if start.get_sensitive():
                dialog.destroy()
            else:
                cancel.set()
                close.set_sensitive(False)
                status.set_text('Cancelling…')
            return
        if not start.get_sensitive():
            return
        target = folder.get_filename()
        if not target:
            status.set_text('Choose a destination folder.')
            return
        selected = sizes.get_active_id()
        size = None if selected == 'best' else tuple(map(int, selected.split('x')))
        set_running(True)
        status.set_text('Downloading and checking media…')
        future = owner.pool.submit(download, entry.get_text().strip(), target, cancel, kind.get_active_id() == 'audio', size)
        future.add_done_callback(lambda result: GLib.idle_add(finished, result))

    dialog.connect('response', respond)
    dialog.show_all()
    entry.grab_focus()
