from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path 
from shutil import which
from typing import Any


_PARTIAL_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp")

# yt-dlp names DASH fragment partials "video.mp4.part-Frag0", whose
# suffix is "-Frag0" rather than ".part", so a suffix check alone misses
# them. But a bare ".part" substring also flags finished files whose
# title contains ".part" ("S01E01.part1.mp4") as partials, so _final_path
# reported a successful download as missing and cleanup could delete a
# finished file. Match ".part" only at the end of the name or before a
# "-FragN" fragment suffix; ".ytdl" sidecars always end in ".ytdl", so
# the suffix check covers them without a substring test.
_PARTIAL_FRAGMENT_RE = re.compile(r"\.part(-frag\d*)?$")


def sanitize_filename(title: str, fallback: str = "download") -> str:
    # yt-dlp metadata is not guaranteed clean: a missing title is
    # guarded by callers with `or "download"`, but a non-string title
    # (a number, for example) is truthy, so it slipped through and
    # crashed re.sub with TypeError. Coerce it instead; None has no
    # text at all, so it falls back.
    def clean(value) -> str:
        if value is None:
            value = ""
        elif not isinstance(value, str):
            # str() itself can fail: an int with more than 4300
            # digits raises ValueError (Python's int-to-string
            # limit), which crashed here instead of falling back
            # like a title that cleans to nothing.
            try:
                value = str(value)
            except ValueError:
                value = ""
        return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", value).strip(" ._")

    # The fallback must go through the same cleaning as the title: it
    # used to be returned verbatim when the title cleaned to nothing,
    # so a fallback of "../../evil" or "///" came back as a path
    # instead of a filename, an empty fallback came back empty, and a
    # None/non-string fallback crashed on the slice below. A fallback
    # that itself cleans to nothing gets the default name.
    cleaned = clean(title) or clean(fallback) or "download"
    name = cleaned[:160]
    # A title decoded from JSON can carry a lone surrogate (e.g.
    # "\ud800" with no matching low half): it is not encodable as
    # UTF-8, so the byte cap below crashed with UnicodeEncodeError,
    # and no filesystem could store the name anyway. Replace lone
    # surrogates like the other illegal filename characters above;
    # this also covers a fallback that contains one.
    name = re.sub(r"[\ud800-\udfff]", "_", name)
    # The 160 cap counts characters, not bytes: 160 Pashto/Arabic
    # characters are 320 UTF-8 bytes and 160 emoji 640, past the
    # 255-byte filename limit once the quality label, counter,
    # extension and .part-FragN suffixes are appended - the download
    # then failed with ENAMETOOLONG after the metadata fetch. Also
    # cap at 180 bytes, leaving room for those suffixes; ASCII names
    # are unchanged (160 chars < 180 bytes).
    encoded = name.encode("utf-8")
    if len(encoded) > 180:
        name = encoded[:180].decode("utf-8", errors="ignore").strip(" ._")
    return name or "download"


safe_filename = sanitize_filename


def get_quality_label(selected_quality: str) -> str:
    labels = {
        "Best video": "best",
        "1080p": "1080p",
        "720p": "720p",
        "480p": "480p",
        "Audio only MP3": "audio-mp3",
    }
    return labels.get(selected_quality, sanitize_filename(selected_quality).lower() or "video")


def get_unique_output_template(download_folder: str | Path, title: str, quality_label: str) -> tuple[str, str]:
    folder = ensure_folder(download_folder)
    base = f"{sanitize_filename(title)} [{quality_label}]"
    candidate = base
    counter = 1
    while _has_final_file(folder, candidate):
        candidate = f"{base} ({counter})"
        counter += 1
    return str(folder / f"{candidate}.%(ext)s"), candidate


def cleanup_partial_files(download_folder: str | Path, base_filename: str) -> None:
    folder = Path(download_folder).expanduser()
    if not folder.exists():
        return
    safe_base = Path(base_filename).name
    if safe_base in {"", ".", ".."}:
        # No real base name: the dot-boundary match below degenerates
        # to startswith("."), which deleted every dotfile partial in
        # the folder (".hidden.mp4.part") even though none of them
        # belonged to this download. Nothing to clean up.
        return
    # Cleanup runs inside download error handlers: if the folder was
    # deleted, replaced by a file, or lost permissions mid-download,
    # iterdir() raises OSError and would mask the real download error.
    # Best-effort only -- a failed cleanup must never hide the failure
    # it is cleaning up after.
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for path in entries:
        # Match on a dot boundary, not a bare prefix: repeat downloads
        # are named "Title [best]", "Title [best] (1)", "Title [best]
        # (2)", so a bare startswith deleted the (1) download's
        # resumable partial when the first download failed or was
        # cancelled. Partials are always "{base}.mp4.part",
        # "{base}.mp4.part-FragN", "{base}.mp4.ytdl", ... — all start
        # with base + ".", the same boundary _final_path uses.
        if path.is_file() and (path.name == safe_base or path.name.startswith(safe_base + ".")) and is_partial_file(path):
            try:
                path.unlink()
            except OSError:
                pass


def check_ffmpeg_installed() -> bool:
    return bool(find_tool("ffmpeg"))


def _has_final_file(folder: Path, base_filename: str) -> bool:
    prefix = f"{base_filename}."
    # The folder may have become unreadable (or been replaced by a file)
    # since ensure_folder created it: iterdir() then raises OSError, which
    # used to escape get_unique_output_template as a raw error. Treat it
    # as holding no finished file and let the download fail later with
    # the real error instead. The same guard already exists in
    # cleanup_partial_files and _final_path.
    try:
        entries = list(folder.iterdir())
    except OSError:
        return False
    for path in entries:
        if not path.name.startswith(prefix):
            continue
        # A regular partial file is the one entry that must NOT block
        # reuse: continuedl resumes it. Anything else carrying the
        # output name does block it, even though it is not a finished
        # file: a directory named "Title [best].mp4" made yt-dlp fail
        # trying to write over it, and a symlink with that name (or a
        # ".mp4.part" symlink left in the folder) would be written
        # *through*, overwriting whatever it points at outside the
        # download folder. is_file() alone missed both -- it is False
        # for a directory and for a broken symlink, and True for a
        # symlink to a file, which the partial check then waved
        # through as resumable.
        if path.is_symlink() or not path.is_file():
            return True
        if not is_partial_file(path):
            return True
    return False


def is_partial_file(path: Path) -> bool:
    name = path.name.lower()
    if path.suffix.lower() in _PARTIAL_SUFFIXES:
        return True
    return bool(_PARTIAL_FRAGMENT_RE.search(name))


def ensure_folder(path: str | Path) -> Path:
    # An empty path used to resolve to "." via Path(""), so a blank
    # download folder silently dropped files into whatever directory
    # the process was launched from — the app's own blank-folder
    # fallback guards the UI path, but direct callers (download(),
    # open_folder(), the output template) had no such guard. Reject
    # it here so every caller is protected.
    if path is None or not str(path).strip():
        raise ValueError("Download folder must not be empty.")
    folder = Path(path).expanduser()
    # A folder path that is already a file (or cannot be created, e.g.
    # permissions) used to escape as a raw "[Errno 17] File exists"
    # OSError, which the UI showed verbatim. Say what could not be
    # created and why instead; the exception type is unchanged, so
    # callers' handling is unaffected.
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(f"Could not create folder {folder}: {exc.strerror or exc}") from exc
    return folder


# Settings are a handful of keys and history is capped at 100
# entries, so a JSON file beyond a few MiB is not one this app wrote
# (a hand-edit gone wrong, another file copied over it). read_json
# used to pull it whole into memory at startup before any shape
# check could apply; oversized falls back like a corrupt file.
_MAX_JSON_FILE_BYTES = 5 * 1024 * 1024


def read_json(path: Path, fallback: Any) -> Any:
    try:
        # Read one byte past the cap so an oversized file is detected
        # without reading it whole (a stat-then-read check would race
        # a file still being written or replaced).
        with path.open("rb") as stream:
            payload = stream.read(_MAX_JSON_FILE_BYTES + 1)
        if len(payload) > _MAX_JSON_FILE_BYTES:
            return fallback
        # utf-8-sig, not utf-8: settings/history are hand-editable, and
        # Windows editors (Notepad, PowerShell Out-File) save UTF-8
        # with a byte-order mark. Plain utf-8 keeps the BOM as a
        # leading U+FEFF, json.loads rejects it, and the file fell
        # back to defaults -- silently resetting the user's settings
        # and download history after a hand-edit. utf-8-sig strips a
        # BOM when present and decodes plain UTF-8 unchanged; invalid
        # bytes still raise UnicodeDecodeError into the fallback.
        return json.loads(payload.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        # ValueError covers both malformed JSON (JSONDecodeError) and a
        # file that is not valid UTF-8 at all (UnicodeDecodeError, raised
        # by decode before json.loads runs): either used to escape
        # here, so a settings/history file with garbage bytes crashed
        # the app at startup instead of falling back to defaults.
        # RecursionError is the deeply-nested case ("[[[[...]]]]"):
        # syntactically valid JSON, but json.loads recurses per level
        # and blows the stack instead of returning a value.
        return fallback

def coerce_dict(value: Any) -> dict:
    """Return *value* when it is a dict, else an empty dict.

    Settings and history files are hand-editable JSON: a wrong shape
    (a list where a dict belongs, or vice versa) used to crash the app
    at startup on .get/.insert instead of falling back to defaults.
    read_json only guards unreadable or malformed JSON, not valid JSON
    of the wrong shape.
    """
    return value if isinstance(value, dict) else {}


def coerce_list(value: Any) -> list:
    """Return *value* when it is a list, else an empty list (see coerce_dict)."""
    return value if isinstance(value, list) else []


def write_json(path: Path, data: Any) -> None:
    """Write JSON atomically so a crash cannot leave a half-written file.

    Settings and history are read with a silent fallback on corrupt JSON;
    without an atomic write, a crash mid-save would silently reset the
    user's settings and download history. The temp file + os.replace
    dance keeps the old file intact until the new one is fully written.

    Best-effort: every caller is a fire-and-forget persistence step
    (saving settings, recording history), so an unwritable location
    (a read-only folder, a path blocked by a file) must not raise out
    of the UI action that triggered the save — clicking Download used
    to do nothing but print a traceback when the settings file could
    not be written. A failed save just means the data does not persist.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2, ensure_ascii=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    except (OSError, TypeError, ValueError, RecursionError):
        # json.dumps is inside this try on purpose: a value that is not
        # JSON-serializable (a set, a Path) raises TypeError, a
        # circular structure raises ValueError, and a deeply nested
        # one raises RecursionError — all used to escape this
        # "best-effort" write and crash the UI action that triggered
        # the save, exactly like the unwritable-location case above.
        # A failed save just means the data does not persist; the old
        # file is untouched because the temp file was never swapped in.
        pass


def now_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def format_duration(seconds: int | float | None) -> str:
    # yt-dlp metadata is not guaranteed clean: a negative, NaN, infinite,
    # or non-numeric duration used to render nonsense ("-2:30") or crash
    # with ValueError/TypeError instead of showing "Unknown". A bool is
    # an int subclass, not a duration: int(True) fabricated "0:01"
    # (format_eta inherited the same 1-second ETA through this guard).
    if isinstance(seconds, bool):
        return "Unknown"
    try:
        total = int(seconds) if seconds is not None else 0
    except (TypeError, ValueError, OverflowError):
        return "Unknown"
    # Bound the magnitude like the other metadata guards: an absurd
    # duration (10**400) rendered as a 403-character "duration", and
    # one past Python's 4300-digit int-to-string limit crashed the
    # f-string below with ValueError instead of reporting "Unknown"
    # (format_eta inherited the crash). No real media or ETA is
    # anywhere near 10**18 seconds.
    if total <= 0 or total >= 10**18:
        return "Unknown"
    minutes, sec = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{sec:02d}" if hours else f"{minutes}:{sec:02d}"


def format_bytes(value: int | float | None) -> str:
    # Same guard as format_duration: a negative, NaN, infinite, or
    # non-numeric size used to render as "-90.0 B" or "nan B".
    # OverflowError too: float(10**400) raises it, not ValueError, so
    # a huge-int size crashed here even though format_duration (which
    # already catches it) reported the same value as "Unknown". A bool
    # is not a size either: float(True) rendered a fabricated "1.0 B"
    # (and "1.0 B/s" for a bool speed in the progress line).
    if isinstance(value, bool):
        return "-"
    try:
        size = float(value) if value is not None else 0.0
    except (TypeError, ValueError, OverflowError):
        return "-"
    if size <= 0 or size != size or size == float("inf"):
        return "-"
    # Bound the magnitude like format_duration: the unit loop ends
    # at PB, so an absurd size/speed from broken metadata (1e308)
    # rendered as a 298-character "888... PB" label in the progress
    # line instead of "-". No real file or transfer rate is
    # anywhere near 10**18 bytes (about 900 PB).
    if size >= 10**18:
        return "-"
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    for index, unit in enumerate(units):
        if size < 1024 or unit == "PB":
            # A size just under a unit boundary rounds up to it at
            # one decimal (1023.96 B rendered "1024.0 B" instead of
            # "1.0 KB"): promote to the next unit when the rounded
            # value reaches 1024, except at PB where there is no
            # next unit to promote to.
            if unit != "PB" and round(size, 1) >= 1024:
                return f"{size / 1024:.1f} {units[index + 1]}"
            return f"{size:.1f} {unit}"
        size /= 1024


def format_eta(seconds: int | float | None) -> str:
    # An ETA is a countdown, never a duration label: reuse the duration
    # guard but report an unusable value as "-" rather than "Unknown".
    if format_duration(seconds) == "Unknown":
        return "-"
    return format_duration(seconds)


def find_tool(name: str) -> str | None:
    found = which(name)
    if found:
        return found

    # The WinGet Links/Packages scan below is Windows-only. On other
    # systems LOCALAPPDATA is unset, so Path("") resolved to the working
    # directory and the recursive glob walked the whole folder tree
    # looking for "<name>.exe" on every ffmpeg check (startup, each
    # download, each audio-quality check) -- slow, and pointless outside
    # Windows, where no .exe would ever be a usable ffmpeg anyway.
    if os.name != "nt":
        return None
    local_app_data = os.getenv("LOCALAPPDATA") or ""
    if not local_app_data:
        return None
    exe = f"{name}.exe"
    roots = [
        Path(local_app_data) / "Microsoft" / "WinGet" / "Links",
        Path(local_app_data) / "Microsoft" / "WinGet" / "Packages",
    ]
    for root in roots:
        if not root.exists():
            continue
        direct = root / exe
        if direct.exists():
            return str(direct)
        # WinGet package scan only; add a user setting if portable tool paths matter later.
        for match in root.glob(f"**/{exe}"):
            return str(match)
    return None


def open_folder(path: str | Path) -> None:
    folder = ensure_folder(path)
    try:
        if os.name == "nt":
            os.startfile(folder)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["open" if os.uname().sysname == "Darwin" else "xdg-open", str(folder)])
    except OSError:
        # A minimal install may have no xdg-open (or no associated viewer);
        # that used to raise FileNotFoundError out of the button callback.
        # There is nothing useful to show without a viewer, so stay silent
        # rather than surfacing a traceback for a folder that does exist.
        pass


if __name__ == "__main__":
    assert sanitize_filename('bad<>:"/\\|?*name') == "bad_name"
    assert sanitize_filename(None) == "download"
    assert sanitize_filename(12345) == "12345"
    assert sanitize_filename("bad\ud800title") == "bad_title"
    assert sanitize_filename("", fallback="../../evil") == "evil"
    assert sanitize_filename("", fallback=None) == "download"
    assert format_duration(-90) == "Unknown"
    assert format_duration(float("nan")) == "Unknown"
    assert format_duration(float("inf")) == "Unknown"
    assert format_duration("not-a-number") == "Unknown"
    assert format_duration(90) == "1:30"
    assert format_bytes(-5) == "-"
    assert format_bytes(float("nan")) == "-"
    assert format_bytes(2048) == "2.0 KB"
    assert format_eta(-10) == "-"
    assert format_eta(90) == "1:30"
    assert format_duration(True) == "Unknown"
    assert format_bytes(True) == "-"
    assert format_eta(True) == "-"
    assert get_quality_label("Audio only MP3") == "audio-mp3"
    assert coerce_dict({"a": 1}) == {"a": 1}
    assert coerce_dict(["not", "a", "dict"]) == {}
    assert coerce_dict(None) == {}
    assert coerce_list([1, 2]) == [1, 2]
    assert coerce_list({"a": 1}) == []
    assert coerce_list(None) == []
    # atomic write_json: round-trips data and leaves no temp files behind
    import tempfile
    with tempfile.TemporaryDirectory() as tmpdir:
        target = Path(tmpdir) / "sub" / "settings.json"
        write_json(target, {"a": 1})
        assert read_json(target, {}) == {"a": 1}
        write_json(target, {"b": [1, 2]})
        assert read_json(target, {}) == {"b": [1, 2]}
        leftovers = [f.name for f in target.parent.iterdir() if f.name.startswith(".settings.json.")]
        assert not leftovers, leftovers



