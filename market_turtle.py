"""모의 자동매수 전용 시장 필터. 당일 장중 지수와 종목 매도에는 관여하지 않는다."""

from datetime import date, datetime, timedelta
from functools import lru_cache
import logging
import math

import index_state
import screener

logger = logging.getLogger(__name__)
# 시즌 시작 전부터 고정된 출발점에서 재생한다. 이동 창을 쓰면 마지막 돌파가
# 창 밖으로 밀려났다는 이유만으로, 10일 저가 이탈 없이도 OFF가 될 수 있다.
REPLAY_START = date(2025, 11, 1)
MARKETS = {"코스피": "KOSPI", "KOSPI": "KOSPI", "코스닥": "KOSDAQ",
           "KOSDAQ": "KOSDAQ", "KOSDAQ GLOBAL": "KOSDAQ"}


def decide(frame, sessions):
    """이미 마감된 거래일을 순서대로 재생한다. 확인된 ON 신호가 없으면 보류."""
    if len(sessions) < 21 or tuple(frame["날짜"]) != tuple(sessions):
        raise ValueError("지수 일봉과 거래일 달력이 일치하지 않음")
    highs, lows = [], []
    allowed, signal = False, "확인된 20일 고가 돌파 없음"
    for day, high, low, close in frame[["날짜", "고가", "저가", "종가"]].itertuples(index=False, name=None):
        if not all(math.isfinite(v) for v in (high, low, close)) or not 0 < low <= close <= high:
            raise ValueError(f"{day} 지수 가격 오류")
        if len(highs) >= 20 and close > max(highs[-20:]):
            allowed, signal = True, f"{day} 종가 20일 고가 돌파"
        elif len(lows) >= 10 and close < min(lows[-10:]):
            allowed, signal = False, f"{day} 종가 10일 저가 이탈"
        highs.append(high)
        lows.append(low)
    return allowed, f"{sessions[-1]} 마감 기준 · {signal}"


@lru_cache(maxsize=2)
def _sessions(today):
    days = screener.trading_days(today - timedelta(days=1), (today - REPLAY_START).days + 1)
    calendar = tuple(datetime.strptime(d, "%Y%m%d").date() for d in days)
    if not calendar or calendar[0] > REPLAY_START or tuple(sorted(set(calendar))) != calendar:
        raise ValueError("직전 거래일 달력 확인 실패")
    sessions = tuple(d for d in calendar if d >= REPLAY_START)
    if len(sessions) < 21 or sessions[-1] >= today:
        raise ValueError("확정된 거래일 부족")
    return sessions


@lru_cache(maxsize=4)
def _market_decision(market: str, today: date):
    # 매 감시 실행은 별도 프로세스. 같은 회차 신규·추가매수는 같은 판정을 쓴다.
    try:
        sessions = _sessions(today)
        frame = index_state.fetch_index_ohlcv(market, sessions[0].strftime("%Y%m%d"), today)
        allowed, reason = decide(frame, sessions)
        logger.info("%s 지수 필터: %s (%s)", market, "매수 허용" if allowed else "매수 보류", reason)
        return allowed, f"{market} 지수 필터: {reason}"
    except Exception as exc:
        logger.warning("%s 지수 확인 실패 - 신규·추가매수 보류: %s", market, exc)
        return False, f"{market} 지수 자료 확인 실패"


def buy_permission(market, today: date):
    key = MARKETS.get(str(market).strip().upper())
    return _market_decision(key, today) if key else (False, "종목의 상장시장 확인 실패")
