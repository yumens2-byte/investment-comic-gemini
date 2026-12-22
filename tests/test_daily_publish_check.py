"""ICG 잔여 과제 E — 당일 미발행 점검 (scripts/check_daily_publish.py, daily_publish_check.yml).

운영 실측 근거:
- 12-19: cron 21:37Z → 실제 00:53Z 시작, 체인 성공 → published
- 12-14·12-16·12-17: 실행 success, gate=same_session_as_previous → 회차 없음
- 12-22: cron 21:37Z → 23:36Z 까지 미발화
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from scripts import check_daily_publish as cdp
from scripts.check_daily_publish import Observation, RunInfo

WF = Path(".github/workflows/daily_publish_check.yml")


def _run(workflow="run_market.yml", event="schedule", status="completed",
         conclusion="success", created_at="2026-12-19T00:53:21Z") -> RunInfo:
    return RunInfo(workflow=workflow, event=event, status=status,
                   conclusion=conclusion, created_at=created_at)


def _obs(**kwargs) -> Observation:
    kwargs.setdefault("target_date", "2026-12-19")
    return Observation(**kwargs)


ENFORCE_REPEAT = {"mode": "enforce", "repeat_of_previous": True,
                  "effective_session_date": "2026-12-16", "previous_session_date": "2026-12-16"}


# ── classify ──────────────────────────────────────────────────────────────────
def test_published_wins_over_everything():
    obs = _obs(episode_statuses=["published"], run_market_runs=[_run(status="in_progress")])
    assert cdp.classify(obs) == cdp.PUBLISHED


def test_not_fired_when_no_scheduled_run_in_window():
    assert cdp.classify(_obs(target_date="2026-12-22")) == cdp.NOT_FIRED


def test_manual_run_alone_does_not_count_as_scheduled():
    obs = _obs(run_market_runs=[_run(event="workflow_dispatch")])
    assert cdp.classify(obs) == cdp.NOT_FIRED


@pytest.mark.parametrize("status", ["queued", "in_progress", "waiting"])
def test_in_progress_when_run_market_active(status):
    obs = _obs(run_market_runs=[_run(status=status, conclusion=None)])
    assert cdp.classify(obs) == cdp.IN_PROGRESS


def test_in_progress_when_chain_downstream_active():
    obs = _obs(episode_statuses=["assembled"], run_market_runs=[_run()],
               downstream_runs=[_run("publish_sns.yml", "workflow_dispatch", "in_progress", None)])
    assert cdp.classify(obs) == cdp.IN_PROGRESS


def test_run_failed_uses_latest_scheduled_run():
    obs = _obs(run_market_runs=[
        _run(conclusion="success", created_at="2026-12-18T21:40:00Z"),
        _run(conclusion="failure", created_at="2026-12-19T00:53:21Z"),
    ])
    assert cdp.classify(obs) == cdp.RUN_FAILED


def test_stalled_when_episode_exists_but_not_published():
    obs = _obs(episode_statuses=["assembled"], run_market_runs=[_run()])
    assert cdp.classify(obs) == cdp.STALLED


def test_skipped_same_session_when_enforce_repeat():
    obs = _obs(target_date="2026-12-17", market_session=ENFORCE_REPEAT,
               run_market_runs=[_run(created_at="2026-12-16T23:12:35Z")])
    assert cdp.classify(obs) == cdp.SKIPPED_SAME_SESSION


def test_shadow_repeat_is_not_treated_as_skip():
    obs = _obs(market_session={**ENFORCE_REPEAT, "mode": "shadow"}, run_market_runs=[_run()])
    assert cdp.classify(obs) == cdp.NO_EPISODE_UNKNOWN


def test_unknown_when_success_without_episode_or_skip_record():
    assert cdp.classify(_obs(run_market_runs=[_run()])) == cdp.NO_EPISODE_UNKNOWN


# ── should_alert (점검 시각 규칙) ─────────────────────────────────────────────
@pytest.mark.parametrize("code,slot,expected", [
    (cdp.NOT_FIRED, "first", True),
    (cdp.IN_PROGRESS, "first", False),
    (cdp.STALLED, "first", False),
    (cdp.SKIPPED_SAME_SESSION, "mid", True),
    (cdp.IN_PROGRESS, "mid", False),
    (cdp.RUN_FAILED, "mid", False),  # Watchdog 이 이미 알림
    (cdp.IN_PROGRESS, "final", True),
    (cdp.RUN_FAILED, "final", True),
    (cdp.PUBLISHED, "final", False),
    (cdp.PUBLISHED, "manual", False),
])
def test_slot_rules(code, slot, expected):
    assert cdp.should_alert(code, slot) is expected


def test_unknown_slot_is_rejected():
    with pytest.raises(ValueError):
        cdp.should_alert(cdp.NOT_FIRED, "noon")


def test_every_code_has_reason_text_and_non_published_has_action():
    for code in cdp.CODES:
        assert code in cdp.REASON_TEXT
        if code != cdp.PUBLISHED:
            assert code in cdp.ACTION_TEXT


# ── 날짜 경계 ────────────────────────────────────────────────────────────────
def test_run_window_covers_previous_utc_evening_to_kst_midnight():
    start, end = cdp.run_window("2026-12-22")
    assert start == datetime(2026, 12, 21, 21, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    cron = datetime(2026, 12, 21, 21, 37, tzinfo=timezone.utc)
    late = datetime(2026, 12, 22, 0, 53, tzinfo=timezone.utc)
    assert start <= cron < end and start <= late < end


def test_run_window_rejects_bad_date():
    with pytest.raises(ValueError):
        cdp.run_window("2026-12-2")


def test_kst_today_crosses_utc_midnight():
    assert cdp.kst_today(datetime(2026, 12, 21, 23, 36, tzinfo=timezone.utc)) == "2026-12-22"
    with pytest.raises(ValueError):
        cdp.kst_today(datetime(2026, 12, 21, 23, 36))


def test_message_names_date_reason_and_session():
    obs = _obs(target_date="2026-12-17", market_session=ENFORCE_REPEAT)
    text = cdp.build_message(obs, cdp.SKIPPED_SAME_SESSION, "mid", "https://example.invalid/a")
    assert text.startswith("ℹ️ ICG 당일 미발행 — 2026-12-17 (목)")
    assert "skipped_same_session" in text and "effective=2026-12-16" in text
    assert "조치:" in text


# ── 워크플로 계약 ─────────────────────────────────────────────────────────────
def _load() -> dict:
    data = yaml.safe_load(WF.read_text(encoding="utf-8"))
    data["on"] = data.pop(True, data.get("on"))
    return data


def test_workflow_schedule_maps_to_kst_slots_tue_to_sat():
    wf = _load()
    crons = [entry["cron"] for entry in wf["on"]["schedule"]]
    assert crons == ["30 1 * * 2-6", "30 4 * * 2-6", "30 9 * * 2-6"]
    step = next(s for s in wf["jobs"]["check"]["steps"] if s.get("name") == "Check today's publication")
    for cron, slot in zip(crons, ("first", "mid", "final")):
        assert f"'{cron}') SLOT={slot}" in step["run"]


def test_workflow_is_read_only_and_uses_watchdog_channel():
    wf = _load()
    assert wf["permissions"] == {"contents": "read", "actions": "read"}
    env = wf["jobs"]["check"]["env"]
    assert env["TELEGRAM_INTERNAL_CHAT_ID"] == "${{ secrets.TELEGRAM_PAID_CHANNEL_ID }}"
    watchdog = WF.with_name("notify_watchdog.yml").read_text(encoding="utf-8")
    assert "CHAT_ID: ${{ secrets.TELEGRAM_PAID_CHANNEL_ID }}" in watchdog


def test_manual_dispatch_defaults_to_no_notification():
    wf = _load()
    assert wf["on"]["workflow_dispatch"]["inputs"]["notify"]["default"] == "false"


def test_script_never_writes_to_database():
    source = Path("scripts/check_daily_publish.py").read_text(encoding="utf-8")
    for verb in (".insert(", ".upsert(", ".update(", ".delete("):
        assert verb not in source


# ── main (조회·발송은 대역) ───────────────────────────────────────────────────
@pytest.mark.parametrize("obs,slot,notify,sent", [
    (_obs(target_date="2026-12-22"), "first", True, True),            # not_fired
    (_obs(target_date="2026-12-22"), "first", False, False),          # 판정만
    (_obs(episode_statuses=["published"]), "final", True, False),     # 발행 완료
    (_obs(episode_statuses=["assembled"], run_market_runs=[_run()]), "first", True, False),
])
def test_main_sends_only_when_slot_rule_and_notify_allow(monkeypatch, tmp_path, obs, slot, notify, sent):
    calls = []
    monkeypatch.setattr(cdp, "observe", lambda day: obs)
    monkeypatch.setattr(cdp, "send_telegram", calls.append)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    report = tmp_path / "r.json"
    argv = ["--slot", slot, "--date", obs.target_date, "--report", str(report)]
    assert cdp.main(argv + (["--notify"] if notify else [])) == 0
    assert bool(calls) is sent
    assert '"code"' in report.read_text(encoding="utf-8")


def test_send_telegram_refuses_missing_credentials(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_INTERNAL_CHAT_ID", raising=False)
    with pytest.raises(RuntimeError):
        cdp.send_telegram("x")
