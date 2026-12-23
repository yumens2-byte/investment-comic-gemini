"""Yahoo 와 공급사가 다른 채널에서 특정 세션의 종가를 얻는다 (DN2026_0147).

모든 채널은 "요청한 날짜의 관측값" 만 돌려준다. 다른 날짜 값으로 대신하지 않는다(STD-DATA-03).

| 종목   | 채널                         | 갱신(실측 2026-12-23~24)            |
| Nasdaq | FRED NASDAQCOM               | 그 세션 다음 날 13:40 KST 무렵      |
| VIX    | Cboe VIX_History.csv → FRED  | 11:11 KST 무렵 / 23:40 KST 무렵     |
| SPY    | FMP EOD (FMP_API_KEY 필요)   | 마감 뒤 2시간 안에 확인             |

06:37 KST 예약 실행에서 FRED·Cboe 는 직전 세션 종가만 줄 수 있다. 최신 세션은 늦은 실행에서만 나온다.
FMP 나스닥 값은 마감 뒤에도 장중 값에 멈춘 사례가 있어(12-23: 24975.38, 실제 25028.96) 쓰지 않는다.
"""

from __future__ import annotations

import csv
import logging
import os
from datetime import date
from math import isfinite

import requests

VERSION = "1.0.0"

logger = logging.getLogger(__name__)

_TIMEOUT_SEC = 10
_FRED_URL = "https://api.stlouisfed.org/fred/series/observations"
_CBOE_VIX_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
_FMP_URL = "https://financialmodelingprep.com/stable/historical-price-eod/light"
# 마감 전 값이 섞일 수 있어 최신 세션에 쓰려면 다른 근거와 대조해야 하는 채널.
NEEDS_CROSS_CHECK = frozenset({"fmp_eod"})


def _fred(series: str, session: date) -> float | None:
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        return None
    day = session.isoformat()
    reply = requests.get(_FRED_URL, timeout=_TIMEOUT_SEC, params={
        "series_id": series, "api_key": key, "file_type": "json",
        "observation_start": day, "observation_end": day})
    reply.raise_for_status()
    for row in reply.json().get("observations", []):
        if row.get("date") == day and row.get("value") not in (None, "", "."):
            return float(row["value"])
    return None


def _cboe_vix(session: date) -> float | None:
    reply = requests.get(_CBOE_VIX_URL, timeout=_TIMEOUT_SEC)
    reply.raise_for_status()
    wanted = session.strftime("%m/%d/%Y")
    for row in csv.DictReader(reply.text.splitlines()):
        if row.get("DATE") == wanted:
            return float(row["CLOSE"])
    return None


def _fmp(symbol: str, session: date) -> float | None:
    key = os.environ.get("FMP_API_KEY", "").strip()
    if not key:
        return None
    day = session.isoformat()
    # 키는 헤더로 보낸다. URL 에 넣으면 예외·로그에 남을 수 있다(STD-SEC-02).
    reply = requests.get(_FMP_URL, timeout=_TIMEOUT_SEC, headers={"apikey": key},
                         params={"symbol": symbol, "from": day, "to": day})
    reply.raise_for_status()
    rows = reply.json()
    for row in rows if isinstance(rows, list) else []:
        if row.get("symbol") == symbol and row.get("date") == day:
            return float(row["price"])
    return None


_CHANNELS = {
    "^IXIC": (("fred_nasdaqcom", lambda session: _fred("NASDAQCOM", session)),),
    "^VIX": (("cboe_vix_history", _cboe_vix),
             ("fred_vixcls", lambda session: _fred("VIXCLS", session))),
    "SPY": (("fmp_eod", lambda session: _fmp("SPY", session)),),
}


def dated_close(ticker: str, session: date) -> tuple[float, str] | None:
    """(종가, 채널). 어느 채널에도 그 날짜 값이 없으면 None. 예외를 밖으로 내지 않는다."""
    for channel, fetch in _CHANNELS.get(ticker, ()):
        try:
            value = fetch(session)
        except Exception as exc:  # URL·응답 본문은 기록하지 않는다
            logger.warning("[SecondaryClose] %s %s %s 조회 실패: %s",
                           ticker, session, channel, type(exc).__name__)
            continue
        if value is not None and isfinite(value) and value > 0:
            logger.info("[SecondaryClose] v%s %s %s 종가 확보: %s", VERSION, ticker, session, channel)
            return value, channel
        logger.info("[SecondaryClose] %s %s %s 값 없음", ticker, session, channel)
    return None
