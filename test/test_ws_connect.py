"""Regression tests for the WebSocket transport address walk.

Why this exists
---------------
``websocket-client`` resolves a host and then walks the addresses, but
``_http._open_socket`` ABORTS on the first address that fails with anything
other than ECONNREFUSED / ENETUNREACH — a connect TIMEOUT lands in that branch.
So a dual-stack host that publishes an unreachable IPv6 address ahead of its
reachable IPv4 ones kills the whole attempt, and the reachable addresses are
never tried.

That is exactly ``sfeed.kotaksecurities.com``: it resolves IPv6-first with
``2001:4c68:201::5`` (unreachable from this host) ahead of two reachable IPv4
addresses. The Kotak market-data feed therefore never connected and no ticks
were ever delivered, while the REST APIs kept working because httpx does walk
every address.

``utils/ws_connect.py#open_websocket_socket`` does the walk itself and hands
``WebSocketApp`` a socket that is already connected, so the library's
first-address abort can no longer decide whether the feed connects.

These tests are hermetic — no network, no real sockets. The stdlib ``socket``
and ``ssl`` modules are replaced with stubs in the ``ws_connect`` module
namespace only, so nothing else in the process is affected.

Run: .venv/Scripts/python.exe -m pytest test/test_ws_connect.py -q
"""

import socket
import threading
import types

import pytest

from utils import ws_connect

# Import the websocket_proxy package BEFORE the kotak streaming package: its
# __init__ imports every broker adapter, so importing the kotak adapter first
# hits the circular path (kotak_adapter -> websocket_proxy.base_adapter ->
# websocket_proxy.__init__ -> kotak_adapter) mid-initialization.
import websocket_proxy  # noqa: F401

URL = "wss://sfeed.example.invalid/apifeed"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeSocket:
    """Records connect/close and fails for the addresses told to fail."""

    def __init__(self, family, socktype, proto, fail_for, calls):
        self.family = family
        self.socktype = socktype
        self.proto = proto
        self._fail_for = fail_for
        self._calls = calls
        self.closed = False
        self.timeout = "unset"

    def settimeout(self, value):
        self.timeout = value

    def connect(self, sockaddr):
        self._calls.append(sockaddr[0])
        if sockaddr[0] in self._fail_for:
            raise TimeoutError(f"timed out connecting to {sockaddr[0]}")

    def close(self):
        self.closed = True


class _FakeTLSContext:
    def __init__(self, calls):
        self._calls = calls
        self.server_hostname = None

    def wrap_socket(self, sock, server_hostname=None):
        self.server_hostname = server_hostname
        self._calls.append(f"tls:{server_hostname}")
        return sock


def _install(monkeypatch, addresses, fail_for=(), secure=True):
    """Point ws_connect at a fixed address list and fake sockets.

    The stubs replace the ``socket`` / ``ssl`` references inside the
    ``ws_connect`` module only. Patching attributes on the real stdlib modules
    would leak into every other importer in the process (ssl's own socket
    handling included), which is not what these tests are about.
    """
    calls = []
    context = _FakeTLSContext(calls)

    def fake_getaddrinfo(host, port, proto=None):
        return [
            (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))
            for family, ip in addresses
        ]

    def fake_socket(family, socktype, proto):
        return _FakeSocket(family, socktype, proto, set(fail_for), calls)

    socket_stub = types.SimpleNamespace(
        AF_INET=socket.AF_INET,
        AF_INET6=socket.AF_INET6,
        SOCK_STREAM=socket.SOCK_STREAM,
        IPPROTO_TCP=socket.IPPROTO_TCP,
        getaddrinfo=fake_getaddrinfo,
        socket=fake_socket,
    )
    ssl_stub = types.SimpleNamespace(create_default_context=lambda: context)

    monkeypatch.setattr(ws_connect, "socket", socket_stub)
    monkeypatch.setattr(ws_connect, "ssl", ssl_stub)
    return calls, context


# ---------------------------------------------------------------------------
# The defect itself
# ---------------------------------------------------------------------------


def test_unreachable_first_address_does_not_abort_the_walk(monkeypatch):
    """The exact production shape: a dead IPv6 address ahead of live IPv4 ones.

    Before the fix the library raised on the first address and the feed never
    connected. The walk must skip it and reach a working address.
    """
    calls, _ = _install(
        monkeypatch,
        [
            (socket.AF_INET6, "2001:4c68:201::5"),
            (socket.AF_INET6, "2403:0:22b::5"),
            (socket.AF_INET, "121.240.153.54"),
            (socket.AF_INET, "141.137.232.13"),
        ],
        fail_for={"2001:4c68:201::5"},
    )

    sock = ws_connect.open_websocket_socket(URL)

    assert sock is not None
    assert calls[0] == "2001:4c68:201::5", "the dead address is tried first"
    assert "2403:0:22b::5" in calls, "the walk continued past the dead address"


def test_every_address_failing_raises_with_all_of_them_named(monkeypatch):
    """A genuine outage must be one clear error, not a silent None."""
    addresses = [
        (socket.AF_INET6, "2001:4c68:201::5"),
        (socket.AF_INET, "121.240.153.54"),
    ]
    _install(monkeypatch, addresses, fail_for={ip for _, ip in addresses})

    with pytest.raises(OSError) as excinfo:
        ws_connect.open_websocket_socket(URL)

    message = str(excinfo.value)
    for _, ip in addresses:
        assert ip in message, f"{ip} must be named in the failure"


def test_tls_validates_against_the_hostname_not_the_address(monkeypatch):
    """Connecting to a resolved IP must still verify the real certificate."""
    _, context = _install(
        monkeypatch, [(socket.AF_INET, "121.240.153.54")], secure=True
    )

    ws_connect.open_websocket_socket(URL)

    assert context.server_hostname == "sfeed.example.invalid"


def test_socket_is_handed_over_blocking(monkeypatch):
    """A read timeout left in place would abort the stream on a quiet market."""
    _install(monkeypatch, [(socket.AF_INET, "121.240.153.54")], secure=False)

    sock = ws_connect.open_websocket_socket(URL, timeout=7.0)

    assert sock.timeout is None


def test_prefer_ipv4_reorders_without_dropping_ipv6(monkeypatch):
    """The pin is a preference, not a filter: IPv6 stays as a fallback."""
    calls, _ = _install(
        monkeypatch,
        [
            (socket.AF_INET6, "2001:4c68:201::5"),
            (socket.AF_INET, "121.240.153.54"),
        ],
        fail_for={"121.240.153.54"},
        secure=False,
    )

    ws_connect.open_websocket_socket(URL, prefer_ipv4=True)

    assert calls[0] == "121.240.153.54", "IPv4 is tried first"
    assert calls[1] == "2001:4c68:201::5", "IPv6 is still tried afterwards"


def test_plain_ws_url_skips_tls(monkeypatch):
    calls, _ = _install(
        monkeypatch, [(socket.AF_INET, "127.0.0.1")], secure=False
    )

    ws_connect.open_websocket_socket("ws://127.0.0.1:8765")

    assert not any(str(c).startswith("tls:") for c in calls)


def test_non_websocket_url_is_rejected(monkeypatch):
    _install(monkeypatch, [(socket.AF_INET, "127.0.0.1")], secure=False)

    with pytest.raises(ValueError):
        ws_connect.open_websocket_socket("https://example.invalid")


# ---------------------------------------------------------------------------
# The SFeed client must actually use it
# ---------------------------------------------------------------------------


def test_sfeed_connect_hands_a_preconnected_socket_to_websocket_app(monkeypatch):
    """Guards the wiring: the helper is useless if connect() ignores it."""
    from broker.kotak.streaming import sfeed_websocket

    sentinel = object()
    captured = {}
    ran = threading.Event()

    monkeypatch.setattr(
        sfeed_websocket, "open_websocket_socket", lambda url, **kw: sentinel
    )

    class _FakeApp:
        def __init__(self, url, **kwargs):
            captured["url"] = url
            captured["socket"] = kwargs.get("socket")

        def run_forever(self, **kwargs):
            ran.set()

    monkeypatch.setattr(sfeed_websocket.websocket, "WebSocketApp", _FakeApp)

    client = sfeed_websocket.KotakSFeedWebSocket(
        {"sid": "sid", "auth_token": "tok"}, ws_url=URL, ucc="UCC"
    )
    client.connect()
    assert ran.wait(5), "connect() must run the socket loop"

    assert captured["socket"] is sentinel, (
        "KotakSFeedWebSocket.connect must pass the pre-connected socket to "
        "WebSocketApp; without it websocket-client resolves the host itself and "
        "aborts on the unreachable IPv6 address"
    )
    assert captured["url"] == URL
