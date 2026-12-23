"""DN2026_0146: 있어야 할 미국 세션 기준 판정, 빈 최신 봉의 정규장 가격 보정.

재현 대상 (운영 실측):
- 2026-12-23 1차: Nasdaq 12-22 / SPY 12-21 → STEP 2 실패 (run 51221112715 attempt 1)
- 2026-12-23 2차: 둘 다 12-21 → aligned=True 로 통과, 같은 세션 반복으로 조용히 생략 (attempt 2)
- 2026-12-16: 둘 다 12-14 (12-15 세션 누락) → 같은 방식으로 조용히 생략
종가는 FMP 일별 종가 대조값.
"""
from datetime import date, datetime, timezone
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from engine.data import market_fetcher, market_session, snapshot_writer
from engine.data.yfinance_client import (  # conftest 차단 전 원본
    previous_close_quote,
    regular_market_quote,
)
from scripts import check_major_event_gate as gate
from tests.test_dn2026_0138_market_session_guard import _run_step_data

NY = ZoneInfo("America/New_York")
SPY = [("2026-12-17", 719.14), ("2026-12-18", 727.39), ("2026-12-21", 731.48), ("2026-12-22", 728.70)]
NDQ = [("2026-12-17", 24420.18), ("2026-12-18", 24888.18), ("2026-12-21", 25017.28),
       ("2026-12-22", 24745.98)]
VIX = [("2026-12-18", 17.39), ("2026-12-21", 17.00), ("2026-12-22", 17.35)]
RUN1 = datetime(2026, 12, 23, 1, 44, tzinfo=timezone.utc)
RUN2 = datetime(2026, 12, 23, 11, 27, tzinfo=timezone.utc)
SPY_1222 = round((728.70 - 731.48) / 731.48 * 100, 4)
NDQ_1222 = round((24745.98 - 25017.28) / 25017.28 * 100, 4)


def ny(month, day, hour, minute, year=2026):
    return datetime(year, month, day, hour, minute, tzinfo=NY)


def frame(rows):
    return pd.DataFrame({"Close": [v for _, v in rows]}, index=pd.to_datetime([d for d, _ in rows]))


def blank_last(rows):
    return rows[:-1] + [(rows[-1][0], None)]


def quote(price, stamp):
    return {"price": price, "time": stamp}


def collect(monkeypatch, frames, quotes=None, *, now=RUN2):
    """frames·quotes: 티커 → 값. quotes 가 없으면 정규장 가격 조회 실패로 본다."""
    monkeypatch.setattr(market_fetcher, "_download_ticker",
                        lambda t, p: frame(frames.get(t, [("2026-12-21", 1.0), ("2026-12-22", 2.0)])))
    monkeypatch.setattr(market_fetcher, "_regular_market_quote",
                        lambda t: (quotes or {}).get(t), raising=False)
    status: dict = {}
    market = market_fetcher.fetch_all("2026-12-23", source_status=status, completed_only=True, now=now)
    waits: list[float] = []
    summary = market_fetcher.align_equity_sessions(market, status, sleep=waits.append, now=now)
    verdict = market_session.evaluate(status, mode="enforce", previous_session="2026-12-21", now=now)
    return market, status, summary, verdict, waits


# ── 결함 1: 둘 다 뒤처지면 통과하던 문제 (12-23 2차, 12-16) ───────────────────
def test_both_indices_stale_is_not_aligned(monkeypatch):
    market, status, summary, verdict, waits = collect(
        monkeypatch, {"SPY": SPY[:3], "^IXIC": NDQ[:3]})
    assert summary["aligned"] is False
    assert summary["target_session"] == "2026-12-22"
    assert summary["mismatched"] == ["nasdaq_change", "spy_change"]
    assert market["spy_change"] is None and market["nasdaq_change"] is None
    assert status["spy_change"]["status"] == "session_mismatch"
    assert waits == [20.0, 20.0]
    assert verdict["would_block"] is True
    # 핵심: 장애가 '같은 세션 반복' 으로 위장되지 않는다.
    assert verdict["repeat_of_previous"] is not True


def test_december_16_stale_pair_is_blocked(monkeypatch):
    rows = [("2026-12-11", 705.29), ("2026-12-14", 697.43)]
    _, _, summary, _, _ = collect(monkeypatch, {"SPY": rows, "^IXIC": rows},
                                  now=datetime(2026, 12, 16, 7, 46, tzinfo=timezone.utc))
    assert summary["aligned"] is False and summary["target_session"] == "2026-12-15"


# ── 결함 2: 빈 최신 봉 보정 ───────────────────────────────────────────────────
@pytest.mark.parametrize("now", [RUN1, RUN2])
@pytest.mark.parametrize("shape", [blank_last, lambda rows: rows[:-1]], ids=["null_close", "row_absent"])
def test_blank_latest_bar_is_filled_from_regular_price(monkeypatch, shape, now):
    close = ny(12, 22, 16, 0)
    market, status, summary, verdict, waits = collect(
        monkeypatch, {"SPY": shape(SPY), "^IXIC": shape(NDQ)},
        {"SPY": quote(728.70, close), "^IXIC": quote(24745.98, ny(12, 22, 17, 15))}, now=now)
    assert market["spy_change"] == SPY_1222 == -0.3801
    assert market["nasdaq_change"] == NDQ_1222
    assert summary["aligned"] is True and waits == []
    meta = status["spy_change"]
    assert meta["status"] == "ok" and meta["market_session_date"] == "2026-12-22"
    assert meta["previous_session_date"] == "2026-12-21"
    assert meta["close_source"] == "regular_market_price"
    assert verdict["effective_session_date"] == "2026-12-22"
    assert verdict["repeat_of_previous"] is False and verdict["would_block"] is False


def test_complete_bars_never_ask_for_the_quote(monkeypatch):
    monkeypatch.setattr(market_fetcher, "_download_ticker",
                        lambda t, p: frame(SPY if t == "SPY" else NDQ))
    asked = []
    monkeypatch.setattr(market_fetcher, "_regular_market_quote", asked.append, raising=False)
    status: dict = {}
    market = market_fetcher.fetch_all(source_status=status, completed_only=True, now=RUN2)
    assert market["spy_change"] == SPY_1222 and asked == []
    assert "close_source" not in status["spy_change"]


@pytest.mark.parametrize("bad", [
    None,
    quote(728.70, ny(12, 21, 16, 0)),      # 이전 세션 가격
    quote(728.70, ny(12, 23, 9, 45)),      # 다음 세션 장중 가격
    quote(728.70, ny(12, 22, 15, 30)),     # 마감 전에 멈춘 가격
    quote(None, ny(12, 22, 16, 0)),
    quote(float("nan"), ny(12, 22, 16, 0)),
    quote(0.0, ny(12, 22, 16, 0)),
    quote(728.70, None),
    quote(728.70, datetime(2026, 12, 22, 16, 0)),  # 시간대 없는 시각
])
def test_unusable_quote_is_rejected(monkeypatch, bad):
    market, _, summary, _, _ = collect(
        monkeypatch, {"SPY": SPY[:3], "^IXIC": NDQ}, {"SPY": bad})
    assert market["spy_change"] is None
    assert summary["mismatched"] == ["spy_change"]


def test_early_close_day_accepts_one_pm_price(monkeypatch):
    # 12-24 는 13:00 조기 폐장. 12-25 휴장일 실행은 12-24 세션이 기준이다.
    now = datetime(2026, 12, 25, 21, 37, tzinfo=timezone.utc)
    rows = [("2026-12-22", 100.0), ("2026-12-23", 101.0)]
    q = {t: quote(102.0, ny(12, 24, 13, 0)) for t in ("SPY", "^IXIC")}
    market, _, summary, _, _ = collect(monkeypatch, {"SPY": rows, "^IXIC": rows}, q, now=now)
    assert summary["aligned"] is True and summary["target_session"] == "2026-12-24"
    assert market["spy_change"] == round(1 / 101 * 100, 4)


# ── 결함 3: 중간 봉 누락 → 이틀치 등락률 ──────────────────────────────────────
def test_missing_previous_bar_is_not_a_daily_change(monkeypatch):
    gap = [SPY[0], SPY[1], SPY[3]]         # 12-21 누락, 12-22 존재
    market, _, summary, _, _ = collect(monkeypatch, {"SPY": gap, "^IXIC": NDQ})
    assert market["spy_change"] is None
    assert summary["mismatched"] == ["spy_change"]


def test_fill_requires_previous_bar(monkeypatch):
    market, _, _, _, _ = collect(
        monkeypatch, {"SPY": SPY[:2], "^IXIC": NDQ}, {"SPY": quote(728.70, ny(12, 22, 16, 0))})
    assert market["spy_change"] is None


def test_failed_first_download_is_retried(monkeypatch):
    calls = {"SPY": 0}

    def download(ticker, period):
        if ticker == "SPY":
            calls["SPY"] += 1
            if calls["SPY"] == 1:
                raise ValueError("empty")
            return frame(SPY)
        return frame(NDQ)

    monkeypatch.setattr(market_fetcher, "_download_ticker", download)
    status: dict = {}
    market = market_fetcher.fetch_all(source_status=status, completed_only=True, now=RUN2)
    assert market["spy_change"] is None
    summary = market_fetcher.align_equity_sessions(market, status, sleep=lambda s: None, now=RUN2)
    assert summary["aligned"] is True and market["spy_change"] == SPY_1222


# ── 거래일 달력 (NYSE 공식 일정 대조) ─────────────────────────────────────────
NYSE = {
    2026: ["01-01", "01-19", "02-16", "04-03", "05-25", "06-19", "07-03", "09-07", "11-26", "12-25"],
    2027: ["01-01", "01-18", "02-15", "03-26", "05-31", "06-18", "07-05", "09-06", "11-25", "12-24"],
    2028: ["01-17", "02-21", "04-14", "05-29", "06-19", "07-04", "09-04", "11-23", "12-25"],
}


@pytest.mark.parametrize("year", sorted(NYSE))
def test_trading_days_match_official_calendar(year):
    days = pd.date_range(f"{year}-01-01", f"{year}-12-31")
    closed = [d.strftime("%m-%d") for d in days
              if d.weekday() < 5 and not market_session.is_trading_day(d.date())]
    assert closed == NYSE[year]


def test_early_close_days_match_official_calendar():
    days = pd.date_range("2026-01-01", "2028-12-31")
    assert [d.date().isoformat() for d in days if market_session.is_early_close(d.date())] == [
        "2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24"]


@pytest.mark.parametrize("now, expected", [
    (ny(12, 22, 16, 14), "2026-12-21"),
    (ny(12, 22, 16, 15), "2026-12-22"),
    (ny(12, 23, 6, 27), "2026-12-22"),
    (ny(12, 25, 16, 37), "2026-12-24"),     # 성탄절 휴장
    (ny(12, 27, 17, 0), "2026-12-24"),      # 일요일
    (ny(12, 28, 16, 37), "2026-12-28"),
    (ny(1, 1, 16, 37, 2027), "2026-12-31"),
])
def test_expected_session_matrix(now, expected):
    assert market_session.expected_session(now).isoformat() == expected


@pytest.mark.parametrize("collected, sessions", [
    ("2026-11-25T01:00:51", ("2026-11-23", "2026-11-24")),
    ("2026-12-16T07:46:04", ("2026-12-14", "2026-12-14")),
    ("2026-12-23T01:44:42", ("2026-12-21", "2026-12-22")),
    ("2026-12-23T11:27:53", ("2026-12-21", "2026-12-21")),
])
def test_known_stale_runs_are_detected(collected, sessions):
    now = datetime.fromisoformat(collected + "+00:00")
    assert any(date.fromisoformat(s) != market_session.expected_session(now) for s in sessions)


# ── STEP 2 통합 ───────────────────────────────────────────────────────────────
def test_holiday_repeat_is_still_skipped(monkeypatch):
    rows = [("2026-12-23", 100.0), ("2026-12-24", 101.0)]
    _, status, summary, _, _ = collect(monkeypatch, {"SPY": rows, "^IXIC": rows},
                                       now=datetime(2026, 12, 25, 21, 37, tzinfo=timezone.utc))
    record = market_session.evaluate(status, mode="enforce", previous_session="2026-12-24",
                                     now=datetime(2026, 12, 25, 21, 37, tzinfo=timezone.utc))
    assert summary["aligned"] is True and record["repeat_of_previous"] is True
    decision = gate.apply_session_repeat(gate.decide_major_gate("BATTLE", ""), record)
    assert decision.gate_source == "same_session_as_previous"


def test_step_data_fails_with_expected_session_in_message(monkeypatch):
    # INTRADAY 봉은 12-03 까지. 12-04 마감 뒤 실행이면 두 지수가 함께 뒤처진 상태다.
    with pytest.raises(snapshot_writer.CriticalDataMissingError) as exc:
        _run_step_data(monkeypatch, "enforce", now=ny(12, 4, 17, 37), vix_rows=VIX)
    assert "expected_session=2026-12-04" in str(exc.value)


def test_step_data_fills_vix_only_in_enforce(monkeypatch):
    monkeypatch.setattr(market_fetcher, "_regular_market_quote",
                        lambda t: quote(18.16, ny(12, 3, 16, 15)) if t == "^VIX" else None)
    rows = [("2026-12-01", 21.96), ("2026-12-02", 19.26)]
    payload = _run_step_data(monkeypatch, "enforce", now=ny(12, 3, 17, 37), vix_rows=rows)
    assert payload["vix"] == 18.16
    assert payload["data_quality"]["source_status"]["vix"]["close_source"] == "regular_market_price"
    assert payload["data_quality"]["market_session"]["expected_session_date"] == "2026-12-03"
    shadow = _run_step_data(monkeypatch, "shadow", now=ny(12, 3, 17, 37), vix_rows=rows)
    assert shadow["vix"] == 19.0           # shadow 는 기존 동작(FRED 유지)


# ── yfinance 메타데이터 읽기 ──────────────────────────────────────────────────
@pytest.mark.parametrize("raw", [
    int(ny(12, 22, 16, 0).timestamp()), pd.Timestamp("2026-12-22 16:00", tz="America/New_York")])
def test_quote_reads_history_metadata(monkeypatch, raw):
    from engine.data import yfinance_client

    ticker = MagicMock()
    ticker.history_metadata = {"regularMarketPrice": 728.7, "regularMarketTime": raw}
    fake = MagicMock()
    fake.Ticker.return_value = ticker
    monkeypatch.setitem(__import__("sys").modules, "yfinance", fake)
    monkeypatch.setattr(yfinance_client, "configure_yfinance_cache", lambda: None)
    result = regular_market_quote("SPY")
    assert result["price"] == 728.7
    assert result["time"] == ny(12, 22, 16, 0)


def test_quote_failure_does_not_break_collection(monkeypatch):
    from engine.data import yfinance_client

    monkeypatch.setattr(yfinance_client, "regular_market_quote",
                        MagicMock(side_effect=RuntimeError("offline")))
    monkeypatch.setattr(market_fetcher, "_download_ticker", lambda t, p: frame(SPY[:3]))
    info = market_fetcher._fetch_ticker_safe("SPY", with_source=True, completed_only=True, now=RUN2)
    assert info["source_session"].date() == date(2026, 12, 21)


# ── VIX: 새벽 거래로 정규장 가격이 다음 세션으로 넘어간 경우 (러너 실측 12-23 20:58 KST) ──
VIX_LIVE = [("2026-12-18", 17.39), ("2026-12-21", 17.00), ("2026-12-23", 17.24)]


def _vix(monkeypatch, previous, now=RUN2):
    from engine.data import yfinance_client

    monkeypatch.setattr(market_fetcher, "_download_ticker", lambda t, p: frame(VIX_LIVE))
    monkeypatch.setattr(market_fetcher, "_regular_market_quote",
                        lambda t: quote(17.24, ny(12, 23, 6, 43)))
    monkeypatch.setattr(yfinance_client, "previous_close_quote", lambda *a, **k: previous)
    status: dict = {}
    values = market_fetcher.fetch_macro_overrides(
        source_status=status, vix_session="2026-12-22", fill_blank=True, now=now)
    return values["vix"], status["vix"]


def _previous(price=17.35, stamp=ny(12, 23, 6, 45), intraday=17.36):
    return {"price": price, "time": stamp, "intraday_close": intraday}


def test_vix_uses_previous_close_after_overnight_trading_starts(monkeypatch):
    value, meta = _vix(monkeypatch, _previous())
    assert value == 17.35
    assert meta["status"] == "ok" and meta["market_session_date"] == "2026-12-22"
    assert meta["close_source"] == "chart_previous_close"


@pytest.mark.parametrize("previous", [
    _previous(price=None),
    _previous(price=float("nan")),
    _previous(intraday=None),                       # 대조할 5분봉 없음
    _previous(price=17.00, intraday=17.36),         # 12-21 종가가 온 경우 (2.07% 차이)
    _previous(stamp=ny(12, 24, 6, 45)),             # 이틀 뒤 시각이면 12-23 종가일 수 있음
    _previous(stamp=ny(12, 22, 16, 15)),            # 같은 날이면 전일 종가는 12-21
    _previous(stamp=None),
])
def test_vix_previous_close_is_rejected_without_proof(monkeypatch, previous):
    value, meta = _vix(monkeypatch, previous)
    assert value is None and meta["status"] != "ok"


def test_previous_close_path_is_vix_only(monkeypatch):
    from engine.data import yfinance_client

    asked = MagicMock(return_value=_previous())
    monkeypatch.setattr(yfinance_client, "previous_close_quote", asked)
    market, _, _, _, _ = collect(monkeypatch, {"SPY": SPY[:3], "^IXIC": NDQ})
    assert market["spy_change"] is None
    asked.assert_not_called()


def test_previous_close_quote_reads_day_meta_and_session_bar(monkeypatch):
    from engine.data import yfinance_client

    index = pd.DatetimeIndex(["2026-12-22 16:05", "2026-12-22 16:10", "2026-12-23 03:15"],
                             tz="America/New_York")
    ticker = MagicMock()
    ticker.history_metadata = {"chartPreviousClose": 17.35,
                               "regularMarketTime": int(ny(12, 23, 6, 45).timestamp())}
    ticker.history.side_effect = lambda **kw: pd.DataFrame(
        {"Close": [17.34, 17.36, 17.30]}, index=index)
    fake = MagicMock()
    fake.Ticker.return_value = ticker
    monkeypatch.setitem(__import__("sys").modules, "yfinance", fake)
    monkeypatch.setattr(yfinance_client, "configure_yfinance_cache", lambda: None)
    assert previous_close_quote("^VIX", date(2026, 12, 22)) == {
        "price": 17.35, "time": ny(12, 23, 6, 45), "intraday_close": 17.36}
    # 전일 종가 메타는 1일 조회에서만 직전 세션을 뜻한다.
    assert ticker.history.call_args_list[0].kwargs["period"] == "1d"


@pytest.mark.parametrize("stamp, accepted", [
    (ny(12, 22, 16, 5), False),      # 주식은 마감, VIX 는 아직 산출 중
    (ny(12, 22, 16, 13), False),
    (ny(12, 22, 16, 14), True),
    (ny(12, 22, 16, 15), True),
])
def test_vix_quote_waits_for_its_own_close(monkeypatch, stamp, accepted):
    monkeypatch.setattr(market_fetcher, "_regular_market_quote", lambda t: quote(17.35, stamp))
    close = market_fetcher._session_close_from_quote("^VIX", date(2026, 12, 22))
    assert close == (17.35 if accepted else None)
    assert market_fetcher._session_close_from_quote("SPY", date(2026, 12, 22)) == 17.35


def test_yfinance_floor_keeps_one_day_metadata():
    from pathlib import Path

    from packaging.requirements import Requirement

    lines = [line.split("#")[0].strip() for line in Path("requirements.txt").read_text().splitlines()]
    found = [Requirement(line) for line in lines if line.startswith("yfinance")]
    assert len(found) == 1
    assert not found[0].specifier.contains("0.2.66") and found[0].specifier.contains("1.9.0")


# ── 12-24 07:48 KST 운영 실패(run 51456733385): 최신 봉은 있고 직전(12-22) 봉이 계속 비어 있음 ──
NOW_1224 = datetime(2026, 12, 23, 22, 48, tzinfo=timezone.utc)
SPY_GAP = [("2026-12-18", 727.39), ("2026-12-21", 731.48), ("2026-12-23", 734.44)]
NDQ_GAP = [("2026-12-18", 24888.1797), ("2026-12-21", 25017.2793), ("2026-12-23", 25028.963)]
CLOSE_1223 = ny(12, 23, 16, 0)
PREVIOUS = {
    "SPY": {"price": 728.7, "time": CLOSE_1223, "intraday_close": 728.68},
    "^IXIC": {"price": 24745.98, "time": ny(12, 23, 17, 15), "intraday_close": 24742.15625},
}


def _previous_gap(monkeypatch, previous, *, frames=None, quotes=None, now=NOW_1224):
    from engine.data import yfinance_client

    asked = []

    def lookup(ticker, session, **kwargs):
        asked.append((ticker, session.isoformat()))
        return previous.get(ticker) or {"price": None, "time": None, "intraday_close": None}

    monkeypatch.setattr(yfinance_client, "previous_close_quote", lookup)
    result = collect(monkeypatch, frames or {"SPY": SPY_GAP, "^IXIC": NDQ_GAP}, quotes, now=now)
    return (*result, asked)


def test_missing_previous_bar_is_recovered(monkeypatch):
    market, status, summary, verdict, waits, asked = _previous_gap(monkeypatch, PREVIOUS)
    assert market["spy_change"] == round((734.44 - 728.7) / 728.7 * 100, 4) == 0.7877
    assert market["nasdaq_change"] == round((25028.963 - 24745.98) / 24745.98 * 100, 4) == 1.1436
    assert summary["aligned"] is True and waits == []
    meta = status["spy_change"]
    assert (meta["market_session_date"], meta["previous_session_date"]) == ("2026-12-23", "2026-12-22")
    assert meta["previous_close_source"] == "chart_previous_close" and "close_source" not in meta
    assert meta["completed_session"]["value"] == 0.7877
    assert verdict["would_block"] is False and verdict["repeat_of_previous"] is False
    assert sorted(asked) == [("SPY", "2026-12-22"), ("^IXIC", "2026-12-22")]


@pytest.mark.parametrize("bad", [
    {"price": 731.48, "time": CLOSE_1223, "intraday_close": 728.68},    # 12-21 종가(0.38% 차이)
    {"price": 728.7, "time": CLOSE_1223, "intraday_close": None},
    {"price": 728.7, "time": ny(12, 24, 9, 31), "intraday_close": 728.68},  # 다음 세션으로 넘어감
    {"price": None, "time": CLOSE_1223, "intraday_close": 728.68},
])
def test_unproven_previous_close_still_blocks(monkeypatch, bad):
    market, _, summary, _, _, _ = _previous_gap(monkeypatch, {**PREVIOUS, "SPY": bad})
    assert market["spy_change"] is None and summary["mismatched"] == ["spy_change"]
    assert market["nasdaq_change"] == 1.1436


def test_blank_latest_and_missing_previous_are_both_recovered(monkeypatch):
    frames = {"SPY": SPY_GAP[:2], "^IXIC": NDQ_GAP[:2]}
    quotes = {"SPY": quote(734.44, CLOSE_1223), "^IXIC": quote(25028.963, ny(12, 23, 17, 15))}
    market, status, summary, _, _, _ = _previous_gap(
        monkeypatch, PREVIOUS, frames=frames, quotes=quotes)
    assert summary["aligned"] is True and market["spy_change"] == 0.7877
    assert status["spy_change"]["close_source"] == "regular_market_price"
    assert status["spy_change"]["previous_close_source"] == "chart_previous_close"


def test_complete_bars_never_ask_for_previous_close(monkeypatch):
    _, _, summary, _, _, asked = _previous_gap(
        monkeypatch, PREVIOUS, frames={"SPY": SPY, "^IXIC": NDQ}, now=RUN2)
    assert summary["aligned"] is True and asked == []


def test_shadow_does_not_recover_previous_close(monkeypatch):
    from engine.data import yfinance_client

    asked = MagicMock()
    monkeypatch.setattr(yfinance_client, "previous_close_quote", asked)
    monkeypatch.setattr(market_fetcher, "_download_ticker",
                        lambda t, p: frame({"SPY": SPY_GAP}.get(t, NDQ_GAP)))
    market_fetcher.fetch_all(source_status={}, completed_only=False, now=NOW_1224)
    asked.assert_not_called()
