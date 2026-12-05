"""DN2026_0141: 스토리 방향 1단계(shadow 기록) — 시장 강도·주간 편성·빌런·결과.

고정 입력은 운영 DB icg.daily_snapshots 2026-04-15 ~ 2026-12-04 197행이다(STD-CI-10).
유료 API·DB 를 호출하지 않는다(STD-TEST-14).
"""

from __future__ import annotations

import copy
import csv
from collections import Counter
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from engine.analysis import market_intensity as mi
from engine.analysis import reader
from engine.narrative import programming as pg
from engine.narrative import story_direction as sd
from scripts import run_market

FIXTURE = Path("tests/fixtures/story_direction_snapshots_20261204.csv")


def _operational_rows() -> list[dict]:
    rows = []
    with FIXTURE.open() as handle:
        for raw in csv.DictReader(handle):
            row: dict = {"snapshot_date": raw["snapshot_date"]}
            for col in ("spy_change", "nasdaq_change", "vix", "us10y", "oil_wti", "btc_usd"):
                row[col] = float(raw[col]) if raw[col] != "" else None
            if raw["spy_session_date"]:
                row["data_quality"] = {
                    "source_status": {
                        "spy_change": {"market_session_date": raw["spy_session_date"]}
                    }
                }
            rows.append(row)
    return rows


def _row(day: str, spy: float | None, *, session: str | None = None, **extra) -> dict:
    row = {"snapshot_date": day, "spy_change": spy, "nasdaq_change": spy, "vix": 18.0,
           "us10y": 4.5, "oil_wti": 80.0, "btc_usd": 60000.0}
    row.update(extra)
    if session:
        row["data_quality"] = {"market_session": {"effective_session_date": session}}
    return row


def _flat_history(count: int, start_day: int = 1) -> list[dict]:
    """등락률이 ±1 로 번갈아 나오는 세션 count 개(표준편차 1)."""
    from datetime import date, timedelta

    base = date(2026, 1, 1)
    return [
        _row((base + timedelta(days=start_day + i)).isoformat(), 1.0 if i % 2 else -1.0)
        for i in range(count)
    ]


def _scored(day: str, tier: str, driver: str = "equity", session: str | None = None) -> dict:
    return {"snapshot_dates": [day], "session_date": session, "tier": tier, "driver": driver}


# ── T-01 세션 묶기 ────────────────────────────────────────────────────────────


def test_same_recorded_session_is_one_session():
    rows = [_row("2026-12-05", 0.5, session="2026-12-04"),
            _row("2026-12-07", 0.5, session="2026-12-04")]
    sessions = mi.build_sessions(rows)
    assert len(sessions) == 1
    assert sessions[0]["snapshot_dates"] == ["2026-12-05", "2026-12-07"]


def test_legacy_rows_without_session_merge_on_identical_equity_returns():
    rows = [_row("2026-05-02", 0.2769, nasdaq_change=0.8924),
            _row("2026-05-03", 0.2769, nasdaq_change=0.8924),
            _row("2026-05-05", -0.3122, nasdaq_change=-0.0921)]
    assert [s["snapshot_dates"] for s in mi.build_sessions(rows)] == [
        ["2026-05-02", "2026-05-03"], ["2026-05-05"]]


def test_later_snapshot_of_same_session_supersedes_earlier_values():
    """10-17(장중)·10-19 는 같은 10-16 세션이다. 나중 값이 확정 값이다(PR #145 리뷰)."""
    rows = [r for r in _operational_rows() if r["snapshot_date"] <= "2026-10-19"]
    latest = mi.build_sessions(rows)[-1]
    assert latest["snapshot_dates"] == ["2026-10-17", "2026-10-19"]
    assert latest["spy_change"] == -1.1065
    record = sd.evaluate(rows, mode="shadow", snapshot_date="2026-10-19")
    assert record["spy_z"] == pytest.approx(-1.861, abs=0.001)
    assert record["repeat_of_previous_session"] is True


def test_later_snapshot_does_not_overwrite_with_missing_values():
    rows = [_row("2026-12-05", 0.5, session="2026-12-04", vix=21.0),
            _row("2026-12-07", 0.6, session="2026-12-04", vix=None)]
    session = mi.build_sessions(rows)[0]
    assert (session["spy_change"], session["vix"]) == (0.6, 21.0)


def test_different_recorded_sessions_stay_separate_even_with_equal_values():
    rows = [_row("2026-12-02", 0.5, session="2026-12-01"),
            _row("2026-12-03", 0.5, session="2026-12-02")]
    assert len(mi.build_sessions(rows)) == 2


def test_rows_without_spy_change_are_not_sessions_and_input_order_is_irrelevant():
    rows = [_row("2026-01-03", 1.0), _row("2026-01-01", None), _row("2026-01-02", -1.0)]
    assert [s["snapshot_dates"][0] for s in mi.build_sessions(rows)] == [
        "2026-01-02", "2026-01-03"]


# ── T-02 이력 부족 ────────────────────────────────────────────────────────────


def test_nineteen_sessions_of_history_gives_no_verdict():
    rows = _flat_history(19) + [_row("2026-03-01", 3.0)]
    record = sd.evaluate(rows, mode="shadow", snapshot_date="2026-03-01")
    assert record["status"] == "insufficient_history"
    assert record["applied"] is False
    assert "kind" not in record


def test_twenty_sessions_of_history_gives_a_verdict():
    rows = _flat_history(20) + [_row("2026-03-01", 3.0)]
    record = sd.evaluate(rows, mode="shadow", snapshot_date="2026-03-01")
    assert record["status"] == "ok"
    assert record["driver"] == "equity"
    assert record["intensity"] == pytest.approx(3.0)


def test_empty_rows_and_unscored_current_snapshot_are_reported_not_substituted():
    assert sd.evaluate([], mode="shadow")["status"] == "no_sessions"
    rows = _flat_history(25) + [_row("2026-03-01", None)]
    record = sd.evaluate(rows, mode="shadow", snapshot_date="2026-03-01")
    assert record["status"] == "current_snapshot_not_scored"


# ── T-03 결측 지표 ────────────────────────────────────────────────────────────


def test_missing_indicator_is_excluded_not_zero_filled():
    rows = _flat_history(30)
    for i, row in enumerate(rows):
        row["vix"] = 18.0 + (i % 2)
    rows.append(_row("2026-03-01", 0.1, vix=None, oil_wti=None))
    sessions = mi.build_sessions(rows)
    result = mi.score(sessions, len(sessions) - 1)
    assert "vol" not in result["components"]
    assert "oil" not in result["components"]
    assert "equity" in result["components"]


def test_non_numeric_and_nan_values_are_missing():
    assert mi._num("n/a") is None
    assert mi._num(float("nan")) is None
    assert mi._num(True) is None
    assert mi._num("1.5") == 1.5


def test_level_driver_uses_change_against_previous_session():
    rows = _flat_history(30)
    for i, row in enumerate(rows):
        row["us10y"] = 4.50 + (0.01 if i % 2 else 0.0)  # 1bp 씩 오르내림
    rows.append(_row("2026-03-01", 0.1, us10y=rows[-1]["us10y"] + 0.05))
    sessions = mi.build_sessions(rows)
    result = mi.score(sessions, len(sessions) - 1)
    assert result["driver"] == "rates"
    assert result["changes"]["rates"] == pytest.approx(5.0)
    assert result["intensity"] == pytest.approx(5.0, rel=0.05)


def test_equity_change_comes_from_the_index_that_drove_intensity():
    """SPY +0.2, Nasdaq −3.0 이면 주식 지표를 움직인 것은 Nasdaq 하락이다(PR #146 리뷰)."""
    rows = _flat_history(30) + [_row("2026-03-01", 0.2, nasdaq_change=-3.0)]
    sessions = mi.build_sessions(rows)
    result = mi.score(sessions, len(sessions) - 1)
    assert result["driver"] == "equity"
    assert result["changes"]["equity"] == -3.0
    record = sd.evaluate(rows, mode="shadow")
    assert record["driver_adverse"] is True
    assert record["spy_z"] == pytest.approx(0.2)  # 결과는 여전히 SPY 기준


# ── T-04 등급 경계 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("intensity", "tier"), [
    (2.50, "BATTLE"), (2.49, "SKIRMISH"), (1.50, "SKIRMISH"), (1.49, "OBSERVE"), (0.0, "OBSERVE"),
])
def test_tier_boundaries(intensity, tier):
    assert mi.tier_of(intensity) == tier


# ── T-05 전투 상한·연속 제한 ──────────────────────────────────────────────────


def test_fourth_battle_in_a_week_becomes_skirmish():
    # 월·화 전투, 수 관측(연속 끊김), 목 전투, 금 전투 → 금요일이 주 4번째
    week = [_scored("2026-11-03", "BATTLE"), _scored("2026-11-04", "BATTLE"),
            _scored("2026-11-05", "OBSERVE"), _scored("2026-11-06", "BATTLE"),
            _scored("2026-11-07", "BATTLE")]
    result = pg.program(week)
    assert [r["kind"] for r in result] == ["BATTLE", "BATTLE", "OBSERVE", "BATTLE", "SKIRMISH"]
    assert result[-1]["reason"] == pg.REASON_WEEKLY_CAP
    assert result[-1]["week_battles"] == 3


def test_third_consecutive_battle_becomes_skirmish_across_weeks():
    days = [_scored("2026-11-06", "BATTLE"), _scored("2026-11-07", "BATTLE"),
            _scored("2026-11-10", "BATTLE"), _scored("2026-11-11", "BATTLE")]
    result = pg.program(days)
    assert [r["kind"] for r in result] == ["BATTLE", "BATTLE", "SKIRMISH", "BATTLE"]
    assert result[2]["reason"] == pg.REASON_CONSECUTIVE_CAP


def test_driver_without_villain_is_capped_at_skirmish():
    result = pg.program([_scored("2026-11-03", "BATTLE", driver="crypto")])
    assert (result[0]["kind"], result[0]["reason"]) == ("SKIRMISH", pg.REASON_NO_VILLAIN)


# ── T-06 액션 하한 ────────────────────────────────────────────────────────────


def test_quiet_week_gets_a_skirmish_on_its_last_session():
    days = [_scored("2026-11-03", "OBSERVE"), _scored("2026-11-04", "OBSERVE"),
            _scored("2026-11-07", "OBSERVE"), _scored("2026-11-10", "OBSERVE")]
    result = pg.program(days)
    assert [r["kind"] for r in result[:3]] == ["OBSERVE", "OBSERVE", "SKIRMISH"]
    assert result[2]["reason"] == pg.REASON_ACTION_FLOOR


def test_week_with_action_is_not_raised():
    days = [_scored("2026-11-03", "SKIRMISH"), _scored("2026-11-07", "OBSERVE"),
            _scored("2026-11-10", "OBSERVE")]
    assert pg.program(days)[1]["kind"] == "OBSERVE"


@pytest.mark.parametrize(("session", "snapshot", "expected"), [
    ("2026-12-04", "2026-12-05", True),   # 금요일 세션
    ("2026-12-03", "2026-12-04", False),  # 목요일 세션
    (None, "2026-12-05", True),           # 세션 기록 없음, 토요일(KST) 스냅샷
    (None, "2026-12-04", False),
])
def test_latest_session_week_close_rule(session, snapshot, expected):
    latest = _scored(snapshot, "OBSERVE", session=session)
    assert pg.is_week_close(latest) is expected
    assert pg.program([latest])[0]["kind"] == ("SKIRMISH" if expected else "OBSERVE")


# ── T-07 결과 환산 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("spy_z", "outcome"), [
    (4.32, "HERO_VICTORY"), (1.5, "HERO_VICTORY"), (1.49, "HERO_TACTICAL_VICTORY"),
    (0.5, "HERO_TACTICAL_VICTORY"), (0.49, "DRAW"), (0.0, "DRAW"), (-0.49, "DRAW"),
    (-0.5, "VILLAIN_TEMP_VICTORY"), (-1.49, "VILLAIN_TEMP_VICTORY"),
    (-1.5, "HERO_DEFEAT"), (-2.18, "HERO_DEFEAT"), (-3.0, "HERO_DEFEAT"),
    (-3.01, "SYSTEM_COLLAPSE"), (-6.8, "SYSTEM_COLLAPSE"), (None, None),
])
def test_outcome_bands_are_symmetric_and_collapse_is_rare(spy_z, outcome):
    """DN2026_0142: 승·패 문턱은 ±1.5 로 대칭, 붕괴는 −3.0 미만만."""
    assert sd.outcome_from_spy(spy_z) == outcome


def test_outcome_does_not_depend_on_notion_battle_constants(monkeypatch):
    from engine.common import notion_loader

    def _must_not_be_called():
        raise AssertionError("shadow 결과가 Notion 임계값을 읽으면 안 된다")

    monkeypatch.setattr(notion_loader, "load_battle_constants", _must_not_be_called)
    record = sd.evaluate(_flat_history(30) + [_row("2026-03-01", -3.5)], mode="shadow")
    assert (record["kind"], record["outcome"]) == ("BATTLE", "SYSTEM_COLLAPSE")
    assert "balance" not in record


@pytest.mark.parametrize(("driver", "change", "expected"), [
    ("oil", 5.0, True), ("oil", -13.0, False), ("rates", 12.0, True), ("rates", -17.0, False),
    ("vol", 30.0, True), ("equity", -2.0, True), ("equity", 2.0, False),
    ("crypto", -12.18, True), ("crypto", 6.0, False), ("oil", None, None), ("oil", 0.0, None),
])
def test_driver_direction_is_recorded_separately_from_outcome(driver, change, expected):
    assert sd.driver_adverse(driver, change) is expected


def test_outcome_is_recorded_for_battles_only():
    rows = _flat_history(30) + [_row("2026-03-01", 3.0)]
    battle = sd.evaluate(rows, mode="shadow")
    assert (battle["kind"], battle["episode_type"]) == ("BATTLE", "BATTLE")
    assert battle["outcome"] == "HERO_VICTORY"
    assert battle["villain_id"] == "CHAR_VILLAIN_005"

    rows = _flat_history(30) + [_row("2026-03-01", -1.8)]
    skirmish = sd.evaluate(rows, mode="shadow")
    assert (skirmish["kind"], skirmish["episode_type"]) == ("SKIRMISH", "TACTICAL")
    assert skirmish["outcome"] is None
    assert skirmish["driver_adverse"] is True
    assert skirmish["skirmish_lean"] == "villain"

    rows = _flat_history(30) + [_row("2026-03-02", 0.2)]
    quiet = sd.evaluate(rows, mode="shadow")
    assert (quiet["kind"], quiet["episode_type"]) == ("OBSERVE", "INTEL")
    assert quiet["villain_id"] is None and quiet["outcome"] is None


def test_observation_after_a_battle_is_aftermath():
    assert sd.episode_type_for("OBSERVE", "BATTLE") == "AFTERMATH"
    assert sd.episode_type_for("OBSERVE", "SKIRMISH") == "INTEL"
    assert sd.episode_type_for("OBSERVE", None) == "INTEL"


def test_driver_villains_exist_in_canon():
    canon = yaml.safe_load(Path("config/characters.yaml").read_text())
    names = {vid: canon["villains"][vid]["name_ko"] for vid in sd.DRIVER_VILLAIN.values()}
    assert names == {
        "CHAR_VILLAIN_001": "데트 타이탄", "CHAR_VILLAIN_002": "오일 쇼크 타이탄",
        "CHAR_VILLAIN_004": "볼래틸리티 하이드라", "CHAR_VILLAIN_005": "알고리즘 리퍼",
    }
    assert "crypto" not in sd.DRIVER_VILLAIN
    assert pg.DRIVERS_WITHOUT_VILLAIN == frozenset({"crypto"})


# ── T-08 shadow: 기존 결정 불변 ───────────────────────────────────────────────


@pytest.mark.parametrize(("raw", "expected"), [
    ("shadow", "shadow"), ("enforce", "enforce"), (" ENFORCE ", "enforce"),
    ("", "shadow"), ("-", "shadow"), ("live", "shadow"),
])
def test_mode_parsing(raw, expected):
    assert sd.direction_mode(raw) == expected


def test_mode_defaults_to_shadow_when_unset(monkeypatch):
    monkeypatch.delenv(sd.MODE_ENV, raising=False)
    assert sd.direction_mode() == "shadow"


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
def test_stage_one_never_applies(mode):
    record = sd.evaluate(_operational_rows(), mode=mode, snapshot_date="2026-12-04")
    assert record["mode"] == mode
    assert record["applied"] is False


def _ctx() -> dict:
    return {
        "event_type": "BATTLE", "episode_type_v3": "BATTLE", "scenario_type": "ONE_VS_ONE",
        "villain_id": "CHAR_VILLAIN_001", "hero_id": "CHAR_HERO_001",
        "battle_result": {"outcome": "DRAW", "balance": 0},
        "episode_decision": {"episode_type": "BATTLE", "action_mode": "COMBAT"},
        "_snapshot_row": {"snapshot_date": "2026-12-04"},
    }


def test_shadow_record_leaves_existing_decision_untouched(monkeypatch):
    monkeypatch.delenv(sd.MODE_ENV, raising=False)
    monkeypatch.setattr(reader, "get_market_history", lambda n: _operational_rows()[-n:])
    ctx = _ctx()
    before = copy.deepcopy(ctx)
    record = run_market._story_direction_shadow(ctx, MagicMock())
    assert ctx == before
    assert record["status"] == "ok" and record["mode"] == "shadow"
    assert record["legacy"] == {
        "event_type": "BATTLE", "episode_type": "BATTLE", "scenario_type": "ONE_VS_ONE",
        "villain_id": "CHAR_VILLAIN_001", "outcome": "DRAW", "balance": 0,
    }


def test_shadow_record_failure_does_not_stop_the_run(monkeypatch):
    def _boom(n):
        raise RuntimeError("db down")

    monkeypatch.setattr(reader, "get_market_history", _boom)
    log = MagicMock()
    record = run_market._story_direction_shadow(_ctx(), log)
    assert record == {"status": "error", "applied": False, "error": "RuntimeError"}
    log.warning.assert_called_once()
    assert "db down" not in log.warning.call_args.args[1]


def test_record_is_json_serialisable():
    import json

    record = sd.evaluate(_operational_rows(), mode="shadow", snapshot_date="2026-12-04")
    assert json.loads(json.dumps(record)) == record


def test_history_reader_selects_only_needed_columns(monkeypatch):
    from engine.common import supabase_client

    table = MagicMock()
    chain = table.select.return_value.order.return_value.limit.return_value
    chain.execute.return_value.data = [{"snapshot_date": "2026-12-04"}]
    monkeypatch.setattr(supabase_client, "icg_table", lambda name: table)
    assert reader.get_market_history(130) == [{"snapshot_date": "2026-12-04"}]
    table.select.assert_called_once_with(reader.MARKET_HISTORY_COLUMNS)
    table.select.return_value.order.assert_called_once_with("snapshot_date", desc=True)
    table.select.return_value.order.return_value.limit.assert_called_once_with(130)


# ── T-09 운영 데이터 재생 ─────────────────────────────────────────────────────


def test_operational_replay_matches_design_report():
    rows = _operational_rows()
    assert len(rows) == 197
    sessions = mi.build_sessions(rows)
    scored = mi.score_all(sessions)
    slots = pg.program(scored)
    assert (len(sessions), len(scored)) == (174, 154)
    assert Counter(s["kind"] for s in slots) == {"BATTLE": 22, "SKIRMISH": 53, "OBSERVE": 79}
    assert Counter(s["reason"] for s in slots if s["reason"] != pg.REASON_INTENSITY) == {
        pg.REASON_NO_VILLAIN: 8, pg.REASON_ACTION_FLOOR: 2}

    window = [(a, b) for a, b in zip(scored, slots) if a["snapshot_dates"][0] >= "2026-10-21"]
    assert Counter(b["kind"] for _, b in window) == {"BATTLE": 9, "SKIRMISH": 10, "OBSERVE": 12}

    battles = [a for a, b in zip(scored, slots) if b["kind"] == "BATTLE"]
    assert Counter(sd.outcome_from_spy(a["spy_z"]) for a in battles) == {
        "HERO_TACTICAL_VICTORY": 6, "HERO_VICTORY": 5, "SYSTEM_COLLAPSE": 4, "DRAW": 3,
        "HERO_DEFEAT": 2, "VILLAIN_TEMP_VICTORY": 2}

    weeks: dict = {}
    for session, slot in zip(scored, slots):
        weeks.setdefault(mi.week_key(session), Counter())[slot["kind"]] += 1
    assert max(c["BATTLE"] for c in weeks.values()) == 3
    assert all(c["BATTLE"] + c["SKIRMISH"] > 0 for c in weeks.values())


def test_operational_latest_session_record():
    record = sd.evaluate(_operational_rows(), mode="shadow", snapshot_date="2026-12-04")
    assert record["status"] == "ok"
    assert record["session_date"] == "2026-12-03"
    assert record["history_sessions"] == 60
    assert (record["driver"], record["tier"], record["kind"]) == ("crypto", "BATTLE", "SKIRMISH")
    assert record["programming_reason"] == pg.REASON_NO_VILLAIN
    assert record["episode_type"] == "TACTICAL"
    assert record["villain_id"] is None
    assert record["driver_adverse"] is True  # BTC −12.18%


def test_history_window_of_130_rows_gives_same_latest_verdict_as_full_history():
    rows = _operational_rows()
    full = sd.evaluate(rows, mode="shadow")
    windowed = sd.evaluate(sorted(rows, key=lambda r: r["snapshot_date"])[-sd.HISTORY_ROWS:],
                           mode="shadow")
    for key in ("intensity", "driver", "tier", "kind", "programming_reason", "week_battles",
                "week_actions", "episode_type", "history_sessions"):
        assert windowed[key] == full[key], key


# ── T-10 배선 ─────────────────────────────────────────────────────────────────


def test_workflow_passes_story_direction_mode_with_shadow_default():
    workflow = yaml.safe_load(Path(".github/workflows/run_market.yml").read_text())
    value = workflow["jobs"]["pipeline"]["env"][sd.MODE_ENV]
    assert value == "${{ vars.STORY_DIRECTION_MODE || 'shadow' }}"


def test_run_market_records_story_direction_before_saving_ctx():
    source = Path("scripts/run_market.py").read_text()
    record_at = source.index('ctx["story_direction"] = _story_direction_shadow(ctx, logger_inst)')
    save_at = source.index("save_analysis_ctx(episode_date, event_type, ctx)")
    assert record_at < save_at
    assert source.count("DN2026_0141") >= 2
