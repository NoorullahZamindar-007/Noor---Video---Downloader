from __future__ import annotations

import importlib.util
import math
import os
import re 
import threading 
from pathlib import Path
from typing import Callable

from config import QUALITY_FORMATS
from utils import (
    check_ffmpeg_installed,
    cleanup_partial_files,
    ensure_folder,
    find_tool,
    get_quality_label,
    get_unique_output_template,
    is_partial_file,
)
from urllib.parse import urlparse

from validators import detect_platform, resolve_host_status, validate_url


class DownloadCancelled(Exception):
    pass


class DependencyError(RuntimeError):
    pass


ProgressCallback = Callable[[dict], None]


def has_ytdlp() -> bool:
    return importlib.util.find_spec("yt_dlp") is not None


def has_ffmpeg() -> bool:
    return check_ffmpeg_installed()


def _check_public_host(url: str) -> None:
    """Reject hosts that resolve to a private address, or not at all.

    validate_url() only inspects the literal host string, so a
    public-looking hostname whose DNS points at 127.0.0.1 (or any
    private range -- attacker-controlled DNS / DNS rebinding) would sail
    through it and reach yt-dlp. A DNS failure is a third case, not a
    private one: it used to be reported as "Local or private URLs are
    not supported", which sent users looking for a local-network
    problem when the host simply did not exist (a typo, or no internet
    connection). Shared by get_info() and download() so the two paths
    cannot drift apart.
    """
    host_status = resolve_host_status(urlparse(url.strip()).hostname or "")
    if host_status == "unresolvable":
        raise ValueError("Could not resolve the host name. Check the URL and your internet connection.")
    if host_status == "non-public":
        raise ValueError("Local or private URLs are not supported.")


def _metadata_text(value) -> str:
    """One metadata text field, trimmed, or "" when it carries no text.

    yt-dlp metadata is not guaranteed clean: a blank title/uploader
    ("   ") is truthy, so the old `or "Untitled"` / `or "Unknown"`
    fallbacks in get_info() never fired and the preview (and the
    history entry recorded from it) showed blank text. A padded
    value is trimmed for the same reason. A numeric value still
    counts as text (str() it, like a numeric server name elsewhere);
    a bool does not -- str(True) would display a title literally
    called "True". Containers and other types carry no text here.
    """
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, str):
        # Bound the length too: a megabyte-long "title" from broken
        # or hostile metadata was shown whole in the preview label
        # and recorded whole in the history entry, pushing
        # history.json past its load-time size cap so the next
        # start silently reset the whole history. No real title or
        # uploader is anywhere near 500 characters.
        return value.strip()[:500].strip()
    if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
        # Bound the magnitude before str(): an int with more than
        # 4300 digits raises ValueError on str() (Python's
        # int-to-string limit), which crashed get_info()/download()
        # instead of falling back like other unusable titles, and
        # str(1e308) displayed "1e+308" as the title. No real title
        # or uploader is a number anywhere near 10**18.
        return str(value) if abs(value) < 10**18 else ""
    return ""


class VideoDownloader:
    def __init__(self) -> None:
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def reset(self) -> None:
        self._cancel.clear()

    def _fetch_metadata(self, ytdlp, url: str) -> dict:
        """Fetch a URL's metadata once, with one error mapping.

        get_info() and download() used to carry identical copies of
        this block; the copies drifted, so a fix in one path silently
        left the other behind. Both callers want the same behaviour:
        a DownloadError becomes the friendly message, any other
        failure becomes "Could not read video information", a Cancel
        pressed during the (possibly slow) fetch aborts before any
        download starts, and a None/non-dict result is a readable
        error instead of an AttributeError further down.
        """
        try:
            with ytdlp.YoutubeDL({**self._base_options(), "skip_download": True}) as ydl:
                info = ydl.extract_info(url, download=False)
        except ytdlp.utils.DownloadError as exc:
            raise RuntimeError(self._friendly_error(str(exc), include_raw=True)) from exc
        except Exception as exc:
            # yt-dlp wraps most failures in DownloadError, but a raw
            # exception (a socket timeout, an extractor bug) used to
            # escape with no context — the UI showed e.g. bare "timed
            # out". Say what was being done instead.
            raise RuntimeError("Could not read video information for this URL.") from exc

        # Cancel is otherwise only checked in the download progress
        # hook, so pressing Cancel during a slow metadata fetch did
        # nothing until the fetch finished (up to ~20 s, longer with
        # yt-dlp retries). The worker already surfaces this as
        # "Download cancelled". In download() no partial file exists
        # yet at this point, so there is nothing to clean up.
        if self._cancel.is_set():
            raise DownloadCancelled("Download cancelled.")

        # yt-dlp can return None for a URL whose extractor yields no
        # result; using it unguarded raised a raw AttributeError instead
        # of a clear message.
        if not isinstance(info, dict):
            raise RuntimeError("Could not read video information for this URL.")
        return info

    def get_info(self, url: str) -> dict:
        ok, message = validate_url(url)
        if not ok:
            raise ValueError(message)
        # A cancelled download leaves the flag set until the next
        # download() call resets it; without this, fetching info after
        # a cancelled download raised DownloadCancelled even though the
        # user never cancelled the fetch.
        self.reset()
        _check_public_host(url)

        ytdlp = self._yt_dlp()
        info = self._fetch_metadata(ytdlp, url)

        # Blank/padded text fields fall back like missing ones (see
        # _metadata_text): a blank thumbnail likewise means no
        # thumbnail (not a fetch that fails validation), and a blank
        # webpage_url means the URL the user actually gave.
        thumbnail = info.get("thumbnail")
        webpage_url = info.get("webpage_url")
        return {
            "title": _metadata_text(info.get("title")) or "Untitled",
            "duration": info.get("duration"),
            "uploader": _metadata_text(info.get("uploader"))
            or _metadata_text(info.get("channel"))
            or "Unknown",
            "thumbnail": thumbnail.strip()
            if isinstance(thumbnail, str) and thumbnail.strip()
            else None,
            "platform": detect_platform(url),
            "formats": self._simple_formats(info),
            "webpage_url": webpage_url.strip()
            if isinstance(webpage_url, str) and webpage_url.strip()
            else url,
        }

    def download(self, url: str, folder: str | Path, quality: str, progress: ProgressCallback) -> Path:
        ok, message = validate_url(url)
        if not ok:
            raise ValueError(message)
        # An unknown quality string used to fall through to
        # QUALITY_FORMATS.get(quality, "Best video") below and silently
        # download the best format instead of the one asked for; fail
        # fast here instead, before any metadata fetch or reset.
        if quality not in QUALITY_FORMATS:
            raise ValueError(
                f"Unknown quality option: {quality!r}. "
                f"Choose one of: {', '.join(QUALITY_FORMATS)}."
            )

        # Reset before the DNS check, like get_info(): the check can
        # take seconds, and a Cancel pressed during it used to be
        # cleared by the reset below, so the download ran anyway.
        self.reset()
        _check_public_host(url)
        if self._cancel.is_set():
            raise DownloadCancelled("Download cancelled.")

        ytdlp = self._yt_dlp()
        output_dir = ensure_folder(folder)

        if quality == "Audio only MP3" and not has_ffmpeg():
            raise DependencyError("Audio conversion requires FFmpeg. Please install FFmpeg and add it to PATH.")

        info = self._fetch_metadata(ytdlp, url)

        quality_label = get_quality_label(quality)
        # Same metadata-text rule as get_info(): a non-text title
        # (True, a list/dict, NaN) is truthy, so `or "download"`
        # never fired and sanitize_filename stringified it into a
        # file literally named "True [best].mp4" / "['Test'] [best].mp4"
        # instead of the fallback. A numeric title still counts.
        output_template, base_filename = get_unique_output_template(output_dir, _metadata_text(info.get("title")) or "download", quality_label)
        # Do NOT clean up partials here: get_unique_output_template only
        # avoids finished files, so a .part left by a crashed run reuses
        # this base name, and deleting it would defeat continuedl resume.
        # Failed/cancelled downloads are still cleaned up below.

        def hook(status: dict) -> None:
            if self._cancel.is_set():
                raise DownloadCancelled("Download cancelled.")
            if status.get("status") == "downloading":
                total = status.get("total_bytes") or status.get("total_bytes_estimate")
                downloaded = status.get("downloaded_bytes") or 0
                # total_bytes_estimate is rough: downloaded can pass it
                # near the end of a file, so the raw ratio can exceed 1
                # and the bar (or any other progress consumer) would show
                # over 100%. Clamp at the source; a non-numeric payload
                # reports no percent instead of crashing the hook. A
                # bool is not a byte count either (downloaded=True
                # fabricated 1%, total=True slammed the bar to full),
                # negative counts are not measurements (two negatives
                # divided into a plausible-looking 50%), and a huge-int
                # count raises OverflowError on division, which used to
                # escape the hook and fail the whole download.
                try:
                    percent = (
                        downloaded / total
                        if total
                        and not isinstance(downloaded, bool)
                        and not isinstance(total, bool)
                        and downloaded >= 0
                        and total > 0
                        else None
                    )
                except (TypeError, ValueError, OverflowError):
                    percent = None
                if percent is not None and not math.isfinite(percent):
                    # A NaN total (or downloaded) slips past the clamp
                    # below -- min(1.0, nan) is 1.0 -- so the bar jumped
                    # to 100% mid-download. A non-finite ratio is not
                    # a measurement; report no percent instead.
                    percent = None
                if percent is not None:
                    percent = max(0.0, min(1.0, percent))
                progress(
                    {
                        "percent": percent,
                        "speed": status.get("speed"),
                        "eta": status.get("eta"),
                        "text": f"Downloading {quality_label}",
                    }
                )
            elif status.get("status") == "finished":
                progress({"percent": 1.0, "speed": None, "eta": None, "text": "Finalizing"})
 
        options = self._base_options()
        options.update(
            {
                # The quality string was validated against QUALITY_FORMATS at the
                # top of download(): index it directly instead of falling
                # back to "Best video" here, which would silently download
                # the wrong format if the guard above ever regressed.
                "format": QUALITY_FORMATS[quality],
                "outtmpl": output_template,
                "progress_hooks": [hook],
                "windowsfilenames": True, 
                "skip_download": False,
                "nooverwrites": False,
                "continuedl": True,
                "postprocessors": [],
            }
        )
        ffmpeg = find_tool("ffmpeg")
        if ffmpeg:
            ffmpeg_path = Path(ffmpeg)
            options["ffmpeg_location"] = str(ffmpeg_path)
            # yt-dlp spawns ffmpeg by name; prepend its dir only once so
            # repeated downloads do not grow PATH without bound.
            ffmpeg_dir = str(ffmpeg_path.parent)
            path_entries = os.environ.get("PATH", "").split(os.pathsep)
            if ffmpeg_dir not in path_entries:
                os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
        if quality == "Audio only MP3":
            options["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]

        try:
            with ytdlp.YoutubeDL(options) as ydl:
                downloaded_info = ydl.extract_info(url, download=True)
            # Same None-result guard as the metadata fetch above: _final_path
            # calls .get on this, so a None result escaped as a raw
            # AttributeError after a "successful" download.
            if not isinstance(downloaded_info, dict):
                raise RuntimeError("Download finished but no video information was returned.")
            # Inside the try on purpose: a download that "finished" but
            # produced no findable file used to leave its .part files
            # behind, because _final_path's RuntimeError escaped past
            # the cleanup handlers below.
            return self._final_path(downloaded_info, output_dir, base_filename, quality_label)
        except DownloadCancelled:
            cleanup_partial_files(output_dir, base_filename)
            raise
        except ytdlp.utils.DownloadError as exc:
            cleanup_partial_files(output_dir, base_filename)
            raise RuntimeError(self._friendly_error(str(exc), include_raw=True)) from exc
        except Exception:
            cleanup_partial_files(output_dir, base_filename)
            raise

    @staticmethod
    def _yt_dlp():
        if not has_ytdlp():
            raise DependencyError("yt-dlp is not installed. Run: pip install -r requirements.txt")
        import yt_dlp

        return yt_dlp

    @staticmethod
    def _base_options() -> dict:
        return {
            "quiet": True,
            "no_warnings": True,
            "no_color": True,
            "noplaylist": True,
            "ignoreconfig": True,
            "socket_timeout": 20,
        }

    @staticmethod
    def _simple_formats(info: dict) -> list[str]:
        labels: list[str] = []
        seen: set[str] = set()
        formats = info.get("formats")
        # yt-dlp metadata is not guaranteed clean: "formats" can be a
        # non-list value, or hold non-dict entries, and either used to
        # crash here on .get instead of showing an empty quality list.
        if not isinstance(formats, list):
            return []
        for item in formats:
            if not isinstance(item, dict):
                continue
            acodec = item.get("acodec")
            vcodec = item.get("vcodec")
            if vcodec == "none" and acodec == "none":
                # Neither audio nor video (e.g. a storyboard format):
                # it is not a quality the user can pick, so it must not
                # be listed as one ("144p mhtml"). A format that merely
                # omits its codecs (None) is still listed below.
                continue
            height = item.get("height")
            # Height is not guaranteed to be a clean int either: a float,
            # a negative value, or a bool used to render as "720.0p",
            # "-720p", or "Truep". Keep only a positive whole number of
            # pixels (an integral float still counts).
            if isinstance(height, float) and height.is_integer():
                height = int(height)
            # Bound the magnitude too: an absurd height rendered as a
            # hundreds-of-digits label, and one past Python's
            # 4300-digit int-to-string limit crashed the label
            # f-string below, failing the whole info fetch. No real
            # format is anywhere near 100000 pixels tall.
            if (
                isinstance(height, bool)
                or not isinstance(height, int)
                or height <= 0
                or height > 100_000
            ):
                height = None
            # yt-dlp does not guarantee "ext" on every format; a missing
            # extension previously produced labels like "720p None", and
            # a non-string one produced "720p 123". A real extension is
            # a short alphanumeric token: an unbounded or
            # whitespace/control-carrying value produced a
            # megabyte-long (or multi-line) quality label in the UI.
            ext = item.get("ext")
            ext = ext.strip() if isinstance(ext, str) else ""
            if len(ext) > 16 or not ext.isalnum():
                ext = ""
            label = f"{height}p {ext}".strip() if height else ext
            if vcodec == "none" and acodec != "none":
                label = f"audio {ext}".strip() or "audio"
            if label and label not in seen: 
                seen.add(label)
                labels.append(label)
        return labels[:24]

    @staticmethod
    def _final_path(info: dict, output_dir: Path, base_filename: str, quality_label: str) -> Path:
        # is_file(), not exists(): a directory carrying the output
        # name was returned as the downloaded file ("Saved: <dir>").
        def _inside_output_dir(candidate: Path) -> bool:
            # The output template always writes inside output_dir, so
            # a metadata filepath resolving anywhere else is not this
            # download: returning it made the app report "Saved:" (and
            # record history) for an unrelated pre-existing file the
            # metadata happened to name. Resolve both sides so a
            # symlinked download folder still matches, and a symlink
            # inside the folder pointing out of it does not.
            try:
                return candidate.resolve().is_relative_to(output_dir.resolve())
            except (OSError, RuntimeError):
                return False

        requested = info.get("requested_downloads")
        # The container itself can be malformed too, not just its
        # entries: a non-list value (a number, a bool) is not iterable,
        # so iterating it crashed this lookup with TypeError after a
        # successful download instead of falling through to the
        # filepath/folder checks below.
        for item in requested if isinstance(requested, list) else []:
            # yt-dlp's info dict is untrusted input here: a malformed
            # entry (a string instead of a dict, a non-string filepath)
            # used to crash this lookup with AttributeError/TypeError
            # even though the download itself had succeeded.
            if not isinstance(item, dict):
                continue
            path = item.get("filepath")
            if isinstance(path, str) and path:
                candidate = Path(path)
                # A filepath naming a partial (".mp4.part", ".ytdl",
                # ...) is not the finished download, even though it
                # is a real file: returning it made the app report
                # "Saved:" for an incomplete file. Skip it and let
                # the folder scan below find the finished file (or
                # fail, so the caller cleans the partial up). A
                # filepath outside the download folder is skipped
                # the same way (see _inside_output_dir).
                if (
                    candidate.is_file()
                    and not is_partial_file(candidate)
                    and _inside_output_dir(candidate)
                ):
                    return candidate
        path = info.get("filepath")
        if (
            isinstance(path, str)
            and path
            and Path(path).is_file()
            and not is_partial_file(Path(path))
            and _inside_output_dir(Path(path))
        ):
            return Path(path)
        if quality_label == "audio-mp3":
            mp3 = output_dir / f"{base_filename}.mp3"
            # _inside_output_dir here and in the scan/fallback below,
            # not just for metadata filepaths: a symlink carrying the
            # output name but pointing outside the download folder
            # passed is_file() and was returned as the download, so
            # the app reported "Saved:" (and recorded history) for an
            # unrelated file outside the folder -- the same trap the
            # metadata check above already closes.
            if mp3.is_file() and _inside_output_dir(mp3):
                return mp3
        prefix = f"{base_filename}."
        try:
            entries = list(output_dir.iterdir())
        except OSError:
            # The folder may have been deleted mid-download; fall through
            # to the "output file could not be found" error below instead
            # of escaping as a raw FileNotFoundError.
            entries = []
        # Use the shared partial-file check, not an inline substring
        # test: the old ".part"/".ytdl" check let a leftover .temp
        # or .tmp sidecar through as the finished download.
        matches = [
            path
            for path in entries
            if path.is_file()
            and path.name.startswith(prefix)
            and not is_partial_file(path)
            and _inside_output_dir(path)
        ]
        if matches:
            # Alphabetical order used to win here, so a sidecar file
            # (thumbnail .jpg, .info.json) sorting after the media could
            # be reported as the download. Prefer a real media file, and
            # among those the most recently written one (the file this
            # download actually produced, not a leftover from an earlier
            # run that shares the base name).
            media_exts = {
                ".mp4", ".mkv", ".webm", ".mov", ".avi",
                ".mp3", ".m4a", ".opus", ".wav", ".flac",
            }

            def sort_key(path):
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    mtime = 0.0
                return (path.suffix.lower() in media_exts, mtime)

            return max(matches, key=sort_key)
        # yt-dlp reported success but left no file we can point at (e.g.
        # a postprocessor renamed the output unexpectedly). Returning
        # the bare base path here used to make the app report "Saved:"
        # and log a history entry for a file that does not exist, so
        # fail loudly instead of claiming a success the user cannot open.
        fallback = output_dir / base_filename
        if fallback.is_file() and _inside_output_dir(fallback):
            return fallback
        raise RuntimeError(
            "Download finished but the output file could not be found in "
            f"{output_dir}. The download may have produced an unexpected filename."
        )

    @staticmethod
    def _friendly_error(error: str, include_raw: bool = False) -> str: 
        error = re.sub(r"\x1b\[[0-9;]*m", "", error).strip()
        text = error.lower()
        # A bare 401/403 status (no "Forbidden"/"Unauthorized" wording
        # for the keyword check to catch) used to fall through to the
        # generic "check the URL" message, even though it means the
        # same login/protected restriction as the keywords below.
        # Match them as HTTP statuses only, like 404/429 below -- a
        # video id can contain 401 or 403.
        if any(word in text for word in ("private", "login", "sign in", "cookies", "members-only", "forbidden")) or re.search(
            r"(http error|error) 40[13]|401 unauthorized|403 forbidden", text
        ):
            friendly = "This link appears private, login-restricted, or protected. Noor Video Downloader will not bypass restrictions."
        # A bare "404" substring used to map any error mentioning 404
        # anywhere - a video id, a URL, a redirect target - to
        # "removed or unavailable". Only match 404 as an actual
        # HTTP status ("HTTP Error 404", "Error 404", "404 Not Found").
        # 410 Gone is the same case with stronger wording -- the
        # content was there and was deliberately removed -- and used
        # to fall through to the generic message.
        elif any(word in text for word in ("removed", "deleted", "not found")) or re.search(
            r"(http error|error) (404|410)|404 not found|410 gone", text
        ):
            friendly = "This content appears removed or unavailable."
        # A 429 is the service rate-limiting, not a dead link: the reel
        # script already tells users to wait on a 429, but the main
        # downloader mapped it to the generic "check the URL" message,
        # which sent users re-checking a URL that was fine. Match 429
        # as an HTTP status (like the 404 branch above), not as a bare
        # substring -- a video id can contain 429.
        elif "too many requests" in text or re.search(
            r"(http error|error) 429|429 too many requests", text
        ):
            friendly = "The service is rate-limiting requests right now. Wait a few minutes and try again."
        # A 5xx is the service failing, not a dead or restricted link:
        # it used to fall through to the generic "check the URL,
        # permissions, and platform support" message, sending users
        # re-checking a URL that was fine while the server was down.
        # Match 5xx as an HTTP status only, like 404/429 above -- a
        # video id can contain 503.
        elif re.search(
            r"(http error|error) 5\d\d\b"
            r"|5\d\d (internal server error|bad gateway|service unavailable|gateway timeout)",
            text,
        ):
            friendly = "The service returned a server error. Wait a few minutes and try again."
        # Bare "geo"/"region"/"country" substrings also match ordinary
        # words in a title or error ("geography", "country music"), so
        # an unrelated failure was reported as a region lock. Match
        # only the restriction phrasings yt-dlp actually emits.
        elif any(
            phrase in text
            for phrase in (
                "geo-block",
                "geoblock",
                "geo block",
                "geo-restrict",
                "georestrict",
                "region-lock",
                "region lock",
                "region-restrict",
                "region restrict",
                "in your country",
                "in your region",
                "in your location",
            )
        ):
            friendly = "This content appears region-restricted. Region locks are not bypassed."
        elif "unsupported url" in text:
            friendly = "This URL is unsupported by yt-dlp."
        else:
            friendly = "Could not download this public media. Check the URL, permissions, and platform support."
        return f"{friendly}\n\nyt-dlp error:\n{error}" if include_raw else friendly



