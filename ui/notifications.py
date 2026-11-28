"""
User notifications: system notifications (native Windows toast via
Windows-Toasts) and the in-app toast (a brief label that slides in from the
bottom-right corner).

System notifications: all of them go through notify() — a download finishing
(core/download_controller.py), the sidebar's "preview notification" and
"update notification" toggle buttons (main.py), and the startup update check
(UpdateChecker, which main.py hands notify() to). Each caller passes its own
`enabled` flag, since not all of them follow the same setting. This is also the
only place that imports windows_toasts, so none of the callers needs to know it
exists.

In-app toast: ToastNotifier (below) owns the slide-in/out animation and its
timers. The label widget itself is built by build_app_window() and handed in
by DownloadController.bind_widgets(); this module only animates and
shows/hides it, it doesn't decide *when* a toast appears.
"""

import logging
import os
import re
from pathlib import Path

from utils import get_icon_path

logger = logging.getLogger(__name__)

# Windows-Toasts raises on import on unsupported Windows versions (older than
# Windows 10). Notifications are optional, so that must not stop the app.
try:
    from windows_toasts import (
        InteractableWindowsToaster,
        Toast,
        ToastAudio,
        ToastButton,
        ToastDisplayImage,
        ToastDuration,
        ToastImagePosition,
    )
    from windows_toasts.register_hkey_aumid import register_hkey
    _import_error = None
except Exception as e:
    _import_error = e

# Name Windows shows as the toast's source (and in Settings > Notifications).
APP_DISPLAY_NAME = "Video Downloader"

# Identifies the app to Windows (AppUserModelID). Registered under
# HKCU\\Software\\Classes\\AppUserModelId; the installer removes it on uninstall.
APP_ID = "VideoDownloaderToast.Desktop"

# Shared by the toasts without an action button, so a new one immediately
# replaces the previous one. Toasts with an action button (finished downloads)
# keep the library's random tag, so they never replace another toast.
TOAST_TAG = "video-downloader"

# What each button sends back when clicked.
_OPEN_ARGUMENT = "open"
_PLAY_ARGUMENT = "play"

# os.startfile() runs programs and scripts, so "play" only opens these.
_MEDIA_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".flv", ".3gp", ".ts",
    ".mp3", ".m4a", ".aac", ".opus", ".ogg", ".wav", ".flac",
}

# Control characters and lone surrogates, which a video title could contain and
# toast XML can't hold.
_INVALID_CHARS = re.compile(r"[\x00-\x1f\ud800-\udfff\ufffe\uffff]+")

_toaster = None  # created on the first notification, see _get_toaster()


def _clean_text(text: str, max_len: int = 200) -> str:
    return _INVALID_CHARS.sub(" ", str(text))[:max_len]


def _is_media_file(path: str) -> bool:
    return (os.path.isfile(path)
            and os.path.splitext(path)[1].lower() in _MEDIA_EXTENSIONS)


def _get_toaster():
    """Registers the app ID and creates the toaster, once per run. Buttons need
    InteractableWindowsToaster; without our own app ID, toasts would be shown
    as coming from Command Prompt."""
    global _toaster
    if _toaster is None:
        app_icon = Path(get_icon_path("appIcon.ico"))
        try:
            register_hkey(APP_ID, APP_DISPLAY_NAME,
                          app_icon if app_icon.is_file() else None)
        except Exception as e:  # e.g. registry writes blocked by policy
            logger.warning("Could not register the notification app ID: %s", e)
        _toaster = InteractableWindowsToaster(APP_DISPLAY_NAME, APP_ID)
    return _toaster


def _add_buttons(toast, open_path, open_label, play_path, play_label) -> None:
    """Adds the "play" and "open folder" buttons (each needs its path and its
    label). Web URLs are opened by Windows itself. Local files and folders are
    opened by the app with os.startfile(), which takes the path as it is; such
    a click only does something while the app is still running."""
    targets = {}  # button argument -> (path, check it has to pass)

    if play_path and play_label:
        toast.AddAction(ToastButton(content=_clean_text(play_label), arguments=_PLAY_ARGUMENT))
        targets[_PLAY_ARGUMENT] = (os.path.abspath(play_path), _is_media_file)

    if open_path and open_label:
        label = _clean_text(open_label)
        if open_path.lower().startswith(("http://", "https://")):
            toast.AddAction(ToastButton(content=label, launch=open_path))
        else:
            toast.AddAction(ToastButton(content=label, arguments=_OPEN_ARGUMENT))
            targets[_OPEN_ARGUMENT] = (os.path.abspath(open_path), os.path.isdir)

    if not targets:
        return

    def on_activated(args) -> None:
        # Called on a Windows thread. A click on the toast body arrives here
        # too, with other arguments.
        if args.arguments not in targets:
            return
        path, is_allowed = targets[args.arguments]
        try:
            if is_allowed(path):
                os.startfile(path)
            else:
                logger.warning("Missing or not allowed, not opening: %s", path)
        except OSError as e:
            logger.warning("Could not open %s: %s", path, e)

    toast.on_activated = on_activated


def notify(enabled: bool, title: str, message: str, icon: str,
           open_path: str = None, open_label: str = None,
           play_path: str = None, play_label: str = None) -> None:
    """Shows a native Windows toast, unless `enabled` is False — the user's
    "system_notification" checkbox setting in main.py.

    open_path / open_label (both required together) add a button that opens a
    folder or URL. play_path / play_label add one that plays a media file.

    A failure is logged and swallowed: a notification must never stop the
    download queue from moving on to the next item."""
    if not enabled:
        return
    if _import_error is not None:
        logger.warning("System notifications unavailable: %s", _import_error)
        return
    try:
        toast = Toast(
            [_clean_text(title), _clean_text(message)],
            audio=ToastAudio(),
            duration=ToastDuration.Short,
        )
        if icon and os.path.isfile(icon):
            toast.AddImage(ToastDisplayImage.fromPath(
                icon, position=ToastImagePosition.AppLogo))
        _add_buttons(toast, open_path, open_label, play_path, play_label)
        if not toast.actions:
            toast.tag = TOAST_TAG
        toast.on_failed = lambda args: logger.warning(
            "Windows could not show the notification: %s", args)
        _get_toaster().show_toast(toast)
    except Exception as e:
        logger.warning("System notification failed: %s", e)


class ToastNotifier:
    """Slides a pre-built label in from the right edge, holds it, then slides
    it back out.

    CTk has no built-in animation, so the slide is done by hand: repeatedly
    nudging the label's place(x=...) offset via root.after(). Used for things
    that are neither an error (no popup wanted) nor worth a persistent status
    line — currently just the "cancelled" notice.

    Must be used from the main (Tk) thread only.
    """

    # REST_X/Y are the place() offsets once fully shown; the "hidden" x (fully
    # off the right edge) is computed per-show from the label's own width,
    # since that depends on the message text. ANIM_FRAMES * ANIM_INTERVAL_MS
    # is roughly how long the slide itself takes (12 * 15ms ~ 180ms).
    REST_X = -18
    Y = -50
    ANIM_FRAMES = 12
    ANIM_INTERVAL_MS = 15

    def __init__(self, root, label):
        self.root = root
        self.label = label
        self._hidden_x = 0
        # root.after() ids for the pending hide timer and the in-flight
        # animation frame, so a second toast while one is still showing or
        # sliding cancels it cleanly instead of the two fighting over the
        # widget's position.
        self._hide_job = None
        self._anim_job = None

    def show(self, text: str, duration_ms: int = 2500) -> None:
        self._cancel_timers()
        self.label.configure(text=text)

        # Place far off-screen first, purely to get an accurate width out of
        # winfo_reqwidth() below (it needs the label mapped with its final
        # text/padding to measure correctly) - this position is never seen.
        self.label.place(relx=1.0, rely=1.0, y=self.Y, anchor="se", x=-9999)
        self.label.update_idletasks()
        # A bit past the edge, so no sliver peeks in. Stored so the hide
        # animation slides back to exactly where the show animation started.
        self._hidden_x = self.label.winfo_reqwidth() + 20
        self.label.place_configure(x=self._hidden_x)

        self._animate_x(self._hidden_x, self.REST_X,
                        on_complete=lambda: self._schedule_hide(duration_ms))

    def _schedule_hide(self, duration_ms: int) -> None:
        self._hide_job = self.root.after(duration_ms, self._start_hide)

    def _start_hide(self) -> None:
        self._hide_job = None
        self._animate_x(self.REST_X, self._hidden_x, on_complete=self.label.place_forget)

    def _animate_x(self, start_x: int, end_x: int, frame: int = 0, on_complete=None) -> None:
        t = frame / self.ANIM_FRAMES
        eased = 1 - (1 - t) ** 3  # ease-out cubic: fast start, gentle landing
        self.label.place_configure(x=round(start_x + (end_x - start_x) * eased))

        if frame >= self.ANIM_FRAMES:
            self._anim_job = None
            if on_complete:
                on_complete()
            return
        self._anim_job = self.root.after(
            self.ANIM_INTERVAL_MS,
            lambda: self._animate_x(start_x, end_x, frame + 1, on_complete),
        )

    def _cancel_timers(self) -> None:
        if self._hide_job is not None:
            self.root.after_cancel(self._hide_job)
            self._hide_job = None
        if self._anim_job is not None:
            self.root.after_cancel(self._anim_job)
            self._anim_job = None