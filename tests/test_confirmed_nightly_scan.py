"""A delayed scan must use the latest eligible daily bar."""
from datetime import date, datetime, timezone

import pandas as pd
import pytest

import scan_all
import screener


def freeze_time(monkeypatch, stamp):
    now = datetime.fromisoformat(stamp)
    original = screener.confirmed_scan_end
    monkeypatch.setattr(screener, "confirmed_scan_end", lambda end: original(end, now=now))


@pytest.mark.parametrize("module", [scan_all, screener])
def test_delayed_scan_uses_prior_session(monkeypatch, module):
    freeze_time(monkeypatch, "2026-12-08T01:49:00+00:00")
    monkeypatch.setattr(screener, "check_krx_auth", lambda: None)

    def calendar(end, count):
        assert end == date(2026, 12, 7)
        # Stop after verifying the bound supplied by the actual scan entry point.
        raise screener.KrxUnavailable("calendar stub")

    monkeypatch.setattr(screener, "trading_days", calendar)
    with pytest.raises(screener.KrxUnavailable, match="calendar stub"):
        module.scan()


@pytest.mark.parametrize("module", [scan_all, screener])
def test_explicit_unfinished_date_is_rejected_before_krx(monkeypatch, module):
    freeze_time(monkeypatch, "2026-12-08T10:49:00+09:00")
    monkeypatch.setattr(screener, "check_krx_auth", lambda: pytest.fail("KRX called"))
    with pytest.raises(screener.KrxUnavailable, match="미확정 기준일"):
        module.scan(end=date(2026, 12, 8))


@pytest.mark.parametrize(
    "hour, minute, expected",
    [(6, 59, date(2026, 12, 7)), (7, 0, date(2026, 12, 8))],
)
def test_close_cutoff_in_korea(hour, minute, expected):
    now = datetime(2026, 12, 8, hour, minute, tzinfo=timezone.utc)
    assert screener.confirmed_scan_end(now=now) == expected


def test_delayed_monday_scan_resolves_weekend_to_friday(monkeypatch):
    freeze_time(monkeypatch, "2026-12-07T10:49:00+09:00")
    monkeypatch.setattr(screener, "check_krx_auth", lambda: None)
    monkeypatch.setattr(screener, "_call", lambda desc, func: func())

    def ohlcv(start, end, ticker):
        assert end == "20261206"
        return pd.DataFrame({"종가": [100, 101]}, index=pd.to_datetime(["2026-12-03", "2026-12-04"]))

    def ensure(days):
        assert days[-1] == "20261204"
        raise screener.KrxUnavailable("history stub")

    monkeypatch.setattr(screener.krx, "get_market_ohlcv", ohlcv)
    monkeypatch.setattr(scan_all, "ensure_history", ensure)
    with pytest.raises(screener.KrxUnavailable, match="history stub"):
        scan_all.scan()


def test_missing_latest_day_keeps_saved_results(monkeypatch):
    freeze_time(monkeypatch, "2026-12-08T10:49:00+09:00")
    monkeypatch.setattr("sys.argv", ["scan_all.py", "--capital", "10000000"])
    monkeypatch.setattr(screener, "check_krx_auth", lambda: None)
    monkeypatch.setattr(screener, "trading_days", lambda end, n: ["20261204", "20261207"])
    cache = pd.DataFrame([["20261204", "001000", 100, 102, 98, 101, 2000]],
                         columns=["날짜", "티커", "시가", "고가", "저가", "종가", "거래량"])
    monkeypatch.setattr(screener, "load_cache", lambda: cache)
    monkeypatch.setattr(screener, "fetch_day", lambda day: pd.DataFrame(columns=screener.CACHE_COLUMNS))
    monkeypatch.setattr(screener, "_sleep", lambda: None)
    monkeypatch.setattr(screener, "save_cache", lambda cache: None)
    monkeypatch.setattr(scan_all, "save_scan", lambda *args: pytest.fail("old scan published"))
    assert scan_all.main() == 1


def test_refresh_replaces_whole_day_only(monkeypatch):
    old = pd.DataFrame({
        "날짜": ["20261207", "20261208", "20261208"],
        "티커": ["001000", "001000", "002000"],
        "종가": [100, 108, 300],
    })
    fresh = pd.DataFrame({"날짜": ["20261208"], "티커": ["001000"], "종가": [110]})
    saved = []
    monkeypatch.setattr(screener, "load_cache", lambda: old)
    monkeypatch.setattr(screener, "fetch_day", lambda day: fresh)
    monkeypatch.setattr(screener, "save_cache", saved.append)
    hist, day = scan_all.ensure_history(["20261207", "20261208"], refresh_day="20261208")
    assert day == "20261208"
    assert len(saved) == 1
    assert hist[["티커", "종가"]].values.tolist() == [["001000", 100], ["001000", 110]]


def test_empty_refresh_keeps_cache(monkeypatch):
    monkeypatch.setattr(screener, "load_cache", lambda: pd.DataFrame({"날짜": ["20261208"]}))
    monkeypatch.setattr(screener, "fetch_day", lambda day: pd.DataFrame())
    monkeypatch.setattr(screener, "save_cache", lambda *args: pytest.fail("cache changed"))
    with pytest.raises(screener.KrxUnavailable, match="재조회 시세가 비어"):
        scan_all.ensure_history(["20261208"], refresh_day="20261208")
