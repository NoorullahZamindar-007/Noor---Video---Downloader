"""Tests for utils.py — filename sanitising, formatting, atomic JSON
writes and partial-file cleanup.

These were previously only covered by `__main__` assert blocks that run
only when the file is executed directly, never in CI or via pytest.
"""

from pathlib import Path

import pytest

from utils import (
    _has_final_file,
    check_ffmpeg_installed,
    cleanup_partial_files,
    coerce_dict,
    coerce_list,
    ensure_folder,
    find_tool,
    format_bytes,
    format_duration,
    format_eta,
    get_quality_label,
    get_unique_output_template,
    is_partial_file,
    now_stamp,
    open_folder,
    read_json,
    sanitize_filename,
    write_json,
)


def test_sanitize_filename():
    assert sanitize_filename('bad<>:"/\\|?*name') == "bad_name"
    assert sanitize_filename(None) == "download"
    assert sanitize_filename(12345) == "12345"
    assert sanitize_filename("") == "download"
    assert sanitize_filename("a" * 200) == "a" * 160
    # The character cap alone let long non-ASCII titles exceed the
    # 255-byte filename limit (160 Pashto chars = 320 bytes, 160
    # emoji = 640) once label/extension/partial suffixes were added.
    assert len(sanitize_filename("پ" * 200).encode("utf-8")) <= 180
    assert len(sanitize_filename("🎬" * 200).encode("utf-8")) <= 180
    # A title decoded from JSON can carry a lone surrogate ("\ud800"
    # with no matching low half): it cannot be encoded as UTF-8, so
    # the byte cap used to crash with UnicodeEncodeError and no
    # filesystem could store the name anyway. It is replaced like
    # the other illegal filename characters, in the fallback too.
    assert sanitize_filename("bad\ud800title") == "bad_title"
    assert sanitize_filename(None, fallback="fall\udfffback") == "fall_back"
    assert sanitize_filename("\ud800" * 200).encode("utf-8")
    # The fallback is cleaned like the title, not returned verbatim:
    # a path-like fallback used to come back as "../../evil" / "///"
    # when the title cleaned to nothing, an empty fallback came back
    # empty, and a None/non-string fallback crashed on the slice.
    assert sanitize_filename("", fallback="../../evil") == "evil"
    assert sanitize_filename("...", fallback="///") == "download"
    assert sanitize_filename("", fallback="") == "download"
    assert sanitize_filename("", fallback=None) == "download"
    assert sanitize_filename("", fallback=12345) == "12345"
    assert sanitize_filename("", fallback="My File") == "My File"


def test_format_duration():
    assert format_duration(-90) == "Unknown"
    assert format_duration(float("nan")) == "Unknown"
    assert format_duration(float("inf")) == "Unknown"
    assert format_duration("not-a-number") == "Unknown"
    assert format_duration(90) == "1:30"
    assert format_duration(0) == "Unknown"
    assert format_duration(None) == "Unknown"
    # An absurd magnitude rendered as a hundreds-of-characters
    # "duration", and one past Python's 4300-digit int-to-string
    # limit crashed the f-string with ValueError instead of
    # reporting "Unknown" like other unusable values.
    assert format_duration(10**400) == "Unknown"
    assert format_duration(10**5000) == "Unknown"


def test_format_bytes():
    assert format_bytes(-5) == "-"
    assert format_bytes(float("nan")) == "-"
    assert format_bytes(2048) == "2.0 KB"
    assert format_bytes(500) == "500.0 B"
    # An infinite or missing size is not a size: without these guards
    # it used to render as "inf B" (or crash on None) instead of "-".
    assert format_bytes(float("inf")) == "-"
    assert format_bytes(float("-inf")) == "-"
    assert format_bytes(None) == "-"
    # A non-numeric size must render as "-" instead of crashing on float().
    assert format_bytes("not-a-number") == "-"
    # The unit loop ends at PB: a petabyte-scale size still renders
    # instead of falling through to the dead code after the loop.
    assert format_bytes(1024**5) == "1.0 PB"
    assert format_bytes(1024**5 * 2) == "2.0 PB"
    # float(10**400) raises OverflowError, not ValueError: a huge-int
    # size crashed here even though format_duration reports the same
    # value as "Unknown".
    assert format_bytes(10**400) == "-"
    # A size just under a unit boundary rounds up to it at one
    # decimal: 1023.96 B used to render "1024.0 B" (and 1048575
    # "1024.0 KB") instead of promoting to the next unit.
    assert format_bytes(1023.96) == "1.0 KB"
    assert format_bytes(1024 * 1024 - 1) == "1.0 MB"
    assert format_bytes(1023.94) == "1023.9 B"


def test_format_eta():
    assert format_eta(-10) == "-"
    assert format_eta(90) == "1:30"
    # Inherits format_duration's magnitude bound (and its crash).
    assert format_eta(10**5000) == "-"


def test_format_helpers_reject_bool_values():
    # A bool is an int subclass, not a measurement: int(True) fabricated
    # a "0:01" duration/ETA and float(True) a "1.0 B" size/speed.
    assert format_duration(True) == "Unknown"
    assert format_eta(True) == "-"
    assert format_bytes(True) == "-"


def test_get_quality_label():
    assert get_quality_label("Audio only MP3") == "audio-mp3"
    assert get_quality_label("1080p") == "1080p"
    assert get_quality_label("Best video") == "best"
    # An unknown quality is not one of the presets: it is sanitised
    # and lowercased instead of crashing, and an empty/garbage label
    # falls back to "download" rather than producing an empty label.
    assert get_quality_label("Custom 4K") == "custom 4k"
    assert get_quality_label("") == "download"
    assert get_quality_label("???") == "download"


def test_coerce_dict_and_list():
    assert coerce_dict({"a": 1}) == {"a": 1}
    assert coerce_dict(["not", "a", "dict"]) == {}
    assert coerce_dict(None) == {}
    assert coerce_list([1, 2]) == [1, 2]
    assert coerce_list({"a": 1}) == []
    assert coerce_list(None) == []


def test_write_json_round_trips_and_leaves_no_temp_files(tmp_path):
    target = tmp_path / "sub" / "settings.json"
    write_json(target, {"a": 1})
    assert read_json(target, {}) == {"a": 1}
    write_json(target, {"b": [1, 2]})
    assert read_json(target, {}) == {"b": [1, 2]}
    leftovers = [
        f.name for f in target.parent.iterdir() if f.name.startswith(".settings.json.")
    ]
    assert not leftovers


def test_read_json_falls_back_on_non_utf8_bytes(tmp_path):
    # A settings/history file with invalid UTF-8 bytes used to raise
    # UnicodeDecodeError out of read_json — and the app reads its
    # settings at startup, so garbage bytes crashed the whole app
    # instead of falling back to defaults like corrupt JSON does.
    target = tmp_path / "settings.json"
    target.write_bytes(b"\xff\xfe not utf-8 \x80\x81")
    assert read_json(target, {"fallback": True}) == {"fallback": True}


def test_read_json_accepts_utf8_bom(tmp_path):
    # Settings/history are hand-editable, and Windows editors
    # (Notepad, PowerShell Out-File) save UTF-8 with a byte-order
    # mark. The BOM used to survive a plain utf-8 decode as a leading
    # U+FEFF, json.loads rejected it, and read_json fell back to
    # defaults -- silently resetting settings and history after a
    # hand-edit that changed nothing else.
    target = tmp_path / "settings.json"
    target.write_bytes(b'\xef\xbb\xbf{"quality": "720p"}')
    assert read_json(target, {"fallback": True}) == {"quality": "720p"}
    # A BOM does not rescue genuinely invalid content.
    target.write_bytes(b"\xef\xbb\xbfnot json")
    assert read_json(target, {"fallback": True}) == {"fallback": True}


def test_read_json_falls_back_on_deeply_nested_json(tmp_path):
    # "[[[[...]]]]" is syntactically valid JSON, but json.loads
    # recurses per nesting level, so a deeply nested settings/history
    # file raised RecursionError at startup instead of falling back
    # to defaults like other corrupt content does.
    target = tmp_path / "settings.json"
    target.write_text("[" * 10000 + "]" * 10000, encoding="utf-8")
    assert read_json(target, {"fallback": True}) == {"fallback": True}


def test_read_json_falls_back_on_oversized_file(tmp_path, monkeypatch):
    # Settings are a handful of keys and history is capped at 100
    # entries, so a multi-MiB settings/history file is not one this
    # app wrote. read_json used to pull it whole into memory at
    # startup before any shape check could apply; oversized must
    # fall back to defaults like a corrupt file, while a file at
    # exactly the cap still loads.
    import utils

    monkeypatch.setattr(utils, "_MAX_JSON_FILE_BYTES", 64)
    target = tmp_path / "history.json"
    target.write_text('{"pad": "' + "x" * 100 + '"}', encoding="utf-8")
    assert read_json(target, {"fallback": True}) == {"fallback": True}
    target.write_text('{"a": 1}', encoding="utf-8")
    assert read_json(target, {"fallback": True}) == {"a": 1}


def test_write_json_tolerates_unwritable_location(tmp_path):
    # When the settings/history folder cannot be created (here its
    # parent path is a file), write_json used to raise out of the UI
    # action that triggered the save, so e.g. clicking Download did
    # nothing but print a traceback. Persistence is best-effort: the
    # save is skipped and the action goes ahead.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a folder")
    write_json(blocker / "settings.json", {"a": 1})
    assert read_json(blocker / "settings.json", {}) == {}


def test_write_json_tolerates_unserializable_data(tmp_path):
    # json.dumps raises TypeError for a set (or a Path) and ValueError
    # for a circular structure; both used to escape this best-effort
    # write and crash the UI action that triggered the save, even
    # though the old file was never at risk — the temp file is only
    # swapped in after a successful dump. The save is skipped and
    # the previous file stays intact.
    target = tmp_path / "settings.json"
    write_json(target, {"a": 1})
    assert read_json(target, {}) == {"a": 1}
    write_json(target, {"bad": {1, 2, 3}})
    circular: dict = {}
    circular["self"] = circular
    write_json(target, circular)
    # A deeply nested structure is serializable in principle, but
    # json.dumps recurses per level and raises RecursionError; that
    # escaped the best-effort write the same way.
    deep: list = []
    current = deep
    for _ in range(10000):
        nested: list = []
        current.append(nested)
        current = nested
    write_json(target, deep)
    assert read_json(target, {}) == {"a": 1}
    leftovers = [
        f.name for f in tmp_path.iterdir() if f.name.startswith(".settings.json.")
    ]
    assert not leftovers


@pytest.mark.parametrize(
    "name, expected",
    [
        ("video.mp4.part", True),
        ("video.mp4.ytdl", True),
        ("video.mp4.temp", True),
        ("video.mp4.tmp", True),
        ("video.mp4.part-Frag0", True),
        ("video.mp4.part-Frag12", True),
        ("video.mp4", False),
        ("video.mp3", False),
        # A finished file whose title contains ".part" is not a partial:
        # the old ".part" substring check flagged these, so _final_path
        # reported a successful download as missing.
        ("S01E01.part1 [best].mp4", False),
        ("My Video.part2 [720p].mp4", False),
        ("video.ytdl.mp4", False),
    ],
)
def test_is_partial_file(name, expected):
    from pathlib import Path

    assert is_partial_file(Path(name)) == expected


def test_cleanup_partial_files_removes_partials_only(tmp_path):
    base = "My Video [best]"
    (tmp_path / f"{base}.mp4.part").write_text("partial")
    (tmp_path / f"{base}.mp4.ytdl").write_text("partial")
    (tmp_path / f"{base}.mp4").write_text("finished")
    (tmp_path / "Other Video [best].mp4.part").write_text("unrelated")
    # A repeat download shares the base as a prefix ("My Video [best]
    # (1).mp4.part"): the old bare-prefix match deleted its resumable
    # partial when the first download failed, so the next run restarted
    # from zero. It must survive.
    (tmp_path / f"{base} (1).mp4.part").write_text("other download's partial")

    cleanup_partial_files(tmp_path, base)

    assert not (tmp_path / f"{base}.mp4.part").exists()
    assert not (tmp_path / f"{base}.mp4.ytdl").exists()
    assert (tmp_path / f"{base}.mp4").exists()
    assert (tmp_path / "Other Video [best].mp4.part").exists()
    assert (tmp_path / f"{base} (1).mp4.part").exists()


def test_cleanup_partial_files_with_empty_base_deletes_nothing(tmp_path):
    # An empty (or dot-only) base name degenerates the dot-boundary
    # match to startswith("."), which deleted every dotfile partial
    # in the folder even though none belonged to this download.
    (tmp_path / ".hidden.mp4.part").write_text("unrelated partial")
    (tmp_path / "...mp4.part").write_text("unrelated partial")

    for base in ("", "/", ".", ".."):
        cleanup_partial_files(tmp_path, base)

    assert (tmp_path / ".hidden.mp4.part").exists()
    assert (tmp_path / "...mp4.part").exists()


def test_cleanup_partial_files_tolerates_missing_folder(tmp_path):
    # Cleanup runs inside error handlers: it must never raise.
    cleanup_partial_files(tmp_path / "no-such-folder", "Video [best]")


def test_get_unique_output_template_avoids_existing_files(tmp_path):
    (tmp_path / "My Video [best].mp4").write_text("existing")
    template, base = get_unique_output_template(tmp_path, "My Video", "best")

    assert base == "My Video [best] (1)"
    assert template.endswith("My Video [best] (1).%(ext)s")


def test_get_unique_output_template_avoids_directory_with_output_name(tmp_path):
    # A directory carrying the output name is not a finished file, so
    # the old is_file() check reused the name and yt-dlp then failed
    # trying to write over the directory. Pick the next counter name.
    (tmp_path / "My Video [best].mp4").mkdir()
    _template, base = get_unique_output_template(tmp_path, "My Video", "best")
    assert base == "My Video [best] (1)"


def test_get_unique_output_template_avoids_symlinks_but_resumes_partials(tmp_path):
    # A regular .part file must keep its name so continuedl can resume
    # it, but a .part *symlink* must not: resuming would write through
    # the link and overwrite whatever it points at outside the folder.
    (tmp_path / "Resume Me [best].mp4.part").write_text("partial")
    _template, base = get_unique_output_template(tmp_path, "Resume Me", "best")
    assert base == "Resume Me [best]"

    (tmp_path / "outside.txt").write_text("not a partial")
    try:
        (tmp_path / "Linked [best].mp4.part").symlink_to(tmp_path / "outside.txt")
        (tmp_path / "Broken [best].mp4").symlink_to(tmp_path / "missing.txt")
    except OSError:
        pytest.skip("symlinks not supported here")
    _template, base = get_unique_output_template(tmp_path, "Linked", "best")
    assert base == "Linked [best] (1)"
    _template, base = get_unique_output_template(tmp_path, "Broken", "best")
    assert base == "Broken [best] (1)"


def test_has_final_file_tolerates_unreadable_folder(tmp_path):
    # iterdir() raises OSError when the path is a file, not a folder
    # (or the folder lost its permissions): _has_final_file must treat
    # it as "no finished file" and let the download fail later with
    # the real error, instead of escaping as a raw OSError. The same
    # guard already exists in cleanup_partial_files and _final_path.
    not_a_folder = tmp_path / "not-a-folder"
    not_a_folder.write_text("x")
    assert _has_final_file(not_a_folder, "video") is False
    # And a folder holding a finished file still reports True.
    (tmp_path / "video [best].mp4").write_text("finished")
    assert _has_final_file(tmp_path, "video [best]") is True


def test_find_tool_skips_winget_scan_off_windows(monkeypatch):
    import os
    import pathlib

    import utils

    # The WinGet Links/Packages scan is Windows-only: with LOCALAPPDATA
    # unset, Path("") used to resolve to the working directory and the
    # recursive glob walked the whole tree looking for "<name>.exe".
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(utils, "which", lambda name: None)

    def _forbidden_glob(self, pattern):
        raise AssertionError("WinGet glob must not run off Windows")

    monkeypatch.setattr(pathlib.Path, "glob", _forbidden_glob)
    assert find_tool("definitely-not-a-tool-xyz") is None


def test_find_tool_finds_winget_link_on_windows(monkeypatch, tmp_path):
    import os

    import utils

    # Patch os inside utils only: patching the real os.name to "nt" would
    # also flip pathlib.Path to WindowsPath, which cannot instantiate on
    # a POSIX test runner. The stub delegates everything except the name.
    class _FakeOs:
        def __init__(self, name):
            self.name = name

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(utils, "os", _FakeOs("nt"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(utils, "which", lambda name: None)
    links = tmp_path / "Microsoft" / "WinGet" / "Links"
    links.mkdir(parents=True)
    target = links / "ffmpeg.exe"
    target.write_text("fake")
    assert find_tool("ffmpeg") == str(target)


def test_find_tool_returns_none_on_windows_without_localappdata(monkeypatch):
    import os
    import pathlib

    import utils

    class _FakeOs:
        def __init__(self, name):
            self.name = name

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(utils, "os", _FakeOs("nt"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(utils, "which", lambda name: None)

    def _forbidden_glob(self, pattern):
        raise AssertionError("glob must not run without LOCALAPPDATA")

    monkeypatch.setattr(pathlib.Path, "glob", _forbidden_glob)
    assert find_tool("ffmpeg") is None


def test_ensure_folder_creates_nested_folders(tmp_path):
    target = tmp_path / "a" / "b"
    assert ensure_folder(target) == target
    assert target.is_dir()
    # Idempotent: an existing folder is fine.
    assert ensure_folder(target) == target


def test_ensure_folder_reports_clear_error_when_path_is_a_file(tmp_path):
    # The download folder setting can point at an existing file: mkdir
    # then raises a bare "[Errno 17] File exists" OSError, which the UI
    # showed verbatim. The error must name the folder that could not be
    # created instead.
    target = tmp_path / "not-a-folder"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(OSError, match="Could not create folder"):
        ensure_folder(target)


def test_ensure_folder_rejects_blank_path():
    # Path("") resolves to ".", so a blank folder used to silently
    # drop files into the working directory — the failure the app's
    # own blank-folder fallback guards against in the UI.
    for blank in ("", "   "):
        with pytest.raises(ValueError, match="must not be empty"):
            ensure_folder(blank)


def test_cleanup_partial_files_tolerates_unreadable_folder(monkeypatch, tmp_path):
    # Same class as the missing-folder case, one level deeper: the
    # folder exists but iterdir() raises (permissions lost, folder
    # replaced by a file mid-download). Cleanup runs inside error
    # handlers, so it must stay silent instead of masking the real
    # download error with a raw OSError.
    import pathlib

    (tmp_path / "Video [best].mp4.part").write_text("partial")

    def _raise(self):
        raise OSError("unreadable")

    monkeypatch.setattr(pathlib.Path, "iterdir", _raise)
    cleanup_partial_files(tmp_path, "Video [best]")


def test_cleanup_partial_files_tolerates_unlink_failure(monkeypatch, tmp_path):
    # A .part file that cannot be deleted (locked by another process)
    # must not make cleanup raise either; the file is simply left.
    import pathlib

    part = tmp_path / "Video [best].mp4.part"
    part.write_text("partial")

    def _raise(self, *args, **kwargs):
        raise OSError("locked")

    monkeypatch.setattr(pathlib.Path, "unlink", _raise)
    cleanup_partial_files(tmp_path, "Video [best]")
    assert part.exists()


def test_write_json_tolerates_tmp_cleanup_failure(monkeypatch, tmp_path):
    # The temp file is removed in a finally after the atomic swap; if
    # that unlink fails (a locked file, a disappearing folder) the
    # write must still succeed — the new data is already in place.
    import pathlib

    target = tmp_path / "settings.json"
    write_json(target, {"a": 1})
    original_unlink = pathlib.Path.unlink

    def _raise_for_tmp(self, *args, **kwargs):
        if self.name.startswith(".settings.json."):
            raise OSError("locked")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "unlink", _raise_for_tmp)
    write_json(target, {"a": 2})
    assert read_json(target, {}) == {"a": 2}


def test_open_folder_uses_platform_viewer(monkeypatch, tmp_path):
    # open_folder must hand the folder to the platform viewer
    # (xdg-open on Linux) instead of opening it itself.
    import subprocess

    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda args: calls.append(args))
    open_folder(tmp_path)
    assert calls == [["xdg-open", str(tmp_path)]]


def test_open_folder_tolerates_missing_viewer(monkeypatch, tmp_path):
    # A minimal install may have no xdg-open: that must stay silent
    # rather than surfacing a traceback for a folder that does exist.
    import subprocess

    def _raise(*args, **kwargs):
        raise OSError("no xdg-open")

    monkeypatch.setattr(subprocess, "Popen", _raise)
    open_folder(tmp_path)


def test_check_ffmpeg_installed(monkeypatch):
    import utils

    monkeypatch.setattr(utils, "find_tool", lambda name: "/usr/bin/ffmpeg")
    assert check_ffmpeg_installed() is True
    monkeypatch.setattr(utils, "find_tool", lambda name: None)
    assert check_ffmpeg_installed() is False


def test_now_stamp_format():
    import re

    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", now_stamp())


def test_find_tool_finds_nested_winget_package_on_windows(monkeypatch, tmp_path):
    import os

    import utils

    # A WinGet package install lives nested under Packages/<pkg>/, with
    # no direct hit in Links or Packages: only the recursive glob finds
    # it, so pin that branch — the Links-hit test returns before the
    # glob ever runs.
    class _FakeOs:
        def __init__(self, name):
            self.name = name

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(utils, "os", _FakeOs("nt"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(utils, "which", lambda name: None)
    links = tmp_path / "Microsoft" / "WinGet" / "Links"
    links.mkdir(parents=True)
    nested = tmp_path / "Microsoft" / "WinGet" / "Packages" / "SomeTool_1.0" / "bin"
    nested.mkdir(parents=True)
    target = nested / "ffmpeg.exe"
    target.write_text("fake")
    assert find_tool("ffmpeg") == str(target)


def test_find_tool_returns_none_when_winget_roots_hold_no_match(monkeypatch, tmp_path):
    import os

    import utils

    # Links exists but is empty, and Packages does not exist at all: the
    # scan must walk both roots (skipping the missing one) and return
    # None, not crash or keep searching elsewhere.
    class _FakeOs:
        def __init__(self, name):
            self.name = name

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(utils, "os", _FakeOs("nt"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(utils, "which", lambda name: None)
    links = tmp_path / "Microsoft" / "WinGet" / "Links"
    links.mkdir(parents=True)
    assert find_tool("ffmpeg") is None


def test_open_folder_uses_startfile_on_windows(monkeypatch, tmp_path):
    import os

    import utils

    # The Windows branch calls os.startfile, which does not exist on a
    # POSIX test runner: stub it on the fake os so the branch itself is
    # pinned, not just the Linux xdg-open path.
    calls = []

    class _FakeOs:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

        def startfile(self, folder):
            calls.append(folder)

    monkeypatch.setattr(utils, "os", _FakeOs())
    open_folder(tmp_path)
    assert calls == [tmp_path]


def test_module_main_block_runs_as_a_script():
    # The __main__ assert block at the bottom of utils.py is the
    # module's original smoke test, but it only runs when the file is
    # executed directly — never under pytest — so a regression in one
    # of its asserts (or a typo in the block itself) shipped silently.
    # Execute the file as __main__ in-process (runpy, so coverage
    # counts it) and pin a clean run; the individual behaviours are
    # pinned above, this pins that the block itself still runs.
    import runpy

    module = Path(__file__).resolve().parent.parent / "utils.py"
    runpy.run_path(str(module), run_name="__main__")


def test_sanitize_filename_huge_int_falls_back_instead_of_crashing():
    # str() of an int with more than 4300 digits raises ValueError
    # (Python's int-to-string limit): a numeric title that large
    # crashed sanitize_filename instead of falling back like a title
    # that cleans to nothing.
    assert sanitize_filename(10**5000) == "download"
    assert sanitize_filename("", fallback=10**5000) == "download"
    assert sanitize_filename(12345) == "12345"


def test_format_bytes_bounds_absurd_magnitudes():
    # The unit loop ends at PB, so an absurd size/speed from broken
    # metadata rendered as a hundreds-of-characters label
    # (format_bytes(1e308) was 298 characters ending in "PB") in the
    # progress line instead of "-". format_duration already bounds
    # its magnitude the same way; a petabyte-scale size still
    # renders.
    assert format_bytes(1e308) == "-"
    assert format_bytes(10**18) == "-"
    assert format_bytes(1024**5 * 2) == "2.0 PB"
