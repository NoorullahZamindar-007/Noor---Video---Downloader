"""Tests for 5_insta_reel.py — the standalone Instagram reel downloader.

The reel URL check had no test coverage at all, so a valid link shape
could be rejected (or an invalid one accepted) without anyone noticing.

The module name starts with a digit, so it cannot be imported with a
plain import statement; importlib handles it. Importing the module does
not open a window: the GUI only runs under `__main__`.
"""

import importlib

import pytest

reel = importlib.import_module("5_insta_reel")
_is_instagram_reel_url = reel._is_instagram_reel_url


@pytest.mark.parametrize(
    "url",
    [
        "https://www.instagram.com/reel/ABC123/",
        "https://instagram.com/reel/ABC123",
        "https://instagr.am/reel/ABC123/",
        # Mobile-web links use a subdomain; only the bare host and www
        # were accepted, so a reel shared from a phone browser failed
        # with "Enter a public Instagram reel URL".
        "https://m.instagram.com/reel/ABC123/",
        "http://www.instagram.com/reel/ABC123/",
        # Instagram's own share links also use the plural /reels/<id>/
        # shape, which used to be rejected as not a reel URL.
        "https://www.instagram.com/reels/ABC123/",
    ],
)
def test_accepts_instagram_reel_urls(url):
    assert _is_instagram_reel_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        # Not a reel: a post, a profile, or another site entirely.
        "https://instagram.com/p/ABC123/",
        "https://instagram.com/someuser/",
        "https://example.com/reel/ABC123/",
        # A lookalike host is not Instagram.
        "https://notinstagram.com/reel/ABC123/",
        "https://instagram.com.evil.example/reel/ABC123/",
        # A non-http(s) scheme has no requests adapter for it.
        "ftp://instagram.com/reel/ABC123/",
        # A reel path with no shortcode can never download; reject it
        # up front instead of after fetching the page.
        "https://www.instagram.com/reel/",
        "https://www.instagram.com/reels/",
        # Malformed URL that urlparse rejects.
        "http://[::1/reel/ABC123/",
        # Embedded credentials would be sent to Instagram by requests,
        # and an invalid port fails inside requests with a raw error:
        # the main app's validate_url rejects both up front, and the
        # reel check must too (it used to accept all of these).
        "https://user:secret@instagram.com/reel/ABC123/",
        "https://instagram.com:99999/reel/ABC123/",
        "https://instagram.com:abc/reel/ABC123/",
        "https://instagram.com:0/reel/ABC123/",
    ],
)
def test_rejects_non_reel_urls(url):
    assert _is_instagram_reel_url(url) is False


@pytest.mark.parametrize(
    "host",
    [
        "scontent.cdninstagram.com",
        "video.fbcdn.net",
        # One trailing dot is the same DNS name (validate_url accepts
        # it), but the endswith check used to miss it, so a
        # playable_url on this host was refused as not Instagram media.
        "scontent.cdninstagram.com.",
        "video.fbcdn.net.",
        # The bare CDN apex, like the bare instagram.com host above.
        "cdninstagram.com",
        "fbcdn.net",
    ],
)
def test_accepts_instagram_media_hosts(host):
    assert reel._is_instagram_media_host(host) is True


@pytest.mark.parametrize(
    "host",
    [
        # Lookalikes must stay refused.
        "evilcdninstagram.com",
        "cdninstagram.com.evil.example",
        "notfbcdn.net",
        "fbcdn.net.evil.example",
        "example.com",
    ],
)
def test_rejects_non_instagram_media_hosts(host):
    assert reel._is_instagram_media_host(host) is False


def test_extract_playable_url_decodes_escapes():
    # Instagram's page JSON escapes forward slashes and & as \/ and
    # \u0026; both must come back as plain characters in the media URL.
    page = r'{"playable_url":"https:\/\/scontent.cdninstagram.com\/v\/abc.mp4?x=1\u0026y=2"}'
    assert (
        reel._extract_playable_url(page)
        == "https://scontent.cdninstagram.com/v/abc.mp4?x=1&y=2"
    )


def test_extract_playable_url_keeps_escaped_quote_in_url():
    # An escaped quote inside the JSON string used to end the old [^"]+
    # match early, truncating the URL so it failed the media-host check.
    page = r'{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4?x=1\"y=2"}'
    assert (
        reel._extract_playable_url(page)
        == 'https://scontent.cdninstagram.com/v/a.mp4?x=1"y=2'
    )


def test_extract_playable_url_returns_none_without_match():
    assert reel._extract_playable_url('{"no_video_here":true}') is None
    assert reel._extract_playable_url("") is None


def test_extract_playable_url_allows_whitespace_around_colon():
    # JSON allows whitespace around the colon; a re-spaced page embed
    # used to return None ("Cannot find video URL") even though the
    # URL was right there in the page.
    page = '{"playable_url" : "https://scontent.cdninstagram.com/v/a.mp4"}'
    assert (
        reel._extract_playable_url(page)
        == "https://scontent.cdninstagram.com/v/a.mp4"
    )


def test_extract_playable_url_skips_blank_first_match():
    # A page embed can carry several playable_url keys, and an early
    # one can be empty: returning it made the caller report "Cannot
    # find video URL" even though a usable URL sat later in the page.
    page = (
        '{"playable_url":"","other":{"playable_url":'
        '"https://scontent.cdninstagram.com/v/a.mp4"}}'
    )
    assert (
        reel._extract_playable_url(page)
        == "https://scontent.cdninstagram.com/v/a.mp4"
    )
    # Blank-only matches are still no video at all.
    assert reel._extract_playable_url('{"playable_url":"  "}') is None


class _FakeOutput:
    """Stand-in for the Tk text widget: records what the downloader shows."""

    def __init__(self):
        self.text = ""

    def delete(self, *args):
        self.text = ""

    def insert(self, index, text):
        self.text += text


class _FakeResponse:
    def __init__(self, body, status_code=200, content_type="text/html", url="", chunks=None):
        self._body = body
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        # requests sets .url to the final URL after following redirects;
        # the download code checks it, so the fake must carry it too.
        self.url = url
        # Optional chunk list for iter_content: a page split across
        # chunks (or with an empty keep-alive chunk in the middle) must
        # be fed chunk by chunk instead of as one body.
        self._chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size=65536):
        if self._chunks is not None:
            yield from self._chunks
        else:
            yield self._body


def _no_fetch(*args, **kwargs):
    raise AssertionError("requests.get must not be called")


def test_reel_url_with_credentials_is_never_fetched(monkeypatch):
    # A reel URL carrying a username/password must be refused before
    # any request goes out, so the credentials are never sent.
    monkeypatch.setattr(reel.requests, "get", _no_fetch)
    output = _FakeOutput()

    reel.download_instagram_reel(
        "https://user:secret@instagram.com/reel/ABC123/", output
    )

    assert "Enter a public Instagram reel URL" in output.text


def test_reel_page_not_fetched_when_host_resolves_private(monkeypatch):
    # The page fetch used to run with no host check at all: a poisoned
    # or rebinding resolver pointing instagram.com at a LAN address
    # would have the app GET an internal address. Refuse before any
    # request goes out.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "non-public")
    monkeypatch.setattr(reel.requests, "get", _no_fetch)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "private address" in output.text


def test_reel_page_not_fetched_when_host_unresolvable(monkeypatch):
    # Same refusal, but reported as a DNS/connection problem rather
    # than a private host: the usual cause is simply no internet.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "unresolvable")
    monkeypatch.setattr(reel.requests, "get", _no_fetch)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Could not resolve" in output.text


def test_reel_download_happy_path_with_mocked_network(monkeypatch, tmp_path):
    # The full download, with the page fetch, the media fetch and the
    # host checks all mocked: proves the new host check does not block
    # a normal public reel.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(b"fake video bytes", content_type="video/mp4", url=url)
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Reel downloaded to" in output.text
    assert (tmp_path / "ABC123.mp4").read_bytes() == b"fake video bytes"


def test_reel_reserved_device_shortcode_gets_suffixed(monkeypatch, tmp_path):
    # A shortcode can be a Windows reserved device name: open("CON.mp4",
    # "wb") fails with Errno 22, so that reel could never download.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(b"fake video bytes", content_type="video/mp4", url=url)
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/CON/", output)

    assert "Reel downloaded to" in output.text
    assert (tmp_path / "CON_.mp4").read_bytes() == b"fake video bytes"


def test_reel_page_redirect_off_instagram_is_refused(monkeypatch, tmp_path):
    # requests follows redirects silently: the host check on the pasted
    # URL does not cover where it ends up, so a redirect to another
    # host must be refused before the page body is read — and the media
    # must never be fetched.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")
    fetched = []

    def fake_get(url, **kwargs):
        fetched.append(url)
        return _FakeResponse(page, url="https://evil.example/reel/ABC123/")

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "redirected" in output.text
    assert fetched == ["https://www.instagram.com/reel/ABC123/"]
    assert list(tmp_path.iterdir()) == []


def test_reel_page_redirect_within_instagram_is_allowed(monkeypatch, tmp_path):
    # Instagram itself redirects (instagram.com -> www/m.), so a
    # redirect that stays on an Instagram host must still download.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(b"fake video bytes", content_type="video/mp4", url=url)
        return _FakeResponse(page, url="https://m.instagram.com/reel/ABC123/")

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Reel downloaded to" in output.text
    assert (tmp_path / "ABC123.mp4").read_bytes() == b"fake video bytes"


def test_reel_media_redirect_off_cdn_is_refused(monkeypatch, tmp_path):
    # A 302 from the CDN to an arbitrary host used to be followed and
    # written to disk (up to 2 GB). Refuse it and leave no partial file.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(
                b"not a video", content_type="video/mp4", url="https://evil.example/v/a.mp4"
            )
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "redirected" in output.text
    assert list(tmp_path.iterdir()) == []


def test_reel_page_redirect_to_http_is_refused(monkeypatch, tmp_path):
    # A redirect that stays on Instagram but downgrades to plain http
    # must be refused like a redirect off Instagram: the page is
    # fetched with browser headers, and the media URL must be https.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")
    fetched = []

    def fake_get(url, **kwargs):
        fetched.append(url)
        return _FakeResponse(page, url="http://www.instagram.com/reel/ABC123/")

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "redirected" in output.text
    assert fetched == ["https://www.instagram.com/reel/ABC123/"]
    assert list(tmp_path.iterdir()) == []


def test_reel_media_redirect_to_http_is_refused(monkeypatch, tmp_path):
    # Same downgrade on the media fetch: a 302 from the CDN to a
    # plain-http CDN URL must be refused, leaving no partial file.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(
                b"not a video",
                content_type="video/mp4",
                url="http://scontent.cdninstagram.com/v/a.mp4",
            )
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "redirected" in output.text
    assert list(tmp_path.iterdir()) == []


def test_reel_empty_media_body_is_refused(monkeypatch, tmp_path):
    # A 200 reply with an empty body used to leave a 0-byte .mp4 behind
    # and report "Reel downloaded to ...", so the user found an
    # unplayable file. Refuse it and leave no file behind.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(b"", content_type="video/mp4", url=url)
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "empty" in output.text
    assert "Reel downloaded to" not in output.text
    assert list(tmp_path.iterdir()) == []


def test_reel_malformed_media_url_gets_clean_refusal(monkeypatch, tmp_path):
    # A playable_url with a malformed bracketed host makes urlparse
    # raise ValueError; that used to escape to the generic
    # "Error: Invalid IPv6 URL" line instead of the clean "not a valid
    # Instagram media URL" refusal, and no file must be written.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = '{"playable_url":"https://[::1/video.mp4"}'.encode("utf-8")

    def fake_get(url, **kwargs):
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "not a valid Instagram media URL" in output.text
    assert "Error:" not in output.text
    assert list(tmp_path.iterdir()) == []


def test_extract_playable_url_falls_back_when_escape_is_invalid():
    # A playable_url with an escape JSON does not know (e.g. \q) fails
    # json.loads: the fallback must still return the URL, decoding the
    # \u0026 it does know, instead of None or a crash.
    page = r'{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4?x=1\q\u0026y=2"}'
    assert (
        reel._extract_playable_url(page)
        == "https://scontent.cdninstagram.com/v/a.mp4?x=1\\q&y=2"
    )


def test_reel_download_refuses_non_reel_url_without_fetching(monkeypatch):
    # A pasted link that is not a reel must fail with the clean message
    # before any network call, not inside the fetch.
    monkeypatch.setattr(reel.requests, "get", _no_fetch)
    output = _FakeOutput()

    reel.download_instagram_reel("https://example.com/reel/ABC123/", output)

    assert "Enter a public Instagram reel URL" in output.text


def test_reel_page_non_200_is_refused(monkeypatch, tmp_path):
    # A 404 (or any non-200) page must stop with "Failed to fetch URL"
    # before the media is ever fetched.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    fetched = []

    def fake_get(url, **kwargs):
        fetched.append(url)
        return _FakeResponse(b"not found", status_code=404, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Failed to fetch URL" in output.text
    assert fetched == ["https://www.instagram.com/reel/ABC123/"]
    assert list(tmp_path.iterdir()) == []


def test_reel_rate_limited_429_says_to_wait(monkeypatch, tmp_path):
    # A 429 is Instagram rate-limiting, not a private link: the old
    # message sent the user to retry immediately, which just got
    # limited again.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)

    def fake_get(url, **kwargs):
        return _FakeResponse(b"", status_code=429, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "rate-limiting" in output.text
    assert "Wait a few minutes" in output.text
    assert list(tmp_path.iterdir()) == []


def test_reel_page_unexpected_status_reports_the_status(monkeypatch, tmp_path):
    # 429 and 403/404 have their own messages; any other non-200 (a 500
    # from Instagram's servers, say) must report the status it actually
    # got instead of the generic "make sure the link is public" hint,
    # which would send the user chasing a link problem that is not there.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)

    def fake_get(url, **kwargs):
        return _FakeResponse(b"", status_code=500, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Failed to fetch URL (HTTP 500)" in output.text
    assert list(tmp_path.iterdir()) == []


def test_reel_page_skips_empty_keep_alive_chunks(monkeypatch, tmp_path):
    # An empty chunk mid-page is a keep-alive, not data: it must be
    # skipped, not counted toward the size cap or joined into the text.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(b"fake video bytes", content_type="video/mp4", url=url)
        return _FakeResponse(b"", url=url, chunks=[b"", page])

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Reel downloaded to" in output.text
    assert (tmp_path / "ABC123.mp4").read_bytes() == b"fake video bytes"


def test_reel_oversized_page_is_refused(monkeypatch, tmp_path):
    # A page over the 10 MB cap must be refused before it is read into
    # memory in full, and the media must never be fetched.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    big = b"x" * (10 * 1024 * 1024 + 1)
    fetched = []

    def fake_get(url, **kwargs):
        fetched.append(url)
        return _FakeResponse(big, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "page is too large" in output.text
    assert fetched == ["https://www.instagram.com/reel/ABC123/"]
    assert list(tmp_path.iterdir()) == []


def test_reel_page_without_video_url_is_refused(monkeypatch, tmp_path):
    # A 200 page with no playable_url (private or removed reel) must
    # say so instead of failing later with a confusing error.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = b'{"no_video_here":true}'

    def fake_get(url, **kwargs):
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Cannot find video URL" in output.text
    assert list(tmp_path.iterdir()) == []


def test_reel_media_url_off_instagram_cdn_is_refused(monkeypatch, tmp_path):
    # A playable_url pointing at an arbitrary host (a lookalike page)
    # must get the clean "not a valid Instagram media URL" refusal,
    # not a download attempt.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = '{"playable_url":"https://evil.example/v/a.mp4"}'.encode("utf-8")

    def fake_get(url, **kwargs):
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "not a valid Instagram media URL" in output.text
    assert "Error:" not in output.text
    assert list(tmp_path.iterdir()) == []


def test_reel_without_shortcode_is_refused(monkeypatch, tmp_path):
    # "/reel/" with nothing after it has no shortcode to name the
    # file with: it is now refused by the URL check up front, before
    # any page fetch, instead of after downloading the page.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    fetched = []

    def fake_get(url, **kwargs):
        fetched.append(url)
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/", output)

    assert "Enter a public Instagram reel URL" in output.text
    assert fetched == []
    assert list(tmp_path.iterdir()) == []


def test_reel_download_does_not_overwrite_existing_file(monkeypatch, tmp_path):
    # A second download of the same reel must land in "ABC123 (2).mp4"
    # and leave the first file untouched.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    (tmp_path / "ABC123.mp4").write_bytes(b"existing download")
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(b"fake video bytes", content_type="video/mp4", url=url)
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Reel downloaded to" in output.text
    assert (tmp_path / "ABC123 (2).mp4").read_bytes() == b"fake video bytes"
    assert (tmp_path / "ABC123.mp4").read_bytes() == b"existing download"


def test_reel_non_video_media_body_is_refused(monkeypatch, tmp_path):
    # A 200 media reply served as HTML (an error page) must be refused
    # instead of being written to disk as a .mp4.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(b"<html>error</html>", content_type="text/html", url=url)
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "did not return a video file" in output.text
    assert "Reel downloaded to" not in output.text
    assert list(tmp_path.iterdir()) == []


def test_reel_media_over_size_cap_is_refused(monkeypatch, tmp_path):
    # The 2 GB cap must abort the download mid-stream and leave no
    # partial file; the cap is shrunk here so the test does not need
    # 2 GB of fake video.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(reel, "MAX_REEL_BYTES", 10)
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(b"fake video bytes", content_type="video/mp4", url=url)
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "larger than 2 GB" in output.text
    assert "Reel downloaded to" not in output.text
    assert list(tmp_path.iterdir()) == []


def test_reel_download_avoids_broken_symlink_output_name(monkeypatch, tmp_path):
    # os.path.exists() is False for a broken symlink, so the old
    # collision check reused "ABC123.mp4" and open(..., "wb") followed
    # the link, writing the reel to its target outside the download
    # folder. The name must count as taken, like an existing file.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    outside = tmp_path / "outside.mp4"
    try:
        (tmp_path / "ABC123.mp4").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not supported here")
    page = (
        '{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}'
    ).encode("utf-8")

    def fake_get(url, **kwargs):
        if "cdninstagram.com" in url:
            return _FakeResponse(b"fake video bytes", content_type="video/mp4", url=url)
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Reel downloaded to" in output.text
    assert (tmp_path / "ABC123 (2).mp4").read_bytes() == b"fake video bytes"
    assert (tmp_path / "ABC123.mp4").is_symlink()
    assert not outside.exists()


def test_reel_skips_unusable_first_playable_url_for_a_valid_later_one(monkeypatch, tmp_path):
    # A page embed can carry several playable_url keys, and an early
    # non-blank one can still be unusable (an http:// link, a non-CDN
    # host from another media object): the caller validated only the
    # first value and refused the whole page as "not a valid
    # Instagram media URL" even though the reel's own CDN link sat
    # later in the same page. Walk every candidate instead.
    monkeypatch.setattr(reel, "resolve_host_status", lambda host: "public")
    monkeypatch.setattr(reel, "host_resolves_to_non_public", lambda host: False)
    monkeypatch.setattr(reel, "DEFAULT_DOWNLOAD_DIR", tmp_path)
    page = (
        '{"playable_url":"http://scontent.cdninstagram.com/v/old.mp4",'
        '"other":{"playable_url":"https://evil.example/v/a.mp4"},'
        '"reel":{"playable_url":"https://scontent.cdninstagram.com/v/a.mp4"}}'
    ).encode("utf-8")
    fetched = []

    def fake_get(url, **kwargs):
        fetched.append(url)
        if "cdninstagram.com" in url:
            return _FakeResponse(b"fake video bytes", content_type="video/mp4", url=url)
        return _FakeResponse(page, url=url)

    monkeypatch.setattr(reel.requests, "get", fake_get)
    output = _FakeOutput()

    reel.download_instagram_reel("https://www.instagram.com/reel/ABC123/", output)

    assert "Reel downloaded to" in output.text
    assert (tmp_path / "ABC123.mp4").read_bytes() == b"fake video bytes"
    # The unusable candidates were never fetched.
    assert fetched == [
        "https://www.instagram.com/reel/ABC123/",
        "https://scontent.cdninstagram.com/v/a.mp4",
    ]
