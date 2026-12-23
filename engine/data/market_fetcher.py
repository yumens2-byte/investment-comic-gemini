"""
engine/data/market_fetcher.py
yfinance 기반 시장 지표 수집.

수집 대상:
  SPY     — S&P 500 ETF (일간 변화율)
  ^IXIC   — 나스닥 종합지수 (일간 변화율)
  BTC-USD — 비트코인 USD 현재가
  USDKRW  — 달러/원 환율

개선:
  - timeout=10 으로 단축 (기존 30초 → 10초)
  - ThreadPoolExecutor로 병렬 수집 (총 대기시간 단축)
  - 데이터 부족/일시 장애는 3회 재시도 후 None fallback
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import date, datetime, timedelta
from math import isfinite

import pandas as pd
import requests

from engine.common.retry import api_retry
from engine.data import market_session, secondary_close, yfinance_client
from engine.data.source_provenance import provenance

VERSION = "1.4.0"

logger = logging.getLogger(__name__)

# 개별 티커 수집 최대 대기 시간 (초)
_TICKER_TIMEOUT_SEC = 12
# 전체 병렬 수집 최대 대기 시간 (초)
_TOTAL_TIMEOUT_SEC = 45
# DN2026_0138: 정규장 세션 가드 대상(미국 주식 지수). BTC·환율은 24시간 시장이라 제외.
_EQUITY_TICKERS = {"spy_change": "SPY", "nasdaq_change": "^IXIC"}
_VIX_TICKER = "^VIX"
# VIX 정규 산출은 주식 마감 15분 뒤(16:15)까지다. 마지막 산출이 16:14 분에 찍히는 경우까지만 인정한다.
_VIX_EXTRA_SESSION = timedelta(minutes=14)
# DN2026_0146: 전일 종가와 그 세션 마지막 5분봉의 허용 차이(실측 0.06%). 넘으면 다른 세션 값으로 본다.
_PREVIOUS_CLOSE_TOLERANCE = 0.01
# 등락률의 분모로 쓰는 지수는 더 엄격하게 본다(실측 SPY 0.003%, Nasdaq 0.015%).
_EQUITY_PREVIOUS_CLOSE_TOLERANCE = 0.001
_SESSION_REFETCH_ATTEMPTS = 2
_SESSION_REFETCH_WAIT_SEC = 20.0


@api_retry(max_attempts=3, min_wait=1.0, max_wait=10.0)
def _download_ticker(ticker: str, period: str) -> pd.DataFrame:
    """Download one yfinance ticker and retry empty responses."""
    data = yfinance_client.download(
        ticker,
        period=period,
        progress=False,
        auto_adjust=True,
        timeout=_TICKER_TIMEOUT_SEC,
    )
    if data.empty:
        raise ValueError(f"empty yfinance response for {ticker}")
    return data


@api_retry(max_attempts=3, min_wait=1.0, max_wait=10.0)
def _fetch_btc_usd_fallback() -> float:
    """Fetch a BTC/USD spot price from Coinbase when yfinance is temporarily sparse."""
    resp = requests.get(
        "https://api.coinbase.com/v2/prices/BTC-USD/spot",
        timeout=8,
    )
    resp.raise_for_status()
    amount = resp.json().get("data", {}).get("amount")
    if amount is None:
        raise ValueError("Coinbase BTC-USD spot amount missing")
    return float(amount)


def _regular_market_quote(ticker: str) -> dict | None:
    """정규장 가격 조회. 실패는 None — 보정을 못 할 뿐 기존 수집 결과는 유지한다."""
    try:
        return yfinance_client.regular_market_quote(ticker, timeout=_TICKER_TIMEOUT_SEC)
    except Exception as exc:
        logger.warning("[yfinance] %s 정규장 가격 조회 실패: %s", ticker, type(exc).__name__)
        return None


def _valid_price(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and isfinite(value) and value > 0)


def _session_close_from_quote(ticker: str, session: date) -> float | None:
    """DN2026_0146: 정규장 가격이 정확히 그 세션의 마감 이후 값일 때만 종가로 인정한다."""
    quote = _regular_market_quote(ticker) or {}
    price, stamp = quote.get("price"), quote.get("time")
    if not _valid_price(price) or not isinstance(stamp, datetime) or stamp.tzinfo is None:
        return None
    stamp = stamp.astimezone(market_session.NEW_YORK)
    settled = market_session.regular_close(session)
    if ticker == _VIX_TICKER:
        settled += _VIX_EXTRA_SESSION
    if stamp.date() != session or stamp < settled:
        logger.warning("[MarketSession] %s 정규장 가격 시각 %s — 세션 %s 종가로 쓰지 않음",
                       ticker, stamp.strftime("%Y-%m-%d %H:%M"), session)
        return None
    return float(price)


def _session_close_from_previous(ticker: str, session: date) -> float | None:
    """DN2026_0146: 다음 세션 가격이 나온 뒤 전일 종가로 그 세션 종가를 얻는다.

    가격 시각이 바로 다음 거래일이어야 하고, 그 세션 마지막 5분봉과 차이가 허용 범위 안이어야 한다.
    """
    try:
        quote = yfinance_client.previous_close_quote(ticker, session, timeout=_TICKER_TIMEOUT_SEC)
    except Exception as exc:
        logger.warning("[yfinance] %s 전일 종가 조회 실패: %s", ticker, type(exc).__name__)
        return None
    price, stamp, intraday = quote.get("price"), quote.get("time"), quote.get("intraday_close")
    if (not _valid_price(price) or not _valid_price(intraday)
            or not isinstance(stamp, datetime) or stamp.tzinfo is None):
        return None
    quoted_on = stamp.astimezone(market_session.NEW_YORK).date()
    if (not market_session.is_trading_day(quoted_on)
            or market_session.previous_trading_day(quoted_on) != session):
        return None
    tolerance = (_PREVIOUS_CLOSE_TOLERANCE if ticker == _VIX_TICKER
                 else _EQUITY_PREVIOUS_CLOSE_TOLERANCE)
    if abs(price - intraday) / intraday > tolerance:
        logger.warning("[MarketSession] %s 전일 종가가 세션 %s 5분봉과 맞지 않아 쓰지 않음", ticker, session)
        return None
    return float(price)


def _session_close_from_secondary(ticker: str, session: date) -> tuple[float | None, str | None]:
    """DN2026_0147: 공급사가 다른 채널의 최신 세션 종가. 마감 전 값이 섞일 수 있는 채널은 5분봉과 대조한다."""
    found = secondary_close.dated_close(ticker, session)
    if found is None:
        return None, None
    price, channel = found
    if channel in secondary_close.NEEDS_CROSS_CHECK:
        try:
            intraday = yfinance_client.previous_close_quote(
                ticker, session, timeout=_TICKER_TIMEOUT_SEC).get("intraday_close")
        except Exception as exc:
            logger.warning("[yfinance] %s 5분봉 조회 실패: %s", ticker, type(exc).__name__)
            intraday = None
        if (not _valid_price(intraday)
                or abs(price - intraday) / intraday > _EQUITY_PREVIOUS_CLOSE_TOLERANCE):
            logger.warning("[MarketSession] %s %s 값이 세션 %s 5분봉으로 확인되지 않아 쓰지 않음",
                           ticker, channel, session)
            return None, None
    return price, channel


def _previous_session_close(ticker: str, session: date) -> tuple[float | None, str | None]:
    """DN2026_0147: 직전 세션 종가를 두 채널에서 얻는다. 둘 다 있으면 서로 맞아야 한다."""
    yahoo = _session_close_from_previous(ticker, session)
    secondary = secondary_close.dated_close(ticker, session)
    if yahoo is None:
        return secondary if secondary is not None else (None, None)
    if secondary is None:
        return yahoo, "chart_previous_close"
    price, channel = secondary
    if abs(yahoo - price) / price > _EQUITY_PREVIOUS_CLOSE_TOLERANCE:
        logger.warning("[MarketSession] %s 직전 세션 %s 종가가 두 채널에서 다름(%s) — 쓰지 않음",
                       ticker, session, channel)
        return None, None
    return yahoo, f"chart_previous_close+{channel}"


def _fill_blank_session(closes: pd.Series, ticker: str, session: date) -> tuple[pd.Series, str | None]:
    """공급사가 비워 둔 최신 완료 세션을 채운다 (DN2026_0146, enforce 전용). (시계열, 값의 출처)"""
    if not closes.empty and closes.index[-1].date() >= session:
        return closes, None
    source = "regular_market_price"
    price = _session_close_from_quote(ticker, session)
    if price is None and ticker == _VIX_TICKER:
        source = "chart_previous_close"
        price = _session_close_from_previous(ticker, session)
    if price is None:
        price, source = _session_close_from_secondary(ticker, session)
    if price is None:
        return closes, None
    stamp = pd.Timestamp(session)
    if getattr(closes.index, "tz", None) is not None:
        stamp = stamp.tz_localize(closes.index.tz)
    logger.info("[MarketSession] %s 세션 %s 일봉 종가 없음 → %s 로 보정", ticker, session, source)
    filled = pd.Series([*closes.tolist(), price], index=pd.DatetimeIndex([*closes.index, stamp]))
    return filled, source


def _fill_missing_previous(closes: pd.Series, ticker: str, session: date) -> tuple[pd.Series, str | None]:
    """최신 세션은 있는데 바로 앞 거래일 봉이 빠진 경우 그 종가를 채운다 (DN2026_0146, enforce 전용).

    Yahoo 는 빈 봉을 다음 날에도 채우지 않을 수 있다(2026-12-24 07:48 KST 운영 실패).
    """
    if closes.empty or closes.index[-1].date() != session:
        return closes, None
    previous = market_session.previous_trading_day(session)
    if len(closes) >= 2 and closes.index[-2].date() >= previous:
        return closes, None
    price, source = _previous_session_close(ticker, previous)
    if price is None:
        return closes, None
    stamp = pd.Timestamp(previous)
    if getattr(closes.index, "tz", None) is not None:
        stamp = stamp.tz_localize(closes.index.tz)
    logger.info("[MarketSession] %s 직전 세션 %s 봉 없음 → %s 로 보정", ticker, previous, source)
    values = closes.tolist()
    filled = pd.Series([*values[:-1], price, values[-1]],
                       index=pd.DatetimeIndex([*closes.index[:-1], stamp, closes.index[-1]]))
    return filled, source


def _extract_closes(data: pd.DataFrame, ticker: str) -> pd.Series:
    """Return non-null yfinance closes, including yfinance 0.2.x MultiIndex frames."""
    if isinstance(data.columns, pd.MultiIndex):
        close_cols = [c for c in data.columns if c[0] == "Close"]
        if not close_cols:
            raise ValueError(f"Close column missing for {ticker}")
        return data[close_cols[0]].dropna()
    return data["Close"].dropna()


def _close_values(closes: pd.Series) -> tuple[float, float | None, float | None]:
    curr = float(closes.iloc[-1])
    prev = None
    pct = None
    if len(closes) >= 2:
        prev = float(closes.iloc[-2])
        pct = round((curr - prev) / prev * 100, 4) if prev != 0 else 0.0
    return curr, prev, pct


def _completed_view(closes: pd.Series, now: datetime | None) -> tuple[pd.Series, bool]:
    """DN2026_0138: 진행 중인 당일 봉을 뺀 완료 세션만 남긴다."""
    if not closes.empty and market_session.is_in_progress(closes.index[-1].date(), now):
        return closes.iloc[:-1], True
    return closes, False


def _fetch_ticker_safe(
    ticker: str,
    period: str = "5d",
    *,
    with_source: bool = False,
    session_date: str | None = None,
    completed_only: bool = False,
    fill_blank: bool = False,
    now: datetime | None = None,
) -> dict:
    """
    yfinance 단일 티커 수집. timeout + MultiIndex 대응.
    데이터 부족/일시 장애는 3회 재시도 후 None 딕셔너리 반환.

    completed_only=True (DN2026_0138): 진행 중인 당일 봉을 버리고 완료 세션 종가만 쓴다.
    fill_blank=True (DN2026_0146): 있어야 할 세션의 종가가 비었으면 정규장 가격으로 보정한다.
    with_source=True 면 적용 여부와 무관하게 완료 세션 기준 값도 "completed" 로 함께 돌려준다.
    """
    try:
        try:
            closes = _extract_closes(_download_ticker(ticker, period), ticker)
        except Exception as exc:
            if not fill_blank:
                raise
            # DN2026_0147: 일봉 조회가 통째로 실패해도 다른 채널로 두 세션 종가를 모을 수 있다.
            logger.warning("[yfinance] %s 일봉 조회 실패 → 대체 채널 시도: %s", ticker, type(exc).__name__)
            closes = pd.Series(dtype=float, index=pd.DatetimeIndex([]))
        filled = previous_filled = None
        if session_date is not None:
            requested = date.fromisoformat(session_date)
            closes = closes[[stamp.date() <= requested for stamp in closes.index]]
            if fill_blank and requested == market_session.expected_session(now):
                closes, filled = _fill_blank_session(closes, ticker, requested)
            if closes.empty or closes.index[-1].date() != requested:
                raise ValueError("requested market session missing")

        if closes.empty and not fill_blank:
            raise ValueError(f"close rows missing for {ticker}")

        done, dropped = _completed_view(closes, now)
        if fill_blank and session_date is None:
            expected = market_session.expected_session(now)
            done, filled = _fill_blank_session(done, ticker, expected)
            done, previous_filled = _fill_missing_previous(done, ticker, expected)
        if completed_only:
            if done.empty:
                raise ValueError("completed market session missing")
            closes = done

        curr, prev, pct = _close_values(closes)
        if prev is None:
            logger.warning(
                "[yfinance] %s close row가 1개뿐이라 pct_change는 None 처리",
                ticker,
            )

        result = {"close": curr, "prev_close": prev, "pct_change": pct}
        if with_source:
            result["source_session"] = closes.index[-1]
            result["previous_session"] = closes.index[-2] if len(closes) >= 2 else None
            if filled:
                result["close_source"] = filled
            if previous_filled:
                result["previous_close_source"] = previous_filled
            if not done.empty:
                done_curr, done_prev, done_pct = _close_values(done)
                result["completed"] = {
                    "close": done_curr, "prev_close": done_prev, "pct_change": done_pct,
                    "session": done.index[-1],
                    "previous_session": done.index[-2] if len(done) >= 2 else None,
                    "in_progress_bar_dropped": dropped,
                }
        return result

    except Exception as exc:
        logger.warning("[yfinance] %s 수집 실패(3회 재시도 후): %s", ticker, type(exc).__name__)
        if ticker == "BTC-USD":
            try:
                close = _fetch_btc_usd_fallback()
                logger.info("[Coinbase] BTC-USD fallback=%.1f", close)
                result = {"close": close, "prev_close": None, "pct_change": None}
                if with_source:
                    result["source_provider"] = "Coinbase"
                return result
            except Exception as fallback_exc:
                logger.warning(
                    "[Coinbase] BTC-USD fallback 실패(3회 재시도 후): %s",
                    type(fallback_exc).__name__,
                )
        return {"close": None, "prev_close": None, "pct_change": None}


def matched_equity_session(source_status: dict) -> str | None:
    """Use only the actual shared SPY/Nasdaq observation date, never a guessed date."""
    sessions = []
    for field in ("spy_change", "nasdaq_change"):
        meta = source_status.get(field, {})
        if meta.get("status") != "ok":
            return None
        session = meta.get("market_session_date")
        try:
            date.fromisoformat(session)
        except (TypeError, ValueError):
            return None
        sessions.append(session)
    return sessions[0] if sessions[0] == sessions[1] else None


def fetch_macro_overrides(*, source_status: dict | None = None, vix_session: str | None = None,
                          fill_blank: bool = False, now: datetime | None = None) -> dict[str, float | None]:
    """당일 이벤트 반영용 실시간 매크로 오버라이드 (FRED 지연 보정).

    2026-09-03: FRED VIXCLS/DCOILWTICO는 1~수영업일 지연 발표라 급변일 당일의
    VIX 급등·유가 급등이 스냅샷에 반영되지 않아 major event 판정이 구조적으로
    불가능했다 (oil_wti 5일 연속 동일값 정체가 물증). yfinance 실시간 종가를
    1순위로 쓰고, 수집 실패(None) 시 호출부에서 FRED 값을 유지한다.
    """
    tickers = {"vix": _VIX_TICKER, "oil_wti": "CL=F"}
    result: dict[str, float | None] = {}
    for col, ticker in tickers.items():
        options = {"with_source": True} if source_status is not None else {}
        if col == "vix" and vix_session is not None:
            options["session_date"] = vix_session
            options.update(fill_blank=fill_blank, now=now)
        info = _fetch_ticker_safe(ticker, **options)
        close = info.get("close")
        result[col] = float(close) if close is not None else None
        if source_status is not None:
            source_status[col] = provenance(
                field=col, provider="yfinance", instrument=ticker, value=result[col],
                session=info.get("source_session"), market_domain="macro",
                **_close_source(info),
            )
        if close is not None:
            logger.info("[yfinance] macro override %s(%s)=%.4f", col, ticker, close)
    return result


def _session_iso(stamp) -> str | None:
    return stamp.date().isoformat() if hasattr(stamp, "date") else None


def _close_source(data: dict) -> dict:
    return {key: data[key] for key in ("close_source", "previous_close_source") if data.get(key)}


def _market_provenance(key: str, ticker: str, field: str, data: dict, value) -> dict:
    """수집 결과 1건의 출처 메타. 주식 지수에는 완료 세션 기준 값도 함께 남긴다(DN2026_0138)."""
    previous = data.get("previous_session")
    extra: dict = _close_source(data)
    completed = data.get("completed")
    if key in _EQUITY_TICKERS and isinstance(completed, dict):
        extra["completed_session"] = {
            "market_session_date": _session_iso(completed.get("session")),
            "previous_session_date": _session_iso(completed.get("previous_session")),
            "value": completed.get(field),
            "in_progress_bar_dropped": bool(completed.get("in_progress_bar_dropped")),
        }
    return provenance(
        field=key, provider=data.get("source_provider", "yfinance"), instrument=ticker, value=value,
        status="invalid_calculation" if field == "pct_change" and value is not None and
        (data.get("prev_close") is None or not isfinite(data["prev_close"]) or data["prev_close"] <= 0) else "ok",
        session=data.get("source_session"),
        market_domain="crypto" if key == "btc_usd" else "market",
        calculation="close_to_close_percent" if "change" in key else "close",
        previous_session_date=_session_iso(previous),
        **extra,
    )


def align_equity_sessions(
    market: dict,
    source_status: dict,
    *,
    attempts: int = _SESSION_REFETCH_ATTEMPTS,
    wait_sec: float = _SESSION_REFETCH_WAIT_SEC,
    sleep=time.sleep,
    now: datetime | None = None,
) -> dict:
    """DN2026_0138·0146 (enforce 전용): SPY·Nasdaq 을 있어야 할 완료 세션으로 맞춘다.

    기준은 두 지수의 최댓값이 아니라 market_session.expected_session 이다. 등락률은 바로 앞
    거래일 종가 대비여야 하므로 직전 봉이 빠진 종목도 다시 받는다. 정해진 횟수 안에 맞지 않는
    종목은 결측으로 돌려 CriticalDataGate 가 실행을 멈추게 한다. 오래된 세션 값을 발행하지
    않는다(STD-DATA-03). 대기 상한 = attempts × wait_sec.
    """
    expected = market_session.expected_session(now)
    target = expected.isoformat()
    previous = market_session.previous_trading_day(expected).isoformat()

    def held(key: str) -> tuple[str | None, str | None]:
        meta = source_status.get(key) or {}
        return (market_session.session_of(meta, completed=False), meta.get("previous_session_date"))

    lagging = [key for key in _EQUITY_TICKERS if held(key) != (target, previous)]
    refetches = 0
    while lagging and refetches < attempts:
        refetches += 1
        sleep(wait_sec)
        for key in list(lagging):
            ticker = _EQUITY_TICKERS[key]
            data = _fetch_ticker_safe(ticker, "5d", with_source=True, completed_only=True,
                                      fill_blank=True, now=now)
            sessions = (_session_iso(data.get("source_session")),
                        _session_iso(data.get("previous_session")))
            if sessions != (target, previous):
                continue
            market[key] = data.get("pct_change")
            source_status[key] = _market_provenance(key, ticker, "pct_change", data, market[key])
            lagging.remove(key)
            logger.info("[MarketSession] %s 재조회로 세션 %s 확보 (시도 %d)", ticker, target, refetches)
    for key in lagging:
        session, before = held(key)
        logger.warning("[MarketSession] %s 세션 불일치 — 결측 처리 (기준 %s·직전 %s, 보유 %s·직전 %s)",
                       _EQUITY_TICKERS[key], target, previous, session, before)
        market[key] = None
        source_status[key] = {**(source_status.get(key) or {}), "status": "session_mismatch",
                              "value": None, "required_session_date": target}
    return {"aligned": not lagging, "refetches": refetches, "target_session": target,
            "mismatched": sorted(lagging)}


def fetch_all(
    target_date: str | None = None,
    *,
    source_status: dict | None = None,
    completed_only: bool = False,
    now: datetime | None = None,
) -> dict[str, float | None]:
    """
    모든 시장 지표 병렬 수집.

    completed_only=True (DN2026_0138): SPY·Nasdaq 은 완료된 정규장 세션 종가만 사용한다.

    ThreadPoolExecutor로 4개 티커를 동시에 수집.
    전체 최대 대기 시간: _TOTAL_TIMEOUT_SEC (45초)

    Returns:
        icg.daily_snapshots 컬럼명 → 값 딕셔너리.
        수집 실패 필드는 None.
    """
    result: dict[str, float | None] = {}

    # 수집 태스크 정의: (result_key, ticker, period, value_field)
    tasks = [
        ("spy_change",    "SPY",     "5d",  "pct_change"),
        ("nasdaq_change", "^IXIC",   "5d",  "pct_change"),
        ("btc_usd",       "BTC-USD", "2d",  "close"),
        ("usdkrw",        "USDKRW=X","2d",  "close"),
    ]

    # 병렬 수집 — TimeoutError 발생 시 None fallback 처리
    with ThreadPoolExecutor(max_workers=4) as executor:
        def _options(key: str) -> dict:
            options: dict = {"with_source": True} if source_status is not None else {}
            if key in _EQUITY_TICKERS:
                options.update(completed_only=completed_only, fill_blank=completed_only, now=now)
            return options

        future_map = {
            executor.submit(_fetch_ticker_safe, ticker, period, **_options(key)): (key, ticker, field)
            for key, ticker, period, field in tasks
        }

        try:
            for future in as_completed(future_map, timeout=_TOTAL_TIMEOUT_SEC):
                key, ticker, field = future_map[future]
                try:
                    data = future.result(timeout=1)
                    value = data.get(field)
                    result[key] = value
                    if source_status is not None:
                        source_status[key] = _market_provenance(key, ticker, field, data, value)
                    if value is not None:
                        if "change" in key:
                            logger.info("[yfinance] %s change=%.2f%%", ticker, value)
                        else:
                            logger.info("[yfinance] %s=%.1f", ticker, value)
                    else:
                        logger.warning("[yfinance] %s: None 반환", ticker)
                except Exception as exc:
                    logger.warning("[yfinance] %s future 실패: %s", ticker, exc)
                    result[key] = None

        except FuturesTimeoutError:
            # 전체 타임아웃 — 완료되지 않은 항목 None 처리 후 파이프라인 계속
            logger.warning(
                "[yfinance] 전체 타임아웃 (%ds) — 미완료 항목 None 처리",
                _TOTAL_TIMEOUT_SEC,
            )

    # 완료되지 않은 태스크 None 처리 (타임아웃 또는 기타 이유)
    for key, ticker, _period, _field in tasks:
        if key not in result:
            logger.warning("[yfinance] %s: None 처리 (미완료)", key)
            result[key] = None
        if source_status is not None and key not in source_status:
            source_status[key] = provenance(
                field=key, provider="yfinance", instrument=ticker, value=result[key],
            )

    return result
