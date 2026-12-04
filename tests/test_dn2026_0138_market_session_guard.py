"""DN2026_0138: 미국 정규장 세션 가드 — 완료 세션만 사용, 세션 불일치 차단, 같은 세션 반복 생략.

재현 대상 (운영 실측):
- 2026-12-04 회차: 미 동부 목 13:26 수집 → 진행 중인 12-03 봉이 종가로 저장됨
- 2026-11-25 회차: SPY 11-23 세션 + Nasdaq 11-24 세션이 섞여 발행됨
- 월요일·휴장 다음 날: 직전 회차와 같은 세션으로 다시 발행됨
"""
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import yaml

from engine.data import (
    crypto_fetcher,
    feargreed_fetcher,
    market_fetcher,
    market_session,
    sentiment_fetcher,
    snapshot_writer,
)
from engine.data.critical_fallback_resolver import resolve_critical_fallbacks
from scripts import check_major_event_gate as gate
from scripts import run_market

NY = ZoneInfo("America/New_York")


def ny(year, month, day, hour, minute):
    return datetime(year, month, day, hour, minute, tzinfo=NY)


def frame(rows):
    """rows: [(YYYY-MM-DD, close), ...]"""
    return pd.DataFrame({"Close": [v for _, v in rows]}, index=pd.to_datetime([d for d, _ in rows]))


# ── T-04 시각 행렬 ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("now, bar, expected", [
    (ny(2026, 12, 3, 9, 29), date(2026, 12, 3), True),    # 개장 전 당일 봉
    (ny(2026, 12, 3, 13, 26), date(2026, 12, 3), True),   # 12-04 회차 실측 시각
    (ny(2026, 12, 3, 15, 59), date(2026, 12, 3), True),
    (ny(2026, 12, 3, 16, 14), date(2026, 12, 3), True),   # 폐장 직후, 확정 여유 전
    (ny(2026, 12, 3, 16, 15), date(2026, 12, 3), False),
    (ny(2026, 12, 3, 16, 16), date(2026, 12, 3), False),
    (ny(2026, 12, 3, 13, 26), date(2026, 12, 2), False),  # 전일 봉은 완료
    (ny(2026, 12, 6, 15, 44), date(2026, 12, 4), False),  # 일요일 실행, 금요일 봉
    (ny(2026, 7, 8, 12, 36), date(2026, 7, 8), True),     # 여름(EDT) 정규장 중
    (ny(2026, 7, 8, 17, 37), date(2026, 7, 8), False),
])
def test_in_progress_matrix(now, bar, expected):
    assert market_session.is_in_progress(bar, now) is expected


def test_in_progress_uses_new_york_date_not_utc():
    # UTC 로는 이미 12-04 00:30 이지만 뉴욕은 12-03 19:30 — 12-03 봉은 완료.
    utc_now = datetime(2026, 12, 4, 0, 30, tzinfo=timezone.utc)
    assert market_session.is_in_progress(date(2026, 12, 3), utc_now) is False
    assert market_session.is_in_progress(date(2026, 12, 4), utc_now) is False


def test_naive_now_is_rejected():
    with pytest.raises(ValueError):
        market_session.new_york_now(datetime(2026, 12, 3, 13, 26))


# ── T-09 모드 파서 ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw, expected", [
    ("enforce", "enforce"), (" ENFORCE ", "enforce"), ("shadow", "shadow"),
    ("", "shadow"), ("-", "shadow"), ("—", "shadow"), ("none", "shadow"),
    ("true", "shadow"), ("live", "shadow"),
])
def test_guard_mode_defaults_to_shadow(raw, expected):
    assert market_session.guard_mode(raw) == expected


def test_guard_mode_reads_env(monkeypatch):
    monkeypatch.delenv(market_session.MODE_ENV, raising=False)
    assert market_session.guard_mode() == "shadow"
    monkeypatch.setenv(market_session.MODE_ENV, "enforce")
    assert market_session.guard_mode() == "enforce"


# ── T-01 장중 수집 (12-04 회차 재현) ─────────────────────────────────────────
INTRADAY = [("2026-12-01", 739.05), ("2026-12-02", 738.86), ("2026-12-03", 738.86)]


def test_legacy_fetch_takes_in_progress_bar_as_close(monkeypatch):
    """수정 전 동작의 고정: 마지막 봉을 그대로 쓰면 12-03 진행 중 값이 종가가 된다."""
    monkeypatch.setattr(market_fetcher, "_download_ticker", lambda t, p: frame(INTRADAY))
    info = market_fetcher._fetch_ticker_safe(
        "SPY", with_source=True, now=ny(2026, 12, 3, 13, 26))
    assert info["source_session"].date() == date(2026, 12, 3)
    assert info["pct_change"] == 0.0
    assert info["completed"]["in_progress_bar_dropped"] is True
    assert info["completed"]["session"].date() == date(2026, 12, 2)


def test_completed_only_drops_in_progress_bar(monkeypatch):
    monkeypatch.setattr(market_fetcher, "_download_ticker", lambda t, p: frame(INTRADAY))
    info = market_fetcher._fetch_ticker_safe(
        "SPY", with_source=True, completed_only=True, now=ny(2026, 12, 3, 13, 26))
    assert info["source_session"].date() == date(2026, 12, 2)
    assert info["previous_session"].date() == date(2026, 12, 1)
    assert info["pct_change"] == round((738.86 - 739.05) / 739.05 * 100, 4)


def test_completed_only_keeps_settled_bar(monkeypatch):
    monkeypatch.setattr(market_fetcher, "_download_ticker", lambda t, p: frame(INTRADAY))
    info = market_fetcher._fetch_ticker_safe(
        "SPY", with_source=True, completed_only=True, now=ny(2026, 12, 3, 16, 15))
    assert info["source_session"].date() == date(2026, 12, 3)
    assert info["completed"]["in_progress_bar_dropped"] is False


def test_completed_only_with_single_in_progress_bar_is_missing(monkeypatch):
    monkeypatch.setattr(market_fetcher, "_download_ticker",
                        lambda t, p: frame([("2026-12-03", 738.86)]))
    info = market_fetcher._fetch_ticker_safe(
        "SPY", with_source=True, completed_only=True, now=ny(2026, 12, 3, 13, 26))
    assert info == {"close": None, "prev_close": None, "pct_change": None}


# ── T-02·T-03 세션 불일치 (11-25 회차 재현) ───────────────────────────────────
SPY_STALE = [("2026-11-19", 715.87), ("2026-11-20", 689.81), ("2026-11-23", 722.29)]
SPY_FRESH = SPY_STALE + [("2026-11-24", 718.78)]
NDQ_FRESH = [("2026-11-20", 100.0), ("2026-11-23", 106.5074), ("2026-11-24", 104.9333)]
AFTER_CLOSE = ny(2026, 11, 24, 20, 0)


def _collect(monkeypatch, spy_frames, **kwargs):
    """spy_frames: SPY 응답을 호출 순서대로. 마지막 응답은 계속 반복한다."""
    calls = {"SPY": 0}

    def download(ticker, period):
        if ticker == "SPY":
            index = min(calls["SPY"], len(spy_frames) - 1)
            calls["SPY"] += 1
            return frame(spy_frames[index])
        if ticker == "^IXIC":
            return frame(NDQ_FRESH)
        return frame([("2026-11-23", 1300.0), ("2026-11-24", 1310.0)])

    monkeypatch.setattr(market_fetcher, "_download_ticker", download)
    status: dict = {}
    market = market_fetcher.fetch_all(
        "2026-11-25", source_status=status, completed_only=True, now=AFTER_CLOSE)
    waits: list[float] = []
    summary = market_fetcher.align_equity_sessions(
        market, status, sleep=waits.append, now=AFTER_CLOSE, **kwargs)
    return market, status, summary, waits


def test_session_mismatch_blocks_stale_index(monkeypatch):
    market, status, summary, waits = _collect(monkeypatch, [SPY_STALE])
    assert summary == {"aligned": False, "refetches": 2, "target_session": "2026-11-24",
                       "mismatched": ["spy_change"]}
    assert waits == [20.0, 20.0]                      # 대기 상한 40초 (job timeout 45분)
    assert market["spy_change"] is None               # 전 세션 +4.71% 를 쓰지 않는다
    assert status["spy_change"]["status"] == "session_mismatch"
    assert status["spy_change"]["required_session_date"] == "2026-11-24"
    assert market["nasdaq_change"] == round((104.9333 - 106.5074) / 106.5074 * 100, 4)


def test_refetch_recovers_when_provider_catches_up(monkeypatch):
    market, status, summary, waits = _collect(monkeypatch, [SPY_STALE, SPY_FRESH])
    assert summary["aligned"] is True and summary["refetches"] == 1
    assert waits == [20.0]
    assert market["spy_change"] == round((718.78 - 722.29) / 722.29 * 100, 4)   # 실제 -0.49%
    assert status["spy_change"]["status"] == "ok"
    assert status["spy_change"]["market_session_date"] == "2026-11-24"


def test_aligned_sessions_do_not_wait(monkeypatch):
    market, status, summary, waits = _collect(monkeypatch, [SPY_FRESH])
    assert summary["aligned"] is True and summary["refetches"] == 0 and waits == []


# ── T-06 전날 등락률 복사 금지 ────────────────────────────────────────────────
PAYLOAD = {"us10y": 5.0, "vix": 20.0, "oil_wti": 80.0, "spy_change": None,
           "nasdaq_change": -1.5, "btc_usd": 50000.0, "usdkrw": 1300.0, "fear_greed": 20}
YESTERDAY = [{"snapshot_date": "2026-11-24", "spy_change": 4.7085, "nasdaq_change": 6.5,
              "vix": 26.6}]


def test_legacy_fallback_copies_yesterdays_return():
    resolved, quality = resolve_critical_fallbacks(
        snapshot_date="2026-11-25", payload=PAYLOAD, source_status={},
        recent_snapshots=YESTERDAY)
    assert resolved["spy_change"] == 4.7085           # 기존 동작(이 변경의 대상)
    assert quality["status"] == "resolved_with_fallback"


def test_session_bound_fields_are_never_copied_in_enforce():
    resolved, quality = resolve_critical_fallbacks(
        snapshot_date="2026-11-25", payload=PAYLOAD, source_status={},
        recent_snapshots=YESTERDAY,
        no_fallback_fields=market_session.NO_STALE_FALLBACK_FIELDS)
    assert resolved["spy_change"] is None
    assert quality["status"] == "blocked"
    assert quality["missing_after"] == ["spy_change"]
    assert any("stale fallback not allowed" in reason for reason in quality["blocked_fields"])
    with pytest.raises(snapshot_writer.CriticalDataMissingError):
        snapshot_writer.enforce_critical_quality(resolved)


# ── T-05 같은 세션 반복 ───────────────────────────────────────────────────────
def _status(spy, ndq, completed_spy=None, completed_ndq=None, dropped=False):
    def meta(session, completed):
        return {"status": "ok", "market_session_date": session,
                "completed_session": {"market_session_date": completed or session,
                                      "in_progress_bar_dropped": dropped}}
    return {"spy_change": meta(spy, completed_spy), "nasdaq_change": meta(ndq, completed_ndq)}


def test_evaluate_flags_repeat_of_previous_session():
    result = market_session.evaluate(
        _status("2026-11-20", "2026-11-20"), mode="enforce",
        previous_session="2026-11-20", now=ny(2026, 11, 22, 16, 58))   # 월요일 회차(일요일 실행)
    assert result["effective_session_date"] == "2026-11-20"
    assert result["repeat_of_previous"] is True and result["would_skip"] is True
    assert result["would_block"] is False


def test_evaluate_shadow_reports_what_enforce_would_do():
    # 12-04 회차: 기존 방식은 12-03(진행 중), 완료 세션은 12-02 = 직전 회차와 같은 세션.
    result = market_session.evaluate(
        _status("2026-12-03", "2026-12-03", "2026-12-02", "2026-12-02", dropped=True),
        mode="shadow", previous_session="2026-12-02", now=ny(2026, 12, 3, 13, 26))
    assert result["effective_session_date"] == "2026-12-03"      # shadow 는 기존 값 그대로
    assert result["repeat_of_previous"] is False
    assert result["in_progress_bar_dropped"] is True
    assert result["completed_session_date"] == "2026-12-02"
    assert result["would_skip"] is True
    assert result["run_time_new_york"] == "2026-12-03 13:26"


def test_evaluate_mismatch_has_no_effective_session_in_enforce():
    result = market_session.evaluate(
        _status("2026-11-23", "2026-11-24"), mode="enforce", previous_session="2026-11-23",
        now=AFTER_CLOSE)
    assert result["equity_session_match"] is False
    assert result["effective_session_date"] is None
    assert result["repeat_of_previous"] is None
    assert result["would_block"] is True


def test_previous_session_reads_guard_record_then_legacy_spy_session():
    assert market_session.previous_session_from_quality(
        {"market_session": {"effective_session_date": "2026-12-02"},
         "source_status": {"spy_change": {"market_session_date": "2026-12-03"}}}) == "2026-12-02"
    assert market_session.previous_session_from_quality(
        {"source_status": {"spy_change": {"market_session_date": "2026-11-20"}}}) == "2026-11-20"
    assert market_session.previous_session_from_quality(None) is None
    assert market_session.previous_session_from_quality({"market_session": {}}) is None


MAJOR = gate.decide_major_gate("BATTLE", "TACTICAL")


@pytest.mark.parametrize("record, skipped", [
    ({"mode": "enforce", "repeat_of_previous": True}, True),
    ({"mode": "enforce", "repeat_of_previous": False}, False),
    ({"mode": "enforce", "repeat_of_previous": None}, False),
    ({"mode": "shadow", "repeat_of_previous": True}, False),     # shadow 는 생략하지 않는다
    ({"mode": "enforce", "repeat_of_previous": "true"}, False),  # 불리언만 인정
    (None, False), ("enforce", False), ({}, False),
])
def test_gate_skips_only_enforced_repeats(record, skipped):
    decision = gate.apply_session_repeat(MAJOR, record)
    assert decision.should_run_expensive is (not skipped)
    assert decision.gate_source == ("same_session_as_previous" if skipped else "regime")
    assert decision.regime == "BATTLE"


def test_gate_main_reads_snapshot_record(monkeypatch, capsys):
    from engine.common import supabase_client

    class Query:
        def __init__(self, name):
            self.name = name

        def select(self, *_):
            return self

        def eq(self, *_):
            return self

        def limit(self, *_):
            return self

        def execute(self):
            if self.name == "daily_analysis":
                return MagicMock(data=[{"regime": "BATTLE", "analysis_ctx_json": {}}])
            return MagicMock(data=[{"data_quality": {"market_session": {
                "mode": "enforce", "repeat_of_previous": True}}}])

    monkeypatch.setattr(supabase_client, "icg_table", Query)
    monkeypatch.setattr("sys.argv", ["gate", "--date", "2026-11-23"])
    gate.main()
    out = capsys.readouterr().out
    assert "should_run_expensive=false" in out
    assert "gate_source=same_session_as_previous" in out


# ── T-07·T-08 STEP 2 통합 (shadow / enforce) ─────────────────────────────────
def _run_step_data(monkeypatch, mode, *, now, vix_rows, previous_quality=None):
    monkeypatch.setenv("FRED_API_KEY", "fixture-not-a-secret")
    monkeypatch.setenv("MARKET_DATA_EXTENDED_ENABLED", "false")
    monkeypatch.setenv("CRITICAL_DATA_GATE_ENABLED", "true")
    if mode is None:
        monkeypatch.delenv(market_session.MODE_ENV, raising=False)
    else:
        monkeypatch.setenv(market_session.MODE_ENV, mode)
    monkeypatch.setattr(market_session, "new_york_now", lambda current=None: now)
    import fredapi

    class Fred:
        def __init__(self, **kwargs):
            pass

        def get_series(self, series, **kwargs):
            values = {"DGS10": 5.0, "VIXCLS": 19.0, "DCOILWTICO": 80.0}
            return pd.Series([values.get(series, 1.0)], index=pd.to_datetime(["2026-12-01"]))

    monkeypatch.setattr(fredapi, "Fred", Fred)

    def download(ticker, period):
        if ticker == "^VIX":
            if vix_rows is None:
                return pd.DataFrame()
            return frame(vix_rows)
        return frame(INTRADAY)

    monkeypatch.setattr(market_fetcher, "_download_ticker", download)
    monkeypatch.setattr(market_fetcher, "_SESSION_REFETCH_WAIT_SEC", 0.0)
    monkeypatch.setattr(feargreed_fetcher, "_get_cache", lambda **kwargs: None)
    monkeypatch.setattr(feargreed_fetcher, "_save_cache", lambda parsed: None)
    monkeypatch.setattr(feargreed_fetcher, "_call_api",
                        lambda: {"data": [{"value": "44", "timestamp": "1796256000"}]})
    monkeypatch.setattr(crypto_fetcher, "fetch_all", lambda day: {})
    monkeypatch.setattr(sentiment_fetcher, "fetch_all", lambda day: {})
    monkeypatch.setattr(run_market, "_previous_market_session",
                        lambda day, log: market_session.previous_session_from_quality(
                            previous_quality))
    saved = []
    monkeypatch.setattr(snapshot_writer, "upsert_payload",
                        lambda day, payload: saved.append(payload))
    run_market.step_data("2026-12-04", MagicMock())
    return saved[0]


PREV_1202 = {"source_status": {"spy_change": {"market_session_date": "2026-12-02"}}}
VIX_ROWS = [("2026-12-01", 21.96), ("2026-12-02", 19.26), ("2026-12-03", 18.16)]


@pytest.mark.parametrize("mode", [None, "shadow", "garbage"])
def test_shadow_keeps_legacy_values_and_records_verdict(monkeypatch, mode):
    payload = _run_step_data(monkeypatch, mode, now=ny(2026, 12, 3, 13, 26),
                             vix_rows=VIX_ROWS, previous_quality=PREV_1202)
    assert payload["spy_change"] == 0.0                # 기존 방식 값 그대로(진행 중 봉)
    assert payload["vix"] == 18.16
    record = payload["data_quality"]["market_session"]
    assert record["mode"] == "shadow"
    assert record["effective_session_date"] == "2026-12-03"
    assert record["completed_session_date"] == "2026-12-02"
    assert record["in_progress_bar_dropped"] is True
    assert record["would_skip"] is True and record["would_block"] is False
    completed = payload["data_quality"]["source_status"]["spy_change"]["completed_session"]
    assert completed["value"] == round((738.86 - 739.05) / 739.05 * 100, 4)
    assert gate.apply_session_repeat(MAJOR, record).should_run_expensive is True


def test_enforce_uses_completed_session_for_equities_and_vix(monkeypatch):
    payload = _run_step_data(monkeypatch, "enforce", now=ny(2026, 12, 3, 13, 26),
                             vix_rows=VIX_ROWS, previous_quality=PREV_1202)
    assert payload["spy_change"] == round((738.86 - 739.05) / 739.05 * 100, 4)
    assert payload["vix"] == 19.26                     # 12-02 세션의 VIX, 진행 중 18.16 아님
    sources = payload["data_quality"]["source_status"]
    assert sources["spy_change"]["market_session_date"] == "2026-12-02"
    assert sources["vix"]["market_session_date"] == "2026-12-02"
    record = payload["data_quality"]["market_session"]
    assert record["mode"] == "enforce"
    assert record["effective_session_date"] == "2026-12-02"
    assert record["repeat_of_previous"] is True
    decision = gate.apply_session_repeat(MAJOR, record)
    assert decision.should_run_expensive is False
    assert decision.gate_source == "same_session_as_previous"


def test_enforce_after_close_is_a_new_session(monkeypatch):
    payload = _run_step_data(monkeypatch, "enforce", now=ny(2026, 12, 3, 17, 37),
                             vix_rows=VIX_ROWS, previous_quality=PREV_1202)
    record = payload["data_quality"]["market_session"]
    assert record["effective_session_date"] == "2026-12-03"
    assert record["in_progress_bar_dropped"] is False
    assert record["repeat_of_previous"] is False
    assert payload["vix"] == 18.16
    assert gate.apply_session_repeat(MAJOR, record).should_run_expensive is True


def test_enforce_blocks_when_vix_session_differs(monkeypatch):
    # yfinance VIX 가 기준 세션(12-03)을 주지 못하면 FRED(12-01 관측)가 남는다 → 차단.
    with pytest.raises(snapshot_writer.CriticalDataMissingError) as exc:
        _run_step_data(monkeypatch, "enforce", now=ny(2026, 12, 3, 17, 37),
                       vix_rows=None, previous_quality=PREV_1202)
    assert "vix" in str(exc.value)


def test_shadow_does_not_block_on_vix_session(monkeypatch):
    payload = _run_step_data(monkeypatch, "shadow", now=ny(2026, 12, 3, 17, 37),
                             vix_rows=None, previous_quality=PREV_1202)
    assert payload["vix"] == 19.0                      # 기존 동작: FRED 값 유지


# ── T-10 워크플로 계약 ────────────────────────────────────────────────────────
def test_workflow_wires_guard_mode_with_shadow_default():
    workflow = yaml.safe_load(Path(".github/workflows/run_market.yml").read_text())
    env = workflow["jobs"]["pipeline"]["env"]
    assert env["MARKET_SESSION_GUARD_MODE"] == "${{ vars.MARKET_SESSION_GUARD_MODE || 'shadow' }}"


def test_versions_declared():
    assert int(market_session.VERSION.split(".")[0]) >= 1
    assert int(market_fetcher.VERSION.split(".")[0]) >= 1
