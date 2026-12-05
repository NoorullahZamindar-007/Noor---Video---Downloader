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
