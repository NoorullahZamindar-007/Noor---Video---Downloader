from __future__ import annotations

import queue
import threading
import traceback
from io import BytesIO
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

from config import APP_NAME, DEFAULT_DOWNLOAD_DIR, HISTORY_FILE, NOTICE, QUALITY_OPTIONS, SETTINGS_FILE, WINDOW_SIZE
from downloader import DependencyError, DownloadCancelled, VideoDownloader, has_ffmpeg, has_ytdlp
from utils import coerce_dict, coerce_list, format_bytes, format_duration, format_eta, now_stamp, open_folder, read_json, write_json
from urllib.parse import urlparse

from validators import (
    detect_platform,
    host_resolves_to_non_public,
    validate_url,
)


# The thumbnail fetch caps the *compressed* body at 5 MB, but that
# does not bound the decoded image: a solid-colour 12000x12000 PNG is
# under 0.5 MB on the wire and 432 MB once decoded, and the preview it
# feeds is 220x124. Refuse dimensions no real thumbnail needs before
# decoding anything (see _show_thumbnail).
_MAX_THUMBNAIL_DIMENSION = 8192
_MAX_THUMBNAIL_PIXELS = 16_777_216  # 4096x4096


def _final_url_is_public(url: str) -> bool:
    """True when a fetched URL's final address is still a public http(s) URL.

    requests follows redirects silently, so a thumbnail URL that
    validates up front can still land on a private host (or a
    non-http(s) scheme) after a redirect; the fetch paths check the
    URL they were given, not where it ended up. The reel script
    already closes this gap for its own fetches; do the same here.
    """
    if not validate_url(url)[0]:
        return False
    return not host_resolves_to_non_public(urlparse(url).hostname or "")


def _saved_download_folder(settings: dict) -> str:
    r"""The download folder from settings, or the default when it is unusable.

    settings.json is hand-editable: a non-string value there (a list, a
    number) would otherwise be stringified by StringVar, and the app
    would create a folder literally named "['C:\...']" instead of
    using the default. A blank string is the same case — the folder
    entry would look empty and the download would land in the default
    only by luck of the fallback in _download.
    """
    folder = settings.get("download_folder")
    if not isinstance(folder, str) or not folder.strip():
        return str(DEFAULT_DOWNLOAD_DIR)
    return folder


class NoorVideoDownloaderApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title(APP_NAME)
        self.geometry(WINDOW_SIZE)
        self.minsize(920, 680)

        self.downloader = VideoDownloader()
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        # Settings/history are hand-editable JSON: coerce the shape so a
        # valid-but-wrong JSON value (a list in settings.json, a dict in
        # history.json) falls back to defaults instead of crashing the
        # app at startup on .get/.insert.
        self.settings = coerce_dict(read_json(SETTINGS_FILE, {}))
        self.history: list[dict] = coerce_list(read_json(HISTORY_FILE, []))

        # A hand-edited or older settings.json could hold a quality string
        # that no longer exists; without this the menu shows a value the
        # downloader silently maps back to "Best video" anyway.
        saved_quality = self.settings.get("quality")
        if saved_quality not in QUALITY_OPTIONS:
            saved_quality = QUALITY_OPTIONS[0]
        self.current_info: dict | None = None
        # The URL current_info was fetched for: downloading a different
        # URL without fetching its info first must not record the old
        # video's title in the history (see _download).
        self._info_url: str | None = None
        # URL of the fetch currently in flight; copied to _info_url only
        # when the info actually arrives, so a failed fetch cannot make
        # _info_url point at a URL with no info behind it.
        self._pending_info_url: str | None = None
        self.last_error_details = ""
        self.worker_running = False
        self.thumbnail_image = None
        # Token guards against a stale thumbnail fetch overwriting a newer
        # result when the user fetches info for several URLs in a row.
        self._thumbnail_token = 0

        self.url_var = ctk.StringVar()
        self.platform_var = ctk.StringVar(value="Platform: -")
        self.folder_var = ctk.StringVar(value=_saved_download_folder(self.settings))
        self.quality_var = ctk.StringVar(value=saved_quality)
        self.progress_var = ctk.DoubleVar(value=0)
        self.speed_var = ctk.StringVar(value="Speed: -")
        self.eta_var = ctk.StringVar(value="ETA: -")
        self.status_var = ctk.StringVar(value="Ready")

        self._build_ui()
        self._check_dependencies()
        self.after(100, self._drain_events)

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(6, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, padx=24, pady=(18, 6), sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(header, text=APP_NAME, font=ctk.CTkFont(size=28, weight="bold")).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(header, text=NOTICE, text_color="#f6c177", font=ctk.CTkFont(size=14)).grid(row=1, column=0, pady=(4, 0), sticky="w")
        ctk.CTkButton(header, text="About", width=90, command=self._show_about).grid(row=0, column=1, rowspan=2, sticky="e")

        url_frame = ctk.CTkFrame(self, corner_radius=8)
        url_frame.grid(row=1, column=0, padx=24, pady=10, sticky="ew")
        url_frame.grid_columnconfigure(0, weight=1)
        self.url_entry = ctk.CTkEntry(url_frame, textvariable=self.url_var, placeholder_text="Paste a public video/media URL", height=40)
        self.url_entry.grid(row=0, column=0, padx=(14, 8), pady=14, sticky="ew")
        self.url_entry.bind("<KeyRelease>", lambda _event: self._update_platform())
        ctk.CTkButton(url_frame, text="Paste", width=82, command=self._paste_url).grid(row=0, column=1, padx=6)
        ctk.CTkButton(url_frame, text="Clear", width=82, command=self._clear_url).grid(row=0, column=2, padx=6)
        ctk.CTkButton(url_frame, text="Fetch Info", width=110, command=self._fetch_info).grid(row=0, column=3, padx=(6, 14))

        options = ctk.CTkFrame(self, corner_radius=8)
        options.grid(row=2, column=0, padx=24, pady=(0, 10), sticky="ew")
        options.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(options, textvariable=self.platform_var).grid(row=0, column=0, padx=14, pady=12, sticky="w")
        ctk.CTkEntry(options, textvariable=self.folder_var).grid(row=0, column=1, padx=8, sticky="ew")
        ctk.CTkButton(options, text="Folder", width=86, command=self._choose_folder).grid(row=0, column=2, padx=6)
        ctk.CTkOptionMenu(options, values=QUALITY_OPTIONS, variable=self.quality_var, command=lambda _v: self._save_settings()).grid(row=0, column=3, padx=(6, 14))

        info = ctk.CTkFrame(self, corner_radius=8)
        info.grid(row=3, column=0, padx=24, pady=(0, 10), sticky="ew")
        info.grid_columnconfigure(1, weight=1)
        self.thumbnail = ctk.CTkLabel(info, text="No thumbnail", width=220, height=124, fg_color="#111827", corner_radius=6)
        self.thumbnail.grid(row=0, column=0, rowspan=4, padx=14, pady=14)
        self.title_label = ctk.CTkLabel(info, text="Title: -", anchor="w", wraplength=720)
        self.title_label.grid(row=0, column=1, padx=(0, 14), pady=(14, 2), sticky="ew")
        self.uploader_label = ctk.CTkLabel(info, text="Uploader: -", anchor="w")
        self.uploader_label.grid(row=1, column=1, padx=(0, 14), pady=2, sticky="ew")
        self.duration_label = ctk.CTkLabel(info, text="Duration: -", anchor="w")
        self.duration_label.grid(row=2, column=1, padx=(0, 14), pady=2, sticky="ew")
        self.formats_label = ctk.CTkLabel(info, text="Available qualities: fetch info to preview", anchor="w", wraplength=720)
        self.formats_label.grid(row=3, column=1, padx=(0, 14), pady=(2, 14), sticky="ew")

        actions = ctk.CTkFrame(self, corner_radius=8)
        actions.grid(row=4, column=0, padx=24, pady=(0, 10), sticky="ew")
        actions.grid_columnconfigure(0, weight=1)
        self.progress = ctk.CTkProgressBar(actions, variable=self.progress_var)
        self.progress.grid(row=0, column=0, columnspan=5, padx=14, pady=(14, 8), sticky="ew")
        ctk.CTkLabel(actions, textvariable=self.status_var).grid(row=1, column=0, padx=14, pady=(0, 12), sticky="w")
        ctk.CTkLabel(actions, textvariable=self.speed_var).grid(row=1, column=1, padx=8, pady=(0, 12), sticky="w")
        ctk.CTkLabel(actions, textvariable=self.eta_var).grid(row=1, column=2, padx=8, pady=(0, 12), sticky="w")
        self.download_button = ctk.CTkButton(actions, text="Download", command=self._download)
        self.download_button.grid(row=1, column=3, padx=6, pady=(0, 12))
        ctk.CTkButton(actions, text="Cancel", fg_color="#9f1239", hover_color="#be123c", command=self.downloader.cancel).grid(row=1, column=4, padx=(6, 14), pady=(0, 12))

        tabs = ctk.CTkTabview(self)
        tabs.grid(row=6, column=0, padx=24, pady=(0, 18), sticky="nsew")
        tabs.add("Status Log")
        tabs.add("History")
        tabs.tab("Status Log").grid_columnconfigure(0, weight=1)
        tabs.tab("Status Log").grid_rowconfigure(0, weight=1)
        tabs.tab("History").grid_columnconfigure(0, weight=1)
        tabs.tab("History").grid_rowconfigure(0, weight=1)

        self.log = ctk.CTkTextbox(tabs.tab("Status Log"), wrap="word")
        self.log.grid(row=0, column=0, columnspan=3, padx=8, pady=8, sticky="nsew")
        ctk.CTkButton(tabs.tab("Status Log"), text="Open Downloads Folder", command=self._open_downloads_folder).grid(row=1, column=0, padx=8, pady=(0, 8), sticky="w")
        self.copy_error_button = ctk.CTkButton(tabs.tab("Status Log"), text="Copy Error Details", state="disabled", command=self._copy_error_details)
        self.copy_error_button.grid(row=1, column=1, padx=8, pady=(0, 8), sticky="w")

        self.history_box = ctk.CTkTextbox(tabs.tab("History"), wrap="word")
        self.history_box.grid(row=0, column=0, columnspan=2, padx=8, pady=8, sticky="nsew")
        ctk.CTkButton(tabs.tab("History"), text="Refresh History", command=self._render_history).grid(row=1, column=0, padx=8, pady=(0, 8), sticky="w")
        ctk.CTkButton(tabs.tab("History"), text="Clear History", fg_color="#7f1d1d", hover_color="#991b1b", command=self._clear_history).grid(row=1, column=1, padx=8, pady=(0, 8), sticky="w")
        self._render_history()

    def _check_dependencies(self) -> None:
        if not has_ytdlp():
            self._log("yt-dlp is not installed. Run: pip install -r requirements.txt")
            self.status_var.set("Missing yt-dlp")
        elif not has_ffmpeg():
            self._log("Audio conversion requires FFmpeg. Please install FFmpeg and add it to PATH.")
        else:
            self._log("Dependencies ready.")

    def _paste_url(self) -> None:
        try:
            self.url_var.set(self.clipboard_get().strip())
            self._update_platform()
        except Exception:
            self._log("Clipboard is empty or unavailable.")

    def _clear_url(self) -> None:
        self.url_var.set("")
        self.current_info = None
        self._info_url = None
        self._pending_info_url = None
        self.platform_var.set("Platform: -")
        self.title_label.configure(text="Title: -")
        self.uploader_label.configure(text="Uploader: -")
        self.duration_label.configure(text="Duration: -")
        self.formats_label.configure(text="Available qualities: fetch info to preview")
        self.thumbnail.configure(text="No thumbnail", image=None)
        # Bump the token so an in-flight thumbnail fetch from before the
        # clear cannot repopulate the preview afterwards.
        self._thumbnail_token += 1

    def _choose_folder(self) -> None:
        folder = filedialog.askdirectory(initialdir=self.folder_var.get() or str(DEFAULT_DOWNLOAD_DIR))
        if folder:
            self.folder_var.set(folder)
            self._save_settings()

    def _open_downloads_folder(self) -> None:
        # The folder entry is free text: cleared, it made open_folder
        # raise ValueError (blank path), and pointing at a file it
        # raised OSError -- both escaped the button callback as a
        # traceback and nothing visibly happened. Mirror _download's
        # blank-folder fallback to the default, and report a folder
        # that cannot be opened in the log instead of crashing.
        folder = self.folder_var.get().strip() or str(DEFAULT_DOWNLOAD_DIR)
        self.folder_var.set(folder)
        try:
            open_folder(folder)
        except (OSError, ValueError) as exc:
            self._log(f"Could not open downloads folder: {exc}")

    def _update_platform(self) -> None:
        url = self.url_var.get().strip()
        ok, _message = validate_url(url)
        self.platform_var.set(f"Platform: {detect_platform(url) if ok else '-'}")

    def _fetch_info(self) -> None:
        url = self.url_var.get().strip()
        ok, message = validate_url(url)
        if not ok:
            self._show_error(message)
            return
        # Only record the pending URL when a worker actually starts: if
        # another task is running, _run_worker refuses silently, and
        # recording the new URL here would let the in-flight fetch's
        # result get labelled with the wrong URL when it arrives.
        if self._run_worker("Fetching public metadata", lambda: self.downloader.get_info(url), "info"):
            self._pending_info_url = url
        else:
            self._pending_info_url = None

    def _download(self) -> None:
        url = self.url_var.get().strip()
        ok, message = validate_url(url)
        if not ok:
            self._show_error(message)
            return
        if not self.settings.get("permission_notice_seen"):
            if not messagebox.askokcancel(APP_NAME, f"{NOTICE}\n\nContinue only if this is your content or you have permission."):
                return
            self.settings["permission_notice_seen"] = True
            self._save_settings()
        # The preview may belong to an earlier URL: fetching info for A
        # then downloading B without fetching B first used to record A's
        # title in the history for B's file. Drop it so _add_history
        # falls back to the downloaded filename instead.
        if self._info_url != url:
            self.current_info = None
        self._save_settings()
        quality = self.quality_var.get()
        if quality == "Audio only MP3" and not has_ffmpeg():
            self._show_error("Audio conversion requires FFmpeg. Please install FFmpeg and add it to PATH.")
            return
        # An empty folder entry would otherwise send ensure_folder down
        # Path(""), which resolves to the app's working directory and drops
        # the download somewhere the user will never look.
        folder = self.folder_var.get().strip() or str(DEFAULT_DOWNLOAD_DIR)
        self.folder_var.set(folder)
        self.progress_var.set(0)
        self.speed_var.set("Speed: -")
        self.eta_var.set("ETA: -")
        self._run_worker("Starting download", lambda: self.downloader.download(url, folder, quality, self._progress), "done")

    def _run_worker(self, start_message: str, work, done_kind: str) -> bool:
        if self.worker_running:
            self._log("Another task is already running.")
            return False
        self.worker_running = True
        self.download_button.configure(state="disabled")
        self.status_var.set(start_message)
        self._log(start_message + "...")

        def wrapped() -> None:
            try:
                self.events.put((done_kind, work()))
            except DownloadCancelled as exc:
                self.events.put(("cancelled", str(exc)))
            except Exception as exc:
                details = traceback.format_exc()
                print(details)
                self.events.put(("error", (str(exc), details)))

        threading.Thread(target=wrapped, daemon=True).start()
        return True

    def _progress(self, data: dict) -> None:
        self.events.put(("progress", data))

    def _drain_events(self) -> None:
        # The reschedule must run even if one event handler throws:
        # otherwise a single bad event kills the loop and the UI freezes
        # in its last state while worker threads keep queueing events.
        try:
            while not self.events.empty():
                kind, payload = self.events.get()
                try:
                    if kind == "info":
                        self._show_info(payload)  # type: ignore[arg-type]
                        self._finish_worker("Metadata ready")
                    elif kind == "thumbnail":
                        token, content = payload  # type: ignore[misc]
                        self._show_thumbnail(token, content)
                    elif kind == "progress":
                        self._show_progress(payload)  # type: ignore[arg-type]
                    elif kind == "done":
                        self.progress_var.set(1)
                        self._finish_worker(f"Saved: {payload}")
                        self._add_history(str(payload))
                    elif kind == "cancelled":
                        self._finish_worker("Download cancelled")
                    elif kind == "error":
                        message, details = payload  # type: ignore[misc]
                        self._show_error(message, details)
                        self.worker_running = False
                        self.download_button.configure(state="normal")
                except Exception as exc:
                    self._log(f"Ignoring failed UI event {kind!r}: {exc}")
        finally:
            self.after(100, self._drain_events)

    def _finish_worker(self, message: str) -> None:
        self.worker_running = False
        self.download_button.configure(state="normal")
        self.status_var.set(message)
        self._log(message)

    def _show_info(self, info: dict) -> None:
        self.current_info = info
        self._info_url = self._pending_info_url
        self.title_label.configure(text=f"Title: {info['title']}")
        self.uploader_label.configure(text=f"Uploader: {info.get('uploader') or 'Unknown'}")
        self.duration_label.configure(text=f"Duration: {format_duration(info.get('duration'))}")
        self.platform_var.set(f"Platform: {info.get('platform') or detect_platform(self.url_var.get())}")
        formats = ", ".join(info.get("formats") or []) or "No separate quality list available"
        self.formats_label.configure(text=f"Available qualities: {formats}")
        self._queue_thumbnail_fetch(info.get("thumbnail"))

    def _queue_thumbnail_fetch(self, url: str | None) -> None:
        """Fetch the thumbnail without blocking the UI thread.

        The network read used to run inline here, freezing the whole
        window for up to 8 seconds on slow connections. It now runs in a
        daemon thread and posts the raw bytes back through the events
        queue; the Tk image is still created on the main thread in
        _show_thumbnail.
        """
        self._thumbnail_token += 1
        token = self._thumbnail_token
        if not url:
            self.thumbnail.configure(text="No thumbnail", image=None)
            return
        self.thumbnail.configure(text="Loading thumbnail…", image=None)

        def work() -> None:
            try:
                import requests

                # The thumbnail URL comes from yt-dlp metadata (the
                # video page), so it is attacker-influenced: the
                # download/info paths validate the user URL and reject
                # private hosts, but this fetch did neither, so a
                # thumbnail pointing at 127.0.0.1 or a LAN address made
                # the app GET an internal address. Apply the same
                # checks here; a failure just shows "Thumbnail
                # unavailable" instead of fetching anything.
                if not validate_url(url)[0]:
                    raise ValueError("Thumbnail URL is not a valid public URL.")
                if host_resolves_to_non_public(urlparse(url).hostname or ""):
                    raise ValueError("Thumbnail URL points at a private host.")

                # Stream with a size cap and an image content-type check:
                # the old response.content read the whole body into
                # memory, so an oversized reply (or an error page served
                # with a 200) ballooned RAM before _show_thumbnail could
                # reject it as undecodable.
                max_bytes = 5 * 1024 * 1024
                with requests.get(url, timeout=8, stream=True) as response:
                    response.raise_for_status()
                    # requests follows redirects silently: the host
                    # checks above covered the URL yt-dlp reported,
                    # not where it ended up. A redirect onto a private
                    # host (or off http(s) entirely) must not be read
                    # as the thumbnail.
                    if not _final_url_is_public(response.url):
                        raise ValueError("Thumbnail URL redirected to a private or invalid address.")
                    content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if not content_type.startswith("image/"):
                        raise ValueError("Thumbnail URL did not return an image.")
                    chunks = []
                    total = 0
                    for chunk in response.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError("Thumbnail is too large.")
                        chunks.append(chunk)
                self.events.put(("thumbnail", (token, b"".join(chunks))))
            except Exception:
                self.events.put(("thumbnail", (token, None)))

        threading.Thread(target=work, daemon=True).start()

    def _show_thumbnail(self, token: int, content: bytes | None) -> None:
        # A newer fetch may already be in flight; ignore stale results so
        # the preview always matches the last metadata shown.
        if token != self._thumbnail_token:
            return
        if not content:
            self.thumbnail.configure(text="Thumbnail unavailable", image=None)
            return
        try:
            from PIL import Image

            image = Image.open(BytesIO(content))
            # Image.open only reads the header, so the size is known
            # before any pixel data is decoded: check it here, or a
            # tiny compressed file with huge dimensions (the fetch's
            # 5 MB cap does not stop one) allocates hundreds of MB in
            # load() below just to fill a 220x124 preview.
            width, height = image.size
            if (
                width <= 0
                or height <= 0
                or width > _MAX_THUMBNAIL_DIMENSION
                or height > _MAX_THUMBNAIL_DIMENSION
                or width * height > _MAX_THUMBNAIL_PIXELS
            ):
                raise ValueError("Thumbnail dimensions are too large.")
            # A truncated or corrupt
            # file decodes lazily, so without this the failure surfaced
            # later, when the image was rendered, outside this try —
            # instead of showing "Thumbnail unavailable" here.
            image.load()
            self.thumbnail_image = ctk.CTkImage(image, size=(220, 124))
            self.thumbnail.configure(text="", image=self.thumbnail_image)
        except Exception:
            self.thumbnail.configure(text="Thumbnail unavailable", image=None)

    def _show_progress(self, data: dict) -> None:
        percent = data.get("percent")
        # Progress payloads come from yt-dlp hooks; a non-numeric value
        # used to raise here, killing this event (the drain loop logs it,
        # but the bar then freezes at its last value for the rest of the
        # download). Ignore unusable values and keep the other fields.
        # A bool is not a percent either (float(True) slammed the bar
        # to full), an infinite percent clamped to full/empty below
        # instead of being ignored like NaN, and float(10**400) raises
        # OverflowError, which the except below did not catch.
        try:
            percent_value = (
                float(percent)
                if percent is not None and not isinstance(percent, bool)
                else None
            )
        except (TypeError, ValueError, OverflowError):
            percent_value = None
        if (
            percent_value is not None
            and percent_value == percent_value
            and percent_value not in (float("inf"), float("-inf"))
        ):
            self.progress_var.set(max(0, min(1, percent_value)))
        self.speed_var.set(f"Speed: {format_bytes(data.get('speed'))}/s")
        self.eta_var.set(f"ETA: {format_eta(data.get('eta'))}")
        self.status_var.set(data.get("text") or "Downloading")

    def _show_error(self, message: str, details: str | None = None) -> None:
        # A failed download used to leave the progress bar at its last
        # partial value, which read as progress on a download that had
        # actually failed. No download is in progress when an error is
        # shown, so reset the bar; the status line already says Error.
        self.progress_var.set(0)
        self.last_error_details = details or message
        self.copy_error_button.configure(state="normal")
        friendly = message or "Something went wrong."
        self._log(f"Error: {friendly}")
        if details:
            self._log("Full error details:")
            self.log.insert("end", details + "\n")
            self.log.see("end")
        self.status_var.set("Error")

    def _copy_error_details(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.last_error_details)
        self._log("Error details copied to clipboard.")

    def _add_history(self, filepath: str) -> None:
        item = {
            "time": now_stamp(),
            "title": (self.current_info or {}).get("title") or Path(filepath).name,
            "platform": detect_platform(self.url_var.get()),
            "quality": self.quality_var.get(),
            "url": self.url_var.get().strip(),
            "final_file": filepath,
            "file": filepath,
        }
        self.history.insert(0, item)
        self.history = self.history[:100]
        write_json(HISTORY_FILE, self.history)
        self._render_history()

    def _clear_history(self) -> None:
        if not self.history:
            return
        if not messagebox.askyesno(APP_NAME, "Delete all download history entries?"):
            return
        self.history = []
        write_json(HISTORY_FILE, self.history)
        self._render_history()
        self._log("Download history cleared.")

    def _render_history(self) -> None:
        self.history_box.delete("1.0", "end")
        # Same corrupt-file class as the coerce above: a hand-edited
        # history entry that is not an object must not crash the
        # render on .get; skip it instead. When every entry is
        # skipped there is nothing to show, so say so like an empty
        # history instead of leaving a blank box.
        entries = [item for item in self.history if isinstance(item, dict)]
        if not entries:
            self.history_box.insert("end", "No downloads yet.\n")
            return

        def text(value) -> str:
            # A missing/blank/non-text field rendered as the literal
            # "None" (or "['...']" for a list) in the history box;
            # show a placeholder like the other labels do. A numeric
            # value is still text worth showing; a bool is not.
            if isinstance(value, str) and value.strip():
                return value.strip()
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and value == value
                and abs(value) != float("inf")
            ):
                return str(value)
            return "-"

        for item in entries:
            # Older/hand-edited entries may carry only final_file
            # (the key _add_history also writes); fall back to it
            # instead of showing "-" for a file that is recorded.
            file_text = text(item.get("file"))
            if file_text == "-":
                file_text = text(item.get("final_file"))
            self.history_box.insert(
                "end",
                f"{text(item.get('time'))} | {text(item.get('platform'))} | {text(item.get('quality'))}\n"
                f"{text(item.get('title'))}\n{file_text}\n{text(item.get('url'))}\n\n",
            )

    def _save_settings(self) -> None:
        self.settings["download_folder"] = self.folder_var.get()
        self.settings["quality"] = self.quality_var.get()
        write_json(SETTINGS_FILE, self.settings)

    def _show_about(self) -> None:
        messagebox.showinfo(
            APP_NAME,
            f"{APP_NAME}\n\n{NOTICE}\n\nSupports public media links handled by yt-dlp. Private, login-restricted, paywalled, DRM-protected, removed, or region-restricted content is not bypassed.",
        )

    def _log(self, message: str) -> None:
        self.log.insert("end", f"[{now_stamp()}] {message}\n")
        self.log.see("end")


if __name__ == "__main__":
    NoorVideoDownloaderApp().mainloop()



