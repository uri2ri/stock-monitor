"""
kis_client.py - 한국투자증권(KIS) Open API 연동

1단계: 접근토큰 발급 -> 현재가 조회.
2단계: 모의투자 시장가 매수 주문 1건 전송 -> 주문번호 확인 -> 체결 여부 조회.
3단계: 자금 게이트 - 후보를 실제로 주문 넣기 전에 "이 계좌 규모로 감당되는가"를
       거른다. 신호 판정(20일 고가·갭·손절선)은 core.py 소관이라 여기서는
       core.calc_position()·core.MAX_UNITS* 상수만 가져다 쓰고 다시 만들지 않는다.
매도: 터틀 청산(손절선 이탈·추세청산)을 run_auto_sell()이 실주문으로 잇는다.
판정 자체는 core.evaluate_holding()과 아침 배치가 이미 하고 있어 여기서 다시
만들지 않는다. 중복 매도는 노션 장부가 아니라 증권사 잔고(주문가능수량)로 막는다.

같은 날 같은 종목 중복 주문 방지, 일일 주문 건수 상한은 노션 "자동주문 기록" DB를
조회해서 판단한다 (NOTION_ORDERS_DB_ID). GitHub Actions는 실행마다 컨테이너가 새로
뜨고 사라져 로컬 파일이나 메모리 카운터로는 실행 간 상태를 남길 수 없다.

fail-closed: 이 조회가 실패하면(네트워크·인증 만료 등) "0건"으로 간주하고 진행하지
않는다. 상태를 모르는 채로 주문하는 것보다 안 사는 게 낫다 - 조회 실패는 그 자체로
주문 중단 사유이고 카톡으로 알린다.

접근토큰은 노션(NOTION_TOKEN_CACHE_DB_ID)에 만료시각과 함께 캐싱한다 - KIS
공식 권장 방식대로 만기 도래 전까지는 재사용하고, 안전여유 안으로 들어오면
재발급한다(get_access_token 참고). 발급 실패·거부는 조용히 넘어가지 않고
카톡으로 알린다.

로컬 테스트: python kis_client.py
필요한 .env 값: KIS_APP_KEY, KIS_APP_SECRET, KIS_ACCOUNT, NOTION_TOKEN,
NOTION_ORDERS_DB_ID, NOTION_DB_ID (모의투자). 하나라도 없으면 자동매수·매도를
통째로 건너뛴다 - AUTO_TRADE_ENV 참고. NOTION_TOKEN_CACHE_DB_ID는 이 목록에
없다 - 없어도 캐싱만 건너뛰고(매 실행 새로 발급) 거래는 그대로 진행된다.
"""

from __future__ import annotations

import logging
import math
import os
import time
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import requests

import breakout_tracker
import core
import kakao
import market_turtle
import notion_repo

# .env 지원 (로컬 테스트용, 없으면 무시)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logger = logging.getLogger(__name__)

# 모의투자 서버
PAPER_BASE_URL = "https://openapivts.koreainvestment.com:29443"
BASE_URL = PAPER_BASE_URL

# 모의투자 주식 현금 매수 주문 TR ID
ORDER_BUY_TR_ID = "VTTC0802U"
# 모의투자 주식 현금 매도 주문 TR ID
ORDER_SELL_TR_ID = "VTTC0801U"
# 모의투자 주식 일별 주문체결 조회 TR ID
INQUIRE_CCLD_TR_ID = "VTTC0081R"
# 모의투자 주식 잔고조회 TR ID
INQUIRE_BALANCE_TR_ID = "VTTC8434R"

KST = ZoneInfo("Asia/Seoul")

# 자동매매에 필요한 환경변수. 하나라도 없으면 이 실행 환경은 자동매매용이
# 아니라고 보고 매수·매도를 통째로 건너뛴다.
#
# intraday_watch.py는 두 워크플로가 공유한다: auto-trade.yml(자동매매,
# 자격증명 있음)과 intraday.yml(돌파 알림 전용, 자격증명 없음). 후자에서
# 노션·KIS 조회가 실패하는 건 정상이므로 장애로 다루면 안 된다 - 실패로
# 보고 카톡을 보내면 10분마다 경고가 쏟아진다(경고 억제 판단조차 노션을
# 타서 같이 죽으므로 억제도 안 걸린다). 설정 안 됨은 장애가 아니라 구성이다.
AUTO_TRADE_ENV = (
    "KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ACCOUNT",
    "NOTION_TOKEN", "NOTION_ORDERS_DB_ID", "NOTION_DB_ID",
)


def _auto_trade_configured() -> bool:
    """이 실행 환경에 자동매매 자격증명이 갖춰져 있는가. 없으면 조용히 건너뛴다."""
    missing = [k for k in AUTO_TRADE_ENV if not os.environ.get(k)]
    if missing:
        logger.info("자동매매 환경변수 미설정 (%s) - 자동매수·자동매도를 건너뜁니다",
                    ", ".join(missing))
        return False
    return True


ACCOUNT_TYPE = "모의"  # 이 파일은 모의투자 전용 - 노션 기록의 계좌구분은 항상 이 값
# 하루 상한은 신규 진입과 추가매수를 따로 센다. 한 예산에 섞으면 추가매수가
# 신규 진입 여력을 먹어 그날 새 돌파를 못 잡는다(반대도 마찬가지).
# 모의투자 기준이며 실전 전환 시 다시 판단할 것.
#
# 신규 진입: 첫 배선 확인 동안 1건으로 낮춰뒀다가 매수·매도 배관이 모두
# 실주문으로 확인된 뒤 3건으로 올렸다.
#
# 2026-09-10 운영 점검(PR #2 병합 전)으로 0으로 내려 신규 진입만 보류.
# 이 값은 select_buy_candidates()의 신규(ORDER_NEW) 전용 예산이라
# MAX_PYRAMID_ORDERS_PER_DAY(추가매수)·run_auto_sell(청산)에는 영향이
# 없다. 재개 시 3으로 되돌릴 것 - 사람이 점검 결과를 보고 별도 결정.
# 2026-10-06 재개 - 체결조회 TR 교체(PR #11)·연속조회(PR #12) 완료 후
MAX_ORDERS_PER_DAY = 3
# 추가매수 전체: 종목 4·상관군 6·전체 12유닛 캡이 총 노출을 이미 묶으므로,
# 이 값은 "하루에 얼마나 빨리 키울 수 있나"만 제한한다.
MAX_PYRAMID_ORDERS_PER_DAY = 4
# 같은 종목 하루 추가매수 횟수. 3회면 1유닛에서 4유닛(만유닛)까지 하루 만에
# 시장가로 다 채워진다 - 그날 스파이크가 되돌리면 꼭대기에서 만유닛이 된다.
# 2회로 묶으면 하루 최대 3유닛까지만 가고 4번째는 다음 날로 넘어간다.
MAX_PYRAMID_ADDS_PER_STOCK = 2
WARNING_SUPPRESS_WINDOW_SECONDS = 3600  # 같은 사유의 시스템 경고는 이 간격 안엔 한 번만

# ── 시간 게이트 ─────────────────────────────────────────────
# 이 범위 밖이면 토큰 발급조차 하지 않고 자동매수 경로 전체를 건너뛴다.
# 상수 하나만 바꾸면 백테스트로 09:10 vs 10:00 등을 비교할 수 있다.
#
# 휴장일(주말·공휴일)은 이 시:분 범위만으로는 안 걸러진다 - 토요일도
# 09:10~15:20 안에 들어오기 때문이다. cron-job.org가 요일과 무관하게
# workflow_dispatch를 계속 쏴서(2026-08-22 토요일 확인), 휴장일에도
# 이 범위를 통과해 KIS 토큰 발급을 시도하다 서버가 응답하지 않아
# 타임아웃 경고가 반복됐다. _is_trading_day()가 별도로 막는다
# (아래 3개 진입 함수 전부에 적용).
TRADE_START_TIME = "09:10"
TRADE_END_TIME = "15:20"

# ── 자금 게이트 설정 ────────────────────────────────────────
MAX_STOCK_PRICE = 150_000   # 주가 상한 - 1주 반올림 오차 방지용
MAX_UNIT_RATIO = 0.20       # 1유닛 매수금액이 계좌평가액의 이 비율을 넘으면 제외
# 주문 직전 최신가 재검증(select_buy_candidates 8번 게이트)의 현금 여력
# 확인에만 쓰는 보수적 비용률 - backtest.py의 COST_RATE(수수료+세금 근사)와
# 같은 값이다. 매수는 세금이 없어 실제보다 다소 높게 잡히지만(안전한
# 방향의 오차), 별도 매수/매도 요율을 새로 조사해 들이기보다 기존
# 백테스트 가정을 그대로 재사용한다. 다른 기존 현금 게이트(위 6번)는
# 이 비용률을 적용하지 않은 채 그대로 둔다 - 이번 수정 범위는 새로
# 추가하는 최종 재검증 하나로 한정한다.
ORDER_COST_RATE = 0.0025


def _is_valid_price(value) -> bool:
    """KIS 최신 시세 재조회 결과가 신뢰할 수 있는 가격인가.

    None·비숫자·NaN·inf·0 이하는 전부 무효로 본다. 이 값이 무효면 판정
    시점(네이버) 가격으로 되돌아가 주문을 진행하지 않는다(fail-closed) -
    이 재검증 자체가 "그 사이 가격이 움직였는가"를 확인하는 마지막
    안전장치라, 조회가 실패했다고 검증을 건너뛰면 안전장치가 없는 것과
    같다. 같은 조회 안의 시장경보 필드(investment-warning) 판정은 이와
    별개 정책(조회 실패 시 fail-open, 아래 예외 처리부에서 그대로 유지)
    이다 - 두 검증을 하나의 실패 정책으로 묶지 않는다.
    """
    if value is None:
        return False
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v > 0
# ACCOUNT_SIZE는 상수로 두지 않는다. 계좌 평가액은 그때그때 달라지므로
# get_account_balance()로 매번 KIS 잔고조회 API에서 실시간으로 가져온다.


# 토큰 발급 재시도. KIS 모의투자 서버는 간헐적으로 응답이 늦어 read timeout이
# 난다. 토큰은 매수·매도 양쪽의 단일 관문이라 여기서 죽으면 그 회차는 손절
# 감시까지 통째로 건너뛴다 - 10분을 그냥 버리느니 짧게 한 번 더 시도한다.
#
# 네트워크 계층 오류(타임아웃·연결 끊김)에만 재시도한다. 4xx/5xx 응답은
# 다시 걸어도 같은 답이 오고(인증 오류·이용 제한 등) KIS는 잦은 재발급 자체를
# 제한하므로, 서버가 "대답을 한" 경우엔 재시도하지 않는다.
TOKEN_TIMEOUT_SECONDS = 20
TOKEN_RETRIES = 1
TOKEN_RETRY_WAIT_SECONDS = 2


# ── 조회(읽기) 재시도 ───────────────────────────────────────
#
# 현재가 조회(inquire-price)와 잔고조회(inquire-balance)에만 쓴다. 이 둘은
# 판정에 꼭 필요한 입력인데, 실패하면 호출부가 전부 "이번 회차 건너뜀"으로
# 빠진다 - 2026-09-15 실측으로 09:23·09:33·09:43 현재가 조회 HTTP 500,
# 13:23·15:03 잔고조회 10초 시간초과가 났고 그 회차의 매도 판정(13:23은
# 추가매수까지)이 통째로 생략됐다. 워크플로 자체는 성공으로 끝나서 겉으로는
# 드러나지도 않는다. 서버가 일시적으로 흔들린 것이므로 짧게 한두 번 더
# 물어보면 대개 같은 회차 안에서 복구된다.
#
# 재시도 대상은 "서버가 판단을 돌려주지 못한" 실패로 한정한다:
#   - 연결 오류·읽기 시간초과 (requests.ConnectionError/Timeout)
#   - 일시적 5xx (500/502/503/504)
# 다음은 다시 걸어도 같은 답이 오므로 재시도하지 않는다:
#   - 인증·권한·잘못된 요청 등 4xx. 429(유량 초과)도 여기 포함한다 -
#     KIS는 유량 제한을 건 호출을 곧바로 다시 받아주지 않고, 재시도가
#     오히려 제한을 키운다. 토큰 발급이 4xx를 재시도하지 않는 기존 정책
#     (위 TOKEN_* 주석)과 같은 판단이다.
#   - HTTP 200 안의 KIS 오류/불완전 응답(rt_cd != '0', stck_prpr 없음,
#     연속조회 필요). 의미가 확인되지 않은 코드를 일시 장애로 넘겨짚지
#     않는다 - 기존 검증에 그대로 맡겨 판정을 보류시킨다.
#   - 501·505처럼 "이 요청은 원래 안 된다"는 뜻의 5xx.
READ_RETRIES = 2                        # 최초 호출 포함 최대 3회
READ_RETRY_WAITS = (1.0, 2.0)           # 재시도 직전 점증 대기(초)
READ_RETRY_STATUS = frozenset({500, 502, 503, 504})

# 프로세스 전체(자동매도 + 추가매수 + 신규매수가 한 실행을 공유한다)에서
# 재시도에 더 쓸 수 있는 총 시간. 여러 종목이 동시에 흔들리면 종목마다
# 재시도가 쌓여 워크플로 제한(intraday/auto-trade 모두 8분)을 잡아먹는다.
# 남은 예산은 재시도 묶음을 시작할 때뿐 아니라 매 대기 직전과 대기 뒤
# 다음 호출 직전에도 다시 확인한다 - 예산이 재시도 도중 소진되면 거기서
# 멈추고 마지막 조회 오류를 그대로 올려 기존 보류 경로로 넘긴다.
#
# 이 예산은 "재시도를 얼마나 더 할지"를 억제하는 근사 상한이지, 실행
# 시간의 엄밀한 상한이 아니다. requests의 timeout=10은 연결·읽기 각
# 단계에서 "무응답으로 기다리는" 한도일 뿐 한 요청의 총 소요를 10초로
# 묶어주지 않는다(서버가 응답을 조금씩 흘려보내면 그만큼 길어진다).
# 진행 중인 호출도 중간에 끊지 않으므로, 초과분은 "마지막으로 시작한
# 호출 하나" 만큼 남는다 - 정확한 추가 소요 상한을 보장하지는 않는다.
# 워크플로 쪽 8분 제한이 최종 안전장치다.
READ_RETRY_TOTAL_BUDGET_SECONDS = 60.0
_read_retry_spent = 0.0


def _reset_read_retry_budget() -> None:
    """재시도 예산을 초기화한다 (프로세스 시작 상태로)."""
    global _read_retry_spent
    _read_retry_spent = 0.0


def _read_retry_budget_left(started: Optional[float]) -> float:
    """재시도에 더 쓸 수 있는 남은 시간(초).

    _read_retry_spent는 재시도 묶음이 끝날 때 한 번에 더해지므로, 진행
    중인 묶음(started)의 경과 시간을 여기서 같이 빼야 "재시도 도중"의
    소진을 알아챌 수 있다.
    """
    spent = _read_retry_spent
    if started is not None:
        spent += time.monotonic() - started
    return READ_RETRY_TOTAL_BUDGET_SECONDS - spent


def _is_retryable_read_error(e: Exception) -> bool:
    """이 조회 실패가 "다시 물어보면 달라질 수 있는" 종류인가."""
    if isinstance(e, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(e, requests.HTTPError):
        resp = getattr(e, "response", None)
        status = getattr(resp, "status_code", None)
        return status in READ_RETRY_STATUS
    return False


def _read_with_retry(label: str, call):
    """조회 call()을 일시적 실패에 한해 제한된 횟수만큼 다시 시도한다.

    call()은 네트워크 호출까지만 담당한다 - 응답 내용 검증(rt_cd, 필수
    필드 등)은 호출부가 이 함수 밖에서 해야 재시도 대상이 아닌 오류가
    잘못 반복되지 않는다.

    끝까지 실패하면 마지막 예외를 그대로 올린다 - 호출부의 기존 예외
    처리(판정 보류)가 그대로 동작한다. 빈 값·대체값으로 바꾸지 않는다.
    전역 재시도 예산이 도중에 소진된 경우도 마찬가지로 마지막 조회
    오류를 그대로 올려 같은 보류 경로로 넘긴다.
    """
    global _read_retry_spent
    started = None
    try:
        for attempt in range(READ_RETRIES + 1):
            try:
                result = call()
                if attempt:
                    logger.info("%s 재시도 %d회째 성공", label, attempt)
                return result
            except Exception as e:          # noqa: BLE001
                if attempt >= READ_RETRIES or not _is_retryable_read_error(e):
                    if attempt:
                        logger.warning("%s 재시도 %d회 후에도 실패 (%s)",
                                       label, attempt, type(e).__name__)
                    raise
                # 대기 직전: 예산이 남아 있어야 다음 시도를 시작한다.
                if _read_retry_budget_left(started) <= 0:
                    logger.warning(
                        "%s 실패 - 재시도 예산 소진으로 보류 (%d회 시도, %s)",
                        label, attempt + 1, type(e).__name__)
                    raise
                if started is None:
                    started = time.monotonic()
                wait = READ_RETRY_WAITS[min(attempt, len(READ_RETRY_WAITS) - 1)]
                logger.warning("%s 일시 실패 (%s) - %.1f초 뒤 재시도 (%d/%d)",
                               label, type(e).__name__, wait,
                               attempt + 1, READ_RETRIES)
                time.sleep(wait)
                # 대기 뒤 호출 직전: 대기·직전 호출로 예산이 넘어갔으면
                # 여기서 멈추고 마지막 조회 오류를 그대로 올린다.
                if _read_retry_budget_left(started) <= 0:
                    logger.warning(
                        "%s 실패 - 대기 중 재시도 예산 소진으로 보류 (%d회 시도, %s)",
                        label, attempt + 1, type(e).__name__)
                    raise
    finally:
        if started is not None:
            _read_retry_spent += time.monotonic() - started


# 이 프로세스 실행 동안만 유효한 토큰 캐시. GitHub Actions는 실행마다 새
# 컨테이너라 다음 실행으로 새지 않는다 - 실행 간 영속 캐싱은 아래 노션
# 캐시(NOTION_TOKEN_CACHE_DB_ID)가 맡고, 이건 그것과 별개로 한 실행
# 안에서의 중복 네트워크 호출만 막는다.
#
# 왜 필요한가: intraday_watch.py가 같은 주기 안에서 run_auto_sell()과
# run_auto_trade()를 각각 부르는데, 둘 다 독립적으로 get_access_token()을
# 호출한다. KIS는 짧은 간격의 재발급을 레이트리밋(403)하고 이건 타임아웃이
# 아니라서 재시도 대상도 아니라 그대로 실패한다 - 먼저 실행되는 쪽이 이미
# 성공한 토큰이 있는데도 나중 쪽이 새로 받으려다 걸려서 그 회차를 통째로
# 놓친다(2026-08-19 13:03 "토큰 발급 실패"가 이 충돌로 추정된다).
_cached_token: Optional[str] = None
_cached_token_error: Optional[Exception] = None

# 노션 캐시 재사용 안전여유. 만료시각까지 이 값 미만으로 남으면(만료
# 임박) 재사용하지 않고 새로 발급한다 - KIS 공식 권장 방식("접근토큰
# 만기일을 저장하고 있다가 만기 도래 전에 갱신") 그대로다. 재발급
# 자체는 무제한이라 여유를 넉넉히 둬도 손해가 없다.
TOKEN_SAFETY_MARGIN = timedelta(hours=1)


def _parse_token_expiry(data: dict) -> datetime:
    """KIS 토큰 발급 응답에서 만료시각(KST)을 구한다.

    공식 응답 필드 access_token_token_expired("YYYY-MM-DD HH:MM:SS", KST
    naive)를 우선 쓴다. 없거나 파싱에 실패하면 expires_in(초)으로 지금부터
    계산하고, 그것도 없으면 문서상 유효기간(24시간)으로 폴백한다 - 순서를
    이렇게 둔 이유는 실제보다 짧게 잡는 실수는 재발급 한 번 더 하는 것으로
    끝나지만, 길게 잡으면 이미 만료된 토큰을 계속 쓰게 되기 때문이다.
    """
    raw = data.get("access_token_token_expired")
    if raw:
        try:
            return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        except ValueError:
            logger.warning("access_token_token_expired 파싱 실패: %r", raw)

    expires_in = data.get("expires_in")
    if expires_in:
        try:
            return datetime.now(KST) + timedelta(seconds=int(expires_in))
        except (TypeError, ValueError):
            logger.warning("expires_in 파싱 실패: %r", expires_in)

    return datetime.now(KST) + timedelta(hours=24)


def get_access_token() -> str:
    """모의투자 접근토큰을 발급받는다. 토큰 값은 반환만 하고 출력하지 않는다.

    재사용을 3단계로 시도한다:
    1) 이 프로세스 안에서 이미 받은 토큰(_cached_token) - 위 설명 참고.
    2) 노션 캐시(NOTION_TOKEN_CACHE_DB_ID) - GitHub Actions는 실행마다
       컨테이너가 새로 뜨므로 1)은 실행 간에는 안 남는다. KIS 접근토큰은
       발급 후 24시간 유효한데 지금까지는 실행마다 무조건 새로 발급받아서,
       짧은 간격에 몰리면 KIS가 거부했다(9일간 10건 "토큰 발급 실패",
       대부분 장중). KIS 공식 권장 방식대로 만료시각을 저장해두고
       TOKEN_SAFETY_MARGIN 이상 남았으면 그대로 재사용한다.
    3) 위 둘 다 없거나 만료 임박이면 KIS에 새로 발급 요청 - 기존 로직
       그대로(타임아웃 재시도, 실패 시 카톡 알림).

    노션 캐시 조회·저장은 각각 실패해도 무시한다(fail-open): 조회 실패는
    캐싱 없이 매번 새로 발급하는 예전 방식으로 자연스럽게 폴백하고, 저장
    실패는 그냥 무시하고 진행한다(발급 자체는 이미 성공했다). 이 캐싱
    기능 때문에 거래가 막히면 안 된다.

    실패를 프로세스 캐시(_cached_token_error)에 담는 것도 의도적이다:
    첫 시도가 레이트리밋으로 실패했다면 같은 실행 안에서 곧바로 다시
    시도해도 같은 응답이 온다.

    KIS는 잦은 재발급 시 이용 제한이 걸릴 수 있는데, 발급 실패·거부를
    조용히 넘어가지 않고 카톡으로 알린 뒤 예외를 올린다 (실행당 1회만).

    타임아웃은 짧게 한 번 재시도한다 (TOKEN_RETRIES). 알림은 재시도까지
    모두 실패했을 때만 보낸다 - 한 번 늦었다가 곧바로 성공한 건 사람이
    알 필요가 없다.
    """
    global _cached_token, _cached_token_error

    if _cached_token is not None:
        return _cached_token
    if _cached_token_error is not None:
        raise _cached_token_error

    try:
        cached = notion_repo.get_cached_token()
    except Exception as e:                  # noqa: BLE001
        logger.warning("노션 토큰 캐시 조회 실패 - 캐싱 없이 새로 발급합니다: %s", e)
        cached = None

    if cached is not None:
        cached_value, expires_at = cached
        if datetime.now(KST) < expires_at - TOKEN_SAFETY_MARGIN:
            logger.info("KIS 접근토큰 캐시 재사용 (만료 %s)", expires_at.isoformat())
            _cached_token = cached_value
            return cached_value
        logger.info("KIS 접근토큰 캐시 만료 임박(%s) - 재발급합니다",
                    expires_at.isoformat())

    app_key = os.environ["KIS_APP_KEY"]
    app_secret = os.environ["KIS_APP_SECRET"]

    last_error: Optional[Exception] = None
    for attempt in range(TOKEN_RETRIES + 1):
        try:
            resp = requests.post(
                f"{BASE_URL}/oauth2/tokenP",
                json={
                    "grant_type": "client_credentials",
                    "appkey": app_key,
                    "appsecret": app_secret,
                },
                timeout=TOKEN_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
            data = resp.json()
            token = data.get("access_token")
            if not token:
                raise RuntimeError("토큰 발급 응답에 access_token이 없습니다.")
            if attempt:
                logger.info("KIS 접근토큰 발급 성공 (재시도 %d회째)", attempt)
            _cached_token = token

            expires_at = _parse_token_expiry(data)
            try:
                notion_repo.save_cached_token(token, expires_at)
            except Exception as e:          # noqa: BLE001
                logger.warning(
                    "노션 토큰 캐시 저장 실패 - 다음 실행에서 다시 발급됩니다: %s", e)

            return token
        except (requests.Timeout, requests.ConnectionError) as e:
            # 서버가 대답을 못 준 경우만 재시도 대상이다.
            last_error = e
            if attempt < TOKEN_RETRIES:
                logger.warning("KIS 접근토큰 발급 지연 (%s) - %d초 뒤 재시도",
                               e, TOKEN_RETRY_WAIT_SECONDS)
                time.sleep(TOKEN_RETRY_WAIT_SECONDS)
                continue
            break
        except Exception as e:              # noqa: BLE001
            last_error = e
            break

    logger.error("KIS 접근토큰 발급 실패: %s", last_error)
    _notify_warning_throttled(
        WARN_TOKEN_FAILED, f"[KIS] ⚠ 접근토큰 발급 실패 - {last_error}")
    _cached_token_error = last_error
    raise last_error


# 시장경보(mrkt_warn_cls_code) 정상 코드. 이 값이 아니면 투자경고·투자위험
# 등 어떤 형태로든 경보가 걸린 상태다 - 등급을 구분하지 않고 전부 제외한다.
MARKET_WARN_NORMAL = "00"


def _fetch_price_quote(access_token: str, stock_code: str) -> dict:
    """주식현재가시세(inquire-price) 원본 응답의 output을 그대로 돌려준다.

    get_current_price()·get_price_quote()가 같은 호출을 공유한다 - 현재가와
    시장경보 상태(mrkt_warn_cls_code)가 이 응답 한 번에 같이 온다.
    """
    app_key = os.environ["KIS_APP_KEY"]
    app_secret = os.environ["KIS_APP_SECRET"]

    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {access_token}",
        "appkey": app_key,
        "appsecret": app_secret,
        "tr_id": "FHKST01010100",
    }
    params = {
        "FID_COND_MRKT_DIV_CODE": "J",
        "FID_INPUT_ISCD": stock_code,
    }

    def _call():
        resp = requests.get(
            f"{BASE_URL}/uapi/domestic-stock/v1/quotations/inquire-price",
            headers=headers,
            params=params,
            timeout=10,
        )
        resp.raise_for_status()
        return resp

    # 재시도는 네트워크 호출까지만이다. 아래 응답 검증(stck_prpr 없음 =
    # KIS가 200으로 돌려준 오류)은 다시 걸어도 같으므로 재시도하지 않는다.
    # get_current_price()·get_price_quote()가 모두 이 함수 하나를 지나므로
    # 재시도가 겹쳐 호출 수가 곱해지지 않는다.
    resp = _read_with_retry(f"현재가 조회({stock_code})", _call)
    data = resp.json()

    output = data.get("output", {})
    if not output.get("stck_prpr"):
        raise RuntimeError(f"현재가 조회 실패: {data.get('msg1', '알 수 없는 오류')}")
    return output


def get_current_price(access_token: str, stock_code: str = "005930") -> str:
    """access_token으로 종목 현재가를 조회한다."""
    return _fetch_price_quote(access_token, stock_code)["stck_prpr"]


def get_price_quote(access_token: str, stock_code: str) -> dict:
    """현재가와 시장경보(투자경고 등) 상태를 한 번의 조회로 같이 얻는다.

    투자경고·투자위험 등 시장경보종목은 그 시점 상태만 본다 - 영구 차단이
    아니라 매번 새로 조회해서, 경보가 해제되면 다음 판정부터 자동으로
    다시 정상 후보가 된다.

    반환: {"price": float, "market_warned": Optional[bool]}
        market_warned=True  - mrkt_warn_cls_code가 "00"이 아님 (경보 상태)
        market_warned=False - "00" (정상)
        market_warned=None  - 응답에 이 필드가 없음 (조회 자체는 성공) -
            fail-open으로 필터 미적용과 동일하게 다룬다.

    Raises:
        조회 자체(가격 포함)가 실패하면 그대로 예외를 올린다 - 호출부가
        이미 현재가 조회 실패를 처리하는 fail-open/fail-closed 로직을
        재사용하도록, 여기서 따로 삼키지 않는다.
    """
    output = _fetch_price_quote(access_token, stock_code)
    warn_code = output.get("mrkt_warn_cls_code")
    market_warned = (warn_code != MARKET_WARN_NORMAL) if warn_code else None
    return {"price": float(output["stck_prpr"]), "market_warned": market_warned}


# ── 안전장치 (fail-closed) ──────────────────────────────────
#
# 중복 주문 방지·일일 주문 상한은 노션 "자동주문 기록" DB(NOTION_ORDERS_DB_ID)를
# 조회해서 판단한다. GitHub Actions는 실행마다 컨테이너가 새로 뜨고 사라져
# 로컬 파일·메모리 카운터로는 실행 간 상태가 안 남는다 - 09:00에 3건 주문하고
# 09:10에 또 3건 나가는 사고가 그래서 생긴다.
#
# fail-closed 원칙: 이 조회가 실패하면(네트워크·인증 만료 등) 절대 "0건"으로
# 간주하고 진행하지 않는다. 상태를 모르는 채로 주문하는 것보다 안 사는 게
# 낫다 - 조회 실패는 그 자체로 주문 중단 사유이고 카톡으로 알린다.

def _today() -> date:
    return core.today_kst()


def _trade_start_dt(day: date) -> datetime:
    """오늘(day)의 TRADE_START_TIME 시각(KST, tz-aware)."""
    return datetime.combine(
        day, datetime.strptime(TRADE_START_TIME, "%H:%M").time(), tzinfo=KST,
    )


def _within_trading_hours(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(KST)
    start = datetime.strptime(TRADE_START_TIME, "%H:%M").time()
    end = datetime.strptime(TRADE_END_TIME, "%H:%M").time()
    return start <= now.time() <= end


# 요일 게이트 - 2026-08-22(토) cron-job.org가 시간대만 보고
# workflow_dispatch를 계속 쏴서(자체적으로 요일을 모른다), 토요일
# 내내 KIS 토큰 발급이 타임아웃나며 경고를 반복해 보낸 사고가 있었다.
# _within_trading_hours()는 시:분만 보고 요일은 안 보므로 주말에도
# 통과된다 - 여기서 따로 막는다. 한 프로세스(=한 회차) 안에서
# run_auto_sell·run_auto_pyramid·run_auto_trade가 모두 불릴 수 있어
# 날짜별로 캐싱해 pykrx 조회를 회차당 최대 1번으로 묶는다.
_trading_day_cache: dict[date, bool] = {}


def _is_trading_day(day: Optional[date] = None) -> bool:
    """오늘이 실제 거래일인가 (토·일·공휴일 전부 포함해서 판단).

    core.last_trading_date()가 pykrx 데이터의 마지막 날짜를 그대로
    쓰므로 별도 공휴일 목록을 유지할 필요가 없다. 조회 자체가
    실패하면 True를 돌려준다(fail-open) - 이 판정은 "낼지 말지"가
    아니라 "KIS를 불러볼지 말지"만 정하는 것이라, 모르면 기존처럼
    시도하고 진짜 장애면 아래 KIS 호출이 실패하며 기존 알림 경로로
    알려진다. 반대로 fail-closed(모르면 건너뜀)로 두면 pykrx만 일시
    장애여도 실제 거래일에 하루 종일 자동매매가 조용히 멈추는 새로운
    장애 유형을 만든다.
    """
    day = day or _today()
    if day not in _trading_day_cache:
        last = core.last_trading_date()
        _trading_day_cache[day] = True if last is None else last == day
    return _trading_day_cache[day]


def _notify_failure(message: str) -> None:
    """주문 실패/차단을 기존 카톡 알림 파이프라인으로 통지한다. 매번 보낸다 -
    주문 성공·실패·거부·중복·상한 알림은 억제 대상이 아니다.

    알림 전송 자체가 실패해도(네트워크 등) 주문 흐름을 죽이지 않는다.
    """
    try:
        kakao.send_kakao_message(message)
    except Exception as e:                  # noqa: BLE001
        logger.warning("실패 알림 전송도 실패했습니다 (%s)", e)


# 억제 대상 시스템 경고의 사유 키. 노션 "자동주문 기록" DB에 상태="경고" 행의
# 사유 칸에 그대로 저장되고, 같은 키로 최근 발송 시각을 다시 조회한다.
WARN_ORDER_STATUS_UNKNOWN = "주문 상태 조회 실패"
WARN_TOKEN_FAILED = "토큰 발급 실패"
WARN_NOTION_RECORD_FAILED = "노션 기록 실패"
WARN_LEDGER_RECORD_FAILED = "매매일지 기록 실패"
WARN_NO_SECTOR_MAP = "업종 맵 없음"
WARN_NOTION_CORR_FAILED = "노션 상관군 조회 실패"
WARN_PENDING_ORDERS = "주문중 상태로 남은 행 있음"
WARN_AUTO_TRADE_STATUS_UNKNOWN = "자동매매 제어 상태 조회 실패"
# 반복 거부는 종목마다 별도 사유로 취급한다(종목코드를 키에 포함) - 한
# 종목의 반복 거부 경고가 다른 종목의 같은 경고를 억제해버리면 안 된다.
WARN_REPEATED_REJECTION_PREFIX = "같은 종목 반복 거부"
# 투자경고종목 제외도 같은 이유로 종목별 키를 쓴다 - 보유 중인 종목은
# 10분마다 재평가되므로, 억제 없이 그대로 보내면 경고가 풀릴 때까지
# 같은 카톡이 계속 온다 (그 시점마다 재확인하는 것 자체는 의도한
# 동작이라 - 확인 주기가 아니라 알림 발송만 억제한다).
WARN_MARKET_WARNED_PREFIX = "투자경고종목 제외"
# 야간 스캔(scan_all.py) 기준일이 직전 거래일이 아닐 때 - intraday_watch.py
# 가 신규 진입을 보류하며 이 사유로 억제 경고를 보낸다.
WARN_STALE_SCAN = "야간 스캔 기준일 오래됨"
# 신규매수 후보가 자금·캡 때문에 막힌 경우. 2026-10-06 신규매수 재개 직후
# 회차당 수십 통이 나가 카카오가 429(유량 제한)로 토큰 발급을 거부했다 -
# 거절 알림이 주문 실패·체결 미확인 같은 중요한 알림까지 밀어냈다. 그래서
# 후보별로 보내지 않고 한 통으로 묶어 억제한다. 종목별 상세는 알림이 아니라
# 노션 돌파 추적에 남는다(_track_no_entry).
WARN_NEW_BUY_REJECTED = "신규매수 거절 요약"
# 가용현금이 어떤 후보의 1유닛 금액에도 못 미쳐 이번 회차에 살 수 있는
# 종목이 아예 없는 경우. 후보 루프를 돌기 전에 한 번만 알린다.
WARN_NEW_BUY_NO_CASH = "신규매수 현금 부족(회차 전체)"

# 묶음 알림에서 사유별로 보여줄 종목명 개수. 나머지는 "외 N종목"으로 접는다.
NEW_BUY_REJECT_NAMES_SHOWN = 5

MAX_REJECTIONS_PER_STOCK = 3  # 같은 종목 오늘 거부 누적 이 값 이상이면 재시도 중단


def _repeated_rejection_reason_key(stock_code: str) -> str:
    return f"{WARN_REPEATED_REJECTION_PREFIX} - {stock_code}"


def _market_warned_reason_key(stock_code: str) -> str:
    return f"{WARN_MARKET_WARNED_PREFIX} - {stock_code}"


def _notify_new_buy_rejections(rejections: list[tuple[str, str]],
                               cash_remaining: float) -> None:
    """후보별 거절을 사유별로 묶어 **한 통**으로, 억제해서 보낸다.

    후보마다 _notify_failure를 부르면 회차당 수십 통이 나가고, 그 상태가
    10분마다 반복된다. 종목 하나하나가 왜 막혔는지는 카톡으로 알아야 할
    정보가 아니라 **기록해 두고 나중에 보는** 정보다 - 그래서 상세는
    노션 돌파 추적에 남기고, 카톡에는 "몇 건이 어떤 사유로 막혔나"만 보낸다.

    조회 실패·데이터 이상(기존 보유 확인 실패, ATR 이상, 시세 조회 실패
    등)은 **여기로 오지 않는다** - 그건 시장 상황이 아니라 고장 신호라
    기존의 즉시 알림 경로를 그대로 탄다.
    """
    if not rejections:
        return

    grouped: dict[str, list[str]] = {}
    for category, name in rejections:
        grouped.setdefault(category, []).append(name)

    lines = []
    # 건수 많은 사유부터 - 지금 무엇이 가장 많이 막고 있는지가 먼저 보여야 한다.
    for category, names in sorted(grouped.items(),
                                  key=lambda kv: (-len(kv[1]), kv[0])):
        shown = ", ".join(names[:NEW_BUY_REJECT_NAMES_SHOWN])
        hidden = len(names) - NEW_BUY_REJECT_NAMES_SHOWN
        more = f" 외 {hidden}종목" if hidden > 0 else ""
        lines.append(f"· {category} {len(names)}건: {shown}{more}")

    _notify_warning_throttled(
        WARN_NEW_BUY_REJECTED,
        f"[KIS] 신규매수 거절 {len(rejections)}건 "
        f"(가용현금 {cash_remaining:,.0f}원)\n"
        + "\n".join(lines)
        + "\n종목별 상세는 노션 돌파 추적에 기록됩니다.",
    )


def _notify_warning_throttled(reason_key: str, message: str,
                              window_seconds: Optional[int] = None) -> None:
    """반복되는 시스템 경고(조회/발급/기록 실패류)를 억제해서 보낸다.

    window_seconds를 주면 그 간격으로, 안 주면 기본
    WARNING_SUPPRESS_WINDOW_SECONDS(1시간)로 억제한다 - 하루 한 번이면
    충분한 경고(업종 맵 노후 등)가 매시간 오지 않게 한다.

    같은 reason_key로 그 창 안에 이미
    보냈으면 이번엔 카톡을 건너뛴다 - cron-job.org가 10분마다 불러도 노션/KIS가
    몇 시간 죽어 있으면 같은 경고가 수십 통 오는 걸 막는다. 억제되더라도
    logger.warning은 매번 남긴다 (알림만 줄이고 기록까지 줄이면 안 됨).

    억제 상태는 메모리·로컬파일에 두지 않는다 (컨테이너가 매번 새로 뜨면
    무의미하다) - 노션 "자동주문 기록" DB에 상태="경고" 행으로 남기고 그
    최근 시각을 조회한다.

    fail-open 주의: 이 억제 판단 자체가 실패해도(노션 조회 불가가 바로 이
    경고의 원인일 수 있다) 절대 주문을 막는 방향으로 쓰면 안 된다. 판단이
    안 되면 그냥 보낸다 - 알림 과다는 불편이지만 알림 누락은 사고다. 이
    파일의 다른 노션 조회(_check_order_allowed 등)는 반대로 fail-closed인데,
    그건 "판단 안 되면 주문 안 한다"이고 여기는 "판단 안 되면 그냥 알린다"라
    방향이 다르다.
    """
    logger.warning(message)
    window = (WARNING_SUPPRESS_WINDOW_SECONDS if window_seconds is None
              else window_seconds)

    try:
        last = notion_repo.latest_warning_at(reason_key)
        suppress = (
            last is not None
            and (datetime.now(KST) - last).total_seconds() < window
        )
    except Exception as e:                  # noqa: BLE001
        logger.warning("경고 억제 판단 실패 (%s) - fail-open으로 그냥 보냅니다", e)
        suppress = False

    if suppress:
        logger.info("경고 억제됨 (최근 %d초 내 동일 사유): %s", window, reason_key)
        return

    _notify_failure(message)

    try:
        notion_repo.create_order_record(
            name=reason_key, ticker="", order_no="", qty=0, price=0,
            status="경고", reason=reason_key, account_type=ACCOUNT_TYPE,
            when=datetime.now(KST),
        )
    except Exception as e:                  # noqa: BLE001
        logger.warning("경고 기록 실패 (%s) - 다음 억제 판단에 이번 발송이 "
                       "안 잡힐 수 있습니다", e)


def _auto_trade_paused() -> bool:
    """노션 "자동매매 제어" DB 상태를 확인한다. 신규 진입·추가매수 전용
    게이트다 - run_auto_sell()은 이 함수를 쓰지 않는다(정지 중에도
    손절·추세청산은 항상 나가야 한다).

    fail-closed: 조회 자체가 실패하면(네트워크·DB ID 미설정 등) 상태를
    모른 채 매수하는 것보다 이번 회차 하나 쉬는 게 안전하므로 True(정지)로
    간주하고 카톡으로 알린다. 행이 없으면(기능을 처음 배포한 직후라
    아직 아무도 노션에서 안 건드린 상태) 조회 자체는 성공한 것이므로
    "실행중"(기본 동작)으로 본다 - 이건 실패가 아니다.
    """
    try:
        status = notion_repo.get_auto_trade_status()
    except Exception as e:                  # noqa: BLE001
        logger.error("자동매매 제어 상태 조회 실패 - fail-closed로 매수 건너뜀: %s", e)
        _notify_warning_throttled(
            WARN_AUTO_TRADE_STATUS_UNKNOWN,
            f"[KIS] ⚠ 자동매매 제어 상태 조회 실패 - 안전을 위해 신규 매수 중단: {e}",
        )
        return True

    if status is None:
        return False

    return status != notion_repo.AUTO_TRADE_RUNNING


def _check_order_allowed(stock_code: str,
                          order_type: str = notion_repo.ORDER_NEW) -> Optional[str]:
    """중복 주문·반복 거부·일일 상한을 노션 DB 조회로 판단한다.

    order_type에 따라 세는 기준이 달라진다:
      - 신규(ORDER_NEW): 같은 종목 하루 1건. 신규 진입은 종목당 한 번뿐이다.
      - 추가(ORDER_ADD): 같은 종목 하루 MAX_PYRAMID_ADDS_PER_STOCK건까지.
        터틀 피라미딩은 원래 여러 번 나가는 주문이라 boolean으로 막을 수 없다.
    일일 총량도 신규·추가를 각자 예산으로 센다.

    반환: 막힌 이유(사람이 읽을 메시지) 또는 통과라면 None.
    조회 자체가 실패하면 fail-closed로 막는다 (0건으로 간주하지 않음).
    """
    day = _today()
    is_add = order_type == notion_repo.ORDER_ADD
    try:
        # 주의: 이 중복 방지는 "1유닛 신규 진입" 전용 규칙임.
        # 터틀 추가매수(2·3·4유닛)를 자동화할 경우, 같은 날 같은 종목의
        # 정당한 추가매수까지 차단됨. 그때는 종목코드 단독이 아니라
        # 종목코드+유닛번호 기준으로 변경해야 함.
        # (현재는 추가매수를 증권사 앱 지정가 알림으로 수동 처리 중)
        #
        # "거부"는 이 중복 방지에서 뺀다(has_order_today가 이미 그렇게
        # 걸러준다) - 거래소가 명시적으로 안 받았다는 뜻이라 체결 가능성이
        # 사실상 없다. 터틀은 돌파 당일 진입이 핵심이라, 장 초반 일시적
        # 오류(호가 미개시·수량 오류·네트워크)로 거부됐다고 그날을 통째로
        # 막으면 다음날 갭 때문에 추격금지에 걸릴 위험이 크다. 반대로
        # "실패"는 응답을 못 받았을 뿐 실제로는 체결됐을 수 있어 차단을
        # 유지한다("주문중"과 같은 취급).
        if is_add:
            adds = notion_repo.count_orders_today(
                stock_code, day, order_type=notion_repo.ORDER_ADD)
            if adds >= MAX_PYRAMID_ADDS_PER_STOCK:
                return (f"{stock_code} 오늘 추가매수 {adds}회 - "
                        f"종목당 하루 {MAX_PYRAMID_ADDS_PER_STOCK}회 상한")
        elif notion_repo.has_order_today(stock_code, day,
                                         order_type=notion_repo.ORDER_NEW):
            return f"{stock_code} 오늘 이미 주문했습니다 (중복 방지 - 1유닛 진입 기준)"

        # 거부 재시도를 무한 허용하진 않는다 - 같은 종목이 오늘 계속
        # 거부된다는 건 일시적 오류가 아니라 구조적 문제(계좌 상태·종목
        # 자체 이슈 등)라는 신호다. 이때부턴 재시도를 막고 경고 1회
        # (종목별 1시간 억제 - 다른 종목의 반복 거부까지 같이 억제되면 안 됨).
        #
        # 스트라이크는 TRADE_START_TIME 이후 거부만 센다 - 장 열리기 전
        # (호가 미확정 구간)에 거부가 쌓이면, 정작 09:10에 진짜 진입해야
        # 할 때 이미 차단 상태가 되는 문제가 있었다.
        rejected = notion_repo.count_rejected_orders_today(
            stock_code, day, since=_trade_start_dt(day),
        )
        if rejected >= MAX_REJECTIONS_PER_STOCK:
            _notify_warning_throttled(
                _repeated_rejection_reason_key(stock_code),
                f"[KIS] ⚠ {stock_code} 오늘 거부 {rejected}건 누적 - 구조적 문제로 "
                f"보고 재시도를 중단합니다. 원인 확인 필요",
            )
            return f"{stock_code} 오늘 거부 {rejected}건 누적 - 재시도 중단"

        cap = MAX_PYRAMID_ORDERS_PER_DAY if is_add else MAX_ORDERS_PER_DAY
        counts = notion_repo.count_orders_by_status_today(
            day, ACCOUNT_TYPE, order_type=order_type)
        success_n, pending_n = counts.get("성공", 0), counts.get("주문중", 0)
        if success_n + pending_n >= cap:
            logger.info(
                "일일 상한 상세(%s): 성공 %d건 + 주문중 %d건 / 상한 %d건",
                order_type, success_n, pending_n, cap,
            )
            return (
                f"{order_type} 일일 상한 도달 (성공 {success_n}건 + "
                f"주문중 {pending_n}건 / 상한 {cap}건)"
            )
    except Exception as e:                  # noqa: BLE001
        logger.error("노션 주문 상태 조회 실패 - fail-closed로 주문을 중단합니다: %s", e)
        _notify_warning_throttled(
            WARN_ORDER_STATUS_UNKNOWN,
            "[KIS] ⚠ 주문 상태 조회 실패 — 안전을 위해 주문 중단",
        )
        return "주문 상태 조회 실패 (fail-closed)"
    return None


def _create_pending_record(*, name: str, stock_code: str, qty: float,
                            price: float,
                            order_type: str = notion_repo.ORDER_NEW) -> str:
    """주문 전송 "전"에 상태="주문중"으로 노션에 1행을 미리 만든다.

    기록할 수 없으면 주문하지 않는다: 이 사전 기록이 실패하면 호출자는
    주문을 아예 내지 않는다(fail-closed). 전송 -> 기록 순서였던 이전
    구조는, 주문은 나갔는데 기록이 실패하면 다음 실행이 그 사실을 몰라
    같은 종목을 또 사는 구멍이 있었다. 순서를 뒤집어 그 구멍을 없앤다.

    예외를 그대로 올린다 - 호출자(place_market_buy_order)가 fail-closed로
    처리한다.
    """
    return notion_repo.create_order_record(
        name=name, ticker=stock_code, order_no="", qty=qty, price=price,
        status="주문중", reason="", account_type=ACCOUNT_TYPE,
        order_type=order_type,
        when=datetime.now(KST),
    )


def _update_order_record(page_id: str, *, status: str,
                          order_no: str = "", reason: str = "") -> None:
    """사전에 만들어둔 "주문중" 행을 주문 결과로 갱신한다 (새 행을 만들지 않음).

    이 시점엔 이미 주문이 실제로 나간 뒤라(성공·실패·거부 어느 쪽이든)
    fail-open이다: 갱신이 실패해도 주문 결과 자체는 막지 않는다. 대신
    카톡으로 경고하고 넘어간다. 갱신이 안 되면 행은 "주문중"으로 남는데,
    그 덕분에 has_order_today 기준 중복 방지는 계속 작동한다(다음 실행이
    같은 종목을 또 사지는 않는다) - 다만 일일 상한 계산에서도 "주문중"을
    센다는 전제가 있어야 한다(notion_repo.count_success_orders_today).

    유령 행 트레이드오프: 사전 기록 후 전송 중 프로세스가 죽으면 "주문중"
    행이 영영 안 지워져 그 종목이 하루 동안 차단될 수 있다. 이건 감수한다
    - 실제로 안 산 종목을 하루 못 사는 것보다, 실제로 산 종목을 모르고
    또 사는 게 훨씬 나쁘다. 이 행을 코드가 자동으로 정리하지도 않는다
    (사람이 실제 체결 여부를 확인하고 정리해야 한다) - 대신
    warn_pending_orders_at_startup()이 매 실행 시작 시 알린다.
    """
    try:
        notion_repo.update_order_record(page_id, status=status,
                                         order_no=order_no, reason=reason)
    except Exception as e:                  # noqa: BLE001
        logger.error("노션 주문 기록 갱신 실패 (page_id=%s, status=%s): %s",
                     page_id, status, e)
        _notify_warning_throttled(
            WARN_NOTION_RECORD_FAILED,
            f"[KIS] ⚠ 주문 결과 기록 갱신 실패({status}) - 노션엔 '주문중'으로 "
            f"남아있어 오늘 중복 방지는 유지되지만 실제 결과를 확인해야 "
            f"합니다: {e}",
        )


def warn_pending_orders_at_startup() -> None:
    """실행 시작 시 오늘 "주문중"으로 남은 유령 행이 있으면 알린다.

    자동으로 정리하지 않는다 - 사람이 실제 체결 여부를 확인하고 지워야
    한다(_update_order_record의 유령 행 트레이드오프 참고). 이 조회는
    안전장치가 아니라 알림용이라, 실패해도 주문 흐름을 막지 않고 로그만
    남기고 넘어간다. 같은 사유 경고는 1시간 억제 대상이다.
    """
    try:
        pending = notion_repo.list_pending_orders_today(_today())
    except Exception as e:                  # noqa: BLE001
        logger.warning("주문중 유령 행 조회 실패 (%s) - 이번엔 건너뜁니다", e)
        return

    if not pending:
        return

    names = ", ".join(p["name"] or p["ticker"] for p in pending)
    _notify_warning_throttled(
        WARN_PENDING_ORDERS,
        f"[KIS] ⚠ 주문중 상태로 남은 행 있음: {names} — 실제 체결 여부 확인 필요",
    )


# ── 주문 ────────────────────────────────────────────────────

def _parse_account(account: str) -> tuple[str, str]:
    """KIS_ACCOUNT를 계좌번호 앞 8자리(CANO)/상품코드 뒤 2자리(ACNT_PRDT_CD)로 나눈다.

    "12345678-01" 또는 "1234567801" 두 형식을 모두 허용한다.
    """
    account = account.strip()
    if "-" in account:
        cano, prdt_cd = account.split("-", 1)
        return cano, prdt_cd
    return account[:8], account[8:10]


def mask_account_in_ci_logs() -> None:
    """GitHub Actions 로그에 계좌번호가 찍히면 자동으로 가리게 등록한다.

    저장소(uri2ri/stock-monitor)는 공개다. GitHub은 저장소 시크릿 값을
    로그에서 자동으로 가리지만, `-`를 떼어 만든 CANO처럼 시크릿에서
    **가공된 값**은 자동 마스킹 대상이 아니라 그대로 찍혔다 - 2026-11-20
    balance_check 실행(44685725060)이 `CANO: 50201912`를 남긴 경로다.

    그래서 계좌번호를 해석하는 이 모듈에서, Actions 안에서만
    `::add-mask::`를 걸어 둔다. 이 줄 뒤로는 어떤 코드가 무엇을 찍든
    (예외 트레이스백·요청 URL·디버그 print) 그 값이 로그에서 `***`로
    대체된다 - 호출하는 쪽을 일일이 고치지 않아도 되는 안전망이다.

    로컬 실행(GITHUB_ACTIONS 없음)에서는 아무 것도 하지 않는다.
    """
    # Actions 러너에서만 동작한다. 로컬·테스트 실행에 출력이 섞이지 않게.
    if (os.environ.get("GITHUB_ACTIONS") or "").lower() != "true":
        return
    account = (os.environ.get("KIS_ACCOUNT") or "").strip()
    if not account:
        return
    cano, _ = _parse_account(account)
    # 원문("12345678-01")과 가공값(CANO) 둘 다. set으로 중복을 없앤다.
    for value in {account, cano}:
        if value:
            print(f"::add-mask::{value}", flush=True)


def _get_hashkey(app_key: str, app_secret: str, body: dict) -> str:
    resp = requests.post(
        f"{BASE_URL}/uapi/hashkey",
        headers={
            "content-type": "application/json; charset=utf-8",
            "appkey": app_key,
            "appsecret": app_secret,
        },
        json=body,
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["HASH"]


def _send_market_buy(access_token: str, stock_code: str, qty: int) -> dict:
    """모의투자 시장가 매수 주문을 KIS API로 전송하고 응답 body를 그대로 반환한다.

    HTTP 레벨 오류(인증 실패 등)는 예외로 던지고, "주문 거부" 같은 업무 레벨
    실패는 rt_cd != "0"인 정상 응답으로 돌아오므로 호출자가 판단한다.
    """
    app_key = os.environ["KIS_APP_KEY"]
    app_secret = os.environ["KIS_APP_SECRET"]
    cano, acnt_prdt_cd = _parse_account(os.environ["KIS_ACCOUNT"])

    body = {
        "CANO": cano,
        "ACNT_PRDT_CD": acnt_prdt_cd,
        "PDNO": stock_code,
        "ORD_DVSN": "01",  # 시장가
        "ORD_QTY": str(qty),
        "ORD_UNPR": "0",
    }
    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {access_token}",
        "appkey": app_key,
        "appsecret": app_secret,
        "tr_id": ORDER_BUY_TR_ID,
        "custtype": "P",
    }
    # KIS 공식 현금주문 예제에서는 선택 항목인 해시키를 생략한다.
    # 모의 매수만 적용해 /uapi/hashkey 장애가 주문 전송을 막지 않게 한다.
    if BASE_URL != PAPER_BASE_URL or ACCOUNT_TYPE != "모의":
        headers["hashkey"] = _get_hashkey(app_key, app_secret, body)
    resp = requests.post(
        f"{BASE_URL}/uapi/domestic-stock/v1/trading/order-cash",
        headers=headers,
        json=body,
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def place_market_buy_order(access_token: str, stock_code: str, qty: int,
                            *, name: Optional[str] = None,
                            ref_price: float = 0.0,
                            order_type: str = notion_repo.ORDER_NEW) -> dict:
    """모의투자 시장가 매수 주문 1건을 시도한다.

    순서: 중복 주문·일일 상한 확인(노션 조회, fail-closed) -> 사전 기록
    (상태="주문중", fail-closed) -> 실제 전송 -> 사후 기록 갱신(fail-open).

    사전 기록을 전송보다 먼저 하는 이유: 전송 -> 기록 순서면 주문은
    나갔는데 기록이 실패했을 때 다음 실행이 그 사실을 몰라 같은 종목을
    또 산다. 기록할 수 없으면 애초에 주문을 내지 않는 쪽으로 순서를
    뒤집었다 - "주문중" 행 자체가 이미 중복 방지 역할을 하므로, 전송
    후 결과 갱신이 실패해도(fail-open) 그 행이 "주문중"으로 남아
    같은 종목 재주문은 계속 막힌다.

    Args:
        name: 노션 기록용 종목명. 없으면 종목코드로 대신한다.
        ref_price: 노션 "주문가" 참고용 (시장가라 체결 전엔 정확한 값을 모른다).
    반환: {"status": "sent"|"rejected"|"error"|"blocked", ...}
    """
    display_name = name or stock_code

    blocked_reason = _check_order_allowed(stock_code, order_type)
    if blocked_reason is not None:
        msg = f"[KIS] 매수 주문 건너뜀 - {blocked_reason}"
        logger.warning(msg)
        # "주문 상태 조회 실패"는 _check_order_allowed 안에서 이미 알렸다.
        if "조회 실패" not in blocked_reason:
            _notify_failure(msg)
        return {"status": "blocked", "msg": blocked_reason}

    try:
        page_id = _create_pending_record(
            name=display_name, stock_code=stock_code, qty=qty, price=ref_price,
            order_type=order_type,
        )
    except Exception as e:                  # noqa: BLE001
        msg = f"[KIS] 매수 주문 건너뜀 - 사전 기록 실패로 주문 중단: {stock_code} {e}"
        logger.error(msg)
        _notify_failure(msg)
        return {"status": "blocked", "msg": f"사전 기록 실패 (fail-closed): {e}"}

    try:
        result = _send_market_buy(access_token, stock_code, qty)
    except Exception as e:                  # noqa: BLE001
        msg = f"[KIS] 매수 주문 전송 실패 - {stock_code} {qty}주: {e}"
        logger.error(msg)
        _notify_failure(msg)
        _update_order_record(page_id, status="실패", reason=str(e))
        return {"status": "error", "msg": str(e)}

    if result.get("rt_cd") != "0":
        reason = result.get("msg1", "알 수 없는 오류")
        msg = f"[KIS] 매수 주문 거부 - {stock_code} {qty}주: {reason}"
        logger.warning(msg)
        _notify_failure(msg)
        _update_order_record(page_id, status="거부", reason=reason)
        return {"status": "rejected", "msg": reason}

    order_no = result["output"]["ODNO"]
    _update_order_record(page_id, status="성공", order_no=order_no, reason="")
    return {"status": "sent", "order_no": order_no}


# ── 매도 ────────────────────────────────────────────────────
#
# 매수와 대칭이지만 게이트가 다르다. 매수는 "안 사는 게 안전"이라 자금·
# 일일 상한·중복 방지를 겹겹이 두지만, 매도는 반대로 "못 파는 게 위험"이다.
# 그래서 일일 상한과 자금 게이트를 적용하지 않는다 - 청산은 언제나 나갈 수
# 있어야 한다. 중복 매도만 막으면 되는데, 그건 노션 장부가 아니라 증권사
# 잔고(주문가능수량)로 판단한다 (run_auto_sell 참고).


def _send_market_sell(access_token: str, stock_code: str, qty: int) -> dict:
    """모의투자 시장가 매도 주문을 KIS API로 전송하고 응답 body를 그대로 반환한다.

    _send_market_buy와 본문·헤더 구조가 같고 tr_id만 다르다 (매도 0801U).
    """
    app_key = os.environ["KIS_APP_KEY"]
    app_secret = os.environ["KIS_APP_SECRET"]
    cano, acnt_prdt_cd = _parse_account(os.environ["KIS_ACCOUNT"])

    body = {
        "CANO": cano,
        "ACNT_PRDT_CD": acnt_prdt_cd,
        "PDNO": stock_code,
        "ORD_DVSN": "01",  # 시장가
        "ORD_QTY": str(qty),
        "ORD_UNPR": "0",
    }
    hashkey = _get_hashkey(app_key, app_secret, body)

    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {access_token}",
        "appkey": app_key,
        "appsecret": app_secret,
        "tr_id": ORDER_SELL_TR_ID,
        "custtype": "P",
        "hashkey": hashkey,
    }
    resp = requests.post(
        f"{BASE_URL}/uapi/domestic-stock/v1/trading/order-cash",
        headers=headers,
        json=body,
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def place_market_sell_order(access_token: str, stock_code: str, qty: int,
                             *, name: Optional[str] = None,
                             reason: str = "",
                             ref_price: float = 0.0,
                             holding_page_id: Optional[str] = None) -> dict:
    """모의투자 시장가 매도 주문 1건을 시도한다 (청산은 항상 전량).

    기록 순서는 매수와 같다: 사전 기록("주문중", fail-closed) -> 전송 ->
    사후 갱신(fail-open). 사전 기록조차 못 하면 주문하지 않는다 - 판 걸
    모르면 다음 실행이 또 팔 수 있기 때문이다.

    Args:
        reason: 매도 사유 (손절/추세청산). 노션 기록과 카톡에 그대로 쓴다.
        ref_price: 노션 "주문가" 참고용 (시장가라 체결 전엔 정확한 값을 모른다).
    반환: {"status": "sent"|"rejected"|"error"|"blocked", ...}
    """
    display_name = name or stock_code

    try:
        if not holding_page_id or not _valid_sell_qty(qty):
            raise ValueError('매도 포지션 관계/수량 미확인')
        page_id = notion_repo.create_order_record(
            name=display_name, ticker=stock_code, order_no="", qty=qty,
            price=ref_price, status="주문중", reason=reason,
            account_type=ACCOUNT_TYPE, when=datetime.now(KST),
            side=notion_repo.SIDE_SELL,
            holding_page_id=holding_page_id,
        )
    except Exception as e:                  # noqa: BLE001
        msg = f"[KIS] 매도 주문 건너뜀 - 사전 기록 실패로 주문 중단: {stock_code} {e}"
        logger.error(msg)
        _notify_failure(msg)
        return {"status": "blocked", "msg": f"사전 기록 실패 (fail-closed): {e}"}

    try:
        result = _send_market_sell(access_token, stock_code, qty)
    except Exception as e:                  # noqa: BLE001
        msg = f"[KIS] 매도 주문 전송 실패 - {stock_code} {qty}주: {e}"
        logger.error(msg)
        _notify_failure(msg)
        _update_order_record(page_id, status="실패", reason=f"{reason} / {e}")
        return {"status": "error", "msg": str(e)}

    if result.get("rt_cd") != "0":
        rejected_msg = result.get("msg1", "알 수 없는 오류")
        msg = f"[KIS] 매도 주문 거부 - {stock_code} {qty}주: {rejected_msg}"
        logger.warning(msg)
        _notify_failure(msg)
        _update_order_record(page_id, status="거부",
                             reason=f"{reason} / {rejected_msg}")
        return {"status": "rejected", "msg": rejected_msg}

    order_no = result["output"]["ODNO"]
    # 주문 접수 후 체결 확인 전까지 다음 회차의 확인 대상으로 남긴다.
    _update_order_record(page_id, status="주문중", order_no=order_no, reason=reason)
    _notify_failure(
        f"[KIS] 🔻 자동매도 접수 {display_name}({stock_code}) {qty}주 - {reason}"
    )
    return {"status": "sent", "order_no": order_no, "page_id": page_id}


def _sell_reason(inp, price: float, today: date) -> Optional[str]:
    """이 종목을 지금 팔아야 하는 이유. 없으면 None.

    판정 로직 자체는 core.evaluate_holding()에 있고 아침 배치가 이미 돌려
    노션에 써둔다 - 여기서 그 판정을 다시 구현하지 않는다. 다만 손절선
    이탈만은 장중 현재가로 다시 확인한다 (배치는 전일 종가 기준이라 장중
    급락을 놓친다).

    - 추세청산(10일 저가)은 종가 기준 규칙이라 배치 판정을 그대로 따른다.
    - 손절선은 배치 판정(전일 종가) 또는 장중 현재가, 둘 중 하나만 걸려도
      판다. 손절선은 래칫이라 장중에 값이 내려갈 일이 없다.

    배치 판정은 '오늘 낸 것'만 신뢰한다 - 배치가 못 돈 날의 묵은 판정으로
    팔면 안 되기 때문이다 (checked_date 확인).
    """
    verdict_fresh = inp.checked_date == today
    if verdict_fresh and inp.recent_verdict in ("손절", "추세청산"):
        return f"{inp.recent_verdict} (아침 배치 판정)"

    stop = inp.prev_stop_loss
    if stop and price > 0 and price <= stop:
        return f"손절 (장중 {price:,.0f} ≤ 손절선 {stop:,.0f})"

    return None


def _ledger_exit_reason(reason: str) -> str:
    """_sell_reason()의 사유 문자열을 매매일지 '✱ 청산 사유' select 값으로 옮긴다.

    _sell_reason은 사람이 읽는 문장("손절 (장중 12,630 ≤ 손절선 12,914)",
    "추세청산 (아침 배치 판정)")을 돌려주는데, 매매일지 칸은 정해진 select
    옵션만 받는다. 자동매도가 낼 수 있는 사유는 손절과 추세청산 둘뿐이라
    앞부분만 보면 구분된다.

    모르는 사유는 손절로 떨어뜨리지 않는다 - 통계가 조용히 왜곡되느니
    호출부가 예외로 알아채는 게 낫다.
    """
    if reason.startswith("손절"):
        return notion_repo.LEDGER_EXIT_STOP
    if reason.startswith("추세청산"):
        return notion_repo.LEDGER_EXIT_TREND
    raise ValueError(f"매매일지에 옮길 수 없는 청산 사유: {reason!r}")


def _record_ledger_after_sell(
    access_token: str, page_id: str, inp, *, qty: int, ref_price: float,
    reason: str, order_no: str, today: date, confirmed_fill: Optional[dict] = None,
    estimated_price: bool = False,
) -> bool:
    """확인된 주문 체결가/수량만 일지에 기록한다. 참고가 폴백은 금지한다."""
    if estimated_price:
        return False
    try:
        fill = confirmed_fill or (get_order_execution(access_token, order_no, order_day=today) if order_no else None)
        if (not fill or not _valid_sell_qty(fill.get("filled_qty"))
                or fill["filled_qty"] != qty or not _is_valid_price(fill.get("avg_price"))):
            return False
        exit_price = float(fill["avg_price"])
    except Exception as e:
        logger.warning("[%s] 매도 체결 증빙 부족 - 일지 기록 보류: %s", inp.ticker, e)
        return False

    # 진입일 - HoldingInput은 매수일을 안 들고 있어(core.py는 건드리지
    # 않는다) 점검표 행에서 따로 조회한다. 실패해도 None을 돌려주므로
    # (fetch_holding_buy_date 자체가 예외를 삼킨다) 매매일지 기록은 계속
    # 진행한다 - 평균 보유기간 계산에서만 이 건이 빠질 뿐이다.
    entry_date = notion_repo.fetch_holding_buy_date(page_id)
    # 평단가 - 가중평균이 정의라 ✱ 매수단가(최초 진입 고정값)보다 정확하다
    # (add_auto_holding_units 참고). 못 구했으면 ✱ 매수단가로 폴백한다.
    avg_price = notion_repo.fetch_holding_avg_price(page_id)
    if avg_price is None:
        avg_price = inp.buy_price

    try:
        if notion_repo.has_ledger_for_holding(page_id):
            return notion_repo.ledger_matches_sell(page_id, order_no, qty, exit_price, today)
        notion_repo.create_ledger_record(
            name=inp.name, ticker=inp.ticker, market=inp.market,
            entry_price=avg_price,
            entry_atr=inp.entry_atr,
            # 노션 수량이 오래됐더라도 확인한 실제 체결수량으로 기록한다.
            shares=qty,
            units=inp.units,
            exit_date=today,
            exit_price=exit_price,
            exit_reason=_ledger_exit_reason(reason),
            # 저녁 배치가 추적하던 신호 발생일이 있으면 그대로 이어받는다
            # (지연일수 계산의 기준). 없으면 체결일 - 자동매매는 신호 즉시
            # 실행이라 지연 0으로 보는 게 맞다.
            signal_date=inp.evening_signal_date or today,
            entry_date=entry_date,
            holding_page_id=page_id,
            memo=(f"자동매도 (주문번호 {order_no}) - {reason}"
                  + (" / 체결 확인 조회 미반영 - 증권사 잔고에 없어 전량 체결로 확정,"
                     " 청산가는 주문 시 참고가(추정치)" if estimated_price else "")),
        )
        return True
    except Exception as e:                  # noqa: BLE001
        logger.error("[%s] 매도는 체결됐으나 매매일지 기록 실패: %s", inp.name, e)
        _notify_warning_throttled(
            WARN_LEDGER_RECORD_FAILED,
            f"[KIS] ⚠ {inp.name} 매도는 체결됐지만 매매일지 기록 실패 - "
            f"승률·R배수 통계에서 빠집니다. 손으로 넣어주세요: {e}",
        )
        return False


def _split_stale_pending_sells(pending: list[dict], page_id: Optional[str]
                               ) -> tuple[list[dict], list[dict]]:
    """재진입한 새 포지션에 그 이전 포지션의 미확인 매도 기록을 적용하지 않는다.

    자동주문 기록(노션)은 보유종목 점검표 행과 relation으로 연결돼 있지
    않고 종목코드로만 매칭한다(주문 DB 스키마에 그런 칸이 없다). 한 종목을
    완전청산한 뒤 재진입하면 점검표엔 새 page_id의 새 행이 생기므로, 청산
    처리 후 주문 상태 갱신만 실패해 "주문중"으로 남은 과거 매도 기록이
    새 포지션과 종목코드만으로 잘못 엮여 새 포지션의 매도·추가매수를
    영구히 막을 수 있다. 새 포지션의 매수일보다 이전 주문은 과거 매도로
    보고 분리한다. 매수일을 확인할 수 없으면(page_id 없음·조회 실패)
    안전한 쪽(기존처럼 전부 현재 것으로 취급해 차단)으로 남긴다.

    미확인 매도가 없는 종목(pending이 비어 있음)에는 노션 매수일 조회를
    아예 하지 않는다 - 이 함수는 보유 종목마다 매 회차 불려서, 여기서
    빠지지 않으면 미확인 매도와 무관한 절대다수 종목에도 불필요한 조회가
    매번 추가된다.
    """
    if not pending:
        return [], pending
    if not page_id:
        return [], pending
    entry_date = notion_repo.fetch_holding_buy_date(page_id)
    if entry_date is None:
        return [], pending
    stale, current = [], []
    for o in pending:
        try:
            order_day = date.fromisoformat(o.get('order_day') or '')
        except ValueError:
            current.append(o)   # 날짜 불명은 안전한 쪽(현재 것으로 취급)
            continue
        (stale if order_day < entry_date else current).append(o)
    return stale, current


def _valid_sell_qty(value) -> bool:
    try:
        return not isinstance(value, bool) and math.isfinite(float(value)) and float(value) > 0 and float(value).is_integer()
    except (TypeError, ValueError):
        return False


def _linked_pending(pending: list[dict], page_id: Optional[str]) -> list[dict]:
    return [o for o in pending if not o.get('holding_page_id')
            or o['holding_page_id'].replace('-', '') == (page_id or '').replace('-', '')]


def _recover_closed_sell(token: str, order: dict) -> bool:
    """보유 목록에 없는 청산 포지션의 최종 주문 갱신만 복구한다."""
    page_id = order.get('holding_page_id')
    if not page_id or order.get('account_type') != ACCOUNT_TYPE:
        return False
    identity = notion_repo.holding_identity(page_id)
    if identity['ticker'] != order['ticker']:
        raise ValueError('관계 종목 불일치')
    if identity['status'] != '청산':
        return False
    if not order.get('order_no') or not _valid_sell_qty(order.get('qty')):
        raise ValueError('매도 주문번호/수량 미확인')
    day = date.fromisoformat(order['order_day'])
    fill = get_order_execution(token, order['order_no'], order_day=day)
    if (not fill or not _valid_sell_qty(fill.get('filled_qty'))
            or fill['filled_qty'] != order['qty'] or not _is_valid_price(fill.get('avg_price'))):
        raise ValueError('옛 포지션 매도 체결 미확인')
    qty, exit_price = int(fill['filled_qty']), float(fill['avg_price'])
    if not notion_repo.ledger_matches_sell(page_id, order['order_no'], qty, exit_price, day):
        # 여기까지 왔다는 건 **체결은 확인됐다**는 뜻이다(수량 일치·유효
        # 평균가). 안 맞는 건 일지 쪽이고, 일지는 기록일 뿐 주문이 아니라
        # 고쳐도 매매 판단에 영향이 없다. 반대로 틀린 채 두면 R배수·승률
        # 통계가 계속 틀어지고 이 경고가 매일 반복된다.
        _repair_ledger_from_fill(page_id, order, qty, exit_price, day)
    notion_repo.update_order_record(order['page_id'], status='성공',
                                    order_no=order['order_no'], reason=order['reason'])
    return True


def _repair_ledger_from_fill(page_id: str, order: dict, qty: int,
                             exit_price: float, day: date) -> None:
    """체결 증거에 맞춰 일지를 맞춘다. 2건 이상이면 손대지 않고 보류.

    - 0건: 정상 자동매도와 같은 형식으로 만든다.
    - 1건: 수량·청산가·청산일·메모를 체결 증거로 덮어쓴다. 기존 메모는
      "이전 수기 기록: ..."으로 뒤에 붙여 **지우지 않는다** - 사람이 왜
      그렇게 적었는지가 나중에 대조할 유일한 단서다.
    - 2건 이상: 어느 쪽이 이 주문의 것인지 정할 수 없다. 넘겨짚고 고치느니
      기존처럼 예외로 올려 사람이 보게 한다(이 모듈의 fail-closed 원칙).
    """
    rows = notion_repo.fetch_ledger_rows_for_holding(page_id)
    if len(rows) > 1:
        raise ValueError(f'옛 포지션 일지 {len(rows)}건 - 어느 것이 이 주문인지 '
                         f'확인 불가, 수동 확인 필요')

    memo = f"자동매도 (주문번호 {order['order_no']}) - {order.get('reason', '')}".strip()
    memo += " / 체결 조회로 확정(복구 기록)"

    if not rows:
        holding = notion_repo.fetch_holding_for_ledger(page_id)
        if holding.get('entry_price') is None:
            raise ValueError('옛 포지션 진입가 확인 불가 - 일지 생성 보류')
        notion_repo.create_ledger_record(
            name=holding['name'], ticker=holding['ticker'],
            market=holding['market'],
            entry_price=holding['entry_price'],
            entry_atr=holding['entry_atr'],
            shares=qty,
            units=int(holding['units']) if holding['units'] is not None else None,
            exit_date=day, exit_price=exit_price,
            exit_reason=_ledger_exit_reason(order.get('reason', '')),
            # 신호 발생일이 없으면 체결일 - 자동매매는 신호 즉시 실행이라
            # 지연 0으로 보는 게 맞다(_record_ledger_after_sell과 같은 규칙).
            signal_date=holding['signal_date'] or day,
            entry_date=holding['entry_date'],
            holding_page_id=page_id,
            memo=memo,
        )
        logger.info("[%s] 옛 포지션 일지 없음 - 체결 증거로 생성(주문번호 %s)",
                    order.get('ticker', ''), order['order_no'])
        return

    row = rows[0]
    previous = (row.get('memo') or '').strip()
    if previous:
        memo += f" / 이전 수기 기록: {previous}"
    notion_repo.update_ledger_record(row['page_id'], shares=qty,
                                     exit_price=exit_price, exit_date=day,
                                     memo=memo)
    logger.info("[%s] 옛 포지션 일지를 체결 증거로 갱신(주문번호 %s · "
                "수량 %d · 청산가 %s)", order.get('ticker', ''),
                order['order_no'], qty, f"{round(exit_price):,}")


def _settle_sell_by_balance(token: str, page_id: str, inp, order: dict,
                             order_day: date) -> None:
    """잔고 관측은 체결 증빙이 아니다. 미확정 주문과 재주문 차단을 유지한다."""
    balance = get_account_balance(token)
    if any(h['ticker'] == inp.ticker and h['qty'] > 0 for h in balance['holdings']):
        raise ValueError('이전 거래일 매도 미완료 - 잔여 보유 확인, 체결/취소 수동 확인 필요')
    raise ValueError('잔고 없음 확인 - 주문 체결수량·체결가·체결일 및 회계 확인 미완료; 성공 확정 보류')




def _reconcile_sell(token: str, page_id: str, inp, order: dict) -> None:
    """전체 체결과 실제 잔고 0을 모두 확인한 경우에만 청산한다."""
    try:
        if not order.get('holding_page_id') or not _linked_pending([order], page_id):
            raise ValueError('미연결 매도 - 기존 주문 연결 확인 필요')
        if order.get('account_type') != ACCOUNT_TYPE or not _valid_sell_qty(order.get('qty')):
            raise ValueError('주문 계좌/수량 불일치')
        identity = notion_repo.holding_identity(page_id)
        if identity['ticker'] != inp.ticker or order['ticker'] != inp.ticker or identity['status'] != '보유':
            raise ValueError('매도 포지션 불일치')
        if not order.get('order_no'):
            raise ValueError('주문번호 미확인 - 증권사 주문 내역 수동 확인 필요')
        order_day = date.fromisoformat(order['order_day'])
        fill = get_order_execution(token, order['order_no'], order_day=order_day)
        if not fill or not _valid_sell_qty(fill.get('filled_qty')) or fill['filled_qty'] < order['qty']:
            logger.info('[%s] 매도 미체결/부분체결 - 보유 유지', inp.ticker)
            if order_day < _today():
                _settle_sell_by_balance(token, page_id, inp, order, order_day)
            return
        if fill['filled_qty'] != order['qty']:
            raise ValueError('주문 수량과 체결 수량 불일치')
        if not _is_valid_price(fill.get('avg_price')):
            raise ValueError('매도 체결가 확인 불가')
        balance = get_account_balance(token)
        if any(h['ticker'] == inp.ticker and h['qty'] > 0 for h in balance['holdings']):
            raise ValueError('매도 체결 후 잔여 보유수량 확인 - 수동 확인 필요')
        if not _record_ledger_after_sell(
            token, page_id, inp, qty=int(fill['filled_qty']),
            ref_price=fill['avg_price'], reason=order['reason'],
            order_no=order['order_no'], today=order_day, confirmed_fill=fill,
        ):
            return
        notion_repo.close_auto_holding(page_id)
        notion_repo.update_order_record(order['page_id'], status='성공',
                                        order_no=order['order_no'], reason=order['reason'])
    except Exception as e:
        logger.warning('[%s] 매도 체결 확인/장부 반영 보류: %s', inp.ticker, e)
        _notify_warning_throttled(
            f'sell_reconcile:{inp.ticker}',
            f'[KIS] {inp.name} 매도 확인 보류 - 확인 필요: {e}')


def run_auto_sell(holdings: Optional[list[tuple[str, core.HoldingInput]]] = None) -> None:
    """보유 종목의 청산 판정을 실제 매도 주문으로 잇는다.

    intraday_watch.py가 매 실행마다 호출한다. 매수(run_auto_trade)와 달리
    일일 상한·자금 게이트가 없다 - 못 파는 게 더 위험하기 때문이다.

    holdings를 주지 않으면 노션에서 운용="자동"인 행만 직접 읽는다
    (NOTION_DB_ID 필요). (page_id, HoldingInput) 쌍이어야 한다 - 매도가
    체결되면 그 page_id로 보유종목 점검표를 청산 처리한다(아래 참고).
    조회가 실패하면 판정 자체가 불가능하므로 조용히 건너뛴다 - 여기서
    예외를 올리면 호출부의 돌파 감시·알림까지 같이 죽는다.

    운용="자동"으로 좁히는 이유: 매도 자체는 증권사 잔고(주문가능수량)로
    판단하지만, "무엇을 팔지"는 노션에서 가져온다. 여기서 필터링을 안
    하면 같은 티커의 실계좌 수동 보유 종목이 모의계좌의 매도가능수량과
    우연히 매칭돼 판정 대상에 섞여 들어갈 수 있다 - 자동매수가 실제로
    편입한 종목(find_auto_holding_page와 같은 범위)만 본다.

    중복 매도는 증권사 잔고로 막는다: 주문가능수량(sellable)이 0이면 이미
    팔았거나 매도가 미체결로 걸려 있다는 뜻이라 건너뛴다. 노션 장부 대신
    증권사를 원본으로 삼아, 기록이 어긋나도 두 번 팔지 않는다.

    수량은 노션 보유수량이 아니라 실제 주문가능수량을 쓴다 - 둘이 어긋날 때
    (수동 매매·부분 체결) 증권사에 있는 만큼만 파는 게 항상 안전하다.

    주문 접수 후에는 주문중 기록을 다음 회차에도 조회한다. 주문 전체
    체결과 잔고 0을 확인한 뒤 일지를 기록하고 보유종목을 청산 처리한다.
    부분체결·조회 실패·주문번호 불명 상태는 보유와 주문 기록을 유지한다.
    """
    if not _auto_trade_configured():
        return

    # 시간 게이트를 노션 조회보다 먼저 - 장 밖에선 아무것도 조회하지 않는다.
    if not _within_trading_hours():
        logger.info(
            "거래 시간(%s~%s) 아님 - 자동매도 건너뜀 (현재 %s)",
            TRADE_START_TIME, TRADE_END_TIME, datetime.now(KST).strftime("%H:%M"),
        )
        return

    if not _is_trading_day():
        logger.info("휴장일 - 자동매도 건너뜀 (KIS 호출 생략)")
        return

    if holdings is None:
        try:
            # 운용="자동"만 본다 - 안 그러면 같은 티커의 실계좌 수동 보유
            # 종목이 모의계좌 매도가능수량과 우연히 매칭돼 팔릴 후보에
            # 섞여 들어갈 수 있다 (find_auto_holding_page와 같은 원칙).
            # page_id를 버리지 않는다 - 매도 체결 시 이 행을 청산 처리해야 한다.
            holdings = notion_repo.fetch_holdings(
                managed_by=notion_repo.MANAGED_AUTO,
            )
        except Exception as e:              # noqa: BLE001
            logger.error("보유 종목 조회 실패 - 자동매도를 건너뜁니다: %s", e)
            _notify_warning_throttled(
                WARN_ORDER_STATUS_UNKNOWN,
                "[KIS] ⚠ 보유 종목 조회 실패 — 자동매도 판단 불가로 건너뜀",
            )
            return

    today = _today()
    token = get_access_token()

    try:
        balance = get_account_balance(token)
    except Exception as e:                  # noqa: BLE001
        logger.error("잔고조회 실패 - 자동매도를 건너뜁니다: %s", e)
        _notify_warning_throttled(
            WARN_ORDER_STATUS_UNKNOWN,
            "[KIS] ⚠ 잔고조회 실패 — 자동매도 판단 불가로 건너뜀",
        )
        return

    try:
        pending_sells = notion_repo.fetch_unconfirmed_sell_orders(ACCOUNT_TYPE)
    except Exception as e:
        _notify_warning_throttled(WARN_ORDER_STATUS_UNKNOWN,
                                  f'[KIS] 미확인 매도 조회 실패 - 중복 방지를 위해 매도 보류: {e}')
        return
    remaining = []
    for order in pending_sells:
        try:
            if _recover_closed_sell(token, order):
                continue
        except Exception as e:
            _notify_warning_throttled(f"sell_recovery:{order['page_id']}",
                                      f"[KIS] 매도 기록 복구 보류: {e}")
        remaining.append(order)
    pending_sells = remaining
    sellable = {h["ticker"]: h["sellable"] for h in balance.get("holdings", [])}

    for page_id, inp in holdings:
        pending_all = [o for o in pending_sells if o['ticker'] == inp.ticker]
        pending = _linked_pending(pending_all, page_id)
        if pending:
            if len(pending) == 1:
                _reconcile_sell(token, page_id, inp, pending[0])
            else:
                _notify_warning_throttled(f'sell_reconcile:{inp.ticker}',
                    f'[KIS] {inp.name} 미확인 매도 여러 건 - 수동 확인 필요')
            continue
        qty = sellable.get(inp.ticker, 0)
        if qty <= 0:
            # 이 계좌에 없거나(수동 보유·다른 계좌) 이미 매도가 걸려 있다.
            continue

        try:
            price = float(get_current_price(token, inp.ticker))
        except Exception as e:              # noqa: BLE001
            logger.warning("[%s] 현재가 조회 실패 - 이번 회차 매도 판정 건너뜀: %s",
                           inp.ticker, e)
            continue

        reason = _sell_reason(inp, price, today)
        if reason is None:
            continue

        result = place_market_sell_order(
            token, inp.ticker, qty, name=inp.name, reason=reason, ref_price=price,
            holding_page_id=page_id,
        )
        logger.info("자동매도: %s(%s) %d주 -> %s", inp.name, inp.ticker, qty, result)

        # 접수와 체결은 다르다. 다음 실행에서도 주문중 기록으로 다시 확인한다.
        if result.get("status") == "sent":
            sellable[inp.ticker] = 0
            _reconcile_sell(token, page_id, inp, dict(
                page_id=result.get('page_id', ''), order_no=result.get('order_no', ''),
                holding_page_id=page_id, account_type=ACCOUNT_TYPE, ticker=inp.ticker,
                qty=qty, reason=reason, order_day=today.isoformat()))


# ── 추가매수(피라미딩) ──────────────────────────────────────
#
# 터틀은 1유닛 진입 뒤 0.5×ATR 오를 때마다 1유닛씩 MAX_UNITS까지 더한다.
# 신규 진입(run_auto_trade)과 다른 경로인 이유: 돌파 워치리스트는 아직
# 돌파하지 않은 종목(status="임박")만 보므로, 이미 산 종목은 거기 안 나온다.
#
# 안전장치는 신규 진입보다 오히려 촘촘해야 한다 - 10분마다 도는 루프에서
# 같은 유닛을 반복해서 사면 한 종목에 몇 배가 실린다:
#   1) 보유 유닛수를 노션 장부가 아니라 증권사 잔고에서 계산한다. 노션
#      기록이 실패해도(fail-open) 다음 회차가 같은 유닛을 또 사지 않는다.
#   2) place_market_buy_order()를 그대로 재사용한다 - 그 안의 중복 방지
#      (has_order_today)가 "한 종목 하루 1회"를 보장하고, 일일 주문 상한도
#      신규 진입과 같은 예산을 쓴다.
#   3) 다음 매수가를 넘어도 너무 멀리 뛰었으면(PYRAMID_MAX_CHASE_ATR) 사지
#      않는다. 갭 상승에 시장가로 따라붙으면 의도한 레벨과 크게 어긋난다.

# 다음 매수가를 이만큼(×진입시ATR) 넘게 벗어났으면 추격으로 보고 건너뛴다.
PYRAMID_MAX_CHASE_ATR = 0.5


def _pyramid_plan(inp, price: float, unit_shares: int, held_qty: int) -> Optional[dict]:
    """이 종목을 지금 1유닛 더 살지 판단한다. 안 사면 None.

    보유 유닛수는 증권사 잔고(held_qty)에서 역산한다 - 노션 '유닛수' 칸을
    믿지 않는 이유는 위 주석 1) 참고.

    기준가는 진입시 ATR로 고정한다. 매일 갱신되는 현재 ATR을 쓰면 같은
    포지션의 추가매수 레벨이 날마다 움직여, 어제 안 샀던 가격에 오늘
    사는 일이 생긴다.

    반환: {"units_held", "next_price", "qty", "reason"} 또는 None
    """
    atr = inp.entry_atr or inp.notion_atr
    if not atr or atr <= 0 or unit_shares <= 0 or price <= 0:
        return None

    units_held = round(held_qty / unit_shares)
    if units_held < 1 or units_held >= core.MAX_UNITS:
        return None                     # 미보유이거나 이미 만유닛

    # 기준가는 '추가매수 기준가'를 우선한다. 급등으로 창을 지나쳐 재기준한
    # 값이 여기 들어있을 수 있고, 마지막매수가는 그때 안 바뀐다.
    base = inp.pyramid_anchor or inp.last_buy_price or inp.buy_price
    if not base:
        return None
    step = core.PYRAMID_ATR_STEP * atr
    next_price = base + step
    if price < next_price:
        return None                     # 아직 다음 레벨에 도달 안 함

    if price > next_price + PYRAMID_MAX_CHASE_ATR * atr:
        # 10분 사이 여러 레벨을 건너뛸 만큼 급등했다. 나쁜 가격에 따라붙지
        # 않되, 기준가만 현재가 아래의 가장 가까운 레벨로 올려 다음 창을
        # 연다 - 안 그러면 창이 옛 가격에 얼어붙어 주가가 계속 올라도
        # 영영 1유닛에 갇힌다(가장 잘 가는 종목에서 가장 작은 포지션).
        skipped = int((price - base) // step)
        return {
            "action": "reanchor",
            "units_held": units_held,
            "new_anchor": base + skipped * step,
            "reason": (f"급등으로 {skipped}개 레벨 통과 - 매수 없이 기준가만 "
                       f"{base + skipped * step:,.0f}으로 올림"),
        }

    return {
        "action": "buy",
        "units_held": units_held,
        "next_price": next_price,
        "qty": unit_shares,
        "reason": (f"추가매수 {units_held + 1}유닛째 "
                   f"(기준 {next_price:,.0f} · 현재 {price:,.0f})"),
    }


def run_auto_pyramid(holdings: Optional[list] = None) -> None:
    """자동매매로 보유 중인 종목의 터틀 추가매수를 실주문으로 잇는다.

    운용="자동" 행만 대상으로 한다 - 다른 증권사에서 수동으로 들고 있는
    종목까지 KIS에서 사버리면 안 된다.

    상관군·전체 유닛 캡은 신규 진입과 같은 기준(get_mock_account_corr_units -
    노션 점검표 '유닛수' 합산)으로 본다.
    """
    if not _auto_trade_configured():
        return

    if _auto_trade_paused():
        logger.info("자동매매 일시정지 - 추가매수 건너뜀")
        return

    if not _within_trading_hours():
        return

    if not _is_trading_day():
        logger.info("휴장일 - 추가매수 건너뜀 (KIS 호출 생략)")
        return

    if holdings is None:
        try:
            holdings = [
                inp for _, inp in
                notion_repo.fetch_holdings(managed_by=notion_repo.MANAGED_AUTO)
            ]
        except Exception as e:              # noqa: BLE001
            logger.error("보유 종목 조회 실패 - 추가매수를 건너뜁니다: %s", e)
            return

    if not holdings:
        return

    eligible = []
    for inp in holdings:
        allowed, reason = market_turtle.buy_permission(inp.market, _today())
        if allowed:
            eligible.append(inp)
        else:
            logger.info("[%s] 추가매수 보류: %s", inp.ticker, reason)
    holdings = eligible
    if not holdings:
        return

    token = get_access_token()
    try:
        balance = get_account_balance(token)
    except Exception as e:                  # noqa: BLE001
        logger.error("잔고조회 실패 - 추가매수를 건너뜁니다: %s", e)
        return

    account_size = balance["account_size"]
    cash_remaining = balance["available_cash"]
    held = {h["ticker"]: h["qty"] for h in balance.get("holdings", [])}
    if not held or account_size <= 0:
        return

    try:
        corr = get_mock_account_corr_units(account_size, balance["holdings"])
    except CorrUnitsUnavailable:
        # 경고는 함수 안에서 이미 보냈다. 캡을 모르는 채로 추가매수하지 않는다.
        logger.info("추가매수 보류: 유닛 캡 확인 불가(노션 상관군 조회 실패)")
        return
    group_units = dict(corr["groups"])
    total_units = corr["total_units"]
    sector_map = _get_sector_map()
    try:
        pending_sells_by_ticker: dict[str, list[dict]] = {}
        for o in notion_repo.fetch_unconfirmed_sell_orders(ACCOUNT_TYPE):
            pending_sells_by_ticker.setdefault(o['ticker'], []).append(o)
    except Exception as e:
        logger.warning('미확인 매도 조회 실패 - 추가매수 보류: %s', e)
        return

    for inp in holdings:
        pending = pending_sells_by_ticker.get(inp.ticker)
        if pending:
            # 재진입한 새 포지션에 과거(이전 포지션) 매도 기록이 종목코드만으로
            # 잘못 엮이지 않도록, 이 포지션의 매수일 이후 주문만 "현재 것"으로
            # 본다 (_split_stale_pending_sells 참고).
            try:
                page_id = notion_repo.find_auto_holding_page(inp.ticker)
            except Exception as e:          # noqa: BLE001
                logger.warning('[%s] 보유종목 조회 실패 - 추가매수 보류: %s',
                               inp.ticker, e)
                continue
            pending = _linked_pending(pending, page_id)
            if pending:
                continue
        held_qty = held.get(inp.ticker, 0)
        if held_qty <= 0:
            continue


        atr = inp.entry_atr or inp.notion_atr
        if not atr:
            continue
        unit_shares = core.calc_position(atr, account_size).unit_shares

        try:
            quote = get_price_quote(token, inp.ticker)
        except Exception as e:              # noqa: BLE001
            logger.warning("[%s] 현재가 조회 실패 - 추가매수 판정 건너뜀: %s",
                           inp.ticker, e)
            continue
        price = quote["price"]

        # 투자경고종목 등 시장경보 - 그 시점 상태만 본다(영구 차단 아님).
        # get_current_price와 같은 응답에 이미 있는 mrkt_warn_cls_code를
        # 쓰므로 별도 API 호출은 없다. 필드가 없으면(market_warned=None)
        # fail-open으로 필터 없이 진행한다.
        if quote["market_warned"]:
            _notify_warning_throttled(
                _market_warned_reason_key(inp.ticker),
                f"[KIS] 투자경고종목 제외: {inp.name}",
            )
            continue

        plan = _pyramid_plan(inp, price, unit_shares, held_qty)
        if plan is None:
            continue

        if plan["action"] == "reanchor":
            # 주문은 내지 않는다. 기준가만 올려 다음 회차에 창이 열리게 한다.
            logger.info("[%s] %s", inp.ticker, plan["reason"])
            try:
                page_id = notion_repo.find_auto_holding_page(inp.ticker)
                if page_id:
                    notion_repo.set_pyramid_anchor(page_id, plan["new_anchor"])
            except Exception as e:      # noqa: BLE001
                logger.warning("[%s] 추가매수 기준가 갱신 실패 - 다음 회차에 "
                               "다시 시도합니다: %s", inp.ticker, e)
            continue

        # 상관군·전체 캡 - 이 종목 자체 상한은 _pyramid_plan이 이미 봤다.
        sector = inp.corr_group or sector_map.get(inp.ticker, "")
        if (group_units.get(sector, 0) + 1 > core.MAX_UNITS_GROUP
                or total_units + 1 > core.MAX_UNITS_TOTAL):
            _notify_failure(f"[KIS] 상관군 캡으로 추가매수 보류: {inp.name}")
            continue

        amount = plan["qty"] * price
        if amount > cash_remaining:
            _notify_failure(f"[KIS] 현금 부족으로 추가매수 보류: {inp.name}")
            continue

        result = place_market_buy_order(
            token, inp.ticker, plan["qty"],
            name=inp.name, ref_price=price,
            order_type=notion_repo.ORDER_ADD,
        )
        logger.info("추가매수: %s(%s) %d유닛째 %d주 -> %s",
                    inp.name, inp.ticker, plan["units_held"] + 1,
                    plan["qty"], result)

        if result.get("status") == "sent":
            _notify_failure(f"[KIS] ➕ {inp.name}({inp.ticker}) {plan['reason']}")
            group_units[sector] = group_units.get(sector, 0) + 1
            total_units += 1
            cash_remaining -= amount
            _record_holding_after_buy(
                token,
                {"ticker": inp.ticker, "name": inp.name, "market": inp.market,
                 "sector": sector, "price": price, "atr20": atr,
                 "unit_shares": plan["qty"]},
                result.get("order_no", ""),
            )


def _same_order_no(response_odno, wanted: str) -> bool:
    """체결 조회 응답의 odno가 우리가 보관한 주문번호와 같은 주문인지.

    주문 응답의 ODNO는 0으로 채운 10자리인데 조회 응답의 odno는 표기가
    다를 수 있어, **0 패딩 차이만** 흡수한다. 아래는 모두 "같지 않음"이다:
      - 어느 한쪽이 빈 값 - 주문번호 미확인 행이라 매칭 대상이 아니다
      - 숫자인데 0뿐인 값("0", "0000000000") - 유효한 주문번호가 아니다
        (그대로 정규화하면 둘 다 ""가 되어 서로 같아져버린다)
      - 한쪽만 숫자 - 원문이 정확히 같을 때만 인정한다

    0을 떼고 비교하지 접미사로 비교하지 않는다 - "16229"와 "0000006229"는
    여전히 다른 주문이다.
    """
    a = str(response_odno or "").strip()
    b = str(wanted or "").strip()
    if not a or not b:
        return False
    if a.isdigit() and b.isdigit():
        a, b = a.lstrip("0"), b.lstrip("0")
        return bool(a) and a == b
    return not a.isdigit() and not b.isdigit() and a == b


# ── 체결 조회 연속조회(페이징) ──────────────────────────────
#
# 모의 VTTC0081R은 한 페이지에 15건까지만 준다. 그래서 하루 주문이 15건을
# 넘으면 첫 페이지의 tr_cont가 F/M으로 오고, 예전 코드는 그 자리에서
# 보류했다 - 찾는 주문이 1페이지에 있어도 그날 체결 확인이 통째로 막혔다.
# 이제는 끝까지 모아서 대조한다.
#
# 상한을 두는 이유는 "서버가 계속 F를 돌려주는" 상황에서 호출이 무한정
# 늘어나지 않게 하는 것이다. 10페이지 = 하루 150건으로, 이 계좌의 하루
# 주문량(신규 상한 + 추가매수 4 + 보유 종목 수 + 거부·재시도)보다 한참 크다.
CCLD_MAX_PAGES = 10
# 페이지 사이 간격. 모의투자 유량 제한이 빡빡해 연속 호출이 막힐 수 있다.
CCLD_PAGE_INTERVAL_SECONDS = 0.5


def _ccld_continuation_keys(data: dict, resp_headers) -> tuple[str, str]:
    """다음 페이지 요청에 넣을 (CTX_AREA_FK100, CTX_AREA_NK100).

    KIS는 이 값을 응답 **본문**(`ctx_area_fk100`/`ctx_area_nk100`)으로 준다.
    헤더로 오는 경우도 있다는 보고가 있어 본문에 없으면 헤더도 본다 -
    실제 응답을 양쪽 다 확인하지는 못했으므로 둘 다 받아들인다.

    어느 쪽에서도 못 찾으면 다음 페이지를 요청할 수 없다. 이때 모아둔
    일부 페이지로 판정하면 "없음 = 미체결"을 틀리게 단정할 수 있으므로
    보류시킨다(이 모듈의 fail-closed 원칙).
    """
    def _pick(key: str) -> str:
        for source in (data, resp_headers):
            if source is None:
                continue
            try:
                value = source.get(key)
                if value is None:
                    value = source.get(key.upper())
            except Exception:           # noqa: BLE001 - dict이 아닌 응답 방어
                continue
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""

    # NK100이 다음 페이지 위치다 - 이게 없으면 진행 자체가 불가능하다.
    # FK100은 빈 값으로 오는 경우가 있어 비어도 그대로 넘긴다.
    next_key = _pick("ctx_area_nk100")
    if not next_key:
        raise RuntimeError(
            "체결 조회 연속조회 키 없음 - 전체 내역 확인 전 처리 보류")
    return _pick("ctx_area_fk100"), next_key


def get_order_execution(access_token: str, order_no: str,
                        *, order_day: Optional[date] = None,
                        tracking_identity: Optional[dict] = None) -> dict | None:
    """지정일(기본 오늘) 주문 체결 조회. 체결 전이거나 못 찾으면 None.

    tr_cont가 F/M이면 연속조회로 끝까지 모은 뒤 대조한다 - 일부 페이지만
    보고 "못 찾음"으로 판정하지 않는다. 상한 초과·중간 실패는 예외로
    올려 호출자가 보류·경고하게 한다.
    """
    app_key = os.environ["KIS_APP_KEY"]
    app_secret = os.environ["KIS_APP_SECRET"]
    cano, acnt_prdt_cd = _parse_account(os.environ["KIS_ACCOUNT"])
    if tracking_identity:
        if (tracking_identity.get('account_type') != ACCOUNT_TYPE
                or tracking_identity.get('order_side') != '매수'
                or not tracking_identity.get('account_key')
                or tracking_identity['account_key'] != tracking_account_key()):
            raise ValueError('추적 주문 계좌/매매 구분 불일치')
    today = (order_day or _today()).strftime("%Y%m%d")

    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {access_token}",
        "appkey": app_key,
        "appsecret": app_secret,
        "tr_id": INQUIRE_CCLD_TR_ID,
    }
    params = {
        "CANO": cano,
        "ACNT_PRDT_CD": acnt_prdt_cd,
        "INQR_STRT_DT": today,
        "INQR_END_DT": today,
        "SLL_BUY_DVSN_CD": "00",
        "INQR_DVSN": "00",
        "PDNO": "",
        "CCLD_DVSN": "00",
        "ORD_GNO_BRNO": "",
        "ODNO": "",
        "INQR_DVSN_3": "00",
        "INQR_DVSN_1": "",
        "CTX_AREA_FK100": "",
        "CTX_AREA_NK100": "",
    }
    rows: list[dict] = []
    ctx_fk = ctx_nk = ""
    cont_flag = ""                      # 2페이지부터 요청 헤더 tr_cont='N'

    for page in range(1, CCLD_MAX_PAGES + 1):
        if page > 1:
            time.sleep(CCLD_PAGE_INTERVAL_SECONDS)

        page_headers = dict(headers)
        if cont_flag:
            page_headers["tr_cont"] = cont_flag
        page_params = dict(params)
        page_params["CTX_AREA_FK100"] = ctx_fk
        page_params["CTX_AREA_NK100"] = ctx_nk

        resp = requests.get(
            f"{BASE_URL}/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
            headers=page_headers,
            params=page_params,
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()

        # 오류 응답을 "아직 못 찾음(=미체결)"과 구분하지 않으면 조회 자체가
        # 실패했을 때도 조용히 "미체결"로 해석해 알림 없이 계속 재시도만 하게
        # 된다(당일엔 다음 전날-미완료 검사 전까지 티가 안 남). 여기서 확실히
        # 예외로 올려 호출자가 알림을 보내게 한다. 2페이지 이후에 실패해도
        # 같다 - 모아둔 앞 페이지로 판정하지 않는다.
        if data.get('rt_cd') != '0':
            raise RuntimeError(
                f"체결 조회 응답 오류({page}페이지): "
                f"{data.get('msg1', '알 수 없는 오류')}")
        if not isinstance(data.get('output1'), list):
            raise RuntimeError(f'체결 조회 내역이 유효하지 않습니다({page}페이지)')

        rows.extend(data["output1"])

        if resp.headers.get('tr_cont', '') not in ('F', 'M'):
            break                       # D/E/빈값 = 마지막 페이지
        if page == CCLD_MAX_PAGES:
            raise RuntimeError(
                f'체결 조회 연속조회 상한({CCLD_MAX_PAGES}페이지) 초과 - '
                '전체 내역 확인 전 처리 보류')
        ctx_fk, ctx_nk = _ccld_continuation_keys(data, resp.headers)
        cont_flag = 'N'

    if page > 1:
        logger.info("체결 조회 연속조회 %d페이지 · 누적 %d건 (조회일 %s)",
                    page, len(rows), today)
    matched = [row for row in rows if _same_order_no(row.get("odno"), order_no)]
    # 같은 주문번호가 두 행 이상이면 어느 쪽이 그 주문인지 우리가 정할 수
    # 없다 - 넘겨짚고 청산하느니 보류시킨다(이 모듈의 fail-closed 원칙).
    if len(matched) > 1:
        raise RuntimeError('체결 조회에 같은 주문번호가 여러 건 - 수동 확인 필요')
    if not matched:
        # "주문번호를 아예 못 찾음"과 "찾았는데 아직 미체결"은 원인이 전혀
        # 다르다(전자는 조회 범위·번호 표기 문제일 수 있다). 호출자에게는
        # 똑같이 None이지만 로그로는 구분해 남긴다.
        logger.info("체결 조회: 주문번호 미발견 (조회 %d건, 조회일 %s)",
                    len(rows), today)
        return {'state': 'not_found'} if tracking_identity else None

    row = matched[0]
    if tracking_identity:
        return _tracking_execution_row(row, tracking_identity, today)
    filled_qty = int(row.get("tot_ccld_qty") or 0)
    if filled_qty <= 0:
        return None
    return {
        "filled_qty": filled_qty,
        "avg_price": float(row.get("avg_prvs") or 0),
    }


def tracking_account_key():
    """Opaque configuration binding, never store account numbers or credentials."""
    import hashlib
    account, key = os.environ.get('KIS_ACCOUNT', ''), os.environ.get('KIS_APP_KEY', '')
    return hashlib.sha256((account + '|' + key).encode()).hexdigest() if account and key else ''


def _tracking_execution_row(row, expected, day):
    if (row.get('pdno') != expected['ticker'] or row.get('sll_buy_dvsn_cd') != '02'
            or row.get('ord_dt') != day):
        raise ValueError('추적 주문 종목/매수 구분/주문일 불일치')
    requested = float(row.get('ord_qty', 'nan'))
    filled = float(row.get('tot_ccld_qty', 'nan'))
    price = float(row.get('avg_prvs') or 0)
    if (not _valid_sell_qty(requested) or requested != expected.get('order_qty')
            or not math.isfinite(filled) or filled < 0 or not filled.is_integer()
            or filled > requested or (filled > 0 and not _is_valid_price(price))):
        raise ValueError('추적 주문 체결수량/체결가 증빙 불일치')
    return {'state': 'full' if filled == requested else ('partial' if filled else 'unfilled'),
            'filled_qty': int(filled), 'avg_price': price}


# ── 자금 게이트 ─────────────────────────────────────────────

def _balance_error_detail(data) -> str:
    """잔고조회 실패 응답에서 원인 판별에 필요한 값만 뽑는다.

    KIS 응답 원문이나 output 안의 값(보유종목·평가금액·계좌번호)을 통째로
    남기면 로그에 계좌 정보가 실린다. 여기서는 오류 코드와 구조(타입·건수)만
    남기고, 이 문자열은 그대로 예외 메시지에도 들어가므로 둘 다 같은 규칙이다.
    """
    if not isinstance(data, dict):
        return f"응답 형식={type(data).__name__}"

    def _shape(key: str) -> str:
        # 키가 아예 빠진 응답과 None으로 온 응답은 다르다 - 둘을 뭉뚱그리면
        # 다음에 같은 로그를 보고 또 헤매게 된다.
        if key not in data:
            return "없음"
        value = data[key]
        if isinstance(value, list):
            return f"list({len(value)}건)"
        if isinstance(value, dict):
            return "dict"
        return type(value).__name__

    msg1 = str(data.get("msg1") or "").replace("\n", " ").strip()[:200]
    return (f"rt_cd={data.get('rt_cd')!r} msg_cd={data.get('msg_cd')!r} "
            f"msg1={msg1!r} output1={_shape('output1')} "
            f"output2={_shape('output2')}")


def get_account_balance(access_token: str) -> dict:
    """모의투자 잔고조회 API로 계좌평가액·가용현금·보유종목을 실시간 조회한다.

    반환: {"account_size": 총평가금액, "available_cash": D+2 정산금액,
           "deposit_total": 예수금총금액,
           "holdings": [{"ticker","qty","sellable"}, ...]}  (이 모의계좌 자체 보유분)

    available_cash는 예수금총금액(dnca_tot_amt)이 아니라 가수도정산금액
    (prvs_rcdl_excc_amt = D+2 정산금액)이다. 주식은 T+2 결제라 오늘·어제
    매수한 금액이 예수금에서 아직 안 빠져 있어서, dnca_tot_amt를 가용현금으로
    쓰면 이미 써버린 돈을 또 쓸 수 있다고 착각한다. 2026-08-24 실측:
    dnca_tot_amt 6,264,672원인데 D+2 정산은 -966,123원 - 723만원을 과대평가해
    자금 게이트가 통과시킨 주문마다 KIS가 "주문가능금액이 부족합니다"로
    거부했고, 그때마다 카톡 경고와 종목별 거부 스트라이크만 쌓였다.

    holdings의 sellable은 주문가능수량(ord_psbl_qty)이다. 이미 낸 매도가
    미체결로 걸려 있으면 이 값이 줄어들므로, 자동매도는 hldg_qty가 아니라
    이 값을 보고 "이미 팔았는지"를 판단한다 - 노션 장부가 아니라 증권사
    잔고가 원본이라 중복 매도를 구조적으로 막아준다.
    """
    app_key = os.environ["KIS_APP_KEY"]
    app_secret = os.environ["KIS_APP_SECRET"]
    cano, acnt_prdt_cd = _parse_account(os.environ["KIS_ACCOUNT"])

    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {access_token}",
        "appkey": app_key,
        "appsecret": app_secret,
        "tr_id": INQUIRE_BALANCE_TR_ID,
    }
    params = {
        "CANO": cano,
        "ACNT_PRDT_CD": acnt_prdt_cd,
        "AFHR_FLPR_YN": "N",
        "OFL_YN": "",
        "INQR_DVSN": "02",
        "UNPR_DVSN": "01",
        "FUND_STTL_ICLD_YN": "N",
        "FNCG_AMT_AUTO_RDPT_YN": "N",
        "PRCS_DVSN": "00",
        "CTX_AREA_FK100": "",
        "CTX_AREA_NK100": "",
    }
    def _call():
        resp = requests.get(
            f"{BASE_URL}/uapi/domestic-stock/v1/trading/inquire-balance",
            headers=headers,
            params=params,
            timeout=10,
        )
        resp.raise_for_status()
        return resp

    # 재시도는 네트워크 호출까지만이다. 아래 응답 검증(rt_cd·output 형태·
    # 연속조회 필요)은 재시도 대상이 아니라 그대로 예외로 올려 보류시킨다.
    resp = _read_with_retry("잔고조회", _call)
    data = resp.json()

    # 오류/불완전 응답을 빈 잔고로 해석하면 청산을 잘못 확정할 수 있다.
    if (not isinstance(data, dict) or data.get('rt_cd') != '0'
            or not isinstance(data.get('output1'), list)
            or not data.get('output2')):
        # 실패 사유를 남긴다. 예전에는 "유효하지 않습니다" 한 줄뿐이라 KIS가
        # 무엇을 돌려줬는지 알 수 없었다(2026-11-18부터 매 회차 이 줄로
        # 자동매수·자동매도가 통째로 보류됐는데도 원인 판별이 안 됐다).
        detail = _balance_error_detail(data)
        logger.error("잔고 조회 응답 검증 실패 - %s", detail)
        raise RuntimeError(f'잔고 조회 응답이 유효하지 않습니다 ({detail})')
    if resp.headers.get('tr_cont', '') in ('F', 'M'):
        raise RuntimeError('잔고 연속조회 필요 - 전체 잔고 확인 전 처리 보류')
    output2 = data.get("output2") or [{}]
    row = output2[0]
    holdings = [
        {
            "ticker": h.get("pdno", ""),
            "qty": int(float(h.get("hldg_qty") or 0)),
            "sellable": int(float(h.get("ord_psbl_qty") or 0)),
        }
        for h in data.get("output1") or []
        if int(float(h.get("hldg_qty") or 0)) > 0
    ]
    deposit_total = float(row.get("dnca_tot_amt") or 0)
    # D+2 정산금액이 실제로 쓸 수 있는 현금이다. 미결제 매수가 예수금보다
    # 많으면 음수가 나오므로(=이미 초과 투자) 0으로 깎는다.
    settled = row.get("prvs_rcdl_excc_amt")
    if settled is None:
        # 이 칸이 없는 응답은 본 적이 없다. 그래도 비면 예수금으로 물러서되
        # 과대평가 위험을 로그로 남긴다 (조용히 넘어가면 안 되는 값이다).
        logger.warning("잔고 응답에 가수도정산금액(prvs_rcdl_excc_amt)이 없습니다 "
                       "- 예수금총금액으로 대체합니다 (과대평가 가능)")
        available_cash = deposit_total
    else:
        available_cash = max(0.0, float(settled))

    logger.info("계좌: 평가액 %s원 · 가용현금(D+2) %s원 (예수금총액 %s원)",
                f"{float(row.get('tot_evlu_amt') or 0):,.0f}",
                f"{available_cash:,.0f}", f"{deposit_total:,.0f}")

    return {
        "account_size": float(row.get("tot_evlu_amt") or 0),
        "available_cash": available_cash,
        "deposit_total": deposit_total,
        "holdings": holdings,
    }


# 장중 경로가 업종 맵을 "오래됐다"고 다시 만들지 않게 하는 한계값.
# 재생성은 KRX 로그인이 필요한데(아래 _get_sector_map 주석 참고) 장중
# 워크플로에는 KRX 자격증명이 없다. 이 값은 "너무 낡았으니 사람이 보라"는
# 경고 기준일 뿐, 맵을 버리는 기준이 아니다.
SECTOR_MAP_WARN_AGE_DAYS = 14
WARN_STALE_SECTOR_MAP = "업종 맵 오래됨"


def _get_sector_map() -> dict[str, str]:
    """캐시된 업종 맵(data/sector_map.json)을 **읽기만** 한다. 상관군 구분용.

    상관군(corr_group)은 노션에 사람이 직접 매기는 값이라 시스템이 미리
    알 수 없다 (intraday_watch.py의 _unit_suffix와 같은 전제). 업종을
    대용으로 쓴다. 못 불러오면 빈 dict - 그 경우 노션 상관군 키로만 센다.

    **재생성하지 않는다(나이와 무관).** 재생성은 KRX 지수 목록 조회가
    필요하고 그 엔드포인트는 로그인을 요구한다 - 자격증명 없이 부르면
    KRX가 `HTTP 400 "LOGOUT"`을 돌려주고, 그게 JSON이 아니라서 pykrx가
    빈 DataFrame으로 떨어진 뒤 `KeyError: '시장'`이 된다(2026-10-06 확인).
    장중(auto-trade) 워크플로에는 KRX_ID/KRX_PW가 없으므로 시도해봐야
    매번 실패하고, 지수 목록을 종목마다 훑느라 회차 시간만 길게 먹는다.
    맵 생성은 자격증명이 있는 야간 스캔(nightly-scan)이 하고 결과
    파일(data/sector_map.json)을 커밋한다.

    캐시가 SECTOR_MAP_WARN_AGE_DAYS보다 오래되면 하루 한 번 경고한다 -
    신규 상장·업종 변경이 반영되지 않은 상태로 돌고 있다는 뜻이다.
    """
    try:
        import screener
        cached = screener.read_sector_map_cache()
    except Exception as e:                  # noqa: BLE001
        logger.warning("업종 맵을 불러오지 못했습니다 (%s) - 노션 상관군 "
                       "키로만 집계합니다", e)
        return {}

    if cached is None:
        logger.warning("업종 맵 캐시가 없습니다 - 노션 상관군 키로만 집계합니다")
        return {}

    built_on, mapping = cached
    age = (_today() - built_on).days
    if age > SECTOR_MAP_WARN_AGE_DAYS:
        _notify_warning_throttled(
            WARN_STALE_SECTOR_MAP,
            f"[KIS] ⚠ 업종 맵이 {age}일째 갱신되지 않았습니다 "
            f"(기준일 {built_on}). 신규 상장·업종 변경이 상관군 집계에 "
            f"반영되지 않습니다 - 야간 스캔의 업종 맵 생성을 확인하세요.",
            window_seconds=86400,           # 하루 한 번
        )
    return mapping


class CorrUnitsUnavailable(RuntimeError):
    """상관군·전체 유닛 집계를 확인할 수 없다 - 캡 판정 불가.

    호출부는 이 예외를 "모르면 사지 않는다"로 처리한다. 반환값으로 0을
    돌려주면 호출부가 그걸 "0유닛"으로 읽어 캡이 조용히 풀리므로,
    판단 불가를 값이 아니라 예외로 전달한다.
    """


def get_mock_account_corr_units(account_size: float, holdings: list[dict]) -> dict:
    """자동매매(운용="자동") 점검표 행의 '유닛수' 칼럼을 상관군별로 합산한다.

    예전엔 KIS 잔고(보유수량)를 오늘 기준 ATR·계좌평가액으로 역산해서
    유닛을 냈다("보유수량 ÷ 오늘 기준 유닛주수"). 매수 시점 이후 ATR이나
    계좌평가액이 달라지면(가격이 크게 오른 종목일수록 오늘 기준 유닛주수가
    작게 나와 역산값이 실제보다 커지거나 작아진다) 이 재계산값이 실제
    매수했던 유닛수와 어긋난다. 2026-08-27 오후 GS(상관군 1유닛만 있음)에
    "상관군 캡으로 추가매수 보류"가 30분 안에 3번 연달아 뜬 게 이 드리프트로
    의심된다. 노션 점검표의 '유닛수'는 add_auto_holding_units()가 추가매수
    때마다 정확히 갱신하는 원본 값이라 매번 재계산하는 것보다 진실에 가깝다.

    account_size·holdings 파라미터는 호출부(select_buy_candidates·
    run_auto_pyramid)를 그대로 두기 위해 시그니처만 유지한다 - 이 함수
    안에서는 쓰지 않는다.

    노션 조회가 실패하면 **CorrUnitsUnavailable을 올린다(fail-closed)**.
    예전에는 {"total_units": 0.0, "groups": {}}로 fail-open 했는데, 그러면
    상관군 캡뿐 아니라 **전체 캡까지 같이 풀린다** - total_units가 0으로
    돌아와 `total_units + 1 > MAX_UNITS_TOTAL` 판정이 실제 보유(예: 10유닛)와
    무관해지기 때문이다. 당시 주석은 "전체 캡만 적용"이라고 했지만 실제로는
    두 캡 모두 무효였다. 같은 함수 안의 다른 노션 조회
    (count_success_orders_today)가 "모르면 주문 중단"인데 여기만 반대 방향인
    것도 일관성이 없었다.

    호출부는 이 예외를 받아 **그 회차의 신규 진입·추가매수를 통째로
    건너뛴다**. 자동매도(run_auto_sell)는 이 함수를 쓰지 않으므로 영향이 없다 -
    못 파는 쪽이 더 위험하다는 기존 원칙 그대로다.

    카톡 경고는 예전과 같다(WARN_NOTION_CORR_FAILED, 1시간 억제).

    반환: {"total_units": float, "groups": {상관군명: units}} (예전과 같은 모양)
    """
    try:
        auto_holdings = notion_repo.fetch_holdings(managed_by=notion_repo.MANAGED_AUTO)
    except Exception as e:                  # noqa: BLE001
        logger.error("노션 상관군 조회 실패 - 이번 회차 신규매수·추가매수를 "
                     "건너뜁니다(캡을 모르는 채로 주문하지 않는다): %s", e)
        _notify_warning_throttled(
            WARN_NOTION_CORR_FAILED,
            f"[KIS] ⚠ 노션 상관군 조회 실패 - 유닛 캡을 확인할 수 없어 "
            f"이번 회차 신규매수·추가매수를 건너뜁니다: {e}",
        )
        raise CorrUnitsUnavailable(str(e)) from e

    # 상관군 키가 두 어휘로 갈린다:
    #   - 집계·추가매수는 노션 '상관군'(사람이 쓰는 자유 텍스트: 반도체, 전력기기…)
    #   - 신규매수 후보의 sector는 스캔 CSV = 업종 맵(KRX 지수 업종명: 전기전자…)
    # 그래서 보유를 '반도체'로 적어두면 집계는 {'반도체': 6}인데 반도체 후보의
    # sector는 '전기전자'라 groups.get('전기전자', 0) == 0이 되어, 같은 리스크
    # 군인데 캡을 통과한다. 두 키 **모두에** 더해 어느 어휘로 물어도 같은
    # 유닛이 잡히게 한다(같은 값이면 한 번만, 빈 값은 제외).
    #
    # 전체 유닛은 **한 번만** 더한다 - 이건 키와 무관한 포지션 수다.
    # 맵을 못 읽으면(빈 dict) 노션 키만으로 센다(기존 동작 유지).
    sector_map = _get_sector_map()

    total = 0.0
    groups: dict[str, float] = {}
    dual: list[str] = []
    for _, inp in auto_holdings:
        units = float(inp.units or 0)
        total += units
        keys = {k for k in (inp.corr_group, sector_map.get(inp.ticker, "")) if k}
        for key in keys:
            groups[key] = groups.get(key, 0.0) + units
        if len(keys) > 1:
            dual.append(f"{inp.name}({inp.ticker}) {'/'.join(sorted(keys))}")

    # 디버그용 - 다음에 또 상관군 캡 오탐이 의심되면 이 로그로 바로
    # 확인한다(실제로 몇 유닛으로 집계됐는지).
    logger.info("상관군 유닛 집계(노션+업종맵): 전체 %.2f · 상관군 %s",
                total, {g: round(u, 2) for g, u in groups.items()})
    if dual:
        # 두 어휘가 갈린 종목 - 사람이 노션 상관군을 맵 업종명과 맞추면 사라진다.
        logger.info("상관군 이중 집계(노션≠업종맵) %d종목: %s",
                    len(dual), ", ".join(dual))

    return {"total_units": total, "groups": groups}


def _track_no_entry(candidate: dict, reason: str,
                    category: str = breakout_tracker.OUTCOME_NOT_ORDERED) -> None:
    """돌파 후 미진입 추적에 "주문을 내지 않았다"는 실제 실행 결과를 남긴다.

    여기서 남기는 건 **실제로 일어난 일**뿐이다 - 게이트가 막았다는
    사실과 그 사유. 추정하거나 대표 사유로 뭉뚱그리지 않는다.

    실패·미설정은 breakout_tracker 안에서 흡수된다. 이 호출의 성패는
    매수 판정·주문 경로에 아무 영향을 주지 않는다 (반환값도 안 본다).
    """
    ticker = str(candidate.get("ticker") or "").strip()
    if ticker:
        breakout_tracker.record_no_entry(ticker, reason, category=category)


def _track_no_entry_all(candidates: list[dict], reason: str,
                        category: str = breakout_tracker.OUTCOME_NOT_ORDERED) -> None:
    """후보 전체가 같은 사유로 한 번에 막힌 경우 (일일 상한 0 등)."""
    for candidate in candidates:
        _track_no_entry(candidate, reason, category)


def select_buy_candidates(access_token: str, candidates: list[dict]) -> list[dict]:
    """매수 후보를 자금 게이트로 거른다. 실제 주문은 걸지 않는다 (호출자 몫).

    candidates 원소: {"ticker","name","price","atr20","gap_atr","sector",
                     "value_avg_20"}
        (intraday_watch.py의 judge() 결과 dict와 같은 모양)

    상관군 캡의 기준(현재 보유 유닛)은 항상 이 함수 안에서 구한다
    (get_mock_account_corr_units) - 외부에서 넘겨받지 않는다. 그래서 이
    값이 "결측이라 조용히 스킵"될 길이 없다. get_mock_account_corr_units가
    노션 점검표(운용="자동")의 '유닛수'를 집계하는 것이지 실계좌(수동·
    터틀외) 보유를 섞는 게 아니다 - 자동매매 소관만 본다는 원칙은 그대로다.

    순서: 갭 오름차순 정렬 → 이미 보유 중인지 확인 → 가격 상한 →
          유동성(20일 평균 거래대금) → 유닛금액 비율(핵심 게이트) →
          상관군 캡 → 가용현금 → 일일 주문 상한.
    막힌 종목은 사유별로 기존 카톡 알림 경로로 통지하고 다음 순위로 넘어간다.
    한 번의 호출 안에서 여러 종목이 선정되면, 그만큼 유닛·현금 여력을
    누적해서 소모한다 (같은 상관군 후보를 연달아 다 뽑아버리는 일이 없게).
    반환: 통과한 후보 리스트 (각 원소에 "unit_shares" 추가), 갭 오름차순 그대로.
    """
    if MAX_ORDERS_PER_DAY == 0:
        # 일일 상한 자체가 0(신규매수 운영 보류)이면 후보별 가격·현금
        # 검사와 거절 알림 없이 바로 빈 목록을 반환한다. 상한이 3처럼
        # 정상값일 때 남은 자리(remaining_slots)가 소진돼 0이 되는 경우와는
        # 다르다 - 그쪽은 기존 후보별 검사·알림 흐름을 그대로 탄다.
        logger.info("신규매수 운영 보류: 일일 상한 0")
        _track_no_entry_all(candidates, "신규매수 일일 상한 0 (운영 보류)",
                            breakout_tracker.OUTCOME_CAP)
        return []

    balance = get_account_balance(access_token)
    account_size = balance["account_size"]
    try:
        pending_sell_tickers = {o['ticker'] for o in
                               notion_repo.fetch_unconfirmed_sell_orders(ACCOUNT_TYPE)}
    except Exception as e:
        _notify_warning_throttled(WARN_ORDER_STATUS_UNKNOWN,
                                  f'[KIS] 미확인 매도 조회 실패 - 신규매수 보류: {e}')
        _track_no_entry_all(candidates, "미확인 매도 조회 실패 - 신규매수 보류")
        return []

    try:
        corr = get_mock_account_corr_units(account_size, balance["holdings"])
    except CorrUnitsUnavailable:
        # 경고는 함수 안에서 이미 보냈다. 캡을 모르는 채로 새 포지션을 열지 않는다.
        logger.info("신규매수 보류: 유닛 캡 확인 불가(노션 상관군 조회 실패)")
        _track_no_entry_all(candidates,
                            "유닛 캡 확인 불가(노션 상관군 조회 실패) - 신규매수 보류")
        return []
    if balance["holdings"] and not corr["groups"]:
        _notify_warning_throttled(
            WARN_NO_SECTOR_MAP,
            "[KIS] ⚠ 업종 맵 없이 실행됨 - 상관군별 캡 미적용(전체 캡만 적용)",
        )

    # 1. 갭 오름차순 정렬 - core.sort_by_gap()을 쓴다. app.py·intraday_watch.py와
    #    같은 정렬을 세 군데서 각자 구현하던 걸 core.py 한 곳으로 모았다.
    ordered = core.sort_by_gap(candidates)

    # 이번 호출에서 선정되는 종목만큼 실시간으로 깎아가며 다음 후보를 본다.
    group_units = dict(corr["groups"])
    total_units = corr["total_units"]
    cash_remaining = balance["available_cash"]

    # 일일 주문 상한도 노션 조회 기준 (fail-closed). 조회 자체가 실패하면
    # "0건"으로 간주해 진행하지 않고, 이번 라운드는 통째로 건너뛴다.
    try:
        already_success = notion_repo.count_success_orders_today(_today(), ACCOUNT_TYPE)
    except Exception as e:                  # noqa: BLE001
        logger.error("노션 주문 상태 조회 실패 - fail-closed로 이번 라운드를 건너뜁니다: %s", e)
        _notify_warning_throttled(
            WARN_ORDER_STATUS_UNKNOWN,
            "[KIS] ⚠ 주문 상태 조회 실패 — 안전을 위해 주문 중단",
        )
        _track_no_entry_all(candidates, "주문 상태 조회 실패 - 안전을 위해 주문 중단")
        return []

    remaining_slots = max(0, MAX_ORDERS_PER_DAY - already_success)

    # 현금 게이트를 루프 **앞으로** 당긴다. 가용현금이 어떤 후보의 1유닛
    # 금액에도 못 미치면 이번 회차엔 살 수 있는 종목이 아예 없다 - 후보를
    # 하나씩 돌며 같은 사유로 수십 통을 보낼 이유가 없고, 종목마다 노션
    # 보유 조회(find_auto_holding_page)를 하는 비용도 들일 이유가 없다.
    #
    # 판정은 순수 산술이라 추가 조회가 없다. 6번 게이트(비용 미포함)와
    # 같은 기준으로 **가장 싼** 1유닛과 비교하므로, 여기서 끊는 경우는
    # 루프를 돌아도 전부 현금에서 막혔을 경우뿐이다(살 수 있었던 후보를
    # 건너뛰지 않는 방향).
    unit_amounts: dict[str, float] = {}
    for c in ordered:
        try:
            shares = core.calc_position(c["atr20"], account_size).unit_shares
        except Exception:                   # noqa: BLE001 - ATR 이상 등
            continue
        if shares > 0:
            unit_amounts[c["ticker"]] = shares * c["price"]

    if unit_amounts and cash_remaining < min(unit_amounts.values()):
        cheapest = min(unit_amounts.values())
        logger.info("신규매수 보류: 가용현금 %s원 < 최소 1유닛 %s원 "
                    "(후보 %d종목 전부 현금에서 막힘)",
                    f"{cash_remaining:,.0f}", f"{cheapest:,.0f}", len(ordered))
        _notify_warning_throttled(
            WARN_NEW_BUY_NO_CASH,
            f"[KIS] 신규매수 보류 - 현금 부족 (가용 {cash_remaining:,.0f}원 · "
            f"가장 싼 1유닛 {cheapest:,.0f}원)\n"
            f"후보 {len(ordered)}종목이 모두 현금에서 막혀 이번 회차는 "
            f"종목별 검사를 건너뜁니다. 청산으로 현금이 생기면 재개됩니다.",
        )
        # 추적 기록은 종목별로 남긴다 - 카톡을 묶는 대신 여기 상세가 남는다.
        for c in ordered:
            need = unit_amounts.get(c["ticker"])
            detail = (f"필요 {need:,.0f}원 · " if need is not None else "")
            _track_no_entry(
                c, f"현금 부족({detail}가용 {cash_remaining:,.0f}원)",
                breakout_tracker.OUTCOME_CASH)
        return []

    # 루프에서 쌓아 뒀다가 마지막에 한 통으로 보낸다 (_notify_new_buy_rejections).
    # "시장·계좌 상태라 못 산다"만 여기 담는다 - 조회 실패·데이터 이상은
    # 기존 즉시 알림(_notify_failure)을 그대로 쓴다.
    rejections: list[tuple[str, str]] = []

    selected: list[dict] = []
    for c in ordered:
        name, price, atr = c["name"], c["price"], c["atr20"]
        if c['ticker'] in pending_sell_tickers:
            logger.info('[%s] 미확인 매도 기록 - 신규매수 보류', name)
            _track_no_entry(c, "미확인 매도 기록 있음 - 신규매수 보류")
            continue

        # 2. 이미 보유 중인 종목인지 확인 - 아래 5번 상관군 캡은 "이 종목의
        #    기존 유닛은 0"을 전제로 계산한다(stock_units_after = 1). 이미
        #    자동으로 보유 중인 종목이 워치리스트에 다시 걸리면(예: 보유
        #    중 새 20일 고가에 재차 근접) 그 전제가 깨져 유닛 캡을 우회하게
        #    된다. 특히 이번 회차에 손절/추세청산으로 매도를 접수했지만
        #    아직 체결 확인 전인 종목도 노션엔 여전히 "보유"로 남아 있어
        #    (SELL_CONFIRMATION.md 참고) 여기서 함께 걸러진다 - 매도 확인이
        #    끝나기 전에 신규매수 경로로 같은 종목에 다시 들어가면 안 된다.
        #    추가매수는 run_auto_pyramid의 소관이라 여기서는 그냥 다음
        #    후보로 넘어간다. 조회 자체가 실패하면(이미 보유 중인지 확인
        #    불가) fail-closed로 이 종목만 보류한다 - "모르면 새 포지션을
        #    열지 않는다"가 안전한 방향이다.
        try:
            already_held = bool(notion_repo.find_auto_holding_page(c["ticker"]))
        except Exception as e:                  # noqa: BLE001
            msg = f"[KIS] 주문 직전 재검증 - 기존 보유 여부 확인 실패, 신규매수 보류: {name}"
            logger.warning("%s: %s", msg, e)
            _notify_failure(msg)
            _track_no_entry(c, "기존 보유 여부 확인 실패 - 신규매수 보류")
            continue
        if already_held:
            logger.info("[%s] 이미 자동 보유 중 - 신규매수 후보에서 제외"
                        "(추가매수는 run_auto_pyramid 소관)", name)
            _track_no_entry(c, "이미 자동 보유 중 - 신규매수 대상 아님")
            continue

        # 3. 가격 상한
        if price > MAX_STOCK_PRICE:
            logger.info("[%s] 가격 상한 초과", name)
            rejections.append(("가격 상한 초과", name))
            _track_no_entry(c, f"가격 상한 초과(상한 {MAX_STOCK_PRICE:,.0f}원)")
            continue

        # 3-1. 유동성 - 20일 평균 거래대금이 자동매수 기준(5억) 미만이면 제외.
        #    야간 스캔은 감시 기준(3억)까지 기록하므로 3~5억 종목도 여기까지
        #    올 수 있다 - 그 종목은 관찰 알림만 받고 매수하지 않는다.
        #    값이 없거나 무효면(구버전 알림 이력 등) fail-closed로 제외한다.
        #    가격 상한처럼 조회 없는 산술 게이트다.
        if not core.is_buy_liquid(c.get("value_avg_20")):
            value_20 = core.valid_trading_value(c.get("value_avg_20"))
            shown = f"{value_20 / 1e8:.1f}억" if value_20 is not None else "확인불가"
            logger.info("[%s] 유동성 미달(20일 %s)", name, shown)
            rejections.append(("유동성 미달", name))
            _track_no_entry(
                c, f"유동성 미달(20일 {shown} < "
                   f"{core.BUY_MIN_TRADING_VALUE / 1e8:.0f}억)")
            continue

        # 4. 유닛금액 과다 - 핵심 게이트. 유닛주수는 스캔 시점 값을 재사용하지
        #    않고 지금 막 조회한 실시간 계좌평가액으로 core.calc_position을
        #    다시 호출한다 ("이 계좌 규모로 감당되는가"는 지금 기준이어야 함).
        unit_shares = core.calc_position(atr, account_size).unit_shares
        if unit_shares <= 0:
            _notify_failure(f"[KIS] 유닛 계산 불가(ATR 이상): {name}")
            _track_no_entry(c, "유닛 계산 불가(ATR 이상)")
            continue
        unit_amount = unit_shares * price
        ratio = unit_amount / account_size if account_size > 0 else float("inf")
        if ratio > MAX_UNIT_RATIO:
            # 1000만원 안팎 계좌에서는 ATR%가 낮은(=변동성 작은) 종목일수록
            # 유닛주수가 커져 유닛금액도 커진다. 여기서 자주 걸리는 건
            # 버그가 아니라 계좌 규모 대비 종목이 안 맞는다는 의도된 신호다.
            logger.info("[%s] 유닛금액 과다(계좌 %.1f%%)", name, ratio * 100)
            rejections.append(("유닛금액 과다", name))
            _track_no_entry(c, f"유닛금액 과다(계좌 {ratio * 100:.1f}%)")
            continue

        # 5. 상관군 캡 (종목당 4유닛 · 상관군당 6유닛 · 전체 12유닛)
        #    위 2번에서 이미 보유 중인 종목을 걸렀으므로 이 종목 자체의
        #    기존 유닛은 0이다.
        sector = c.get("sector", "")
        stock_units_after = 1
        group_units_after = group_units.get(sector, 0) + 1
        total_units_after = total_units + 1
        if (stock_units_after > core.MAX_UNITS
                or group_units_after > core.MAX_UNITS_GROUP
                or total_units_after > core.MAX_UNITS_TOTAL):
            logger.info("[%s] 상관군 캡", name)
            rejections.append(("상관군 캡", name))
            _track_no_entry(
                c,
                f"상관군 캡(상관군 {sector or '미분류'} "
                f"{group_units_after:g}/{core.MAX_UNITS_GROUP} · "
                f"전체 {total_units_after:g}/{core.MAX_UNITS_TOTAL})",
                breakout_tracker.OUTCOME_CAP,
            )
            continue

        # 6. 현금 부족 - 마지막 그물
        if unit_amount > cash_remaining:
            logger.info("[%s] 현금 부족", name)
            rejections.append(("현금 부족", name))
            _track_no_entry(
                c,
                f"현금 부족(필요 {unit_amount:,.0f}원 · 가용 {cash_remaining:,.0f}원)",
                breakout_tracker.OUTCOME_CASH,
            )
            continue

        # 7. 일일 주문 건수 상한 - 갭이 낮은(우선순위 높은) 순으로 이미
        #    남은 자리를 다 채웠으면 나머지는 자격이 있어도 밀린다.
        if len(selected) >= remaining_slots:
            logger.info("[%s] 우선순위 밀림", name)
            rejections.append(("우선순위 밀림", name))
            _track_no_entry(
                c, f"우선순위 밀림(오늘 남은 신규매수 자리 {remaining_slots}건 소진)",
                breakout_tracker.OUTCOME_CAP)
            continue

        # 8. 투자경고종목 등 시장경보 + 주문 직전 가격 재검증 - 여기까지
        #    온 후보만 조회한다. 앞의 무료 게이트(가격·유닛금액·상관군·
        #    현금·상한)로 대부분 걸러진 뒤라 실제로는 최종 후보 몇 개만
        #    KIS를 호출한다. 신규 진입 후보 가격은 네이버 시세라 이 필드
        #    (mrkt_warn_cls_code)가 없으므로, get_current_price가 쓰는
        #    것과 같은 "주식현재가시세" 응답을 여기서 딱 한 번 조회해
        #    시장경보·최신가를 같이 얻는다 - 별도 API는 아니다.
        #
        #    이 조회 자체가 실패하면(시장경보 필드도 최신가도 못 얻음)
        #    이 종목의 신규매수는 이번 회차에 보류한다(fail-closed) -
        #    가격 재검증은 "판정과 주문 사이 가격이 움직였는가"를 보는
        #    마지막 안전장치라, 조회가 안 됐다고 판정 시점(네이버) 가격
        #    그대로 주문하면 그 안전장치가 없는 것과 같다. 이건 시장경보
        #    필드 조회 실패에 대한 기존 정책(fail-open, 아래 참고)과는
        #    별개다 - 시장경보는 "모르면 막지 않는다"가 안전한 방향이지만,
        #    가격은 "모르면 진행하지 않는다"가 안전한 방향이라 방향이
        #    서로 다르다. 이 재확인도 시장가 주문이므로 실제 체결가를
        #    보장하지 않는다 - 체결가는 주문 전송 시점 호가로 정해지고,
        #    여기서 확인하는 건 "주문을 낼지 말지"뿐이다.
        try:
            quote = get_price_quote(access_token, c["ticker"])
        except Exception as e:              # noqa: BLE001
            msg = f"[KIS] 주문 직전 재검증 - 최신 시세 조회 실패, 신규매수 보류: {name}"
            logger.warning("%s: %s", msg, e)
            _notify_failure(msg)
            _track_no_entry(c, "주문 직전 재검증 - 최신 시세 조회 실패")
            continue

        if quote["market_warned"]:
            _notify_warning_throttled(
                _market_warned_reason_key(c["ticker"]),
                f"[KIS] 투자경고종목 제외: {name}",
            )
            _track_no_entry(c, "투자경고종목 - 신규매수 제외")
            continue

        # 판정(네이버 시세)과 이 시점 사이에 가격이 움직였을 수 있다 -
        # 돌파가 유지되는지, 추격 허용범위(0.5×ATR) 안인지를 최신가로
        # 다시 본다. 유닛 수량 자체는 ATR·계좌규모로만 정해져 가격과
        # 무관하지만, 유닛금액·현금 여력은 가격에 비례하므로 최신가로
        # 다시 계산해야 그 사이 오른 가격에 못 감당할 주문을 내지 않는다.
        fresh_price = quote.get("price")
        if not _is_valid_price(fresh_price):
            msg = f"[KIS] 주문 직전 재검증 - 최신가가 유효하지 않음, 신규매수 보류: {name}"
            logger.info(msg)
            _notify_failure(msg)
            _track_no_entry(c, "주문 직전 재검증 - 최신가가 유효하지 않음")
            continue

        high20 = c.get("high20")
        if fresh_price > MAX_STOCK_PRICE:
            logger.info("[%s] 재검증 가격 상한 초과", name)
            rejections.append(("가격 상한 초과(재검증)", name))
            _track_no_entry(c, "주문 직전 재검증 - 가격 상한 초과(최신가 기준)")
            continue

        if high20 is None or atr <= 0:
            msg = f"[KIS] 주문 직전 재검증 - 돌파 기준선/ATR 확인 불가, 신규매수 보류: {name}"
            logger.info(msg)
            _notify_failure(msg)
            _track_no_entry(c, "주문 직전 재검증 - 돌파 기준선/ATR 확인 불가")
            continue

        if fresh_price <= high20:
            logger.info("[%s] 재검증 돌파 유지 안 됨", name)
            rejections.append(("돌파 유지 안 됨(재검증)", name))
            _track_no_entry(
                c, f"주문 직전 재검증 - 돌파 유지 안 됨(최신가 {fresh_price:,.0f})")
            continue
        gap_atr_now = (fresh_price - high20) / atr
        if gap_atr_now > core.CHASE_ATR_MULT:
            logger.info("[%s] 재검증 추격범위 초과(+%.2fN)", name, gap_atr_now)
            rejections.append(("추격범위 초과(재검증)", name))
            _track_no_entry(c, f"주문 직전 재검증 - 추격범위 초과(+{gap_atr_now:.2f}N)")
            continue

        fresh_unit_amount = unit_shares * fresh_price
        fresh_ratio = (fresh_unit_amount / account_size
                       if account_size > 0 else float("inf"))
        if fresh_ratio > MAX_UNIT_RATIO:
            logger.info("[%s] 재검증 유닛금액 과다(계좌 %.1f%%)", name, fresh_ratio * 100)
            rejections.append(("유닛금액 과다(재검증)", name))
            _track_no_entry(
                c, f"주문 직전 재검증 - 유닛금액 과다(최신가 기준 계좌 "
                   f"{fresh_ratio * 100:.1f}%)")
            continue
        # 비용 포함(수수료 근사, ORDER_COST_RATE) 현금 여력 - 이 최종
        # 재검증에만 적용한다(위 6번 게이트는 그대로 비용 미포함).
        fresh_cost = fresh_unit_amount * ORDER_COST_RATE
        if fresh_unit_amount + fresh_cost > cash_remaining:
            logger.info("[%s] 재검증 현금 부족(최신가+비용 기준)", name)
            rejections.append(("현금 부족(재검증)", name))
            _track_no_entry(
                c,
                f"현금 부족(최신가+비용 {fresh_unit_amount + fresh_cost:,.0f}원 · "
                f"가용 {cash_remaining:,.0f}원)",
            )
            continue

        price = fresh_price
        unit_amount = fresh_unit_amount

        selected.append({**c, "unit_shares": unit_shares, "price": price})
        group_units[sector] = group_units.get(sector, 0) + 1
        total_units += 1
        cash_remaining -= unit_amount + fresh_cost

    # 루프에서 쌓인 일상적 거절을 한 통으로 묶어 보낸다. 주문 성공·실패
    # 알림은 호출자(run_auto_trade) 쪽이라 이 묶음에 영향받지 않는다.
    _notify_new_buy_rejections(rejections, cash_remaining)

    return selected


# ── 진입점 (intraday_watch.py가 호출) ───────────────────────

def run_auto_trade(candidates: list[dict]) -> None:
    """돌파 후보를 받아 자금 게이트를 통과한 종목만 실제로 매수한다.

    intraday_watch.py가 돌파를 잡을 때마다 호출하는 이 파일의 진입점이다.
    candidates 원소 형태는 intraday_watch.judge()의 결과와 같다
    ({"ticker","name","sector","price","atr20","gap_atr", ...}).

    유령 행 경고(warn_pending_orders_at_startup)를 candidates가 있으면
    항상 먼저 호출한다 - 이 함수가 매 실행마다 반드시 거치는 진입점이라,
    __main__에만 있으면 import로 호출될 때(intraday_watch.py 안에서)
    조용히 빠지는 문제가 없다. 실제 매수 여부와 무관한 건강 체크라
    아래 시간 게이트보다 먼저 돈다(장 시작 전이라도 알아야 하므로).

    유령 행 경고 다음이 시간 게이트다: TRADE_START_TIME~TRADE_END_TIME
    밖이면 토큰 발급조차 하지 않고 로그만 남기고 즉시 반환한다 - 장
    시작 전 호가 미확정 구간에 쏟아지는 거부를 원천적으로 피한다.
    시간 게이트 다음이 요일 게이트(_is_trading_day)다 - 휴장일에도
    이 시:분 범위는 통과하므로 따로 막아야 한다.
    """
    if not candidates:
        return

    if not _auto_trade_configured():
        return

    if _auto_trade_paused():
        logger.info("자동매매 일시정지 - 신규 진입 건너뜀")
        _track_no_entry_all(candidates, "자동매매 일시정지 - 신규 진입 건너뜀")
        return

    # 유령 행 경고는 거래 시간 게이트보다 먼저 - 장 시작 전이라도 이전에
    # 죽은 "주문중" 행이 있으면 바로 알아야 한다. 실제 매수 여부와는
    # 별개의 건강 체크라 시간 게이트를 타지 않는다.
    warn_pending_orders_at_startup()

    if not _within_trading_hours():
        logger.info(
            "거래 시간(%s~%s) 아님 - 자동매수 건너뜀 (현재 %s)",
            TRADE_START_TIME, TRADE_END_TIME, datetime.now(KST).strftime("%H:%M"),
        )
        _track_no_entry_all(
            candidates,
            f"거래 시간({TRADE_START_TIME}~{TRADE_END_TIME}) 밖 - 자동매수 건너뜀",
        )
        return

    if not _is_trading_day():
        logger.info("휴장일 - 자동매수 건너뜀 (KIS 호출 생략)")
        _track_no_entry_all(candidates, "휴장일 - 자동매수 건너뜀")
        return

    eligible = []
    for c in candidates:
        allowed, reason = market_turtle.buy_permission(c.get("market"), _today())
        if allowed:
            eligible.append(c)
        else:
            logger.info("[%s] 신규매수 보류: %s", c.get("ticker"), reason)
            _track_no_entry(c, reason)
    if not eligible:
        return
    token = get_access_token()
    selected = select_buy_candidates(token, eligible)
    if not selected:
        logger.info("자동매수 후보 없음 (게이트 통과 0건, 후보 %d건)", len(candidates))
        return

    for c in selected:
        result = place_market_buy_order(
            token, c["ticker"], c["unit_shares"],
            name=c["name"], ref_price=c["price"],
        )
        logger.info("자동매수: %s(%s) -> %s", c["name"], c["ticker"], result)
        # 돌파 후 미진입 추적에 주문 결과를 그대로 옮긴다. "접수"와
        # "체결"을 구분하고(체결 확인은 _record_holding_after_buy가 남긴다),
        # 전송 중 오류처럼 주문이 나갔는지 알 수 없는 경우는 미진입으로
        # 단정하지 않고 상태미확인으로 남긴다.
        status = result.get("status")
        ticker = c["ticker"]
        if status == "sent":
            breakout_tracker.record_order_sent(ticker, result.get("order_no", ""),
                                               order_day=_today(), qty=c['unit_shares'],
                                               account_type=ACCOUNT_TYPE,
                                               account_key=tracking_account_key())
            _record_holding_after_buy(token, c, result.get("order_no", ""))
        elif status == "rejected":
            breakout_tracker.record_no_entry(
                ticker, f"주문 거부: {result.get('msg', '')}".strip())
        elif status == "blocked":
            breakout_tracker.record_no_entry(
                ticker, f"주문 차단: {result.get('msg', '')}".strip())
        elif status == "error":
            breakout_tracker.record_unknown(
                ticker,
                f"주문 전송 오류 - 접수 여부 확인 필요: {result.get('msg', '')}".strip(),
            )


def _record_holding_after_buy(access_token: str, c: dict, order_no: str) -> None:
    """자동매수로 산 종목을 보유종목 점검표에 편입한다.

    이 기록이 없으면 아침 배치가 손절선을 갱신하지 않아 트레일링이 멈추고,
    자동매도(run_auto_sell)의 판단 대상에서도 빠진다 - 즉 "사기만 하고 못
    파는" 상태가 된다. 자동매수 배선의 마지막 한 칸이다.

    fail-open이다: 여기서 실패해도 주문 자체를 되돌리지 않는다(이미 체결됐다).
    대신 카톡으로 알려 사람이 노션에 손으로 넣을 수 있게 한다 - 넣지 않으면
    그 종목은 자동매도 대상이 되지 않으므로 반드시 알려야 한다.

    체결가는 주문 직후 조회해 실제 평균단가를 쓴다. 시장가라 돌파 시점
    현재가(ref_price)와 어긋날 수 있는데, 손절선이 이 값에서 나오므로
    가능한 한 실제 체결가를 쓴다. 조회가 안 되면 ref_price로 폴백한다.
    """
    ticker, name = c["ticker"], c["name"]
    buy_price = float(c["price"])
    shares = int(c["unit_shares"])

    # 체결 조회가 예외로 끝나면 진입가가 추정치가 된다. 손절선·R배수·손익이
    # 전부 이 값에서 나오므로 조용히 넘기지 않는다 - 카톡으로 알리고 기록에도
    # 추정치임을 남긴다. 기록 자체는 계속 진행한다(여기서 멈추면 그 종목이
    # 자동매도 대상에서 빠져 "사기만 하고 못 파는" 상태가 된다).
    price_estimated = False
    try:
        time.sleep(1)  # 체결 처리 대기
        fill = get_order_execution(access_token, order_no) if order_no else None
        if fill and fill.get("avg_price"):
            buy_price = float(fill["avg_price"])
            if fill.get("filled_qty"):
                shares = int(fill["filled_qty"])
    except Exception as e:                  # noqa: BLE001
        price_estimated = True
        logger.warning("[%s] 체결가 조회 실패 - 돌파 시점 현재가로 기록합니다: %s",
                       ticker, e)
        # 종목별 키 - 한 종목의 경고가 다른 종목의 같은 경고를 억제하면 안 된다.
        _notify_warning_throttled(
            f'buy_fill_unconfirmed:{ticker}',
            f'[KIS] ⚠ {name}({ticker}) 체결 조회 실패 - 돌파 시점 현재가 '
            f'{buy_price:,.0f}원을 추정 진입가로 기록합니다(체결 미확인). '
            f'손절선·R배수가 이 값에서 나오므로 실제 체결가 확인이 필요합니다: {e}',
        )

    # Tracking confirmation is handled by the isolated worker with full account,
    # ticker, side, date, order number and requested-quantity validation.

    memo = f"자동매수 편입 (주문번호 {order_no}) - 손절선은 다음 아침 배치부터 트레일링"
    if price_estimated:
        memo += (" / 추정 진입가(체결 미확인) - 체결 조회 실패로 돌파 시점"
                 " 현재가를 썼습니다. 실제 체결가 확인 후 보정 필요")
    # 산 이유: intraday_watch.judge()가 이미 계산해 candidates에 실어 보낸
    # 돌파 신호(20일 고가·초과폭)를 그대로 옮긴다 - 웹서치 없이도 "왜 샀는지"가
    # 남는다. high20/gap_atr가 없는 호출부(테스트 등)에서는 빈 문자열로
    # 떨어지고, create_auto_holding이 표준 placeholder로 채운다.
    buy_reason = ""
    if "high20" in c and "gap_atr" in c:
        # 진입가가 추정치면 그 숫자 바로 옆에 표시한다 - 나중에 이 문구만
        # 보는 사람이 체결가로 오해하면 안 된다.
        price_note = " 추정" if price_estimated else ""
        buy_reason = (
            f"자동매매 — 20일 고가 {float(c['high20']):,.0f} 돌파 "
            f"(+{float(c['gap_atr']):.2f}N,{price_note} 진입가 {buy_price:,.0f})"
        )
    try:
        # 운용="자동" 행만 찾는다 - 같은 종목을 다른 증권사에서 수동으로
        # 들고 있어도 그 행에 수량을 더하지 않는다 (계좌가 섞이면 안 된다).
        page_id = notion_repo.find_auto_holding_page(ticker)
        if page_id:
            # 이미 자동으로 보유 중 - 추가매수분으로 누적한다 (새 행 안 만듦).
            notion_repo.add_auto_holding_units(
                page_id, add_shares=shares, buy_price=buy_price,
            )
        else:
            notion_repo.create_auto_holding(
                name=name, ticker=ticker, market=c.get("market", ""),
                buy_price=buy_price, shares=shares, atr=float(c["atr20"]),
                corr_group=c.get("sector", ""), memo=memo,
                buy_reason=buy_reason,
            )
    except Exception as e:                  # noqa: BLE001
        msg = (f"[KIS] ⚠ {name}({ticker}) 매수는 체결됐으나 노션 편입 실패 - "
               f"손으로 넣지 않으면 자동매도 대상에서 빠집니다: {e}")
        logger.error(msg)
        _notify_failure(msg)


# import 시점에 한 번 건다. 워크플로 단계가 `import kis_client`를 하는 순간
# 이미 마스킹이 걸려 있어야, 그 뒤에 이어지는 출력이 무엇이든 가려진다.
# 함수 안에서 GITHUB_ACTIONS 여부를 보므로 로컬 실행에는 영향이 없다.
mask_account_in_ci_logs()


if __name__ == "__main__":
    TEST_STOCK_CODE = "005930"
    TEST_QTY = 1

    warn_pending_orders_at_startup()

    token = get_access_token()
    result = place_market_buy_order(token, TEST_STOCK_CODE, TEST_QTY, name="삼성전자")

    if result["status"] == "sent":
        order_no = result["order_no"]
        time.sleep(1)  # 체결 처리 대기
        fill = get_order_execution(token, order_no)
        if fill:
            print(f"주문번호: {order_no}")
            print(f"체결가: {fill['avg_price']}원")
            print(f"체결수량: {fill['filled_qty']}주")
        else:
            print(f"주문번호: {order_no} - 아직 미체결")
    else:
        print(f"[{result['status']}] {result['msg']}")
