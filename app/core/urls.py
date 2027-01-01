"""
urls.py — Tracker URL validation and normalization

Every tracker URL enters the pipeline through classify(). Anything that
cannot be parsed safely is dropped here, so no later step (DNS, ping, scoring,
the GUI) ever sees a malformed URL. One bad line in a remote list must never
be able to fail a run.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

SCHEMES = ("udp", "http", "https", "ws", "wss")
MAX_URL_LENGTH = 512

_TRAILING_JUNK = re.compile(r"[\"'\\,;]+$")
# Characters that never belong in an announce URL. Rejecting them also keeps
# quotes and angle brackets out of anything the GUI later renders.
_FORBIDDEN = re.compile(r"[\s\"'<>\\^`{}|\x00-\x1f\x7f]")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9._-]*[a-z0-9])?$")

OK = "ok"
INVALID = "invalid"
IPV6 = "ipv6"


def classify(raw: str) -> tuple[str | None, str]:
    """
    Returns (normalized_url, OK) or (None, reason) where reason is INVALID or IPV6.

    Normalization lowercases the scheme and host and drops any fragment.
    The path and query are kept exactly as given: qBittorrent must announce to
    the same URL the tracker publishes.
    """
    if not isinstance(raw, str):
        return None, INVALID
    s = _TRAILING_JUNK.sub("", raw.strip())
    if not s or len(s) > MAX_URL_LENGTH or _FORBIDDEN.search(s):
        return None, INVALID

    try:
        parts = urlsplit(s)
        scheme = parts.scheme.lower()
        host = parts.hostname
        port = parts.port          # raises ValueError on a bad port
        has_userinfo = parts.username is not None or parts.password is not None
    except ValueError:
        # Unbalanced brackets are IPv6 literals gone wrong; everything else is junk.
        return None, INVALID

    if scheme not in SCHEMES:
        return None, INVALID
    if "[" in parts.netloc or (host and ":" in host):
        return None, IPV6
    if not host or has_userinfo:
        return None, INVALID
    if len(host) > 253 or ".." in host or not _HOST.match(host):
        return None, INVALID
    if port is not None and not (1 <= port <= 65535):
        return None, INVALID
    if scheme == "udp" and port is None:
        return None, INVALID       # a UDP tracker has no default port

    url = f"{scheme}://{host}"
    if port is not None:
        url += f":{port}"
    url += parts.path
    if parts.query:
        url += f"?{parts.query}"
    return url, OK


def normalize(raw: str) -> str | None:
    return classify(raw)[0]


def normalize_many(raws) -> tuple[set[str], int, int]:
    """Returns (valid_urls, ipv6_dropped, invalid_dropped)."""
    valid: set[str] = set()
    ipv6 = invalid = 0
    for raw in raws:
        url, reason = classify(raw)
        if url:
            valid.add(url)
        elif reason == IPV6:
            ipv6 += 1
        else:
            invalid += 1
    return valid, ipv6, invalid
