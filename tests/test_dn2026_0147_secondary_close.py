"""DN2026_0147: 종가 이중화 — 공급사가 다른 채널(FRED·Cboe·FMP)과 교차 확인."""
from datetime import date
from unittest.mock import MagicMock

import pytest

from engine.data import market_fetcher, secondary_close, yfinance_client
from engine.data.secondary_close import dated_close  # conftest 차단 전 원본
from tests.test_dn2026_0146_expected_session import (
    CLOSE_1223,
    NDQ_GAP,
    NOW_1224,
    PREVIOUS,
    SPY_GAP,
    _previous_gap,
    collect,
    ny,
    quote,
)

D22, D23 = date(2026, 12, 22), date(2026, 12, 23)
CBOE = ("DATE,OPEN,HIGH,LOW,CLOSE\n12/21/2026,17.74,17.94,16.85,17.000000\n"
        "12/22/2026,17.50,18.22,17.08,17.350000\n")


@pytest.fixture
def web(monkeypatch):
    """URL 조각 → 응답. 값이 예외면 던진다."""
    replies, calls = {}, []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        found = next((v for k, v in replies.items() if k in url), None)
        if isinstance(found, Exception):
            raise found
        reply = MagicMock()
        if isinstance(found, str):
            reply.text = found
        else:
            reply.json.return_value = found
        return reply

    monkeypatch.setattr(secondary_close.requests, "get", get)
    monkeypatch.setenv("FRED_API_KEY", "k-fred")
    monkeypatch.setenv("FMP_API_KEY", "k-fmp")
    replies["calls"] = calls
    return replies


def fred(day, value):
    return {"observations": [{"date": day, "value": value}]}


# ── 채널 계약: 요청한 날짜 값만 ────────────────────────────────────────────────
def test_nasdaq_comes_from_fred(web):
    web["stlouisfed"] = fred("2026-12-22", "24745.98")
    assert dated_close("^IXIC", D22) == (24745.98, "fred_nasdaqcom")


@pytest.mark.parametrize("payload", [
    {"observations": []}, fred("2026-12-22", "."), fred("2026-12-21", "25017.28"), {},
    fred("2026-12-22", "nan"), fred("2026-12-22", "0"), ConnectionError("offline")])
def test_fred_never_returns_another_date_or_blank(web, payload):
    web["stlouisfed"] = payload
    assert dated_close("^IXIC", D22) is None


def test_vix_prefers_cboe_then_fred(web):
    web["cboe"] = CBOE
    web["stlouisfed"] = fred("2026-12-23", "15.68")
    assert dated_close("^VIX", D22) == (17.35, "cboe_vix_history")
    assert dated_close("^VIX", D23) == (15.68, "fred_vixcls")
    web["cboe"] = TimeoutError()
    web["stlouisfed"] = fred("2026-12-22", "17.35")
    assert dated_close("^VIX", D22) == (17.35, "fred_vixcls")


def test_spy_uses_fmp_with_header_key(web):
    web["financialmodelingprep"] = [{"symbol": "SPY", "date": "2026-12-22", "price": 728.7}]
    assert dated_close("SPY", D22) == (728.7, "fmp_eod")
    url, kwargs = web["calls"][-1]
    assert kwargs["headers"] == {"apikey": "k-fmp"}
    assert "k-fmp" not in url and "k-fmp" not in str(kwargs["params"])
    assert kwargs["timeout"] == 10


@pytest.mark.parametrize("payload", [
    [], {"Error Message": "limit"}, [{"symbol": "SPY", "date": "2026-12-21", "price": 731.48}],
    [{"symbol": "QQQ", "date": "2026-12-22", "price": 1.0}]])
def test_fmp_unusable_payload(web, payload):
    web["financialmodelingprep"] = payload
    assert dated_close("SPY", D22) is None


@pytest.mark.parametrize("ticker, env", [("SPY", "FMP_API_KEY"), ("^IXIC", "FRED_API_KEY")])
@pytest.mark.parametrize("value", ["", "  "])
def test_missing_key_makes_no_request(web, monkeypatch, ticker, env, value):
    monkeypatch.setenv(env, value)
    assert dated_close(ticker, D22) is None and web["calls"] == []


def test_failure_log_has_no_key(web, caplog):
    web["stlouisfed"] = ConnectionError("https://api.stlouisfed.org/?api_key=k-fred")
    dated_close("^IXIC", D22)
    assert "k-fred" not in caplog.text and "ConnectionError" in caplog.text


def test_fmp_is_not_used_for_nasdaq(web):
    web["financialmodelingprep"] = [{"symbol": "^IXIC", "date": "2026-12-23", "price": 24975.3785}]
    assert dated_close("^IXIC", D23) is None
    assert all("financialmodelingprep" not in url for url, _ in web["calls"])


# ── 직전 종가 이중화 ──────────────────────────────────────────────────────────
SECOND = {("SPY", D22): (728.7, "fmp_eod"), ("^IXIC", D22): (24745.98, "fred_nasdaqcom")}


def second(monkeypatch, values):
    monkeypatch.setattr(secondary_close, "dated_close", lambda t, s: values.get((t, s)))


def test_previous_close_from_second_channel_when_yahoo_has_none(monkeypatch):
    second(monkeypatch, SECOND)
    market, status, summary, _, _, _ = _previous_gap(monkeypatch, {})
    assert summary["aligned"] is True
    assert market["spy_change"] == 0.7877 and market["nasdaq_change"] == 1.1436
    assert status["nasdaq_change"]["previous_close_source"] == "fred_nasdaqcom"


def test_agreeing_channels_are_both_recorded(monkeypatch):
    second(monkeypatch, SECOND)
    market, status, _, _, _, _ = _previous_gap(monkeypatch, PREVIOUS)
    assert market["spy_change"] == 0.7877
    assert status["spy_change"]["previous_close_source"] == "chart_previous_close+fmp_eod"


def test_disagreeing_channels_block(monkeypatch):
    second(monkeypatch, {**SECOND, ("^IXIC", D22): (25017.28, "fred_nasdaqcom")})
    market, _, summary, _, _, _ = _previous_gap(monkeypatch, PREVIOUS)
    assert market["nasdaq_change"] is None and summary["mismatched"] == ["nasdaq_change"]
    assert market["spy_change"] == 0.7877


# ── 최신 종가 이중화 ──────────────────────────────────────────────────────────
def _latest(monkeypatch, values, intraday):
    second(monkeypatch, values)
    monkeypatch.setattr(yfinance_client, "previous_close_quote", lambda t, s, **k: {
        "price": None, "time": None, "intraday_close": intraday})
    rows = SPY_GAP[:2] + [("2026-12-22", 728.7)]
    ndq = NDQ_GAP[:2] + [("2026-12-22", 24745.98), ("2026-12-23", 25028.963)]
    return collect(monkeypatch, {"SPY": rows, "^IXIC": ndq}, now=NOW_1224)


def test_latest_spy_from_fmp_needs_matching_bar(monkeypatch):
    market, status, summary, _, _ = _latest(monkeypatch, {("SPY", D23): (734.44, "fmp_eod")}, 734.40)
    assert summary["aligned"] is True and market["spy_change"] == 0.7877
    assert status["spy_change"]["close_source"] == "fmp_eod"


@pytest.mark.parametrize("price, intraday", [(732.90, 734.40), (734.44, None)])
def test_latest_fmp_price_frozen_or_unverified_is_rejected(monkeypatch, price, intraday):
    market, _, summary, _, _ = _latest(monkeypatch, {("SPY", D23): (price, "fmp_eod")}, intraday)
    assert market["spy_change"] is None and summary["mismatched"] == ["spy_change"]


def test_daily_download_outage_is_recovered(monkeypatch):
    """Yahoo 일봉 조회가 통째로 실패해도 정규장 가격 + 둘째 채널로 계산한다."""
    second(monkeypatch, SECOND)
    monkeypatch.setattr(market_fetcher, "_download_ticker", MagicMock(side_effect=ValueError("empty")))
    monkeypatch.setattr(market_fetcher, "_regular_market_quote", lambda t: {
        "SPY": quote(734.44, CLOSE_1223), "^IXIC": quote(25028.963, ny(12, 23, 17, 15))}.get(t))
    status: dict = {}
    market = market_fetcher.fetch_all(source_status=status, completed_only=True, now=NOW_1224)
    summary = market_fetcher.align_equity_sessions(market, status, sleep=lambda s: None, now=NOW_1224)
    assert summary["aligned"] is True
    assert market["spy_change"] == 0.7877 and market["nasdaq_change"] == 1.1436


def test_total_outage_still_blocks(monkeypatch):
    monkeypatch.setattr(market_fetcher, "_download_ticker", MagicMock(side_effect=ValueError("empty")))
    status: dict = {}
    market = market_fetcher.fetch_all(source_status=status, completed_only=True, now=NOW_1224)
    summary = market_fetcher.align_equity_sessions(market, status, sleep=lambda s: None, now=NOW_1224)
    assert market["spy_change"] is None and summary["aligned"] is False


def test_vix_from_cboe_when_yahoo_has_no_row(monkeypatch):
    second(monkeypatch, {("^VIX", D22): (17.35, "cboe_vix_history")})
    monkeypatch.setattr(market_fetcher, "_download_ticker", MagicMock(side_effect=ValueError("empty")))
    status: dict = {}
    values = market_fetcher.fetch_macro_overrides(
        source_status=status, vix_session="2026-12-22", fill_blank=True, now=ny(12, 23, 6, 27))
    assert values["vix"] == 17.35 and status["vix"]["close_source"] == "cboe_vix_history"


def test_shadow_never_asks_second_channel(monkeypatch):
    asked = MagicMock()
    monkeypatch.setattr(secondary_close, "dated_close", asked)
    monkeypatch.setattr(market_fetcher, "_download_ticker", MagicMock(side_effect=ValueError("empty")))
    market_fetcher.fetch_all(source_status={}, completed_only=False, now=NOW_1224)
    asked.assert_not_called()


def test_workflows_pass_the_optional_key():
    from pathlib import Path

    for name in ("run_market.yml", "market_source_probe.yml"):
        text = Path(".github/workflows", name).read_text(encoding="utf-8")
        assert "FMP_API_KEY: ${{ secrets.FMP_API_KEY }}" in text, name
