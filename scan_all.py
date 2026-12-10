"""
scan_all.py – 코스피·코스닥 전종목 터틀 진입 수치 스캔 (야간)

매일 밤 21시(KST)에 돌아 전종목의 20일 고가 대비 위치를 ATR 배수로
환산해 CSV로 남긴다. 스트림릿과 장중 감시 스크립트가 이 CSV를 읽는다.

★ 이 스크립트는 임계값으로 종목을 걸러내지 않는다.
  "0.5×ATR 이내" 같은 판정은 app.py와 intraday_watch.py에서 하고,
  여기서는 gap_atr / dist_atr 원본 수치를 전종목분 그대로 저장한다.
  나중에 기준을 바꿔도 과거 스냅샷을 다시 해석할 수 있어야 하기 때문이다.

시세 캐시(data/ohlcv_cache.parquet)는 screener.py(16:30)가 갱신한다.
여기서는 읽기만 하고, 기준일이 비어 있을 때(= 스크리너 실패)만 그
하루치를 보충한다. 평상시 KRX OHLCV 호출은 0회다.

노션·카톡·메일에 쓰지 않는다.

로컬 실행:
    python scan_all.py
    python scan_all.py --end 2026-07-31
"""

from __future__ import annotations

import logging
import os
import sys
import time
from datetime import date
from pathlib import Path
from typing import Optional

import pandas as pd

import core
import screener
from screener import KrxUnavailable

logger = logging.getLogger(__name__)

# ── 설정 ────────────────────────────────────────────────────

DATA_DIR = screener.DATA_DIR
LATEST_PATH = DATA_DIR / "scan_latest.csv"

# ATR20은 TR 20개가, 직전 20일 고가는 당일을 뺀 20일이 필요하다.
# 둘 다 종가 21행이 최소치다 (= 상장 20거래일 미만이면 제외).
MIN_ROWS = core.HIGH_PERIOD + 1

# 기록(= 감시) 하한. 자동매수 기준(core.BUY_MIN_TRADING_VALUE, 5억)보다
# 낮게 잡아 3~5억 구간의 돌파도 워치리스트·관찰 알림·돌파 추적에 남긴다.
# 이 구간 종목은 kis_client.select_buy_candidates의 유동성 게이트에서
# 매수만 제외된다 - 감시 대상과 자동매수 허용 대상을 분리한 것이다.
WATCH_MIN_TRADING_VALUE = 300_000_000    # 20일 평균 거래대금 3억
TRADING_VALUE_DAYS = 20
# 최근 거래대금 활성도: 최근 VALUE_RECENT_DAYS일 평균(value_avg_5)과,
# 그중 일 거래대금이 20일 평균을 넘은 날 수(vol_active_days).
VALUE_RECENT_DAYS = 5

# 캐시 보충은 예외 경로다. 오래 끌지 않고 포기한 뒤 그날은 건너뛴다.
BACKFILL_BUDGET_SEC = 10 * 60

SCAN_COLUMNS = [
    "scan_date", "ticker", "name", "market", "sector", "close",
    "atr20", "atr_pct", "high20", "high20_next", "low10",
    "gap", "gap_atr", "dist_to_break", "dist_atr", "vol_mult",
    "unit_shares", "value_avg_20", "value_avg_5", "vol_active_days", "status",
]

# 나중에 추가된 칼럼. 이전에 저장된 CSV(scan_latest·일별 스냅샷)에는 없으므로
# load_scan()이 NaN으로 채워 읽는다 - 쓰는 쪽은 결측을 "모름"으로 다룬다.
LATE_COLUMNS = ("value_avg_5", "vol_active_days")

STATUS_BREAKOUT = "돌파"
STATUS_NEAR = "임박"


def archive_path(day: str) -> Path:
    """일별 스냅샷 경로.

    gzip으로 저장한다. 원본 CSV는 하루 250KB라 1년이면 60MB가 되지만,
    압축하면 30KB 남짓이라 지우지 않고 계속 쌓아둘 수 있다. '임박했던
    종목이 실제로 돌파했는가'를 나중에 되짚으려면 이 스냅샷이 유일한
    근거다. pandas는 확장자를 보고 알아서 풀어 읽는다.
    """
    return DATA_DIR / f"scan_{day}.csv.gz"


# ── 시세 확보 ───────────────────────────────────────────────

def ensure_history(days: list[str], *, refresh_day: Optional[str] = None) -> tuple[pd.DataFrame, str]:
    """캐시를 읽고, 기준일이 비어 있으면 그 하루만 보충한다.

    screener.py가 16:30에 이미 당일 종가까지 채워두므로 보통은 그대로
    쓴다. 캐시에 없는 날, 또는 명시적으로 재조회하는 날만 일괄 조회한다.

    Returns:
        (거래일이 days 안에 드는 시세, 실제 기준일)

    Raises:
        KrxUnavailable: 캐시가 비었고 보충도 실패했을 때
    """
    cache = screener.load_cache()
    if refresh_day is not None:
        if refresh_day not in days:
            raise KrxUnavailable(f"재조회 날짜 {refresh_day}가 스캔 거래일 범위에 없습니다.")
        fresh = screener.fetch_day(refresh_day)
        if (fresh.empty or not fresh["날짜"].eq(refresh_day).all()
                or not fresh["종가"].gt(0).any()):
            raise KrxUnavailable(f"{refresh_day} 재조회 시세가 비어 있거나 유효하지 않습니다.")
        # 재조회에서 빠진 종목의 장중 값도 남기지 않는다.
        cache = screener._merge(cache[cache["날짜"] != refresh_day], [fresh])
    have = set(cache["날짜"]) if not cache.empty else set()
    todo = [d for d in days if d not in have]

    chunks: list[pd.DataFrame] = []
    if todo:
        deadline = time.monotonic() + BACKFILL_BUDGET_SEC
        logger.info(
            "캐시에 없는 거래일 %d일 – 보충합니다 (스크리너 실패 추정)",
            len(todo),
        )
        for i, day in enumerate(todo, start=1):
            if time.monotonic() > deadline:
                logger.warning("보충 시간 초과 – %d/%d일에서 멈춥니다",
                               i - 1, len(todo))
                break
            try:
                chunks.append(screener.fetch_day(day))
            except KrxUnavailable as e:
                logger.warning("전종목 시세 %s 조회 실패: %s", day, e)
                break
            screener._sleep()

    if chunks:
        cache = screener._merge(cache, chunks)
    if chunks or refresh_day is not None:
        screener.save_cache(cache)

    if cache.empty:
        raise KrxUnavailable(
            "시세 캐시가 비어 있고 보충도 실패했습니다. "
            "screener.py를 먼저 돌려 data/ohlcv_cache.parquet을 만드세요."
        )

    hist = cache[cache["날짜"].isin(days)]
    available = sorted(hist["날짜"].unique()) if not hist.empty else []
    if not available:
        raise KrxUnavailable("요청 구간에 시세가 한 건도 없습니다.")
    return hist, available[-1]


# ── 종목별 계산 ─────────────────────────────────────────────

def scan_row(
    ticker: str,
    hist: pd.DataFrame,
    name: str,
    market: str,
    sector: str,
    capital: float,
    scan_day: str,
) -> Optional[dict]:
    """한 종목의 원본 수치. 계산이 불가능하면 None.

    계산은 전부 core.py 함수로 한다 (Wilder 20일 ATR·직전 20일 고가·
    직전 10일 저가·1유닛 주수). 여기서 식을 다시 쓰지 않는다.
    """
    if len(hist) < MIN_ROWS:
        return None

    # 거래정지일은 시가·고가·저가가 0으로, 종가만 직전 값으로 남는다.
    # 그대로 TR을 내면 max(|0 - 전일종가|) = 전일종가가 되어 ATR이
    # 주가만큼 부풀고, 고가·저가도 0에 눌린다. 실제로 25일 정지 후
    # 재개된 종목이 ATR 8,516(주가 10,550원)으로 잡혀 dist_atr 0.03의
    # '임박 1위'가 됐다.
    #
    # 최근 구간(20일 고가를 재는 그 구간)에 정지일이 섞였으면 정지일을
    # 빼도 재개 갭이 TR로 남고, Wilder는 그걸 계속 물고 간다. ATR이
    # 실제 변동성이 아니게 되므로 추정하지 않고 종목을 뺀다.
    if (hist.tail(MIN_ROWS)["거래량"] <= 0).any():
        logger.debug("[%s] 최근 %d일에 거래정지 – 제외", ticker, MIN_ROWS)
        return None

    # 더 오래된 정지일은 빼고 계산한다. 남은 갭 TR은 Wilder 감쇠로 묻힌다.
    hist = hist[hist["거래량"] > 0]
    if len(hist) < MIN_ROWS:
        return None

    try:
        atr = core.round_atr(core.calc_atr(hist))
        sig = core.trend_signals(hist)
    except ValueError as e:
        logger.debug("[%s] 계산 불가: %s", ticker, e)
        return None

    # ATR이 0으로 반올림되면(저가·저변동주) ATR 배수 자체가 성립하지 않는다.
    # 추정하지 않고 뺀다 — core가 atr<=0에서 주수를 비우는 것과 같은 태도다.
    if atr <= 0:
        return None

    close = sig.current_price
    # 스캔 당일 종가의 돌파 여부(화면·status 판정용)는 당일을 뺀 20일 고가로
    # 본다 - 그래야 당일 자기 자신의 고가로 자신을 못 넘는 오류가 안 생긴다
    # (trend_signals의 원래 취지). 하지만 이 값을 "다음 거래일" 장중 감시
    # 기준선으로 그대로 재사용하면, 스캔 당일 하루치 고가가 통째로 빠진
    # 기준선이 하루 밀린 채 남는다 - 당일 크게 오른 종목일수록 실제보다
    # 낮은 선으로 판정돼 가짜 돌파를 더 사게 된다. 다음 거래일 감시용은
    # 당일 포함 20일 고가(high_20)를 별도로 저장한다.
    high20 = sig.high_20_prev
    high20_next = sig.high_20
    gap = close - high20

    window = hist.tail(TRADING_VALUE_DAYS)
    daily_value = window["종가"] * window["거래량"]
    value_avg = float(daily_value.mean())
    # 최근 며칠의 거래대금이 20일 평균보다 살아 있는가 - 20일 평균이
    # 매수 기준(5억)에 못 미치는 관찰 종목을 볼 때 참고하는 값이다.
    recent_value = daily_value.tail(VALUE_RECENT_DAYS)
    value_avg_5 = float(recent_value.mean())
    vol_active_days = int((recent_value > value_avg).sum())

    # 거래량배수 – 오늘의 돌파(screener.py)와 같은 core.calc_vol_mult()를
    # 쓴다. 데이터가 모자라 못 내면 None (표에서는 빈 값으로 둔다).
    vol_mult = core.calc_vol_mult(hist)

    return {
        "scan_date": scan_day,
        "ticker": ticker,
        "name": name,
        "market": market,
        "sector": sector,
        "close": round(close),
        "atr20": atr,
        "atr_pct": round(core.calc_atr_pct(atr, close), 2),
        "high20": round(high20),
        "high20_next": round(high20_next),
        "low10": round(sig.low_10_prev),
        "gap": round(gap),
        "gap_atr": round(gap / atr, 3),
        "dist_to_break": round(-gap),
        "dist_atr": round(-gap / atr, 3),
        "vol_mult": round(vol_mult, 2) if vol_mult is not None else None,
        "unit_shares": core.calc_position(atr, capital).unit_shares,
        "value_avg_20": round(value_avg),
        "value_avg_5": round(value_avg_5),
        "vol_active_days": vol_active_days,
        "status": STATUS_BREAKOUT if sig.breakout else STATUS_NEAR,
    }


def scan(
    end: Optional[date] = None,
    capital: float = core.DEFAULT_CAPITAL,
    *,
    refresh_day: Optional[date] = None,
) -> tuple[pd.DataFrame, str]:
    """전종목 스캔. 저장은 하지 않는다.

    Returns:
        (전종목 수치 DataFrame, 기준일 YYYYMMDD)
    """
    started = time.monotonic()
    end = screener.confirmed_scan_end(end)

    warning = screener.check_krx_auth()
    if warning:
        logger.warning("%s", warning)

    days = screener.trading_days(end, screener.SCAN_DAYS)
    hist_all, scan_day = (ensure_history(days) if refresh_day is None else
                         ensure_history(days, refresh_day=refresh_day.strftime("%Y%m%d")))
    if scan_day != days[-1]:
        raise KrxUnavailable(f"기준일 {days[-1]} 시세가 없습니다 (최근 확보: {scan_day}).")
    logger.info("스캔 기준일 %s · 확보 거래일 %d일", scan_day, len(days))

    meta = screener.load_meta(scan_day)
    for note in meta.notes:
        logger.warning("%s", note)

    # 1차: 시장·관리종목·우선주·스팩 (screener와 같은 규칙)
    pf_meta = screener.prefilter_meta(meta)
    logger.info("1차 필터(메타): %d종목 → %d종목 (%s)",
                pf_meta.total, len(pf_meta.tickers),
                ", ".join(f"{k} {v}" for k, v in pf_meta.dropped.items() if v))

    # 2차: 거래정지·상장일수·유동성. 스크리너보다 문턱이 낮다 —
    # 여기서는 돌파 후보를 고르는 게 아니라 판까지 전부 기록하는 게 목적이다.
    # 하한은 감시 기준(3억)이다. 자동매수 기준(5억)은 kis_client가 따로 본다.
    pf = screener.prefilter_liquidity(
        hist_all, pf_meta.tickers, days,
        min_value=WATCH_MIN_TRADING_VALUE,
        min_days=MIN_ROWS,
    )
    logger.info("2차 필터(유동성): %d종목 → %d종목 (%s)",
                pf.total, len(pf.tickers),
                ", ".join(f"{k} {v}" for k, v in pf.dropped.items()))

    target = hist_all[hist_all["티커"].isin(pf.tickers)].sort_values(
        ["티커", "날짜"]
    )
    groups = dict(tuple(target.groupby("티커")))

    # 오늘의 돌파(screener.py)가 이미 만들어 캐싱해둔 업종 맵을 그대로 쓴다.
    # 여기서 다시 지수 구성종목을 조회하지 않는다.
    sectors = screener.load_sector_map(scan_day)

    rows: list[dict] = []
    skipped = 0
    for ticker in pf.tickers:
        group = groups.get(ticker)
        if group is None or group.empty:
            skipped += 1
            continue
        info = meta.frame.loc[ticker] if ticker in meta.frame.index else None
        row = scan_row(
            ticker,
            group,
            name=str(info["종목명"]) if info is not None else ticker,
            market=str(info["시장"]) if info is not None else "",
            sector=sectors.get(ticker, "미분류"),
            capital=capital,
            scan_day=scan_day,
        )
        if row is None:
            skipped += 1
            continue
        rows.append(row)

    if not rows:
        raise KrxUnavailable("계산에 성공한 종목이 없습니다.")

    frame = pd.DataFrame(rows, columns=SCAN_COLUMNS)
    frame = frame.sort_values("dist_atr").reset_index(drop=True)

    breakouts = int((frame["status"] == STATUS_BREAKOUT).sum())
    logger.info(
        "스캔 완료: %d종목 (돌파 %d · 임박 %d · 계산불가 %d) · %.0f초",
        len(frame), breakouts, len(frame) - breakouts, skipped,
        time.monotonic() - started,
    )
    return frame, scan_day


# ── 저장 ────────────────────────────────────────────────────

def save_scan(frame: pd.DataFrame, day: str) -> tuple[Path, Path]:
    """일별 스냅샷(gz)과 스트림릿용 고정 경로에 각각 쓴다."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    archive = archive_path(day)
    frame.to_csv(archive, index=False, encoding="utf-8-sig",
                 compression="gzip")
    # 고정 경로는 매일 덮어쓰므로 쌓이지 않는다. 압축하지 않아야
    # 스트림릿·장중 스크립트가 확장자 분기 없이 그대로 읽는다.
    frame.to_csv(LATEST_PATH, index=False, encoding="utf-8-sig")
    logger.info("저장: %s (%.0fKB) · %s",
                archive.name, archive.stat().st_size / 1024, LATEST_PATH.name)
    return archive, LATEST_PATH


def load_scan() -> Optional[pd.DataFrame]:
    """scan_latest.csv. 없으면 None. (스트림릿·장중 스크립트 공용)

    LATE_COLUMNS가 없는 구버전 파일도 그대로 읽는다 - 빠진 칼럼은 NaN.
    """
    if not LATEST_PATH.exists():
        return None
    frame = pd.read_csv(LATEST_PATH, dtype={"ticker": str, "scan_date": str})
    frame["ticker"] = frame["ticker"].str.zfill(6)
    for col in LATE_COLUMNS:
        if col not in frame.columns:
            frame[col] = float("nan")
    return frame


def main() -> int:
    import argparse

    screener.setup_logging()
    logger.setLevel(logging.INFO)

    parser = argparse.ArgumentParser(description="KOSPI·KOSDAQ 전종목 스캔")
    parser.add_argument("--end", default=None,
                        help="기준일 YYYY-MM-DD (기본: 확정 일봉 기준)")
    parser.add_argument("--refresh-day", default=None,
                        help="기존 캐시를 확정 시세로 다시 받을 거래일 YYYY-MM-DD")
    parser.add_argument("--capital", type=float, default=None,
                        help="총자본 (기본 TOTAL_CAPITAL 환경변수 또는 1천만원)")
    args = parser.parse_args()

    capital = args.capital
    if capital is None:
        capital = float(os.environ.get("TOTAL_CAPITAL") or core.DEFAULT_CAPITAL)

    try:
        frame, scan_day = scan(
            end=date.fromisoformat(args.end) if args.end else None,
            capital=capital,
            refresh_day=date.fromisoformat(args.refresh_day) if args.refresh_day else None,
        )
    except KrxUnavailable as e:
        # 직전 scan_latest.csv를 그대로 둔다 – 덮어쓰지 않는다.
        # 장중 스크립트가 빈 파일을 읽고 워치리스트를 잃는 것보다 낫다.
        logger.error("스캔 중단: %s", e)
        return 1

    save_scan(frame, scan_day)
    return 0


if __name__ == "__main__":
    sys.exit(main())
