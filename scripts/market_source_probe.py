"""Fresh provider collection; no database, paid calls, or launch approval."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from math import isfinite
from pathlib import Path

from engine.data import (
    feargreed_fetcher,
    fred_fetcher,
    market_fetcher,
    market_session,
    yfinance_client,
)
from engine.data.critical_fallback_resolver import resolve_critical_fallbacks

KST = timezone(timedelta(hours=9))


def safe_json(value):
    if isinstance(value, float) and not isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: safe_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [safe_json(item) for item in value]
    return value


def collect_snapshot(now):
    day = now.astimezone(KST).date().isoformat()
    sources = {}
    fred = fred_fetcher.fetch_all(day, source_status=sources)
    market = market_fetcher.fetch_all(day, source_status=sources)
    overrides = {}
    for field, value in market_fetcher.fetch_macro_overrides(
        source_status=overrides, vix_session=market_fetcher.matched_equity_session(sources)
    ).items():
        if value is not None:
            fred[field] = value
            sources[field] = overrides[field]
    fg = feargreed_fetcher.fetch_all(day, source_status=sources, use_cache=False)
    payload, quality = resolve_critical_fallbacks(
        snapshot_date=day,
        payload={**fred, **market, **fg},
        source_status=sources,
        recent_snapshots=[],
    )
    return safe_json(
        {**payload, "snapshot_date": day, "created_at": now.isoformat(), "data_quality": quality}
    )


def _secondary_raw():
    """공급사가 다른 후보의 최신 관측일과 값 (DN2026_0147 실측)."""
    import csv
    import os

    import requests
    from fredapi import Fred

    raw = {}
    fred = Fred(api_key=os.environ.get("FRED_API_KEY", ""))
    for series in ("NASDAQCOM", "SP500", "VIXCLS"):
        try:
            tail = fred.get_series(series).dropna().tail(3)
            raw[series] = {"rows": [[d.date().isoformat(), float(v)] for d, v in tail.items()],
                           "last_updated": str(fred.get_series_info(series)["last_updated"])}
        except Exception as exc:
            raw[series] = type(exc).__name__
    try:
        reply = requests.get("https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv",
                             timeout=20)
        rows = list(csv.DictReader(reply.text.splitlines()))
        raw["cboe"] = {"status": reply.status_code, "rows": [dict(row) for row in rows[-3:]],
                       "last_modified": reply.headers.get("Last-Modified")}
    except Exception as exc:
        raw["cboe"] = type(exc).__name__
    return raw


def session_evidence(now):
    """DN2026_0146: 최신 봉 누락과 정규장 가격 보정 가능 여부를 공급사 응답 그대로 기록한다."""
    expected = market_session.expected_session(now)
    evidence = {"expected_session": expected.isoformat(),
                "previous_session": market_session.previous_trading_day(expected).isoformat(),
                "tickers": {}}
    for ticker in ("SPY", "^IXIC", "^VIX"):
        row = {}
        try:
            data = market_fetcher._download_ticker(ticker, "5d")
            closes = data[[c for c in data.columns if c == "Close" or c[0] == "Close"][0]]
            row["bars"] = [[stamp.date().isoformat(), None if value != value else round(float(value), 4)]
                           for stamp, value in closes.items()]
        except Exception as exc:
            row["bars_error"] = type(exc).__name__
        quote = market_fetcher._regular_market_quote(ticker) or {}
        stamp = quote.get("time")
        row["regular_price"] = quote.get("price")
        row["regular_time"] = stamp.isoformat() if stamp else None
        row["quote_usable"] = market_fetcher._session_close_from_quote(ticker, expected) is not None
        try:
            before = yfinance_client.previous_close_quote(
                ticker, market_session.previous_trading_day(expected))
            row["previous_close"] = {"price": before["price"], "intraday_close": before["intraday_close"],
                                     "time": before["time"].isoformat() if before["time"] else None}
        except Exception as exc:
            row["previous_close"] = {"error": type(exc).__name__}
        evidence["tickers"][ticker] = row
    evidence["secondary_raw"] = _secondary_raw()
    sources = {}
    values = market_fetcher.fetch_all(source_status=sources, completed_only=True, now=now)
    vix_sources = {}
    vix = market_fetcher.fetch_macro_overrides(
        source_status=vix_sources, vix_session=expected.isoformat(), fill_blank=True, now=now)["vix"]
    alignment = market_fetcher.align_equity_sessions(values, sources, attempts=0, now=now)
    evidence["enforce"] = {
        "aligned": alignment["aligned"], "mismatched": alignment["mismatched"],
        "spy_change": values["spy_change"], "nasdaq_change": values["nasdaq_change"],
        "vix": vix, "vix_source": vix_sources["vix"].get("close_source", "daily_bar"),
        "filled": sorted(k for k, v in sources.items()
                         if v.get("close_source") or v.get("previous_close_source")),
    }
    return safe_json(evidence)


def probe(*, now=None):
    started = now or datetime.now(timezone.utc)
    report = {
        "status": "BLOCKED",
        "mode": "fresh_observation_read_only",
        "checked_at": started.isoformat(),
        "source_commit": os.environ.get("GITHUB_SHA", "local"),
        "database_writes": 0,
        "paid_calls": 0,
        "publishes": 0,
        "unverified": ["source_contract", "persisted_snapshot", "production_db_contract", "facebook_receipt"],
    }
    try:
        snapshot = collect_snapshot(started)
        report["snapshot"] = snapshot
        report["status"] = "COLLECTED"
    except Exception as exc:
        code = getattr(exc, "code", None)
        report["error_code"] = (
            code
            if isinstance(code, str) and re.fullmatch(r"[A-Z_]{1,80}", code)
            else "SOURCE_PROBE_FAILED"
        )
        report["error_type"] = type(exc).__name__
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="output/market-source-probe.json", type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    report = probe()
    try:
        report["session_evidence"] = session_evidence(datetime.now(timezone.utc))
    except Exception as exc:
        report["session_evidence"] = {"error_type": type(exc).__name__}
    report["dependencies"] = {
        name: version(name) for name in ("yfinance", "fredapi", "pandas", "requests")
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False)
    args.output.write_text(body + "\n", encoding="utf-8")
    print("MARKET_SOURCE_PROBE_EVIDENCE=" + body)
    raise SystemExit(0 if report["status"] == "COLLECTED" else 1)


if __name__ == "__main__":
    main()
