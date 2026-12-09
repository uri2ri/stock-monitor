"""KIS cash-order payload and one-shot transmission with HTTP stubbed."""
from unittest.mock import Mock

import pytest
import requests

import kis_client
from helpers import block_external_http, scrub_credential_env


@pytest.fixture
def order_http(monkeypatch):
    scrub_credential_env(monkeypatch)
    block_external_http(monkeypatch)
    monkeypatch.setenv("KIS_APP_KEY", "test-key")
    monkeypatch.setenv("KIS_APP_SECRET", "test-secret")
    monkeypatch.setenv("KIS_ACCOUNT", "12345678-01")
    monkeypatch.setattr(kis_client, "ACCOUNT_TYPE", "모의")
    monkeypatch.setattr(kis_client, "BASE_URL", kis_client.PAPER_BASE_URL)
    return []


def test_paper_buy_works_without_hashkey_service(monkeypatch, order_http):
    payload = {"rt_cd": "0", "output": {"ODNO": "0000000123"}}

    def post(url, *, headers, json, timeout):
        order_http.append(url)
        if url.endswith("/uapi/hashkey"):
            raise requests.HTTPError("500: hashing unavailable")
        assert headers["authorization"] == "Bearer test-token"
        assert headers["tr_id"] == "VTTC0802U"
        assert "hashkey" not in headers
        assert json == {
            "CANO": "12345678", "ACNT_PRDT_CD": "01", "PDNO": "043150",
            "ORD_DVSN": "01", "ORD_QTY": "96", "ORD_UNPR": "0",
        }
        return Mock(**{"json.return_value": payload})

    monkeypatch.setattr(kis_client.requests, "post", post)
    assert kis_client._send_market_buy("test-token", "043150", 96) == payload
    assert order_http == [kis_client.PAPER_BASE_URL + "/uapi/domestic-stock/v1/trading/order-cash"]


def test_order_timeout_is_recorded_as_unknown_without_resend(monkeypatch, order_http):
    def post(url, **kwargs):
        order_http.append(url)
        raise requests.ReadTimeout("response timed out")

    monkeypatch.setattr(kis_client.requests, "post", post)
    monkeypatch.setattr(kis_client, "_check_order_allowed", lambda *a: None)
    monkeypatch.setattr(kis_client, "_create_pending_record", lambda **kw: "test-page")
    monkeypatch.setattr(kis_client, "_notify_failure", Mock())
    update = Mock()
    monkeypatch.setattr(kis_client, "_update_order_record", update)

    result = kis_client.place_market_buy_order("test-token", "043150", 96)
    assert result["status"] == "error"
    assert order_http == [kis_client.PAPER_BASE_URL + "/uapi/domestic-stock/v1/trading/order-cash"]
    update.assert_called_once_with("test-page", status="실패", reason="response timed out")


@pytest.mark.parametrize("side", ["sell", "other-host-buy"])
def test_hashkey_still_required_outside_paper_buy(monkeypatch, order_http, side):
    if side == "other-host-buy":
        monkeypatch.setattr(kis_client, "BASE_URL", "https://unused.invalid")

    def post(url, *, headers, json, timeout):
        order_http.append(url)
        if url.endswith("/uapi/hashkey"):
            return Mock(**{"json.return_value": {"HASH": "test-hash"}})
        assert headers["hashkey"] == "test-hash"
        return Mock(**{"json.return_value": {"rt_cd": "0"}})

    monkeypatch.setattr(kis_client.requests, "post", post)
    send = kis_client._send_market_sell if side == "sell" else kis_client._send_market_buy
    assert send("test-token", "043150", 96)["rt_cd"] == "0"
    assert order_http == [
        kis_client.BASE_URL + "/uapi/hashkey",
        kis_client.BASE_URL + "/uapi/domestic-stock/v1/trading/order-cash",
    ]
