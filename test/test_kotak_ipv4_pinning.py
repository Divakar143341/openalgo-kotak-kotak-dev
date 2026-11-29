"""Regression tests for the Kotak IPv4 egress pin and the error-reason passthrough.

Why the pin exists
------------------
Kotak Neo validates the caller's IP against the IP the API session was created
from, on Place / Modify / Cancel only
(broker-api-docs/kotak-api-docs/03-static-ip-whitelisting.md:41-63). This host
is dual-stack and prefers IPv6, while the whitelisted address is IPv4
117.218.236.45 - so without a pinned client the same machine reaches Kotak from
two different public addresses and every order is refused with stCode 100008
(non-whitelisted IP) or 1037 (session IP mismatch).

The pin is a permanent part of the adapter, not a one-off runtime workaround, so
these tests lock it in: a future refactor that drops it fails here instead of in
production at 09:15.

Why the error-reason test exists
--------------------------------
A Kotak rejection carries its reason in `emsg`/`errMsg`, but OpenAlgo's order
services read `message`. Passing the raw reply through made every rejection read
"Failed to place order", which is how a real stCode 1041 ("LTP not available ...
try placing a limit order") became invisible.

Run: .venv/Scripts/python.exe -m pytest test/test_kotak_ipv4_pinning.py -q
"""

import inspect
import json

import pytest

from broker.kotak.api import auth_api, order_api
from utils import httpx_client

AUTH = "trade-token:::trade-sid:::https://example.invalid:::access-token"


# ---------------------------------------------------------------------------
# The pinned client itself
# ---------------------------------------------------------------------------


def test_ipv4_client_binds_the_ipv4_wildcard():
    """local_address="0.0.0.0" binds an AF_INET socket, which is what forces
    the resolver to hand back an IPv4 address instead of preferring IPv6."""
    client = httpx_client.get_httpx_client_ipv4()
    pool = getattr(client._transport, "_pool", None)
    assert pool is not None, "IPv4 client must carry its own transport/pool"
    assert pool._local_address == "0.0.0.0"


def test_shared_client_stays_dual_stack():
    """The pin is scoped to the Kotak adapter; every other broker keeps the
    shared dual-stack client."""
    client = httpx_client.get_httpx_client()
    pool = getattr(client._transport, "_pool", None)
    assert pool is not None
    assert pool._local_address is None


def test_pinned_and_shared_clients_are_distinct_singletons():
    pinned = httpx_client.get_httpx_client_ipv4()
    shared = httpx_client.get_httpx_client()
    assert pinned is not shared
    assert httpx_client.get_httpx_client_ipv4() is pinned
    assert httpx_client.get_httpx_client() is shared


# ---------------------------------------------------------------------------
# Every session-bound Kotak call must use it
# ---------------------------------------------------------------------------

PINNED_CALLERS = [
    (auth_api, "authenticate_broker"),
    (order_api, "get_api_response"),
    (order_api, "place_order_api"),
    (order_api, "modify_order"),
    (order_api, "cancel_order"),
]


@pytest.mark.parametrize("module,func_name", PINNED_CALLERS)
def test_session_bound_kotak_call_uses_the_pinned_client(module, func_name):
    """Login creates the session; place/modify/cancel are the IP-validated
    endpoints. All of them must leave over the same IPv4 address."""
    source = inspect.getsource(getattr(module, func_name))
    assert "get_httpx_client_ipv4()" in source, (
        f"{module.__name__}.{func_name} no longer uses the IPv4-pinned client; "
        "Kotak will reject its orders with stCode 100008/1037"
    )


# ---------------------------------------------------------------------------
# The broker's real reason must reach the caller
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text


class _FakeClient:
    """Stands in for the pinned httpx client so no network call is made."""

    def __init__(self, response):
        self._response = response
        self.calls = []

    def post(self, url, headers=None, content=None):
        self.calls.append((url, headers, content))
        return self._response


def test_error_reply_carries_both_spellings():
    reply = order_api._error_reply("boom")
    assert reply["stat"] == "Not_Ok"
    assert reply["emsg"] == "boom"
    assert reply["message"] == "boom"


@pytest.mark.parametrize(
    "raw",
    [
        {"stat": "Not_Ok", "emsg": "Insufficient balance.", "stCode": 1004},
        {"stat": "Not_Ok", "errMsg": "unauthorized", "stCode": 100008},
        {"stat": "Not_Ok", "desc": "data not found", "stCode": 5203},
    ],
)
def test_with_message_fills_message_from_any_spelling(raw):
    normalised = order_api._with_message(raw)
    assert normalised["message"] == order_api._error_message(raw)
    # The raw broker shape is preserved, not mutated.
    assert "message" not in raw


def test_with_message_leaves_a_success_reply_alone():
    ok = {"stat": "Ok", "nOrdNo": "261129000002815", "stCode": 200}
    assert order_api._with_message(ok) is ok
    assert "message" not in ok


def test_place_order_rejection_carries_the_broker_reason(monkeypatch):
    """The defect this guards: a real Kotak rejection reached the caller as the
    generic "Failed to place order" because the reason lives in `emsg`."""
    rejection = {
        "stat": "Not_Ok",
        "emsg": "Market order rejected: Last Traded Price (LTP) not available "
        "for this instrument. Please try placing a limit order",
        "stCode": 1041,
    }
    fake = _FakeClient(_FakeResponse(403, json.dumps(rejection)))
    monkeypatch.setattr(order_api, "get_httpx_client_ipv4", lambda: fake)
    monkeypatch.setattr(order_api, "get_token", lambda symbol, exchange: "3045")
    monkeypatch.setattr(
        order_api, "transform_data", lambda data, token: {"ts": "NHPC", "pt": "MKT"}
    )
    monkeypatch.setattr(order_api, "apply_rate_limit", lambda: None)

    res, response_data, orderid = order_api.place_order_api(
        {
            "symbol": "NHPC",
            "exchange": "NSE",
            "action": "BUY",
            "quantity": "1",
            "pricetype": "MARKET",
            "product": "MIS",
            "price": "0",
            "trigger_price": "0",
        },
        AUTH,
    )

    assert fake.calls, "place_order_api must send through the pinned client"
    assert res.status == 403
    assert orderid is None
    assert response_data["stat"] == "Not_Ok"
    assert response_data["emsg"] == rejection["emsg"]
    assert response_data["message"] == rejection["emsg"]
