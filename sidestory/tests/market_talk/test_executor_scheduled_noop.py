"""Delayed schedule ticks that land outside a recovery day are a no-op, not a failure.

Offline only: the store is a stub, no Supabase, Graph or model call is made.
"""
import json
from types import SimpleNamespace

import pytest

from sidestory.market_talk import __main__ as cli
from sidestory.market_talk import executor, store_v5

# KST Saturday 05:43 — the delayed Friday tick of run 48871860489.
SATURDAY = {"slot_date": "2026-12-12", "db_now": "2026-12-12T05:43:00+09:00"}
# KST Thursday 04:30 — a delayed tick before the slot opens (exit 0 already).
WEEKDAY_EARLY = {"slot_date": "2026-12-11", "db_now": "2026-12-11T04:30:00+09:00"}


def snapshot(clock):
    return {
        **clock,
        "policy": {"enabled": True, "policy_version": 5, "effective_from": "2026-10-16"},
        "slot": None, "unresolved": 0, "deliveries": [], "drafts": [], "models": [],
        "cost_count": 0, "recovery": {},
    }


def run(tmp_path, monkeypatch, clock, event, extra=()):
    value = snapshot(clock)
    calls = []

    def claim(*a):
        calls.append("claim")
        raise AssertionError("no-op plan must never claim")

    store = SimpleNamespace(require_hardening=lambda: None, snapshot=lambda *a: value,
                            claim=claim, mode="normal")
    monkeypatch.setattr(cli, "connection", lambda: None)
    monkeypatch.setattr(store_v5, "TalkStoreV5", lambda *a, **kw: store)
    for name in ("MARKET_TALK_LIVE", "MARKET_TALK_AUTO_ENABLED", "MARKET_TALK_SCHEDULE_ENABLED"):
        monkeypatch.setenv(name, "true")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("FACE_PAGE_ID", "123")
    if event is None:
        monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    else:
        monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    output = tmp_path / "report.json"
    code = executor.main(["--mode", "normal", "--live", "--output", str(output), *extra])
    return code, json.loads(output.read_text()), calls


def test_delayed_schedule_on_weekend_is_a_successful_noop(tmp_path, monkeypatch):
    code, report, calls = run(tmp_path, monkeypatch, SATURDAY, "schedule")
    assert code == 0
    assert report["status"] == "OUTSIDE_RECOVERY_DAY" and report["action"] == "none"
    assert report["scheduled_noop"] is True
    assert calls == []


@pytest.mark.parametrize("event,extra", [
    ("workflow_dispatch", ()),
    (None, ()),
    ("schedule", ("--slot-date", "2026-12-12")),
])
def test_manual_or_exact_slot_outside_day_still_fails(tmp_path, monkeypatch, event, extra):
    code, report, calls = run(tmp_path, monkeypatch, SATURDAY, event, extra)
    assert code == 1
    assert report["status"] == "OUTSIDE_RECOVERY_DAY"
    assert "scheduled_noop" not in report
    assert calls == []


def test_other_schedule_outcomes_are_unchanged(tmp_path, monkeypatch):
    code, report, _ = run(tmp_path, monkeypatch, WEEKDAY_EARLY, "schedule")
    assert code == 0 and report["status"] == "WAITING_SLOT"
    assert "scheduled_noop" not in report
    late = {"slot_date": "2026-12-11", "db_now": "2026-12-11T23:40:00+09:00"}
    code, report, _ = run(tmp_path, monkeypatch, late, "schedule")
    assert code == 1 and report["status"] == "MISSED_FINAL"
    assert "scheduled_noop" not in report
