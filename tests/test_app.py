"""Tests for the thumbnail redirect guard in app.py.

Importing app needs customtkinter (a runtime dependency), but creating
the window needs a display, so only the module-level helper is tested
here; the thumbnail worker calls it on the final URL after following
redirects.
"""

import socket

import app


def _public_dns(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))],
    )


def _private_dns(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, 0, 0, "", ("127.0.0.1", 0))],
    )


def test_final_url_is_public_for_public_host(monkeypatch):
    _public_dns(monkeypatch)
    assert app._final_url_is_public("https://i.ytimg.com/vi/abc/hqdefault.jpg") is True


def test_final_url_is_not_public_when_dns_points_private(monkeypatch):
    # A thumbnail redirect onto a public-looking host whose DNS points
    # at 127.0.0.1 (DNS rebinding) must be refused, not fetched.
    _private_dns(monkeypatch)
    assert app._final_url_is_public("https://thumbs.example/x.jpg") is False


def test_final_url_is_not_public_for_literal_private_host(monkeypatch):
    _public_dns(monkeypatch)
    assert app._final_url_is_public("https://127.0.0.1/thumb.jpg") is False


def test_final_url_is_not_public_when_dns_fails(monkeypatch):
    def _boom(host, port):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    assert app._final_url_is_public("https://thumbs.example/x.jpg") is False


def test_final_url_is_not_public_for_non_http_scheme(monkeypatch):
    _public_dns(monkeypatch)
    assert app._final_url_is_public("ftp://i.ytimg.com/x.jpg") is False


def test_saved_download_folder_uses_settings_value():
    assert app._saved_download_folder({"download_folder": "D:/Videos"}) == "D:/Videos"


def test_saved_download_folder_falls_back_for_non_string():
    # A hand-edited settings.json could hold a list or a number here:
    # StringVar would stringify it and the app would create a folder
    # literally named "['C:\\...']" instead of using the default.
    assert app._saved_download_folder({"download_folder": ["C:/Videos"]}) == str(app.DEFAULT_DOWNLOAD_DIR)
    assert app._saved_download_folder({"download_folder": 123}) == str(app.DEFAULT_DOWNLOAD_DIR)


def test_saved_download_folder_falls_back_when_missing_or_blank():
    assert app._saved_download_folder({}) == str(app.DEFAULT_DOWNLOAD_DIR)
    assert app._saved_download_folder({"download_folder": "   "}) == str(app.DEFAULT_DOWNLOAD_DIR)


def test_show_progress_ignores_bool_infinite_and_huge_percent():
    # Progress payloads come from yt-dlp hooks: a bool percent slammed
    # the bar to full (float(True) == 1.0), an infinite one clamped to
    # full/empty instead of being ignored like NaN, and a huge int
    # raised OverflowError out of float(), killing the progress event.
    # Drive the method on a bare instance with recording stand-ins for
    # the Tk variables (no window/display needed).
    class _Var:
        def __init__(self):
            self.value = None

        def set(self, value):
            self.value = value

    window = object.__new__(app.NoorVideoDownloaderApp)
    window.progress_var = _Var()
    window.speed_var = _Var()
    window.eta_var = _Var()
    window.status_var = _Var()

    for bad in (True, float("inf"), float("-inf"), 10**400):
        window.progress_var.value = 0.25
        window._show_progress({"percent": bad, "speed": 2048, "eta": 90, "text": "Downloading"})
        assert window.progress_var.value == 0.25
        # The other fields still update: one bad percent must not
        # freeze the speed/ETA/status line.
        assert window.speed_var.value == "Speed: 2.0 KB/s"
        assert window.status_var.value == "Downloading"

    window._show_progress({"percent": 0.5, "speed": None, "eta": None, "text": ""})
    assert window.progress_var.value == 0.5


def _bare_window(folder):
    class _Var:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    window = object.__new__(app.NoorVideoDownloaderApp)
    window.folder_var = _Var(folder)
    window.logged = []
    window._log = window.logged.append
    return window


def test_open_downloads_folder_falls_back_to_default_when_blank(monkeypatch):
    # The folder entry is free text: cleared, open_folder raised
    # ValueError out of the button callback and nothing visibly
    # happened. Like _download, a blank entry means the default.
    opened = []
    monkeypatch.setattr(app, "open_folder", opened.append)
    window = _bare_window("   ")
    window._open_downloads_folder()
    assert opened == [str(app.DEFAULT_DOWNLOAD_DIR)]
    assert window.folder_var.value == str(app.DEFAULT_DOWNLOAD_DIR)
    assert window.logged == []


def test_open_downloads_folder_reports_unopenable_folder(monkeypatch):
    # A folder entry pointing at a file makes open_folder raise
    # OSError; that used to escape the button callback as a
    # traceback instead of a log line the user can act on.
    def _boom(folder):
        raise OSError(f"Could not create folder {folder}: File exists")

    monkeypatch.setattr(app, "open_folder", _boom)
    window = _bare_window("D:/Videos/clip.mp4")
    window._open_downloads_folder()  # must not raise
    assert len(window.logged) == 1
    assert "Could not open downloads folder" in window.logged[0]


def test_open_downloads_folder_opens_the_entered_folder(monkeypatch):
    opened = []
    monkeypatch.setattr(app, "open_folder", opened.append)
    window = _bare_window("  D:/Videos  ")
    window._open_downloads_folder()
    assert opened == ["D:/Videos"]
    assert window.logged == []


def test_render_history_handles_corrupt_entries():
    # history.json is hand-editable: entries that are not objects
    # were skipped, but a history of only such entries left a blank
    # box (not "No downloads yet."), and an object with missing or
    # blank fields rendered the literal "None" for each one.
    class _Box:
        def __init__(self):
            self.parts = []

        def delete(self, *_args):
            self.parts = []

        def insert(self, _where, text):
            self.parts.append(text)

    window = object.__new__(app.NoorVideoDownloaderApp)
    window.history_box = _Box()

    window.history = ["junk", 123]
    window._render_history()
    assert "".join(window.history_box.parts) == "No downloads yet.\n"

    window.history = [{}]
    window._render_history()
    rendered = "".join(window.history_box.parts)
    assert rendered == "- | - | -\n-\n-\n-\n\n"
    assert "None" not in rendered

    # A real entry still renders as before, with final_file as the
    # fallback when the older file key is absent.
    window.history = [
        {
            "time": "2026-12-23 07:00:00",
            "platform": "YouTube",
            "quality": "720p",
            "title": "Test Video",
            "final_file": "D:/Videos/clip.mp4",
            "url": "https://www.youtube.com/watch?v=abc",
        }
    ]
    window._render_history()
    assert "".join(window.history_box.parts) == (
        "2026-12-23 07:00:00 | YouTube | 720p\n"
        "Test Video\nD:/Videos/clip.mp4\n"
        "https://www.youtube.com/watch?v=abc\n\n"
    )


def test_show_thumbnail_refuses_huge_dimensions_before_decoding(monkeypatch):
    # The fetch caps the compressed body at 5 MB, but a solid-colour
    # 12000x12000 PNG is under 0.5 MB compressed and 432 MB decoded.
    # The header size must be checked before load() decodes anything,
    # or a hostile thumbnail URL balloons memory for a 220x124 preview.
    from PIL import Image

    class _FakeImage:
        size = (12000, 12000)

        def load(self):
            raise AssertionError("oversized thumbnail must not be decoded")

    class _Label:
        def __init__(self):
            self.kwargs = None

        def configure(self, **kwargs):
            self.kwargs = kwargs

    monkeypatch.setattr(Image, "open", lambda _content: _FakeImage())
    window = object.__new__(app.NoorVideoDownloaderApp)
    window._thumbnail_token = 1
    window.thumbnail = _Label()
    window.thumbnail_image = None

    window._show_thumbnail(1, b"not really a png")
    assert window.thumbnail.kwargs == {"text": "Thumbnail unavailable", "image": None}


def test_show_thumbnail_still_shows_a_normal_sized_image(monkeypatch):
    # The dimension cap must not reject a real thumbnail (YouTube's
    # largest is 1280x720): it is decoded and shown as before.
    from PIL import Image

    class _FakeImage:
        size = (1280, 720)

        def __init__(self):
            self.loaded = False

        def load(self):
            self.loaded = True

    class _Label:
        def __init__(self):
            self.kwargs = None

        def configure(self, **kwargs):
            self.kwargs = kwargs

    fake = _FakeImage()
    monkeypatch.setattr(Image, "open", lambda _content: fake)
    monkeypatch.setattr(app.ctk, "CTkImage", lambda image, size: ("image", size))
    window = object.__new__(app.NoorVideoDownloaderApp)
    window._thumbnail_token = 1
    window.thumbnail = _Label()
    window.thumbnail_image = None

    window._show_thumbnail(1, b"png bytes")
    assert fake.loaded
    assert window.thumbnail.kwargs == {"text": "", "image": ("image", (220, 124))}
