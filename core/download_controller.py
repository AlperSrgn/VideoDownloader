"""
Drives the download queue and the lifecycle of each item: queued,
downloading, paused, cancelled, finished or failed. Also owns the
save-location settings (choosing the folder, its sidebar label, opening it),
since that folder is where downloads end up.

It sits on top of QueueView (which holds the queue state and draws the
list): it decides *when* the next item starts, wires download progress
into the progress bar, and reacts to a download finishing, failing or
being cancelled.

Widgets don't exist yet when main.py constructs this, because
build_app_window() needs this class's bound methods as button callbacks.
They are attached afterwards via bind_widgets() — the same build-then-wire
two-step main.py uses for UpdateChecker.
"""

import logging
import os
import threading
import webbrowser
from tkinter import filedialog, messagebox

from downloading.downloader import download_video, download_audio
from core.error_classifier import DenoNotFoundError
from core.quality_options import quality_label, resolve_quality_key
from settings import get_appdata_path, save_setting
from system.process_manager import set_keep_awake
from ui.notifications import ToastNotifier
from ui.queue_view import QueueView
from utils import (
    clean_playlist_url,
    format_duration,
    format_save_location_display,
    get_youtube_playlist_id,
    is_playlist_page_url,
    playlist_url,
    validate_video_url,
)
from ytdlp import ensure_ytdlp, fetch_playlist

logger = logging.getLogger(__name__)


class DownloadController:
    # pause_button's icon depends on the paused state, so it is not in the
    # UI registry. Public constants because App.apply_button_icons() (main.py)
    # also uses them for the first paint.
    PAUSE_ICON_FILE = "pause.png"
    RESUME_ICON_FILE = "resume.png"

    def __init__(self, app_state, theme_manager, make_icon, send_notification,
                 notification_icon, get_system_notification_enabled,
                 default_save_location):
        self.app_state = app_state
        self.theme_manager = theme_manager
        self.make_icon = make_icon
        self.send_notification = send_notification
        self.notification_icon = notification_icon
        self.get_system_notification_enabled = get_system_notification_enabled
        # Fallback folder for the folder picker if the saved one disappeared.
        self.default_save_location = default_save_location

        self.queue_view = QueueView()

        # True while a playlist listing is being fetched in the background
        # (blocks a second add so two listings never run at once).
        self._playlist_loading = False

        # Assigned by bind_widgets() once the real widgets exist (see the
        # module docstring). The user can't trigger any method that uses
        # them before that, so None until then is safe.
        self.root = None
        self.progress_bar = None
        self.progress_label = None
        self.download_button = None
        self.pause_button = None
        self.queue_add_button = None
        self.cancel_button = None
        self.queue_list_frame = None
        self.queue_header_label = None
        self.clear_queue_button = None
        self.url_entry = None
        self.option_var = None
        self.playlist_checkbox_var = None
        self.uninstall_button = None
        self.check_updates_button = None
        self.save_location_value_label = None
        self.toast = None  # ToastNotifier, created in bind_widgets() from the toast label

    def bind_widgets(self, **widgets) -> None:
        """Called once from main.py right after build_app_window() returns.
        Each keyword becomes an attribute of the same name, so the names
        must match the ones initialised to None in __init__."""
        # The toast label is not stored directly: ToastNotifier owns it and
        # its animation (see ui/notifications.py).
        toast_label = widgets.pop("toast_label")
        for name, widget in widgets.items():
            setattr(self, name, widget)
        self.toast = ToastNotifier(self.root, toast_label)

    @property
    def lang(self) -> dict:
        """The current UI language dict (changes when the user switches language)."""
        return self.app_state.current_language


    # -- save location -------------------------------------------------------

    def open_downloads_folder(self) -> None:
        if os.name == "nt":
            os.startfile(self.app_state.save_location)
        else:
            webbrowser.open(self.app_state.save_location)

    def update_save_location_label(self) -> None:
        self.save_location_value_label.configure(
            text=format_save_location_display(self.app_state.save_location)
        )

    def choose_save_location(self) -> None:
        folder = filedialog.askdirectory(
            initialdir=self.app_state.save_location
            if os.path.isdir(self.app_state.save_location) else self.default_save_location,
            title=self.lang.get("choose_folder_button", "Choose Folder"),
        )
        if folder:
            self.app_state.save_location = folder
            save_setting("save_location", folder)
            self.update_save_location_label()

    # -- generic UI helpers --------------------------------------------------

    def set_widgets_state(self, state: str) -> None:
        for w in [self.uninstall_button, self.check_updates_button]:
            w.configure(state=state)

    def show_progress(self, text: str = "") -> None:
        self.progress_bar.set(0)
        self.progress_bar.pack(pady=10)
        self.progress_label.configure(text=text)
        self.progress_label.pack()

    def hide_progress(self) -> None:
        self.progress_bar.pack_forget()
        self.progress_label.pack_forget()

    def _show_downloading_ui(self) -> None:
        """Switch the buttons and progress area to the "download in
        progress" layout."""
        # The bottom panel is laid out with pack(), whose order is the order of
        # the pack() calls: Cancel has to be packed BEFORE the progress bar and
        # label to sit above them. A playlist shows the progress area while it
        # loads (see _set_playlist_loading), i.e. before this runs, and
        # re-packing an already packed widget does not move it. So drop the
        # progress area first; show_progress() below adds it back underneath.
        self.hide_progress()
        self.set_widgets_state("disabled")
        self.download_button.pack_forget()
        # Reset to the non-paused look (text, color and icon), in case the
        # previous queue item ended while paused.
        self._set_pause_button_state(paused=False)
        self.pause_button.pack(side="left", padx=5)
        self.queue_add_button.pack(side="left", padx=5)
        self.cancel_button.pack(pady=5)

        remaining = len(self.queue_view.items)
        starting_text = self.lang["download_starting_message"]
        if remaining:
            starting_text += f"  ({self.lang['queue_remaining_label']}: {remaining})"
        self.show_progress(starting_text)

    def _show_idle_ui(self) -> None:
        """Back to the idle layout once the queue has run out."""
        self.render_queue_list()  # clears the just-ended item from the queue list
        self.hide_progress()
        self.set_widgets_state("normal")
        self.pause_button.pack_forget()
        self.download_button.pack(side="left", padx=5)
        self.download_button.configure(state="normal")
        self.queue_add_button.pack_forget()
        self.cancel_button.pack_forget()

    # -- pause button appearance ----------------------------------------------
    # Single place that sets the pause button's text/color/icon together, so
    # the three can never drift out of sync.

    def _set_pause_button_state(self, paused: bool) -> None:
        icon_file = self.RESUME_ICON_FILE if paused else self.PAUSE_ICON_FILE
        icon = self.make_icon(icon_file, "#fbfbfb")
        text_key = "resume_button" if paused else "pause_button"
        self.pause_button.configure(
            text=self.lang[text_key],
            fg_color="#e0a12e",
            hover_color="#b87f1f",
            **({"image": icon} if icon is not None else {}),
        )

    # -- progress callbacks --------------------------------------------------
    # Called from the background download thread (see downloader.py), which
    # must not touch Tkinter widgets, so each callback hands the actual UI
    # update to the main thread via root.after().

    def on_progress(self, percent: float, downloaded_mb: float, total_mb: float, eta: str) -> None:
        self.root.after(0, lambda: self._update_progress_ui(percent, downloaded_mb, total_mb, eta))

    def _update_progress_ui(self, percent: float, downloaded_mb: float, total_mb: float, eta: str) -> None:
        if self.app_state.pause_requested:
            # Stale update: it was queued via root.after() just before the
            # download thread noticed the pause request. By now the
            # download (or ffmpeg) is already stopped/suspended, so drop it
            # instead of overwriting the "paused" label.
            return
        self.progress_bar.set(percent / 100)
        self.progress_label.configure(
            text=(
                f"{percent:.1f}%   |   {downloaded_mb:.2f} / {total_mb:.2f} MB   |   {eta}\n"
                f"{self.lang['operation_in_progress_message']}"
            )
        )

    def on_merge_progress(self, percent: float, elapsed_seconds: float, total_seconds: float, eta: str) -> None:
        """Separate from on_progress: merge progress is based on media time
        processed by ffmpeg, not MB, so it uses a separate label format.
        Covers both the video+audio merge and the audio-only mp3
        conversion."""
        self.root.after(0, lambda: self._update_merge_progress_ui(percent, eta))

    def _update_merge_progress_ui(self, percent: float, eta: str) -> None:
        if self.app_state.pause_requested:
            # Same stale-update guard as _update_progress_ui.
            return
        self.progress_bar.set(percent / 100)
        self.progress_label.configure(
            text=f"{percent:.1f}%   |   {eta}\n{self.lang['merging_message']}"
        )

    def on_cancel_check(self) -> bool:
        return self.app_state.cancel_requested

    def on_pause_check(self) -> bool:
        return self.app_state.pause_requested

    # -- completion / error handling -----------------------------------------

    def on_download_done(self, success_msg_key: str, output_path: str) -> None:
        self.root.after(0, lambda: self._finalize_download(success_msg_key, output_path))

    def _finalize_download(self, success_msg_key: str, output_path: str) -> None:
        lang = self.lang
        # The item is still current here (it is cleared in
        # _advance_queue_or_reset below). Its preview title, when the preview
        # fetch has already arrived, tells the user WHICH download finished;
        # otherwise fall back to the generic message.
        item = self.queue_view.current_item or {}
        video_title = ((item.get("preview") or {}).get("title") or "").strip()
        self.send_notification(
            self.get_system_notification_enabled(),
            lang["operation_completed_message"],
            video_title or lang[success_msg_key],
            self.notification_icon,
            open_path=item.get("save_location", self.app_state.save_location),
            open_label=lang.get("open_folder_notification_button", "Open folder"),
            play_path=output_path,
            play_label=lang.get("play_notification_button", "Play"),
        )
        self._advance_queue_or_reset()

    def on_download_error(self, msg: str) -> None:
        self.root.after(0, lambda: self._handle_error(msg))

    def on_download_cancelled(self) -> None:
        self.root.after(0, self._handle_cancelled)

    def _handle_cancelled(self) -> None:
        """User pressed Cancel (or closed the app mid-download). This is an
        intended action, not a failure: no popup, just a brief toast, then
        move on to the next queued item (or back to idle)."""
        if not self.app_state.closing:  # window is withdrawn while closing — nothing to show
            self.toast.show(self.lang["download_canceled_message"])
        self._advance_queue_or_reset()

    def _handle_error(self, msg: str) -> None:
        if not self.app_state.closing:  # closing cancels the download on purpose — no error popup
            messagebox.showerror(self.lang["error_title"], msg)
        self._advance_queue_or_reset()

    def _advance_queue_or_reset(self) -> None:
        """Shared by finished, failed and cancelled downloads: drop the item
        that just ended, then either start the next queued one or reset the
        action buttons/progress area back to idle."""
        self.queue_view.current_item = None
        if self.queue_view.items:
            self.process_next_in_queue()
        else:
            set_keep_awake(False)  # nothing left to download: allow sleep again
            self._show_idle_ui()

    # -- queue rendering / preview -------------------------------------------

    def render_queue_list(self) -> None:
        """Redraws the queue list with the current theme color and language
        (see QueueView.render for the row layout). Call it after any change
        to the queue, the theme or the language."""
        self.queue_view.render(
            widgets={
                "list_frame": self.queue_list_frame,
                "header_label": self.queue_header_label,
                "clear_button": self.clear_queue_button,
            },
            text_color=self.theme_manager.queue_item_text_color,
            make_icon=self.make_icon,
            quality_label=lambda key: quality_label(key, self.lang),
            current_language=self.lang,
            on_remove=self.remove_from_queue,
        )
        # Playlist rows: fetch the thumbnails of the rows that were just drawn
        # (rows that already have one, or are being fetched, are skipped).
        self.queue_view.ensure_thumbnails(after=self.root.after, on_done=self._on_thumbnail_ready)

    def _on_thumbnail_ready(self, item_id: int, image) -> None:
        """A playlist row's thumbnail arrived (UI thread, via root.after)."""
        if not self.app_state.closing:
            self.queue_view.apply_thumbnail(item_id, image)

    def fetch_queue_item_preview(self, item: dict) -> None:
        """Fetches preview info in the background and attaches it to the
        queued item. The item is looked up by ID when the result arrives,
        so it is skipped if the item was removed in the meantime."""
        self.queue_view.fetch_preview(item, after=self.root.after, on_done=self._apply_preview_and_render)

    def _apply_preview_and_render(self, item_id: int, info: dict, thumb_bytes) -> None:
        self.queue_view.apply_preview(item_id, info, thumb_bytes)
        self.render_queue_list()

    def remove_from_queue(self, item_id: int) -> None:
        self.queue_view.remove(item_id)
        self.render_queue_list()

    def clear_queue(self) -> None:
        self.queue_view.clear()
        self.render_queue_list()

    # -- adding / starting downloads ------------------------------------------

    def add_to_queue(self) -> None:
        if self._playlist_loading:
            return
        raw_url = self.url_entry.get().strip()
        error_key = validate_video_url(raw_url)
        if error_key:
            messagebox.showwarning(
                self.lang["warning_title"],
                self.lang[error_key],
            )
            return

        quality_key = resolve_quality_key(self.option_var.get())
        if not quality_key:
            messagebox.showwarning(
                self.lang["warning_title"],
                self.lang["quality_error_message"],
            )
            return

        # Playlist: a bare /playlist link always, a watch?v=...&list=... link
        # only when the "download whole playlist" checkbox is ticked.
        list_id = get_youtube_playlist_id(raw_url)
        if list_id and (is_playlist_page_url(raw_url) or self.playlist_checkbox_var.get()):
            self._load_playlist(raw_url, list_id, quality_key)
            return

        url = clean_playlist_url(raw_url)
        queued_item = self.queue_view.enqueue(url, quality_key)
        self.url_entry.delete(0, "end")
        self.render_queue_list()
        self.fetch_queue_item_preview(queued_item)

        if self.queue_view.current_item is None:
            self.process_next_in_queue()

    # -- playlist ---------------------------------------------------------------

    def _set_playlist_loading(self, loading: bool) -> None:
        """While a playlist is being fetched: if nothing is downloading, the
        Download button is hidden and only the loading message is shown (no
        progress bar, there is nothing to measure); if a download is running,
        its progress area is left alone and only "Add to Queue" is disabled.
        Called with False it undoes this; on success the caller switches to the
        downloading layout right after (see _on_playlist_loaded)."""
        self._playlist_loading = loading
        idle = self.queue_view.current_item is None
        self.queue_add_button.configure(state="disabled" if loading else "normal")
        if loading:
            if idle:
                self.download_button.pack_forget()
                self.progress_label.configure(
                    text=self.lang.get("playlist_loading_message", "Loading playlist…")
                )
                self.progress_label.pack()
        elif idle:
            self.hide_progress()
            self.download_button.pack(side="left", padx=5)
            self.download_button.configure(state="normal")

    def _load_playlist(self, raw_url: str, list_id: str, quality_key: str) -> None:
        """Fetches the playlist's video list on a background thread (never on
        the UI thread) and hands the result back via root.after()."""
        self._set_playlist_loading(True)

        def work():
            result, error = None, None
            try:
                exe_path = ensure_ytdlp(get_appdata_path())
                result = fetch_playlist(exe_path, playlist_url(list_id))
            except Exception as e:
                logger.exception("Playlist fetch failed: %s", raw_url)
                error = e
            self.root.after(0, lambda: self._on_playlist_loaded(raw_url, quality_key, result, error))

        threading.Thread(target=work, daemon=True).start()

    def _on_playlist_loaded(self, raw_url: str, quality_key: str, result, error) -> None:
        self._set_playlist_loading(False)
        if self.app_state.closing:
            return
        lang = self.lang
        idle = self.queue_view.current_item is None

        if result is None or not result["entries"]:
            if isinstance(error, DenoNotFoundError):
                msg = lang.get(
                    "error_deno_required",
                    "This playlist requires Deno. Please install Deno "
                    "(e.g. run: winget install DenoLand.Deno) and try again.",
                )
            elif result is not None:
                msg = lang.get("playlist_empty_message", "No downloadable videos found in this playlist.")
            else:
                msg = lang.get("playlist_load_error", "The playlist could not be loaded. Check the link and your connection.")
            messagebox.showerror(lang["error_title"], msg)
            return

        for entry in result["entries"]:
            item = self.queue_view.enqueue(entry["url"], quality_key)
            # No per-video preview request / thumbnail: the flat listing
            # already gives title and duration.
            item["preview"] = {
                "title": entry["title"],
                "duration": format_duration(entry["duration"]),
                "thumb_image": None,
                # Plain HTTP image, no yt-dlp process (see QueueView.ensure_thumbnails).
                "thumb_url": f"https://i.ytimg.com/vi/{entry['id']}/mqdefault.jpg",
            }

        # Clear the entry only if the user did not type something else meanwhile.
        if self.url_entry.get().strip() == raw_url:
            self.url_entry.delete(0, "end")
        self.render_queue_list()  # once, after the loop (never per item)

        if result["truncated"]:
            messagebox.showinfo(
                lang.get("warning_title", "Info"),
                lang.get(
                    "playlist_truncated_message",
                    "The playlist is very long; only the first {n} videos were added.",
                ).replace("{n}", str(len(result["entries"]))),
            )
        if idle:
            self.process_next_in_queue()

    def process_next_in_queue(self) -> None:
        """Pop the next item off the queue and start downloading it. Assumes
        queue_view.current_item is currently None (nothing else is in
        flight)."""
        if self.queue_view.pop_next() is None:
            return

        self.render_queue_list()
        self.app_state.cancel_requested = False
        self.app_state.pause_requested = False

        # Keep the PC from going to sleep while an item is downloading or
        # merging. Stays on across queued items; released by
        # pause_download() while paused, and in _advance_queue_or_reset()
        # once the queue is idle.
        set_keep_awake(True)

        self._show_downloading_ui()
        self._start_download(self.queue_view.current_item)

    def _start_download(self, item: dict) -> None:
        quality_key = item["quality_key"]
        # save_location is read when the item starts, not when it was
        # queued, so a folder changed in the meantime applies. Remembered on
        # the item so the "Open folder" notification button points there.
        item["save_location"] = self.app_state.save_location
        common = dict(
            url=item["url"],
            save_location=item["save_location"],
            on_progress=self.on_progress,
            on_cancel_check=self.on_cancel_check,
            on_error=self.on_download_error,
            on_cancelled=self.on_download_cancelled,
            lang=self.lang,
            on_merge_progress=self.on_merge_progress,
            on_pause_check=self.on_pause_check,
        )
        if quality_key == "audio":
            download_audio(
                **common,
                on_done=lambda path: self.on_download_done("audio_download_complete_message", path),
            )
        else:
            download_video(
                **common,
                target_resolution=quality_key,
                on_done=lambda path: self.on_download_done("download_complete_message", path),
            )

    def cancel_download(self) -> None:
        """Cancels only the item currently downloading. If more items are
        queued, the next one starts automatically once this one stops."""
        self.app_state.cancel_requested = True
        self.progress_label.configure(text=self.lang["download_canceling_message"])

    def pause_download(self) -> None:
        """Toggles the paused state of the item currently downloading.

        The background download thread polls on_pause_check() (see
        downloading/process_runner.py) and reacts differently per phase, so pausing
        genuinely stops network/CPU usage rather than just freezing the
        progress bar: during a yt-dlp download it stops yt-dlp (leaving the
        partial file) and relaunches the same command on resume so it
        continues from that file; during the ffmpeg merge/convert step it
        suspends and later resumes the ffmpeg process in place
        (apply_pause_state in system/process_manager.py).
        """
        self.app_state.pause_requested = not self.app_state.pause_requested
        self._set_pause_button_state(paused=self.app_state.pause_requested)
        # A paused download isn't using the system, so don't hold it awake.
        set_keep_awake(not self.app_state.pause_requested)

        if self.app_state.pause_requested:
            self.progress_label.configure(text=self.lang["operation_paused_message"])