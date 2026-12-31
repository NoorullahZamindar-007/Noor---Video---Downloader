import tkinter as tk
from tkinter import scrolledtext
from urllib.parse import urlparse
import json
import requests
import re
import os

from config import DEFAULT_DOWNLOAD_DIR
from utils import ensure_folder
from validators import host_resolves_to_non_public, resolve_host_status, validate_url


# Instagram serves reel media from its own CDNs; a 2 GB cap keeps a
# misdirected download from filling the disk.
INSTAGRAM_MEDIA_HOSTS = (".cdninstagram.com", ".fbcdn.net")
MAX_REEL_BYTES = 2 * 1024 * 1024 * 1024


def _is_instagram_host(host: str) -> bool:
    """True for instagram.com / instagr.am and any of their subdomains."""
    return (
        host in {"instagram.com", "instagr.am"}
        or host.endswith((".instagram.com", ".instagr.am"))
    )


def _is_instagram_media_host(host: str) -> bool:
    """True for the CDNs Instagram serves reel media from."""
    # DNS treats one trailing dot as the same name, and validate_url()
    # accepts it, but the endswith check below missed it: a playable_url
    # on "scontent.cdninstagram.com." was refused as "not a valid
    # Instagram media URL" even though it is the same host. The bare
    # CDN apex is the same case _is_instagram_host already accepts for
    # instagram.com itself. A lookalike ("evilcdninstagram.com",
    # "cdninstagram.com.evil.example") still fails both checks.
    host = host.lower().removesuffix(".")
    return host in {"cdninstagram.com", "fbcdn.net"} or host.endswith(
        INSTAGRAM_MEDIA_HOSTS
    )


def _is_instagram_reel_url(url: str) -> bool:
    """Only Instagram reel links are fetchable here; anything else used to
    be fetched blindly and then fail with a confusing 'cannot find video
    URL' message (or fetch an arbitrary site the user pasted by mistake)."""
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower().removeprefix("www.").rstrip(".")
    except ValueError:
        return False
    # A non-http(s) scheme (e.g. ftp://instagram.com/reel/...) passed
    # the host/path checks and then failed inside requests with a
    # confusing "No connection adapters" error instead of the clean
    # "Enter a public Instagram reel URL" message.
    # Mobile-web links use subdomains such as m.instagram.com; accept any
    # Instagram subdomain, not just the bare host and www.
    # Instagram also shares reels as /reels/<id>/, which the old
    # "/reel/" substring check rejected; and /reel/ with no shortcode
    # passed, only to fail after the page had been fetched. Require
    # a shortcode up front, in either path shape.
    # validate_url() too: the host/path checks alone accepted embedded
    # credentials ("https://user:secret@instagram.com/reel/..."),
    # which requests would then send to Instagram, and invalid ports
    # ("instagram.com:99999"), which failed inside requests with a raw
    # port error. The main app rejects both up front; do the same here.
    return (
        parsed.scheme in {"http", "https"}
        and _is_instagram_host(host)
        and re.search(r"/reels?/[A-Za-z0-9_-]+", parsed.path) is not None
        and validate_url(url)[0]
    )


def _extract_playable_urls(page_text: str) -> list[str]:
    """Pull every non-blank playable_url out of the page JSON, in order.

    The value is a JSON string literal, so it can contain escaped
    quotes and slashes (\\" \\/ \\u0026): the old [^"]+ pattern stopped
    at the first escaped quote and truncated the URL, which then failed
    the media-host check. Match escape sequences as units, then decode
    them like JSON does.
    """
    # JSON allows whitespace around the colon, so a pretty-printed or
    # re-spaced page embed ("playable_url": "...") must match too: the
    # old pattern required the colon to touch the key and the quote,
    # and a spaced embed returned None ("Cannot find video URL") even
    # though the URL was right there in the page.
    # A page embed can carry several playable_url keys (other media
    # objects around the reel), and an early one can be an empty
    # string: returning it made the caller report "Cannot find video
    # URL" even though a usable URL sat later in the same page. Skip
    # blank values, and hand the caller every candidate: an early
    # non-blank value can still be unusable (an http:// link, a
    # non-CDN host from another media object), and the caller now
    # walks the list for the first one that passes its checks
    # instead of refusing the whole page on the first value.
    urls: list[str] = []
    for match in re.finditer(r'"playable_url"\s*:\s*"((?:\\.|[^"\\])*)"', page_text):
        try:
            value = json.loads(f'"{match.group(1)}"')
        except json.JSONDecodeError:
            value = match.group(1).replace("\\u0026", "&")
        if value.strip():
            urls.append(value.strip())
    return urls


def _extract_playable_url(page_text: str) -> str | None:
    """The first non-blank playable_url in the page, or None."""
    urls = _extract_playable_urls(page_text)
    return urls[0] if urls else None


# ------------------ Functions ------------------
def download_instagram_reel(url, output_text):
    output_text.delete("1.0", tk.END)
    # A pasted URL with leading/trailing whitespace passed the
    # reel check (it strips internally) but was then fetched
    # unstripped, so requests failed on the whitespace instead of
    # fetching the reel. Strip once, up front.
    url = url.strip() if isinstance(url, str) else ""
    if not _is_instagram_reel_url(url):
        output_text.insert(tk.END, "❌ Enter a public Instagram reel URL (instagram.com/reel/...).\n")
        return
    # The reel host is pinned to instagram.com, but DNS is not: a
    # poisoned or rebinding resolver could point it at 127.0.0.1 or a
    # LAN address, and requests would then GET an internal address.
    # The main app's download/info paths and the thumbnail fetch all
    # check the resolved host first; do the same here before fetching
    # the page. An unresolvable host is a different message from a
    # private one (usually just no internet), so distinguish them.
    host_status = resolve_host_status(urlparse(url).hostname or "")
    if host_status == "unresolvable":
        output_text.insert(tk.END, "❌ Could not resolve instagram.com. Check your internet connection.\n")
        return
    if host_status == "non-public":
        output_text.insert(tk.END, "❌ The Instagram host resolves to a private address; refusing to fetch it.\n")
        return
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        # Stream the page with a size cap: the old response.text read
        # the whole body into memory, so a misdirected or bloated page
        # ballooned RAM before the regex ever ran. Reel pages are a
        # few MB at most, so 10 MB leaves ample headroom.
        max_page_bytes = 10 * 1024 * 1024
        chunks = []
        total = 0
        with requests.get(url, headers=headers, timeout=15, stream=True) as page:
            if page.status_code != 200:
                # Every non-200 used to say "make sure the link is
                # public", but the most common non-200 here is 429:
                # Instagram rate-limiting, where retrying immediately
                # just gets limited again. Tell the user to wait
                # instead; other statuses keep the public-link hint.
                if page.status_code == 429:
                    message = "❌ Instagram is rate-limiting requests right now. Wait a few minutes and try again.\n"
                elif page.status_code in (403, 404):
                    message = "❌ Failed to fetch URL. Make sure the link is public.\n"
                else:
                    message = f"❌ Failed to fetch URL (HTTP {page.status_code}). Make sure the link is public.\n"
                output_text.insert(tk.END, message)
                return
            # requests follows redirects silently, so the host check
            # above covered the URL the user pasted, not where it ended
            # up: a redirect off Instagram (or onto an Instagram host
            # that resolves privately) must not be read as the reel
            # page. Instagram's own redirects stay on instagram.com,
            # so a normal reel is unaffected. A redirect that also
            # downgrades to plain http is refused the same way: the
            # page is fetched with the same headers as a browser, and
            # the media URL below must already be https.
            final_url = urlparse(page.url)
            final_host = (final_url.hostname or "").lower().rstrip(".")
            if (
                final_url.scheme != "https"
                or not _is_instagram_host(final_host)
                or resolve_host_status(final_host) != "public"
            ):
                output_text.insert(tk.END, "❌ The reel link redirected away from Instagram; refusing to fetch it.\n")
                return
            for chunk in page.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_page_bytes:
                    output_text.insert(tk.END, "❌ The page is too large to read.\n")
                    return
                chunks.append(chunk)
        page_text = b"".join(chunks).decode("utf-8", errors="replace")
        candidates = _extract_playable_urls(page_text)
        if not candidates:
            output_text.insert(tk.END, "❌ Cannot find video URL. Possibly private or removed.\n")
            return
        # The extracted URLs come straight from page JSON: validate
        # each like the main app validates thumbnails. A lookalike
        # page could point one at a private/LAN address or an
        # arbitrary host, and the body used to be written to disk
        # unbounded. Walk every candidate, not just the first: an
        # early playable_url from another media object can be an
        # http:// link or a non-CDN host while the reel's own usable
        # CDN link sits later in the page — refusing on the first
        # value reported "not a valid Instagram media URL" for a reel
        # that was right there. The cheap checks (shape, https, CDN
        # host) run before the DNS check, so an arbitrary host in
        # the page never even gets a lookup.
        video_url = None
        for candidate in candidates:
            try:
                candidate_host = (urlparse(candidate).hostname or "").lower()
            except ValueError:
                # A malformed bracketed host ("https://[::1/video")
                # makes urlparse raise instead of returning a host:
                # skip that candidate like any other unusable one
                # instead of escaping to the generic "Error: Invalid
                # IPv6 URL" message.
                continue
            if (
                validate_url(candidate)[0]
                and candidate.lower().startswith("https://")
                and _is_instagram_media_host(candidate_host)
                and not host_resolves_to_non_public(candidate_host)
            ):
                video_url = candidate
                break
        if video_url is None:
            output_text.insert(tk.END, "❌ The video link in this page is not a valid Instagram media URL.\n")
            return
        # Extract the reel shortcode robustly: url.split("/")[-2] breaks when
        # the URL has no trailing slash (".../reel/ABC123" -> "reel.mp4") and
        # keeps query strings that are illegal in filenames.
        shortcode_match = re.search(r"/reels?/([A-Za-z0-9_-]+)", url)
        if not shortcode_match:
            output_text.insert(tk.END, "❌ Could not parse a reel ID from the URL.\n")
            return
        base_name = re.sub(r"[^A-Za-z0-9_-]", "_", shortcode_match.group(1))
        # A shortcode can be a Windows reserved device name (CON, PRN,
        # AUX, NUL, COM1-9, LPT1-9): those names are reserved with or
        # without an extension, so open("CON.mp4", "wb") fails with
        # Errno 22 and that reel could never download. Suffix it.
        if base_name.upper() in {
            "CON", "PRN", "AUX", "NUL",
            *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10)),
        }:
            base_name += "_"
        # Save next to the main app's downloads, not in whatever folder
        # the process happened to launch from — a bare relative name
        # used to land the reel in the repo folder or a terminal's CWD
        # where it was easy to lose.
        output_dir = ensure_folder(DEFAULT_DOWNLOAD_DIR)
        # Never silently overwrite a previous download with the same name.
        # lexists(), not exists(): a broken symlink carrying the output
        # name reports False from exists(), so open(..., "wb") below
        # would follow it and write the reel to whatever path it points
        # at, possibly outside the download folder. Treat the name as
        # taken and pick the next counter name instead.
        file_name = str(output_dir / (base_name + ".mp4"))
        counter = 1
        while os.path.lexists(file_name):
            counter += 1
            file_name = str(output_dir / f"{base_name} ({counter}).mp4")

        # Download video; a failure mid-stream used to leave a corrupt
        # partial .mp4 behind that looked like a finished download (and
        # pushed the next run to a "(2)" name), so remove it on failure.
        try:
            with requests.get(video_url, headers=headers, stream=True, timeout=15) as r:
                r.raise_for_status()
                # Same redirect gap as the page fetch: the media URL was
                # validated as an Instagram CDN link, but a 302 from the
                # CDN to an arbitrary host would be followed and written
                # to disk (up to 2 GB). Refuse anything that did not stay
                # on an Instagram media host; the handler below removes
                # any partial file, so nothing is left behind. A
                # redirect that downgrades to plain http is refused the
                # same way — the media URL itself must already be https.
                final_media_url = urlparse(r.url)
                final_media_host = (final_media_url.hostname or "").lower().rstrip(".")
                if (
                    final_media_url.scheme != "https"
                    or not _is_instagram_media_host(final_media_host)
                    or host_resolves_to_non_public(final_media_host)
                ):
                    raise ValueError("The media link redirected away from Instagram's media hosts.")
                # A 200 reply is not necessarily a video: an error page
                # served as HTML used to be written to disk as a .mp4.
                # Refuse a body whose Content-Type is present and not a
                # video type; a missing header is still accepted.
                content_type = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if content_type and not content_type.startswith("video/"):
                    raise ValueError("The media link did not return a video file.")
                written = 0
                with open(file_name, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:  # skip keep-alive chunks
                            written += len(chunk)
                            if written > MAX_REEL_BYTES:
                                raise ValueError("Video is larger than 2 GB; download aborted.")
                            f.write(chunk)
                # A 200 reply with an empty body is not a download: it
                # used to leave a 0-byte .mp4 behind and report success
                # ("Reel downloaded to ..."), so the user found an
                # unplayable file. Refuse it like any other bad media
                # reply; the handler below removes the empty file.
                if written == 0:
                    raise ValueError("The media link returned an empty file.")
        except Exception:
            try:
                os.remove(file_name)
            except OSError:
                pass
            raise
        output_text.insert(tk.END, f"✅ Reel downloaded to {file_name}\n")
        
    except Exception as e:
        output_text.insert(tk.END, f"❌ Error: {e}\n")

# ------------------ GUI ------------------
def _run_gui() -> None:
    root = tk.Tk()
    root.title("📥 Instagram Reel Downloader")
    root.geometry("650x400")
    root.configure(bg="#1e1e2f")

    # Title
    tk.Label(root, text="Instagram Reel Downloader", font=("Helvetica", 18, "bold"),
             fg="#ff79c6", bg="#1e1e2f").pack(pady=10)

    # URL Entry
    tk.Label(root, text="Paste Public Reel URL:", font=("Arial", 12, "bold"),
             fg="#f8f8f2", bg="#1e1e2f").pack(pady=5)
    url_entry = tk.Entry(root, font=("Arial", 12), width=60, fg="black")
    url_entry.pack(pady=5)

    # Output Area (created before the button so the callback can use it)
    output_text = scrolledtext.ScrolledText(root, width=75, height=12,
                                            font=("Arial", 12), bg="#282a36", fg="#f8f8f2",
                                            insertbackground="white")
    output_text.pack(pady=10)

    # Download Button
    tk.Button(root, text="⬇️ Download Reel", command=lambda: download_instagram_reel(url_entry.get(), output_text),
              font=("Arial", 12, "bold"), bg="#50fa7b", fg="black").pack(pady=10)

    # Run App
    root.mainloop()


if __name__ == "__main__":
    # Guarded so the download helper can be imported (e.g. by tests or
    # tooling) without popping open a Tk window.
    _run_gui()
