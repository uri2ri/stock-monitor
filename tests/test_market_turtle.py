from datetime import timedelta
from unittest.mock import Mock

import pandas as pd
import pytest

import kis_client as k
import market_turtle as gate


def bars(closes):
    days = pd.bdate_range("2025-01-02", periods=len(closes)).date
    return pd.DataFrame({"날짜": days, "고가": [c + 1 for c in closes],
                         "저가": [c - 1 for c in closes], "종가": closes})


@pytest.mark.parametrize("tail, allowed", [
    ([101], False), ([102], True), ([102, 100], True), ([102, 99], True),
    ([102, 98], False), ([102, 98, 102], False), ([102, 98, 104], True),
    # 10일 전까지의 저가만 사용 (20일 저가였다면 차단되지 않음).
    ([102] + [101] * 10 + [99.5], False),
])
def test_channels_and_retained_state(tail, allowed):
    df = bars([100] * 20 + tail)
    assert gate.decide(df, tuple(df["날짜"]))[0] is allowed


def test_live_filters_independent_cached_and_fail_closed(monkeypatch):
    gate._market_decision.cache_clear()
    gate._sessions.cache_clear()
    df = bars([100] * 24 + [105])
    monkeypatch.setattr(gate, "REPLAY_START", df["날짜"].iloc[0])
    prev = df["날짜"].iloc[-1]
    today = prev + timedelta(days=1)
    monkeypatch.setattr(gate.screener, "trading_days",
                        lambda end, count: [d.strftime("%Y%m%d") for d in df["날짜"]])
    def fetch(market, start, cutoff):
        assert cutoff == today and start == df["날짜"].iloc[0].strftime("%Y%m%d")
        return df if market == "KOSPI" else df.iloc[:-1]
    lookup = Mock(side_effect=fetch)
    monkeypatch.setattr(gate.index_state, "fetch_index_ohlcv", lookup)
    assert gate.buy_permission("KOSPI", today)[0]
    assert gate.buy_permission("코스피", today)[0]
    assert not gate.buy_permission("KOSDAQ GLOBAL", today)[0]
    assert not gate.buy_permission(None, today)[0]
    assert lookup.call_count == 2
    gate._market_decision.cache_clear()
    gate._sessions.cache_clear()


def test_bad_price_or_missing_session():
    df = bars([100] * 25)
    days = tuple(df["날짜"])
    with pytest.raises(ValueError):
        gate.decide(df.drop(index=5), days)
    df.loc[7, "종가"] = float("nan")
    with pytest.raises(ValueError):
        gate.decide(df, days)


def test_buy_filter_precedes_position_sizing(monkeypatch):
    for name in ("_auto_trade_configured", "_within_trading_hours", "_is_trading_day"):
        monkeypatch.setattr(k, name, lambda: True)
    monkeypatch.setattr(k, "_auto_trade_paused", lambda: False)
    monkeypatch.setattr(k, "warn_pending_orders_at_startup", lambda: None)
    monkeypatch.setattr(k, "get_access_token", lambda: "dummy")
    monkeypatch.setattr(gate, "buy_permission", lambda m, d: (m == "KOSPI", "test"))
    rejected, select = Mock(), Mock(return_value=[])
    monkeypatch.setattr(k, "_track_no_entry", rejected)
    monkeypatch.setattr(k, "select_buy_candidates", select)
    a, b = {"ticker": "A", "market": "KOSDAQ"}, {"ticker": "B", "market": "KOSPI"}
    k.run_auto_trade([a, b])
    select.assert_called_once_with("dummy", [b])
    rejected.assert_called_once_with(a, "test")
