"""
netguard.py — Which addresses Pulsarr will fetch a source list from

Source URLs are typed in by whoever can reach the page (and the page has no
login unless PULSARR_API_KEY is set), and Pulsarr fetches them from inside
your network. Without a check, that is a way to make Pulsarr read things only
it can reach: its own API, other services bound to localhost, or a cloud
metadata address.

Allowed:  http and https, to public addresses and to private LAN addresses
          (a tracker list kept on your own NAS or Gitea is a normal setup).
Refused:  any other scheme, credentials in the URL, and loopback, link-local
          (169.254.x.x, which includes cloud metadata), multicast, unspecified
          and reserved addresses. Redirects are checked hop by hop.

The check resolves the name and the fetch resolves it again, so a DNS server
that changes its answer between the two can still get past it. That takes
control of a domain's DNS, and is out of scope here.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

MAX_REDIRECTS = 5
_allow_local = False      # tests fetch from 127.0.0.1


class UnsafeURL(Exception):
    pass


def _refused(ip: ipaddress._BaseAddress) -> bool:
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved


async def check_url(url: str) -> None:
    """Raises UnsafeURL unless `url` is http(s) and resolves only to addresses Pulsarr may fetch from."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError as exc:
        raise UnsafeURL("not a valid URL") from exc
    if parts.scheme not in ("http", "https"):
        raise UnsafeURL("only http and https URLs can be fetched")
    if not host:
        raise UnsafeURL("the URL has no host name")
    if parts.username or parts.password:
        raise UnsafeURL("URLs with a user name or password are not fetched")
    if _allow_local:
        return
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM
            )
        except OSError as exc:
            raise UnsafeURL("the host name does not resolve") from exc
        addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    if not addresses or any(_refused(ip) for ip in addresses):
        raise UnsafeURL("that address is local to the Pulsarr container or reserved, and is not fetched")
