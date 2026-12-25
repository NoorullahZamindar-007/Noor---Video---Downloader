from __future__ import annotations

import socket
from ipaddress import ip_address, ip_network
from urllib.parse import urlparse


# Carrier-grade NAT (RFC 6598): on Python 3.12 ip.is_private is False for
# 100.64.0.0/10, so without this these addresses sailed past the SSRF
# check and reached yt-dlp as fetchable URLs.
_CGNAT_NETWORK = ip_network("100.64.0.0/10")


SUPPORTED_HOSTS = {
    "youtube.com": "YouTube",
    "youtu.be": "YouTube",
    "instagram.com": "Instagram",
    "instagr.am": "Instagram",
    "facebook.com": "Facebook",
    "fb.watch": "Facebook",
    "tiktok.com": "TikTok",
    "x.com": "X/Twitter",
    "twitter.com": "X/Twitter",
    "vimeo.com": "Vimeo",
}


def _is_non_public_host(host: str) -> bool:
    """Reject local or non-routable hosts; this tool fetches public media only."""
    # DNS treats a trailing dot as the same name, so "localhost." and
    # "0.0.0.0." must be rejected too: without stripping it, those
    # hosts sailed past this check and reached yt-dlp as local URLs.
    host = host.lower().removeprefix("www.").rstrip(".")
    if host in {"localhost", "0.0.0.0"}:
        return True
    try:
        ip = ip_address(host)
    except ValueError:
        # ip_address() only accepts dotted-quad and IPv6 text, but the
        # resolver also accepts inet_aton forms — hex ("0x7f000001"),
        # decimal ("2130706433"), octal ("0177.0.0.1") and short
        # ("127.1") — which all denote real addresses. Those sailed
        # past this check as "hostnames", so a literal 127.0.0.1 in
        # disguise validated as a public URL. Parse them the way the
        # resolver does and check the resulting address instead; a real
        # hostname still raises here and is not an IP at all. (The
        # fetch paths would still have caught these via DNS resolution,
        # but the literal check should not bless them in the first
        # place.)
        try:
            ip = ip_address(socket.inet_ntoa(socket.inet_aton(host)))
        except OSError:
            return False
    # An IPv4-mapped IPv6 address (::ffff:8.8.8.8) is the IPv4 address
    # it wraps: ipaddress marks the whole ::ffff:0:0/96 range reserved,
    # so the check below rejected every mapped address — including
    # public ones — even though only the wrapped address decides
    # whether the host is private. Judge the mapped IPv4 address
    # instead; a mapped loopback (::ffff:127.0.0.1) still fails.
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (ip.version == 4 and ip in _CGNAT_NETWORK)
    )


def resolve_host_status(host: str) -> str:
    """One of "public", "non-public", or "unresolvable".

    validate_url() only inspects the literal host string, so a
    public-looking hostname whose DNS points at 127.0.0.1 (or any private
    range — attacker-controlled DNS / DNS rebinding) would sail through
    it and reach yt-dlp. A host that fails to resolve at all is a third
    case, not a private one: it used to be lumped in with private hosts
    and reported as "Local or private URLs are not supported", which
    sent users looking for a local-network problem when the host simply
    did not exist (a typo, or no internet connection).

    Call this from the download/info paths only — NOT from
    validate_url(), which runs on every keystroke in the URL box.
    """
    import socket

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return "unresolvable"
    except UnicodeError:
        # An over-long label (or other IDNA failure) raises UnicodeError,
        # not gaierror: without this it escaped _check_public_host() as a
        # raw error instead of the friendly "could not resolve the host"
        # message, even though the host simply cannot be looked up.
        return "unresolvable"
    if not infos:
        # No addresses at all is not a public host: the loop below
        # never ran, so an empty result used to fall through to
        # "public" and let the fetch proceed to a host DNS could not
        # place. Report it like any other failed lookup.
        return "unresolvable"
    for _family, _type, _proto, _canon, sockaddr in infos:
        if _is_non_public_host(sockaddr[0]):
            return "non-public"
    return "public"


def host_resolves_to_non_public(host: str) -> bool:
    """True if the host resolves to any non-public address, or cannot be resolved.

    Kept for callers that only need a yes/no (thumbnail fetch, reel
    media check): an unresolvable host is still refused there, it is
    just reported differently by the download/info paths, which use
    resolve_host_status() directly.
    """
    return resolve_host_status(host) != "public"


def validate_url(url: str) -> tuple[bool, str]:
    # Callers pass form input straight through; a None/empty value used to
    # crash here with AttributeError instead of a clean validation error.
    if not isinstance(url, str) or not url.strip():
        return False, "Enter a valid public http(s) media URL."
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url.strip()):
        # A literal space/control character inside the URL (a link
        # pasted from wrapped text, a tab or newline smuggled into
        # the host or query) is not a valid URL, but urlparse accepts
        # it, so it used to validate here and then fail inside
        # yt-dlp/requests with a raw error. Percent-encoded forms
        # (%20) are unaffected.
        return False, "Enter a valid public http(s) media URL."
    # urlparse raises ValueError on malformed bracketed hosts
    # (e.g. "http://[::1/video"); without this a half-typed URL
    # crashes the per-keystroke platform check and the Fetch/Download
    # callbacks instead of showing the friendly message below.
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False, "Enter a valid public http(s) media URL."
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        # A hostname is required, not just a netloc: "http://:8080/x"
        # has a non-empty netloc (":8080") but no host at all.
        return False, "Enter a valid public http(s) media URL."
    host = parsed.hostname or ""
    # An empty DNS label (".youtube.com", "youtube..com", or a
    # double trailing dot in "youtube.com..") is not a hostname:
    # IDNA encoding rejects it ("label empty or too long"), but
    # urlparse accepts it, so it used to validate here -- even
    # showing as YouTube in the platform label -- and then fail
    # inside yt-dlp/requests with a raw resolution error. One
    # trailing dot is the same name in DNS and stays valid. A
    # bracketed host with no colon is not an IPv6 literal either
    # (an IPvFuture like "[v1.fe80]"): nothing here can fetch it.
    hostport = parsed.netloc.rpartition("@")[2]
    if hostport.startswith("[") and ":" not in host:
        return False, "Enter a valid public http(s) media URL."
    if ":" not in host and any(
        not label for label in host.removesuffix(".").split(".")
    ):
        return False, "Enter a valid public http(s) media URL."
    if ":" not in host:
        # The other half of that IDNA error: a label over 63 bytes once
        # punycode-encoded (or a host over 253 bytes in total) can never
        # resolve either, but urlparse accepts it, so it used to
        # validate here and then fail in the DNS check as
        # "unresolvable" -- telling the user to check their internet
        # connection for a host that cannot exist. Encode the way the
        # resolver does and measure the encoded form, so a short-looking
        # unicode label whose punycode overflows is caught too. IP
        # literals (":" in host) skip this; they are judged below.
        try:
            encoded_host = host.encode("idna")
        except UnicodeError:
            return False, "Enter a valid public http(s) media URL."
        if len(encoded_host.removesuffix(b".")) > 253:
            return False, "Enter a valid public http(s) media URL."
    if parsed.username or parsed.password:
        # Never hand embedded credentials to yt-dlp; they would be sent to
        # the media host (and possibly logged) as part of the request.
        return False, "URLs must not contain a username or password."
    try:
        port = parsed.port
    except ValueError:
        # urlparse only raises for the port when it is read, not when the
        # URL is parsed: "youtube.com:99999" and "youtube.com:abc" used
        # to validate fine here and then fail inside yt-dlp/requests
        # with a raw port error instead of this clean message.
        return False, "Enter a valid public http(s) media URL."
    if port is not None and not 1 <= port <= 65535:
        # Port 0 parses but is reserved and cannot be connected to; it
        # is the one out-of-range value urlparse itself does not reject.
        return False, "Enter a valid public http(s) media URL."
    if _is_non_public_host(parsed.hostname or ""):
        return False, "Local or private URLs are not supported."
    return True, ""


def detect_platform(url: str) -> str:
    # DNS treats a trailing dot as the same name, so strip it like
    # _is_non_public_host does: without this, "youtube.com." showed as
    # "Other yt-dlp supported site" even though the URL validates fine.
    if not isinstance(url, str) or not url.strip():
        return "-"
    try:
        host = (urlparse(url.strip()).hostname or "").lower().removeprefix("www.").rstrip(".")
    except ValueError:
        # Same malformed-bracket case as validate_url: a half-typed
        # URL must not crash the per-keystroke platform label.
        return "-"
    for domain, platform in SUPPORTED_HOSTS.items():
        if host == domain or host.endswith(f".{domain}"):
            return platform
    return "Other yt-dlp supported site" if host else "-"


if __name__ == "__main__":
    assert validate_url("https://youtu.be/abc")[0]
    assert not validate_url("http://:8080/x")[0]
    assert not validate_url("https://user:secret@youtube.com/watch?v=abc")[0]
    assert not validate_url("not a url")[0]
    assert not validate_url("http://127.0.0.1/video")[0]
    assert not validate_url("http://localhost./video")[0]
    assert not validate_url("http://0.0.0.0./video")[0]
    assert not validate_url("http://[::1]/video")[0]
    assert not validate_url("http://192.168.1.10/video")[0]
    assert not validate_url("http://0x7f000001/x")[0]
    assert not validate_url("http://2130706433/x")[0]
    assert not validate_url("http://0177.0.0.1/x")[0]
    assert not validate_url("http://127.1/x")[0]
    assert validate_url("http://134744072/x")[0]
    # IPv4-mapped IPv6: judge the wrapped address, not the wrapper —
    # a mapped public address passes, a mapped private one does not.
    assert validate_url("http://[::ffff:8.8.8.8]/x")[0]
    assert not validate_url("http://[::ffff:127.0.0.1]/x")[0]
    assert not validate_url("http://[::ffff:192.168.1.1]/x")[0]
    assert not validate_url("http://[::1/video")[0]
    assert not validate_url("https://[256.256.256.256]/x")[0]
    # An invalid port only raises when urlparse's .port is read, so it
    # must be checked explicitly; a normal explicit port still passes.
    assert not validate_url("https://youtube.com:99999/watch?v=abc")[0]
    assert not validate_url("https://youtube.com:abc/watch?v=abc")[0]
    assert not validate_url("https://youtube.com:0/watch?v=abc")[0]
    assert validate_url("https://youtube.com:443/watch?v=abc")[0]
    assert detect_platform("http://[::1/video") == "-"
    assert detect_platform(None) == "-"
    assert detect_platform("https://www.instagram.com/reel/abc/") == "Instagram"
    assert detect_platform("https://instagr.am/p/abc/") == "Instagram"
    assert detect_platform("https://www.youtube.com./watch?v=abc") == "YouTube"
    assert detect_platform("https://youtu.be./abc") == "YouTube"
