"""Tests for validators.py — the SSRF guards and URL/platform checks.

These were previously only covered by `__main__` assert blocks that run
only when the file is executed directly, never in CI or via pytest, so a
regression in e.g. _is_non_public_host would have shipped silently.
"""

import socket
from pathlib import Path

import pytest

from validators import (
    detect_platform,
    host_resolves_to_non_public,
    resolve_host_status,
    validate_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://youtu.be/abc",
        "https://www.youtube.com/watch?v=abc",
        "https://www.instagram.com/reel/abc/",
        # A public address in decimal inet_aton form (8.8.8.8) must
        # still pass: the check rejects the address, not the notation.
        "http://134744072/video",
        # An IPv4-mapped IPv6 literal wraps a public IPv4 address, so
        # it must pass too — the whole ::ffff:0:0/96 range used to be
        # rejected as "reserved" regardless of the wrapped address.
        "http://[::ffff:8.8.8.8]/video",
        # A normal explicit port is fine; only invalid ones are rejected.
        "https://youtube.com:443/watch?v=abc",
        # Percent-encoded whitespace is a valid URL and must pass;
        # only the literal character is rejected below.
        "https://youtube.com/watch?v=a%20b",
        # One trailing dot is the same DNS name and stays valid;
        # only empty labels (below) are rejected.
        "https://www.youtube.com./watch?v=abc",
        # Boundary of the label-length check below: a 63-byte label is
        # the longest DNS allows and must still pass, as must a normal
        # unicode (IDN) host whose punycode fits.
        "https://" + "a" * 63 + ".com/video",
        "https://münchen.de/video",
    ],
)
def test_validate_url_accepts_public_media_urls(url):
    assert validate_url(url) == (True, "")


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "   ",
        "not a url",
        "http://:8080/x",
        "https://user:secret@youtube.com/watch?v=abc",
        "http://127.0.0.1/video",
        "http://100.64.0.1/video",
        "http://100.127.255.255/video",
        # inet_aton spellings of private/loopback addresses: hex,
        # decimal, octal and short forms all denote real IPs, so they
        # must be rejected like their dotted-quad spellings.
        "http://0x7f000001/video",
        "http://2130706433/video",
        "http://0177.0.0.1/video",
        "http://127.1/video",
        "http://0x7f.0.0.1/video",
        "http://3232235777/video",
        "http://localhost./video",
        "http://0.0.0.0./video",
        "http://[::1]/video",
        "http://192.168.1.10/video",
        # IPv4-mapped IPv6 of a private/loopback address is still that
        # private address: only the wrapped address changed, not the
        # verdict.
        "http://[::ffff:127.0.0.1]/video",
        "http://[::ffff:192.168.1.1]/video",
        "http://[::ffff:0a00:1]/video",
        "http://[::1/video",
        "https://[256.256.256.256]/x",
        # urlparse only raises for a bad port when .port is read, so
        # these used to validate and then fail inside yt-dlp/requests
        # with a raw port error. Port 0 parses but cannot be connected
        # to, so it is rejected too.
        "https://youtube.com:99999/watch?v=abc",
        "https://youtube.com:abc/watch?v=abc",
        "https://youtube.com:0/watch?v=abc",
        "ftp://youtube.com/watch?v=abc",
        # A literal space/control character inside the URL is not a
        # valid URL, but urlparse accepts it: it used to validate
        # here and then fail inside yt-dlp/requests with a raw error.
        "https://youtube.com/watch?v=a b",
        "https://you tube.com/watch?v=abc",
        "https://youtube.com/watch?v=a\tb",
        "https://youtube.com/\nwatch?v=abc",
        # An empty DNS label is not a hostname (IDNA rejects it with
        # "label empty or too long"), but urlparse accepts it: these
        # used to validate -- ".youtube.com" even showed as YouTube
        # in the platform label -- and then fail inside
        # yt-dlp/requests with a raw resolution error. A bracketed
        # IPvFuture host ("[v1.fe80]") is not an IPv6 literal and
        # cannot be fetched either.
        "https://.youtube.com/watch?v=abc",
        "https://youtube..com/watch?v=abc",
        "https://youtube.com../watch?v=abc",
        "https://[v1.fe80]/video",
        # The other half of the same IDNA error: a label over 63 bytes
        # (or a host over 253 bytes total) can never resolve, but used
        # to validate here and then fail the DNS check as
        # "unresolvable", blaming the user's connection. The unicode
        # label is only 60 characters; its punycode form overflows.
        "https://" + "a" * 64 + ".com/video",
        "https://" + ".".join(["a" * 63] * 4) + "/video",
        "https://" + "ü" * 60 + ".de/video",
    ],
)
def test_validate_url_rejects_bad_or_private_urls(url):
    valid, message = validate_url(url)
    assert not valid
    assert message


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://www.instagram.com/reel/abc/", "Instagram"),
        ("https://instagr.am/p/abc/", "Instagram"),
        ("https://www.youtube.com./watch?v=abc", "YouTube"),
        ("https://youtu.be./abc", "YouTube"),
        ("https://vimeo.com/123", "Vimeo"),
        ("https://example.com/video", "Other yt-dlp supported site"),
        ("http://[::1/video", "-"),
        (None, "-"),
        ("", "-"),
    ],
)
def test_detect_platform(url, expected):
    assert detect_platform(url) == expected


def test_host_resolves_to_non_public_when_dns_points_private(monkeypatch):
    # A public-looking hostname whose DNS points at 127.0.0.1 (DNS
    # rebinding) must be rejected even though the literal host is fine.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, 0, 0, "", ("127.0.0.1", 0))],
    )
    assert host_resolves_to_non_public("example.com") is True


def test_host_resolves_to_non_public_when_dns_points_public(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))],
    )
    assert host_resolves_to_non_public("example.com") is False


def test_host_resolves_to_non_public_when_dns_fails(monkeypatch):
    def _boom(host, port):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    assert host_resolves_to_non_public("nonexistent.invalid") is True


def test_resolve_host_status_public_when_dns_points_public(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 0))],
    )
    assert resolve_host_status("example.com") == "public"


def test_resolve_host_status_non_public_when_dns_points_private(monkeypatch):
    # A public-looking hostname whose DNS points at 127.0.0.1 must be
    # reported as non-public, not as unresolvable.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, 0, 0, "", ("127.0.0.1", 0))],
    )
    assert resolve_host_status("example.com") == "non-public"


def test_resolve_host_status_unresolvable_when_dns_fails(monkeypatch):
    # A host that fails to resolve is a third case, not a private one:
    # it used to be lumped in with private hosts and misreported as
    # "Local or private URLs are not supported".
    def _boom(host, port):
        raise socket.gaierror("Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    assert resolve_host_status("nonexistent.invalid") == "unresolvable"


def test_resolve_host_status_unresolvable_for_overlong_label(monkeypatch):
    # A hostname with an over-long label raises UnicodeError from
    # getaddrinfo (IDNA encoding), not gaierror: without catching it,
    # it escaped _check_public_host() as a raw UnicodeError instead of
    # the friendly "could not resolve the host name" message.
    def _boom(host, port):
        raise UnicodeError("label empty or too long")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    assert resolve_host_status("a" * 300 + ".com") == "unresolvable"
    assert host_resolves_to_non_public("a" * 300 + ".com") is True


def test_module_main_block_runs_as_a_script():
    # The __main__ assert block at the bottom of validators.py is the
    # module's original smoke test, but it only runs when the file is
    # executed directly — never under pytest — so a regression in one
    # of its asserts (or a typo in the block itself) shipped silently.
    # Execute the file as __main__ in-process (runpy, so coverage
    # counts it) and pin a clean run; the individual behaviours are
    # pinned above, this pins that the block itself still runs.
    import runpy

    module = Path(__file__).resolve().parent.parent / "validators.py"
    runpy.run_path(str(module), run_name="__main__")


def test_resolve_host_status_unresolvable_when_dns_returns_no_addresses(monkeypatch):
    # An empty getaddrinfo result is not a public host: the address
    # loop never ran, so it used to fall through to "public" and let
    # the fetch proceed to a host DNS could not place.
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [])
    assert resolve_host_status("example.com") == "unresolvable"
