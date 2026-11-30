"""Pre-connect a WebSocket transport socket over the first reachable address.

Why this exists
---------------
``websocket-client`` resolves a host and then walks the addresses it got back,
but its ``_http._open_socket`` ABORTS on the first address that fails with
anything other than ECONNREFUSED / ENETUNREACH::

    if error.errno not in eConnRefused:
        raise error          # a connect TIMEOUT lands here

So a dual-stack host that publishes an IPv6 address this machine cannot reach
kills the whole connection attempt. The timeout on that one address is raised,
and the reachable addresses behind it are never tried.

That is exactly the shape of ``sfeed.kotaksecurities.com``, which resolves
IPv6-first with an unreachable IPv6 address ahead of two reachable IPv4 ones.
The Kotak market-data feed therefore never connected and no ticks were ever
delivered, while the REST APIs kept working - they go through httpx, which does
walk every address.

The fix is to do the address walk here and hand ``websocket-client`` a socket
that is already connected and TLS-wrapped. ``WebSocketApp(socket=...)`` accepts
exactly that and skips its own resolution entirely, so the library's
first-address abort can no longer decide whether we connect.

This is deliberately generic: any broker whose feed host is dual-stack with a
broken first address hits the same defect, and the helper is not tied to Kotak.
"""

import socket
import ssl
from urllib.parse import urlsplit

from utils.logging import get_logger

logger = get_logger(__name__)

# Per-address connect budget. A dead address must not cost the caller the
# operating system's own TCP timeout (~21s on Windows), which is what made the
# original failure look like a hang rather than a refused connection.
DEFAULT_CONNECT_TIMEOUT = 10.0


def _split_ws_url(url):
    """Return (host, port, is_secure) for a ws:// or wss:// URL."""
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("ws", "wss"):
        raise ValueError(f"not a websocket URL: {url!r}")
    host = parts.hostname
    if not host:
        raise ValueError(f"websocket URL has no host: {url!r}")
    secure = scheme == "wss"
    port = parts.port or (443 if secure else 80)
    return host, port, secure


def _ordered_addresses(host, port, prefer_ipv4):
    """Resolved addresses, optionally with IPv4 ahead of IPv6.

    prefer_ipv4 exists for brokers that validate the caller's IP against the
    address their session was created from: the REST client is pinned to IPv4
    (utils/httpx_client.py#get_httpx_client_ipv4), so the feed should leave
    over the same family rather than a second public address. IPv6 is still
    tried afterwards, so this reorders the walk - it never removes a candidate.
    """
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    if not prefer_ipv4:
        return infos
    ipv4 = [info for info in infos if info[0] == socket.AF_INET]
    rest = [info for info in infos if info[0] != socket.AF_INET]
    return ipv4 + rest


def open_websocket_socket(url, timeout=DEFAULT_CONNECT_TIMEOUT, prefer_ipv4=False):
    """Connect a TCP (and, for wss, TLS) socket to the first reachable address.

    Args:
        url: the ws:// or wss:// URL the WebSocket will be opened against. Its
            hostname is used for TLS SNI and certificate verification, so the
            certificate is still validated against the real name even when the
            connection is made to a specific resolved address.
        timeout: seconds allowed per address. Each candidate gets its own
            budget, so one dead address costs at most this much.
        prefer_ipv4: try IPv4 addresses before IPv6 ones.

    Returns:
        socket.socket: a connected socket, TLS-wrapped when the URL is wss.

    Raises:
        OSError: no resolved address accepted the connection. The message
            names every address tried and why each one failed.
    """
    host, port, secure = _split_ws_url(url)
    infos = _ordered_addresses(host, port, prefer_ipv4)
    if not infos:
        raise OSError(f"no addresses resolved for {host}:{port}")

    failures = []
    for family, socktype, proto, _canonname, sockaddr in infos:
        raw = socket.socket(family, socktype, proto)
        raw.settimeout(timeout)
        try:
            raw.connect(sockaddr)
            if secure:
                sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            else:
                sock = raw
        except OSError as e:
            failures.append(f"{sockaddr[0]}: {e}")
            try:
                raw.close()
            except OSError:
                pass
            continue

        # Hand the socket over in blocking mode. websocket-client's own
        # resolution path leaves the socket with no timeout (its default
        # getdefaulttimeout() is None), and a read timeout left in place here
        # would abort the stream every `timeout` seconds of a quiet market.
        sock.settimeout(None)
        logger.debug(f"WebSocket transport to {host}:{port} via {sockaddr[0]}")
        return sock

    raise OSError(
        f"could not reach {host}:{port} on any of {len(infos)} resolved "
        f"address(es): " + "; ".join(failures)
    )
