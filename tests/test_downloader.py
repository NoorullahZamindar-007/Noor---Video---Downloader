"""Tests for downloader.py — the download flow with a stubbed yt-dlp."""

import os
from types import SimpleNamespace

import pytest

import downloader as downloader_module
from downloader import DependencyError, VideoDownloader


class _FakeDownloadError(Exception):
    pass


class _FakeYoutubeDL:
    """Minimal yt-dlp stand-in: metadata fetch succeeds, the download
    "finishes" but produces no findable file — only a .part leftover."""

    def __init__(self, options, output_dir):
        self.output_dir = output_dir

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if not download:
            return {"title": "Test Video"}
        part = self.output_dir / "Test Video [best].mp4.part"
        part.write_text("partial download")
        return {}


def _fake_ytdlp(output_dir):
    return SimpleNamespace(
        YoutubeDL=lambda options: _FakeYoutubeDL(options, output_dir),
        utils=SimpleNamespace(DownloadError=_FakeDownloadError),
    )


def test_failed_final_path_resolution_cleans_up_partials(monkeypatch, tmp_path):
    # A download that "finished" but produced no findable file used to
    # leave its .part files behind: the None-check and _final_path call
    # sat outside the try that cleans up on failure.
    monkeypatch.setattr(
        VideoDownloader, "_yt_dlp", staticmethod(lambda: _fake_ytdlp(tmp_path))
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(RuntimeError, match="could not be found"):
        VideoDownloader().download(
            "https://www.youtube.com/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )

    assert not (tmp_path / "Test Video [best].mp4.part").exists()


def test_unresolvable_host_reports_dns_failure_not_private(monkeypatch):
    # A host that fails to resolve used to be reported as "Local or
    # private URLs are not supported", which blamed the wrong thing.
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "unresolvable"
    )

    with pytest.raises(ValueError, match="Could not resolve the host name"):
        VideoDownloader().get_info("https://nonexistent.invalid/watch?v=abc")


def test_non_public_host_still_reports_private(monkeypatch):
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "non-public"
    )

    with pytest.raises(ValueError, match="Local or private URLs are not supported"):
        VideoDownloader().get_info("https://example.com/watch?v=abc")


def test_download_with_unresolvable_host_reports_dns_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "unresolvable"
    )

    with pytest.raises(ValueError, match="Could not resolve the host name"):
        VideoDownloader().download(
            "https://nonexistent.invalid/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )


class _FakeYoutubeDLMetadataError:
    """yt-dlp stand-in whose metadata fetch raises a raw (non-DownloadError)
    exception, e.g. a socket timeout or an extractor bug."""

    def __init__(self, options):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        raise RuntimeError("boom")


def _fake_ytdlp_metadata_error():
    return SimpleNamespace(
        YoutubeDL=lambda options: _FakeYoutubeDLMetadataError(options),
        utils=SimpleNamespace(DownloadError=_FakeDownloadError),
    )


def test_get_info_wraps_unexpected_metadata_error(monkeypatch):
    # yt-dlp wraps most failures in DownloadError, but a raw exception
    # used to escape with no context — the UI showed e.g. bare "timed out".
    monkeypatch.setattr(
        VideoDownloader, "_yt_dlp", staticmethod(lambda: _fake_ytdlp_metadata_error())
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(RuntimeError, match="Could not read video information"):
        VideoDownloader().get_info("https://www.youtube.com/watch?v=abc")


def test_download_wraps_unexpected_metadata_error(monkeypatch, tmp_path):
    monkeypatch.setattr(
        VideoDownloader, "_yt_dlp", staticmethod(lambda: _fake_ytdlp_metadata_error())
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(RuntimeError, match="Could not read video information"):
        VideoDownloader().download(
            "https://www.youtube.com/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )


def test_final_path_ignores_temp_sidecar(tmp_path):
    # _final_path used its own inline ".part"/".ytdl" substring check, so
    # a leftover .temp file (which the shared partial check treats as
    # partial) was returned as the finished download.
    (tmp_path / "Test Video [best].mp4.temp").write_text("temp")

    with pytest.raises(RuntimeError, match="could not be found"):
        VideoDownloader._final_path({}, tmp_path, "Test Video [best]", "best")


def test_final_path_tolerates_stat_failure(monkeypatch, tmp_path):
    # The newest-file sort reads each candidate's mtime; a file whose
    # stat fails (a disappearing file, a permission error on stat)
    # must fall back to mtime 0.0 instead of escaping as a raw OSError
    # out of a download that already succeeded.
    from pathlib import Path

    finished = tmp_path / "Test Video [best].mp4"
    finished.write_text("finished")
    original_stat = Path.stat

    class _BrokenStat:
        st_mode = 0o100644

        @property
        def st_mtime(self):
            raise OSError("stat failed")

    def _stat(self, *args, **kwargs):
        if self.name == finished.name:
            return _BrokenStat()
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _stat)

    assert (
        VideoDownloader._final_path({}, tmp_path, "Test Video [best]", "best")
        == finished
    )


def test_final_path_prefers_finished_file_over_temp_sidecar(tmp_path):
    (tmp_path / "Test Video [best].mp4.temp").write_text("temp")
    finished = tmp_path / "Test Video [best].mp4"
    finished.write_text("finished")

    assert (
        VideoDownloader._final_path({}, tmp_path, "Test Video [best]", "best")
        == finished
    )


def test_final_path_finds_finished_file_with_part_in_title(tmp_path):
    # A finished file whose title contains ".part" ("S01E01.part1")
    # used to be flagged as a partial by the substring check in
    # is_partial_file, so _final_path reported a successful download
    # as missing even though the file was right there.
    finished = tmp_path / "S01E01.part1 [best].mp4"
    finished.write_text("finished")

    assert (
        VideoDownloader._final_path({}, tmp_path, "S01E01.part1 [best]", "best")
        == finished
    )


def test_final_path_ignores_malformed_requested_downloads(tmp_path):
    # A malformed requested_downloads entry (a string instead of a dict,
    # a non-string filepath) used to crash _final_path with
    # AttributeError/TypeError even though the download had succeeded.
    finished = tmp_path / "Test Video [best].mp4"
    finished.write_text("finished")

    assert VideoDownloader._final_path(
        {
            "requested_downloads": [
                "junk",
                None,
                {"filepath": 42},
                {"filepath": str(finished)},
            ],
            "filepath": 123,
        },
        tmp_path,
        "Test Video [best]",
        "best",
    ) == finished


@pytest.mark.parametrize("requested", [123, True, {"filepath": "junk"}])
def test_final_path_ignores_non_list_requested_downloads(tmp_path, requested):
    # The container itself can be malformed, not just its entries: a
    # non-list requested_downloads (a number, a bool) is not iterable,
    # so _final_path crashed with TypeError after a successful
    # download instead of falling through to the folder scan.
    finished = tmp_path / "Test Video [best].mp4"
    finished.write_text("finished")

    assert VideoDownloader._final_path(
        {"requested_downloads": requested},
        tmp_path,
        "Test Video [best]",
        "best",
    ) == finished


def test_simple_formats_ignores_malformed_format_entries():
    # yt-dlp metadata is not guaranteed clean: a non-dict entry in the
    # formats list used to crash _simple_formats on .get, so the whole
    # info fetch failed instead of showing the usable qualities.
    labels = VideoDownloader._simple_formats(
        {
            "formats": [
                {"height": 720, "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"},
                "junk",
                None,
                42,
                {"height": 480, "ext": "webm", "vcodec": "vp9", "acodec": "opus"},
            ]
        }
    )

    assert labels == ["720p mp4", "480p webm"]


def test_simple_formats_sanitises_height_and_ext_and_skips_storyboards():
    # The entries themselves can be dicts with unusable fields: a float,
    # negative, or bool height rendered as "720.0p" / "-720p" / "Truep",
    # a non-string ext as "720p 123", and a storyboard format (neither
    # audio nor video) was listed as a pickable "144p mhtml" quality.
    labels = VideoDownloader._simple_formats(
        {
            "formats": [
                {"height": 720.0, "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"},
                {"height": -480, "ext": "webm", "vcodec": "vp9", "acodec": "opus"},
                {"height": True, "ext": "mkv", "vcodec": "avc1", "acodec": "mp4a"},
                {"height": 360, "ext": 123, "vcodec": "avc1", "acodec": "mp4a"},
                {"height": 144, "ext": "mhtml", "vcodec": "none", "acodec": "none"},
                # Codecs merely omitted (not "none") still list normally.
                {"height": 240, "ext": "mp4"},
            ]
        }
    )

    assert labels == ["720p mp4", "webm", "mkv", "360p", "240p mp4"]


def test_simple_formats_bounds_absurd_height_and_ext():
    # An absurd height rendered as a hundreds-of-digits label, and one
    # past Python's 4300-digit int-to-string limit crashed the label
    # f-string, failing the whole info fetch. An unbounded or
    # whitespace-carrying ext likewise produced a megabyte-long (or
    # multi-line) quality label. Both fall back like other unusable
    # fields; a real format is unaffected.
    labels = VideoDownloader._simple_formats(
        {
            "formats": [
                {"height": 10**5000, "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"},
                {"height": 720, "ext": "x" * 100_000, "vcodec": "avc1", "acodec": "mp4a"},
                {"height": 480, "ext": "mp4\ninjected", "vcodec": "avc1", "acodec": "mp4a"},
                {"height": 1080, "ext": "webm", "vcodec": "vp9", "acodec": "opus"},
            ]
        }
    )

    assert labels == ["mp4", "720p", "480p", "1080p webm"]


def test_simple_formats_returns_empty_for_non_list_formats():
    # A non-list "formats" value (a dict, a string) used to crash the
    # same loop; an empty quality list is the right fallback.
    assert VideoDownloader._simple_formats({"formats": "not-a-list"}) == []
    assert VideoDownloader._simple_formats({"formats": {"height": 720}}) == []
    assert VideoDownloader._simple_formats({}) == []


class _FakeYoutubeDLHookProgress:
    """yt-dlp stand-in that fires the progress hook with downloaded
    bytes past the reported total, then produces the finished file."""

    def __init__(self, options, output_dir, seen):
        self.options = options
        self.output_dir = output_dir
        self.seen = seen

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if not download:
            return {"title": "Test Video"}
        for hook in self.options.get("progress_hooks") or []:
            hook(
                {
                    "status": "downloading",
                    "downloaded_bytes": 1500,
                    "total_bytes": 1000,
                    "speed": 10,
                    "eta": 5,
                }
            )
            hook(
                {
                    "status": "finished",
                    "filename": str(self.output_dir / "Test Video [best].mp4"),
                }
            )
        finished = self.output_dir / "Test Video [best].mp4"
        finished.write_text("finished")
        return {"filepath": str(finished)}


def test_download_progress_percent_never_exceeds_one(monkeypatch, tmp_path):
    # total_bytes_estimate is rough: downloaded can pass it near the end
    # of a file, so the raw ratio used to exceed 1 and the bar showed
    # over 100%. The hook must clamp at the source.
    seen: list[dict] = []

    def _fake(options):
        return _FakeYoutubeDLHookProgress(options, tmp_path, seen)

    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=_fake, utils=SimpleNamespace(DownloadError=_FakeDownloadError)
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    result = VideoDownloader().download(
        "https://www.youtube.com/watch?v=abc",
        tmp_path,
        "Best video",
        progress=lambda status: seen.append(status),
    )

    assert result == tmp_path / "Test Video [best].mp4"
    downloading = [s for s in seen if s["text"].startswith("Downloading")]
    assert downloading and downloading[0]["percent"] == 1.0


class _FakeYoutubeDLHookNonFinite:
    """yt-dlp stand-in that fires the progress hook once with a
    non-finite downloaded/total value, then produces the finished file."""

    def __init__(self, options, output_dir, payload):
        self.options = options
        self.output_dir = output_dir
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if not download:
            return {"title": "Test Video"}
        for hook in self.options.get("progress_hooks") or []:
            hook({"status": "downloading", "speed": 10, "eta": 5, **self.payload})
            hook(
                {
                    "status": "finished",
                    "filename": str(self.output_dir / "Test Video [best].mp4"),
                }
            )
        finished = self.output_dir / "Test Video [best].mp4"
        finished.write_text("finished")
        return {"filepath": str(finished)}


@pytest.mark.parametrize(
    "payload",
    [
        # A NaN total_bytes_estimate: downloaded / nan is nan, and
        # min(1.0, nan) is 1.0, so the old clamp reported 100%.
        {"downloaded_bytes": 500, "total_bytes": float("nan")},
        # Same the other way round: a NaN downloaded_bytes.
        {"downloaded_bytes": float("nan"), "total_bytes": 1000},
        # A non-numeric downloaded_bytes: the division raises TypeError,
        # which must report no percent instead of crashing the hook.
        {"downloaded_bytes": "not-a-number", "total_bytes": 1000},
        # A bool is not a byte count: downloaded=True fabricated 1%
        # and total=True slammed the bar to full.
        {"downloaded_bytes": True, "total_bytes": 100},
        {"downloaded_bytes": 1, "total_bytes": True},
        # Negative counts are not measurements: two negatives divided
        # into a plausible-looking 50%.
        {"downloaded_bytes": -50, "total_bytes": -100},
        {"downloaded_bytes": -50, "total_bytes": 100},
        # A huge-int count raises OverflowError on division, which
        # used to escape the hook and fail the whole download.
        {"downloaded_bytes": 10**400, "total_bytes": 1000},
    ],
)
def test_download_progress_percent_is_none_for_unusable_values(
    monkeypatch, tmp_path, payload
):
    # An unusable progress ratio is not a measurement: the hook must
    # report no percent (the UI keeps the last good value) instead of
    # jumping the bar to 100% mid-download or crashing the download.
    seen: list[dict] = []

    def _fake(options):
        return _FakeYoutubeDLHookNonFinite(options, tmp_path, payload)

    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=_fake, utils=SimpleNamespace(DownloadError=_FakeDownloadError)
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    result = VideoDownloader().download(
        "https://www.youtube.com/watch?v=abc",
        tmp_path,
        "Best video",
        progress=lambda status: seen.append(status),
    )

    assert result == tmp_path / "Test Video [best].mp4"
    downloading = [s for s in seen if s["text"].startswith("Downloading")]
    assert downloading and downloading[0]["percent"] is None


def test_unknown_quality_fails_fast_before_any_network_work(monkeypatch, tmp_path):
    # An unknown quality string used to fall through to the best format
    # and silently download the wrong thing; the fail-fast guard has
    # zero coverage, so a regression would go unnoticed. The quality
    # check runs before the host check and any metadata fetch, so no
    # stubbing is needed here.
    with pytest.raises(ValueError, match="Unknown quality option"):
        VideoDownloader().download(
            "https://www.youtube.com/watch?v=x",
            tmp_path,
            "Not a quality",
            lambda status: None,
        )


def test_audio_only_without_ffmpeg_fails_fast(monkeypatch, tmp_path):
    # An MP3 conversion with no FFmpeg installed cannot finish; the
    # guard must stop the download before the metadata fetch, not
    # after a long download. Stub the host check and yt-dlp so the
    # only thing standing between the call and the guard is the
    # FFmpeg check itself.
    monkeypatch.setattr(
        VideoDownloader, "_yt_dlp", staticmethod(lambda: _fake_ytdlp(tmp_path))
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )
    monkeypatch.setattr(downloader_module, "has_ffmpeg", lambda: False)

    with pytest.raises(DependencyError, match="Audio conversion requires FFmpeg"):
        VideoDownloader().download(
            "https://www.youtube.com/watch?v=x",
            tmp_path,
            "Audio only MP3",
            lambda status: None,
        )


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("ERROR: Private video", "private, login-restricted, or protected"),
        ("404 Not Found", "removed or unavailable"),
        ("ERROR: HTTP Error 404: Not Found", "removed or unavailable"),
        # A 429 is rate-limiting, not a dead link: tell the user to
        # wait instead of re-checking a URL that was fine.
        ("ERROR: HTTP Error 429: Too Many Requests", "rate-limiting"),
        ("ERROR: HTTP Error 429", "rate-limiting"),
        # A "429" inside a video id or URL is not an HTTP 429, same as
        # the 404 case above.
        ("ERROR: video 42912 failed: Connection reset", "Could not download this public media"),
        # A 5xx is the service failing, not a dead link: tell the user
        # to wait and retry instead of re-checking a URL that was fine.
        ("ERROR: HTTP Error 503: Service Unavailable", "server error"),
        ("ERROR: HTTP Error 500", "server error"),
        ("502 Bad Gateway", "server error"),
        # A "503" inside a video id is not an HTTP 503, same as the
        # 404/429 cases.
        ("ERROR: video 50312 failed: Connection reset", "Could not download this public media"),
        # A bare 401/403 status means the same login/protected
        # restriction as the "private"/"forbidden" keywords, but with
        # no such wording present it used to fall through to the
        # generic "check the URL" message.
        ("ERROR: HTTP Error 401: Unauthorized", "private, login-restricted, or protected"),
        ("ERROR: HTTP Error 403", "private, login-restricted, or protected"),
        # 410 Gone is removed content with stronger wording than 404.
        ("ERROR: HTTP Error 410: Gone", "removed or unavailable"),
        ("ERROR: HTTP Error 410", "removed or unavailable"),
        # A "401"/"403"/"410" inside a video id is not an HTTP status,
        # same as the 404/429 cases.
        ("ERROR: video 40112 failed: Connection reset", "Could not download this public media"),
        ("ERROR: video 40312 failed: Connection reset", "Could not download this public media"),
        ("ERROR: video 41012 failed: Connection reset", "Could not download this public media"),
        ("geo-blocked in your country", "region-restricted"),
        (
            "ERROR: The uploader has not made this video available in your country",
            "region-restricted",
        ),
        ("ERROR: Geoblocked", "region-restricted"),
        # Bare "geo"/"country" substrings in ordinary words are not a
        # region lock: the old match reported these unrelated failures
        # as region-restricted.
        ("ERROR: geography lecture failed: Connection reset", "Could not download this public media"),
        ("ERROR: country music compilation failed", "Could not download this public media"),
        ("Unsupported URL", "unsupported by yt-dlp"),
        ("boom", "Could not download this public media"),
        # A "404" inside a video id or URL is not an HTTP 404: the old
        # bare-substring match mapped it to "removed or unavailable".
        ("ERROR: video 40412 failed: Connection reset", "Could not download this public media"),
    ],
)
def test_friendly_error_maps_each_failure_to_its_message(raw, expected):
    # _friendly_error decides every user-facing download error
    # message; a typo in a keyword or a reordered branch would
    # silently change what users see, including the deliberate
    # "will not bypass restrictions" safety wording.
    assert expected in VideoDownloader._friendly_error(raw)


def test_friendly_error_include_raw_appends_stripped_error():
    # With include_raw the original yt-dlp error is appended for
    # debugging, but its ANSI colour codes must not leak into the UI.
    message = VideoDownloader._friendly_error(
        "\x1b[31mERROR: Private video\x1b[0m", include_raw=True
    )
    assert "private, login-restricted, or protected" in message
    assert "ERROR: Private video" in message
    assert "\x1b" not in message


def test_download_with_invalid_url_fails_before_host_check(tmp_path):
    # download() validates the URL before the host check and any
    # network work; an invalid URL must fail here, not after a DNS
    # lookup or a metadata fetch.
    with pytest.raises(ValueError, match="Enter a valid public http"):
        VideoDownloader().download(
            "not a url", tmp_path, "Best video", lambda status: None
        )


def test_download_with_blank_folder_fails_before_any_work(monkeypatch, tmp_path):
    # ensure_folder("") used to resolve to "." and drop the file into
    # the working directory; download() must fail fast instead, before
    # any metadata fetch.
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )
    monkeypatch.setattr(
        VideoDownloader, "_yt_dlp", staticmethod(lambda: _fake_ytdlp(tmp_path))
    )

    with pytest.raises(ValueError, match="must not be empty"):
        VideoDownloader().download(
            "https://www.youtube.com/watch?v=x",
            "",
            "Best video",
            lambda status: None,
        )


def test_get_info_with_invalid_url_fails_fast():
    with pytest.raises(ValueError, match="Enter a valid public http"):
        VideoDownloader().get_info("not a url")


class _FakeYoutubeDLMetadataDownloadError:
    """yt-dlp stand-in whose metadata fetch raises DownloadError."""

    def __init__(self, options):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        raise _FakeDownloadError("ERROR: Private video")


def _fake_ytdlp_metadata_download_error():
    return SimpleNamespace(
        YoutubeDL=lambda options: _FakeYoutubeDLMetadataDownloadError(options),
        utils=SimpleNamespace(DownloadError=_FakeDownloadError),
    )


def test_get_info_wraps_metadata_download_error(monkeypatch):
    # A DownloadError from the metadata fetch must surface as the
    # friendly message, not the raw yt-dlp error.
    monkeypatch.setattr(
        VideoDownloader, "_yt_dlp", staticmethod(lambda: _fake_ytdlp_metadata_download_error())
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(RuntimeError, match="private, login-restricted, or protected"):
        VideoDownloader().get_info("https://www.youtube.com/watch?v=abc")


def test_download_wraps_metadata_download_error(monkeypatch, tmp_path):
    monkeypatch.setattr(
        VideoDownloader, "_yt_dlp", staticmethod(lambda: _fake_ytdlp_metadata_download_error())
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(RuntimeError, match="private, login-restricted, or protected"):
        VideoDownloader().download(
            "https://www.youtube.com/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )


class _FakeYoutubeDLCancelMidFetch:
    """yt-dlp stand-in that acts as if the user pressed Cancel while
    the metadata fetch was running."""

    def __init__(self, options, canceller):
        self.canceller = canceller

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        self.canceller()
        return {"title": "Test Video"}


def test_get_info_cancelled_during_metadata_fetch(monkeypatch):
    # Cancel is otherwise only checked in the download progress hook,
    # so pressing Cancel during a slow metadata fetch must raise here
    # instead of returning info for a fetch the user abandoned.
    downloader = VideoDownloader()
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLCancelMidFetch(
                    options, downloader.cancel
                ),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(downloader_module.DownloadCancelled):
        downloader.get_info("https://www.youtube.com/watch?v=abc")


def test_download_cancelled_during_metadata_fetch(monkeypatch, tmp_path):
    # Same check on the download path: no file work may start after
    # the fetch was cancelled, and no partial file may be left behind.
    downloader = VideoDownloader()
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLCancelMidFetch(
                    options, downloader.cancel
                ),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(downloader_module.DownloadCancelled):
        downloader.download(
            "https://www.youtube.com/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )
    assert list(tmp_path.iterdir()) == []


class _FakeYoutubeDLNoneResult:
    """yt-dlp stand-in whose metadata fetch yields no result."""

    def __init__(self, options):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        return None


def test_get_info_with_none_result_reports_readable_error(monkeypatch):
    # yt-dlp can return None for a URL whose extractor yields no
    # result; that must be a clear message, not a raw AttributeError.
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLNoneResult(options),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(RuntimeError, match="Could not read video information"):
        VideoDownloader().get_info("https://www.youtube.com/watch?v=abc")


class _FakeYoutubeDLNoneDownloadResult:
    """yt-dlp stand-in whose download reports success but returns no info."""

    def __init__(self, options):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if not download:
            return {"title": "Test Video"}
        return None


def test_download_with_none_result_reports_readable_error(monkeypatch, tmp_path):
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLNoneDownloadResult(options),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(RuntimeError, match="no video information was returned"):
        VideoDownloader().download(
            "https://www.youtube.com/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )


def test_yt_dlp_missing_raises_dependency_error(monkeypatch):
    # _yt_dlp is the single gate for the optional dependency: with no
    # yt-dlp installed, both entry points must fail with the install
    # hint instead of an ImportError from deep inside the download.
    monkeypatch.setattr(downloader_module, "has_ytdlp", lambda: False)
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(DependencyError, match="yt-dlp is not installed"):
        VideoDownloader().get_info("https://www.youtube.com/watch?v=abc")


def test_yt_dlp_returns_real_module_when_installed():
    # The flip side of the missing-dependency gate: when yt-dlp is
    # installed (a hard requirement), _yt_dlp must hand back the real
    # module instead of a stub.
    assert hasattr(VideoDownloader._yt_dlp(), "YoutubeDL")


def test_has_ffmpeg_delegates_to_the_tool_check(monkeypatch):
    # One-liner, but it is the only place the download path asks
    # whether FFmpeg exists: pin that it reports the tool check.
    monkeypatch.setattr(downloader_module, "check_ffmpeg_installed", lambda: True)
    assert downloader_module.has_ffmpeg() is True
    monkeypatch.setattr(downloader_module, "check_ffmpeg_installed", lambda: False)
    assert downloader_module.has_ffmpeg() is False


def test_get_info_returns_cleaned_metadata(monkeypatch):
    # The success path itself had no test: pin the returned shape —
    # title fallback, uploader falling back to channel, platform
    # detection, and the simplified format labels.
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLMetadata(options),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    info = VideoDownloader().get_info("https://www.youtube.com/watch?v=abc")

    assert info == {
        "title": "Test Video",
        "duration": 90,
        "uploader": "Test Channel",
        "thumbnail": "https://example.com/thumb.jpg",
        "platform": "YouTube",
        "formats": ["720p mp4"],
        "webpage_url": "https://www.youtube.com/watch?v=abc",
    }


def test_get_info_blank_or_padded_metadata_text_falls_back(monkeypatch):
    # A blank title/uploader ("   ") is truthy, so the old
    # `or "Untitled"` / `or "Unknown"` fallbacks never fired: the
    # preview and the history entry recorded from it showed blank
    # text. Padded values are trimmed, a blank thumbnail means no
    # thumbnail, and a blank webpage_url means the user's URL.
    payloads = iter(
        [
            {
                "title": "   ",
                "uploader": "  ",
                "channel": "  Test Channel  ",
                "thumbnail": "   ",
                "webpage_url": " ",
                "formats": [],
            },
            {
                "title": "  Test Video  ",
                "uploader": True,
                "channel": None,
                "thumbnail": "  https://example.com/thumb.jpg  ",
                "webpage_url": "  https://www.youtube.com/watch?v=abc  ",
                "formats": [],
            },
        ]
    )
    monkeypatch.setattr(
        VideoDownloader, "_yt_dlp", staticmethod(lambda: object())
    )
    monkeypatch.setattr(
        VideoDownloader,
        "_fetch_metadata",
        lambda self, ytdlp, url: next(payloads),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    info = VideoDownloader().get_info("https://www.youtube.com/watch?v=abc")
    assert info["title"] == "Untitled"
    assert info["uploader"] == "Test Channel"
    assert info["thumbnail"] is None
    assert info["webpage_url"] == "https://www.youtube.com/watch?v=abc"

    info = VideoDownloader().get_info("https://www.youtube.com/watch?v=abc")
    assert info["title"] == "Test Video"
    assert info["uploader"] == "Unknown"
    assert info["thumbnail"] == "https://example.com/thumb.jpg"
    assert info["webpage_url"] == "https://www.youtube.com/watch?v=abc"


class _FakeYoutubeDLMetadata:
    """yt-dlp stand-in returning a full, well-formed metadata dict."""

    def __init__(self, options):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        return {
            "title": "Test Video",
            "duration": 90,
            "uploader": None,
            "channel": "Test Channel",
            "thumbnail": "https://example.com/thumb.jpg",
            "webpage_url": "https://www.youtube.com/watch?v=abc",
            "formats": [
                {"height": 720, "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"},
            ],
        }


def test_download_with_none_metadata_result_reports_readable_error(
    monkeypatch, tmp_path
):
    # Same None-result guard as get_info, on the download path: a
    # metadata fetch that yields nothing must fail here, before any
    # output template or file work.
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLNoneResult(options),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(RuntimeError, match="Could not read video information"):
        VideoDownloader().download(
            "https://www.youtube.com/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )


def test_simple_formats_labels_audio_only_formats():
    # An audio-only format (video codec "none") is labelled "audio
    # <ext>", not "<height>p <ext>" with a missing height.
    labels = VideoDownloader._simple_formats(
        {
            "formats": [
                {"height": 720, "ext": "mp4", "vcodec": "avc1", "acodec": "mp4a"},
                {"height": None, "ext": "m4a", "vcodec": "none", "acodec": "mp4a"},
                {"height": 360, "ext": "mp4", "vcodec": "avc1", "acodec": "none"},
            ]
        }
    )

    assert labels == ["720p mp4", "audio m4a", "360p mp4"]


def test_final_path_falls_back_to_mp3_for_audio_downloads(tmp_path):
    # An MP3 conversion whose metadata carries no filepath must still
    # resolve to the converted file by name.
    mp3 = tmp_path / "Test Video [audio-mp3].mp3"
    mp3.write_text("audio")

    assert (
        VideoDownloader._final_path({}, tmp_path, "Test Video [audio-mp3]", "audio-mp3")
        == mp3
    )


def test_final_path_returns_extensionless_fallback(tmp_path):
    # A download that produced a file with no extension at all is
    # still a finished download: return it instead of reporting the
    # output as missing.
    fallback = tmp_path / "Test Video [best]"
    fallback.write_text("finished")

    assert (
        VideoDownloader._final_path({}, tmp_path, "Test Video [best]", "best")
        == fallback
    )


def test_final_path_tolerates_unreadable_folder(monkeypatch, tmp_path):
    # The folder may have become unreadable mid-download; that must
    # surface as the "output file could not be found" error, not a
    # raw OSError from iterdir.
    from pathlib import Path

    def _raise(self):
        raise OSError("unreadable")

    monkeypatch.setattr(Path, "iterdir", _raise)

    with pytest.raises(RuntimeError, match="could not be found"):
        VideoDownloader._final_path({}, tmp_path, "Test Video [best]", "best")


class _FakeYoutubeDLDownloadError:
    """yt-dlp stand-in whose actual download fails after writing a .part."""

    def __init__(self, options, output_dir):
        self.output_dir = output_dir

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if not download:
            return {"title": "Test Video"}
        part = self.output_dir / "Test Video [best].mp4.part"
        part.write_text("partial download")
        raise _FakeDownloadError("ERROR: 404 Not Found")


def test_download_error_cleans_up_partials(monkeypatch, tmp_path):
    # A DownloadError from the download itself must surface as the
    # friendly message and must not leave the .part behind.
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLDownloadError(options, tmp_path),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(RuntimeError, match="removed or unavailable"):
        VideoDownloader().download(
            "https://www.youtube.com/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )

    assert not (tmp_path / "Test Video [best].mp4.part").exists()


class _FakeYoutubeDLCancelByHook:
    """yt-dlp stand-in that cancels mid-download via the progress hook."""

    def __init__(self, options, output_dir, canceller):
        self.options = options
        self.output_dir = output_dir
        self.canceller = canceller

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if not download:
            return {"title": "Test Video"}
        part = self.output_dir / "Test Video [best].mp4.part"
        part.write_text("partial download")
        self.canceller()
        for hook in self.options.get("progress_hooks") or []:
            hook(
                {
                    "status": "downloading",
                    "downloaded_bytes": 100,
                    "total_bytes": 1000,
                }
            )
        return {}


def test_download_cancelled_by_hook_cleans_up_partials(monkeypatch, tmp_path):
    # Cancelling mid-download must propagate DownloadCancelled (not a
    # generic error) and must remove the .part file.
    downloader = VideoDownloader()
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLCancelByHook(
                    options, tmp_path, downloader.cancel
                ),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    with pytest.raises(downloader_module.DownloadCancelled):
        downloader.download(
            "https://www.youtube.com/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )

    assert not (tmp_path / "Test Video [best].mp4.part").exists()


class _FakeYoutubeDLRecordsOptions:
    """yt-dlp stand-in that records the download options it receives."""

    def __init__(self, options, output_dir, seen):
        self.options = options
        self.output_dir = output_dir
        self.seen = seen

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if not download:
            return {"title": "Test Video"}
        self.seen.append(dict(self.options))
        finished = self.output_dir / "Test Video [audio-mp3].mp3"
        finished.write_text("audio")
        return {"filepath": str(finished)}


def test_audio_download_uses_mp3_postprocessor_and_adds_ffmpeg_dir_once(
    monkeypatch, tmp_path
):
    # The MP3 path must pass the FFmpegExtractAudio postprocessor and
    # the ffmpeg location to yt-dlp, and must prepend ffmpeg's folder
    # to PATH only once — repeated downloads used to grow PATH without
    # bound.
    seen: list[dict] = []
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLRecordsOptions(
                    options, tmp_path, seen
                ),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )
    monkeypatch.setattr(downloader_module, "has_ffmpeg", lambda: True)
    monkeypatch.setattr(downloader_module, "find_tool", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setenv("PATH", "/tmp/bin")

    downloader = VideoDownloader()
    result = downloader.download(
        "https://www.youtube.com/watch?v=abc",
        tmp_path,
        "Audio only MP3",
        progress=lambda status: None,
    )

    assert result == tmp_path / "Test Video [audio-mp3].mp3"
    assert seen[0]["ffmpeg_location"] == "/usr/bin/ffmpeg"
    assert seen[0]["postprocessors"] == [
        {
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }
    ]
    assert os.environ["PATH"] == "/usr/bin" + os.pathsep + "/tmp/bin"

    # A second download must not prepend the folder again.
    downloader.download(
        "https://www.youtube.com/watch?v=abc",
        tmp_path,
        "Audio only MP3",
        progress=lambda status: None,
    )
    assert os.environ["PATH"] == "/usr/bin" + os.pathsep + "/tmp/bin"


def test_download_cancelled_during_dns_check(monkeypatch, tmp_path):
    # download() reset the cancel flag AFTER the DNS check, so a Cancel
    # pressed during that (potentially slow) check was cleared and the
    # download ran anyway. get_info() already reset first.
    downloader = VideoDownloader()

    def cancel_then_public(host):
        downloader.cancel()
        return "public"

    monkeypatch.setattr(downloader_module, "resolve_host_status", cancel_then_public)

    with pytest.raises(downloader_module.DownloadCancelled):
        downloader.download(
            "https://www.youtube.com/watch?v=abc",
            tmp_path,
            "Best video",
            progress=lambda status: None,
        )
    assert list(tmp_path.iterdir()) == []


def test_final_path_never_returns_a_directory(tmp_path):
    # exists() accepted a directory carrying the output name, so the
    # app reported "Saved: <dir>" while the real file sat beside it.
    (tmp_path / "Test Video [best].mp4").mkdir()
    finished = tmp_path / "Test Video [best].webm"
    finished.write_text("finished")

    assert VideoDownloader._final_path(
        {"requested_downloads": [{"filepath": str(tmp_path / "Test Video [best].mp4")}]},
        tmp_path,
        "Test Video [best]",
        "best",
    ) == finished



class _FakeYoutubeDLNonTextTitle:
    """yt-dlp stand-in whose metadata title is not text, and whose
    download writes the file its output template names."""

    def __init__(self, options, title):
        self.options = options
        self.title = title

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if not download:
            return {"title": self.title}
        from pathlib import Path

        output = Path(self.options["outtmpl"].replace("%(ext)s", "mp4"))
        output.write_text("video")
        return {}


@pytest.mark.parametrize("title", [True, ["Test Video"], {"title": "x"}, float("nan")])
def test_download_non_text_title_uses_fallback_filename(monkeypatch, tmp_path, title):
    # get_info() already treats a non-text title as no title, but
    # download() used `info.get("title") or "download"` directly: a
    # bool/list/dict/NaN title is truthy, so the fallback never
    # fired and the file was saved as "True [best].mp4" or
    # "['Test Video'] [best].mp4" instead of "download [best].mp4".
    monkeypatch.setattr(
        VideoDownloader,
        "_yt_dlp",
        staticmethod(
            lambda: SimpleNamespace(
                YoutubeDL=lambda options: _FakeYoutubeDLNonTextTitle(options, title),
                utils=SimpleNamespace(DownloadError=_FakeDownloadError),
            )
        ),
    )
    monkeypatch.setattr(
        downloader_module, "resolve_host_status", lambda host: "public"
    )

    saved = VideoDownloader().download(
        "https://www.youtube.com/watch?v=abc",
        tmp_path,
        "Best video",
        progress=lambda status: None,
    )

    assert saved == tmp_path / "download [best].mp4"


def test_final_path_skips_partial_filepaths_from_metadata(tmp_path):
    # yt-dlp metadata can name a partial file (".mp4.part") in
    # requested_downloads/filepath. That file exists, so the old
    # is_file() check returned it and the app reported "Saved:" for
    # an incomplete download. The finished file beside it must win;
    # with no finished file, resolution must fail so the caller can
    # clean the partial up instead of recording it in history.
    partial = tmp_path / "Test Video [best].mp4.part"
    partial.write_text("partial")
    finished = tmp_path / "Test Video [best].mp4"
    finished.write_text("finished")

    assert VideoDownloader._final_path(
        {"requested_downloads": [{"filepath": str(partial)}]},
        tmp_path,
        "Test Video [best]",
        "best",
    ) == finished
    assert VideoDownloader._final_path(
        {"filepath": str(partial)},
        tmp_path,
        "Test Video [best]",
        "best",
    ) == finished

    finished.unlink()
    with pytest.raises(RuntimeError, match="could not be found"):
        VideoDownloader._final_path(
            {"requested_downloads": [{"filepath": str(partial)}]},
            tmp_path,
            "Test Video [best]",
            "best",
        )


def test_final_path_skips_metadata_filepaths_outside_the_download_folder(tmp_path):
    # The output template always writes inside the download folder,
    # so a requested_downloads/filepath naming an existing file
    # elsewhere is not this download. It used to be returned as-is,
    # so the app reported "Saved:" (and recorded history) for an
    # unrelated pre-existing file the metadata happened to name.
    # The finished file in the folder must win; with none, resolution
    # must fail instead of claiming the outside file.
    outside = tmp_path / "outside.mp4"
    outside.write_text("not the download")
    folder = tmp_path / "downloads"
    folder.mkdir()
    finished = folder / "Test Video [best].mp4"
    finished.write_text("finished")

    assert VideoDownloader._final_path(
        {"requested_downloads": [{"filepath": str(outside)}]},
        folder,
        "Test Video [best]",
        "best",
    ) == finished
    assert VideoDownloader._final_path(
        {"filepath": str(outside)},
        folder,
        "Test Video [best]",
        "best",
    ) == finished
    # A filepath inside the folder (even in a subfolder a
    # postprocessor moved it to) is still honoured.
    assert VideoDownloader._final_path(
        {"filepath": str(finished)},
        folder,
        "Test Video [best]",
        "best",
    ) == finished

    finished.unlink()
    with pytest.raises(RuntimeError, match="could not be found"):
        VideoDownloader._final_path(
            {"requested_downloads": [{"filepath": str(outside)}]},
            folder,
            "Test Video [best]",
            "best",
        )


def test_metadata_text_absurdly_large_numbers_fall_back():
    # str() of an int with more than 4300 digits raises ValueError
    # (Python's int-to-string limit): a title/uploader reported as
    # such an int crashed get_info()/download() instead of falling
    # back like other unusable metadata, and str(1e308) displayed
    # "1e+308" as the title. A normal numeric title still counts.
    assert downloader_module._metadata_text(10**5000) == ""
    assert downloader_module._metadata_text(1e308) == ""
    assert downloader_module._metadata_text(12345) == "12345"
    assert downloader_module._metadata_text(0) == "0"


def test_final_path_skips_output_symlinks_pointing_outside_the_folder(tmp_path):
    # The metadata-filepath check above rejects files outside the
    # download folder, but the folder scan, the audio-mp3 shortcut,
    # and the extensionless fallback only checked is_file() -- which
    # follows symlinks. A symlink carrying the output name but
    # pointing outside the folder was returned as the download, so
    # the app reported "Saved:" (and recorded history) for an
    # unrelated file outside the folder. A symlink that resolves
    # inside the folder is still a real download and is honoured.
    outside = tmp_path / "outside.mp4"
    outside.write_text("not the download")
    folder = tmp_path / "downloads"
    folder.mkdir()

    (folder / "Test Video [best].mp4").symlink_to(outside)
    with pytest.raises(RuntimeError, match="could not be found"):
        VideoDownloader._final_path({}, folder, "Test Video [best]", "best")

    (folder / "Song [audio-mp3].mp3").symlink_to(outside)
    with pytest.raises(RuntimeError, match="could not be found"):
        VideoDownloader._final_path({}, folder, "Song [audio-mp3]", "audio-mp3")

    (folder / "Plain [best]").symlink_to(outside)
    with pytest.raises(RuntimeError, match="could not be found"):
        VideoDownloader._final_path({}, folder, "Plain [best]", "best")

    inside = folder / "real.mp4"
    inside.write_text("finished")
    link = folder / "Linked [best].mp4"
    link.symlink_to(inside)
    assert VideoDownloader._final_path({}, folder, "Linked [best]", "best") == link


def test_metadata_text_bounds_absurdly_long_titles():
    # A megabyte-long "title" from broken or hostile metadata was
    # returned whole: shown in the preview label and recorded whole
    # in the history entry, pushing history.json past its load-time
    # size cap so the next start silently reset the whole history.
    # Bound it like the numeric magnitudes above; a normal long
    # title is untouched.
    assert downloader_module._metadata_text("x" * 100_000) == "x" * 500
    assert downloader_module._metadata_text("  A Real Title  ") == "A Real Title"
