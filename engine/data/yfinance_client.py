"""Thread-safe yfinance download helpers for GitHub Actions.

The GitHub hosted runner can execute several ``yf.download`` calls in parallel.
yfinance initializes a SQLite-backed timezone cache on first use, and concurrent
initialization/downloads can surface noisy ``OperationalError: database is locked``
messages even when retries later succeed.  This module gives the pipeline one
isolated cache directory per run/process and serializes yfinance access so those
cache writes cannot race each other.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

_CACHE_ENV = "YFINANCE_CACHE_DIR"
_CONFIG_LOCK = threading.Lock()
_DOWNLOAD_LOCK = threading.Lock()
_CONFIGURED_CACHE_DIR: Path | None = None


def _default_cache_dir() -> Path:
    """Return an isolated cache path for this workflow run/process."""
    run_id = os.environ.get("GITHUB_RUN_ID") or "local"
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT") or "0"
    return Path(tempfile.gettempdir()) / "icg-yfinance" / f"{run_id}-{run_attempt}-{os.getpid()}"


def _create_cache_dir(cache_dir: Path) -> Path:
    """Create a yfinance cache directory, falling back if the requested path is invalid."""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        if cache_dir.is_dir():
            return cache_dir
        raise NotADirectoryError(str(cache_dir))
    except OSError as exc:
        fallback_dir = Path(tempfile.mkdtemp(prefix="icg-yfinance-"))
        logger.warning(
            "[yfinance] cache dir unavailable path=%s fallback=%s error=%s",
            cache_dir,
            fallback_dir,
            type(exc).__name__,
        )
        return fallback_dir


def configure_yfinance_cache() -> Path:
    """Configure yfinance to use an isolated cache directory once per process."""
    global _CONFIGURED_CACHE_DIR

    with _CONFIG_LOCK:
        if _CONFIGURED_CACHE_DIR is not None:
            return _CONFIGURED_CACHE_DIR

        requested_dir = Path(os.environ.get(_CACHE_ENV) or _default_cache_dir())
        cache_dir = _create_cache_dir(requested_dir)

        import yfinance as yf

        set_cache_location = getattr(yf, "set_tz_cache_location", None)
        if callable(set_cache_location):
            try:
                set_cache_location(str(cache_dir))
            except OSError as exc:
                fallback_dir = Path(tempfile.mkdtemp(prefix="icg-yfinance-"))
                logger.warning(
                    "[yfinance] cache setup failed path=%s fallback=%s error=%s",
                    cache_dir,
                    fallback_dir,
                    type(exc).__name__,
                )
                set_cache_location(str(fallback_dir))
                cache_dir = fallback_dir
        else:
            logger.warning("[yfinance] set_tz_cache_location unavailable; using default cache")

        _CONFIGURED_CACHE_DIR = cache_dir
        return cache_dir


def download(*args: Any, **kwargs: Any) -> pd.DataFrame:
    """Run ``yf.download`` with cache setup and a process-local download lock."""
    import yfinance as yf

    configure_yfinance_cache()
    with _DOWNLOAD_LOCK:
        return yf.download(*args, **kwargs)


def regular_market_quote(ticker: str, *, timeout: float = 12) -> dict[str, Any]:
    """일봉 응답 메타데이터의 정규장 마지막 가격과 그 시각 (DN2026_0146).

    Yahoo 는 최신 완료 세션의 일봉 종가를 비워 보낼 때가 있다. ``yf.download`` 는 메타데이터를
    돌려주지 않아 Ticker 로 읽는다. 값의 유효성 판정은 호출부가 한다.
    """
    import yfinance as yf

    configure_yfinance_cache()
    with _DOWNLOAD_LOCK:
        client = yf.Ticker(ticker)
        client.history(period="5d", interval="1d", timeout=timeout)
        meta = client.history_metadata or {}
    return {"price": meta.get("regularMarketPrice"), "time": _meta_time(meta)}


def _meta_time(meta: dict) -> datetime | None:
    stamp = meta.get("regularMarketTime")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        stamp = datetime.fromtimestamp(stamp, tz=timezone.utc)
    return stamp if isinstance(stamp, datetime) else None


def previous_close_quote(ticker: str, session: date, *, timeout: float = 12) -> dict[str, Any]:
    """1일 조회 메타데이터의 전일 종가와, 대조용으로 ``session`` 의 마지막 5분봉 값 (DN2026_0146).

    VIX 는 뉴욕 새벽에도 거래돼 정규장 가격이 다음 세션 값으로 넘어간다. 그때 직전 세션 종가는
    여기에만 남는다(운영 러너 실측 2026-12-23). 전일 종가에는 날짜가 없어 5분봉으로 대조한다.
    """
    import yfinance as yf

    configure_yfinance_cache()
    with _DOWNLOAD_LOCK:
        client = yf.Ticker(ticker)
        client.history(period="1d", interval="1d", timeout=timeout)
        meta = dict(client.history_metadata or {})
        bars = yf.Ticker(ticker).history(period="5d", interval="5m", prepost=False, timeout=timeout)
    intraday = None
    if not bars.empty:
        closes = bars["Close"].tz_convert("America/New_York").dropna()
        closes = closes[[stamp.date() == session for stamp in closes.index]]
        intraday = float(closes.iloc[-1]) if not closes.empty else None
    return {"price": meta.get("chartPreviousClose"), "time": _meta_time(meta),
            "intraday_close": intraday}
