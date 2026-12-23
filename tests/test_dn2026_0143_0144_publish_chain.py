"""DN2026_0143 (예약 체인 + cron 이동) · DN2026_0144 (세션 반복 판정 = 직전 발행 회차).

배경 (2026-12-15~12-18 운영 실측):
- cron 실행이 4~20시간 지연되어 Publish 가 KST 자정을 넘김 → 당일 회차 규칙에 걸려 조립 회차가 발행 누락.
- cron 16:36Z 는 미국 정규장 진행 중 → 지연·수동 실행과 세션이 엇갈려 같은 세션 반복으로 회차 생략.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import yaml

from engine.data import market_session
from scripts import run_market, run_resume

WF = Path(".github/workflows")
EPISODE_RE = r"^ICG-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{3}$"


def _load(name: str) -> dict:
    data = yaml.safe_load((WF / name).read_text(encoding="utf-8"))
    # PyYAML 은 'on' 키를 True 로 읽는다.
    data["on"] = data.pop(True, data.get("on"))
    return data


def _steps(workflow: dict, job: str) -> list[dict]:
    return workflow["jobs"][job]["steps"]


def _step(workflow: dict, job: str, name_prefix: str) -> dict:
    return next(s for s in _steps(workflow, job) if s.get("name", "").startswith(name_prefix))


# ── DN2026_0143 C-2: cron 은 미국 일봉 확정 뒤 ────────────────────────────────
def test_run_market_cron_runs_after_us_session_settles():
    wf = _load("run_market.yml")
    crons = [entry["cron"] for entry in wf["on"]["schedule"]]
    assert crons == ["37 21 * * 1-5"]
    minute, hour = 37, 21
    for day in ("2026-01-13", "2026-07-14"):  # 표준시·서머타임 각각
        utc = datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00+00:00")
        ny = market_session.new_york_now(utc)
        assert ny.time() >= market_session.SESSION_SETTLED_AT
        assert not market_session.is_in_progress(ny.date(), utc)


@pytest.mark.parametrize("name", ["resume_episode.yml", "publish_sns.yml"])
def test_downstream_workflows_have_no_schedule(name):
    wf = _load(name)
    assert "schedule" not in wf["on"]
    trigger = wf["on"]["workflow_dispatch"]["inputs"]["trigger"]
    assert trigger["type"] == "choice"
    assert trigger["options"] == ["manual", "chain"]
    assert trigger["default"] == "manual"


# ── DN2026_0143 B-2: Run Market → Resume ────────────────────────────────────
def test_run_market_preflight_exports_episode_id():
    pre = _step(_load("run_market.yml"), "pipeline", "Execution preflight")
    assert "out.write(f\"episode_id={report.get('episode_id', '')}\\n\")" in pre["run"]


def test_run_market_chains_resume_only_for_successful_live_schedule():
    wf = _load("run_market.yml")
    step = _step(wf, "pipeline", "Chain → Resume")
    cond = step["if"]
    for clause in ("success()", "github.event_name == 'schedule'", "env.DRY_RUN == 'false'",
                   "steps.preflight.outputs.allowed == 'true'",
                   "steps.major_gate.outputs.should_run_expensive == 'true'"):
        assert clause in cond
    assert step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    run = step["run"]
    assert "${{" not in run
    assert EPISODE_RE in run
    assert "gh workflow run resume_episode.yml" in run
    assert "-f trigger=chain" in run
    assert '-f expected_artifact_run_id="$GITHUB_RUN_ID"' in run
    assert wf["permissions"]["actions"] == "write"


def test_run_market_chain_runs_after_episode_artifact_upload():
    names = [s.get("name", "") for s in _steps(_load("run_market.yml"), "pipeline")]
    assert names.index("Upload Episode Artifact") < names.index("Chain → Resume (schedule only)")


# ── DN2026_0143 B-2: Resume → Publish ───────────────────────────────────────
def test_resume_chain_requires_exact_identity_and_uses_idle_semantics():
    wf = _load("resume_episode.yml")
    step = next(s for s in _steps(wf, "resume") if s.get("id") == "fetch_run_id")
    run = step["run"]
    assert step["env"]["TRIGGER"] == "${{ inputs.trigger }}"
    assert step["env"]["EXPECTED_ARTIFACT_RUN_ID"] == "${{ inputs.expected_artifact_run_id }}"
    assert "${{" not in run
    assert 'args+=(--scheduled --expected-artifact-run-id "$EXPECTED_ARTIFACT_RUN_ID")' in run
    assert "EVENT_NAME" not in run


def test_resume_chains_publish_only_after_assembly_success():
    wf = _load("resume_episode.yml")
    names = [s.get("name", "") for s in _steps(wf, "resume")]
    assert names.index("Upload Assembled Slides") < names.index("Chain → Publish (chain only)")
    step = _step(wf, "resume", "Chain → Publish")
    for clause in ("success()", "inputs.trigger == 'chain'",
                   "steps.fetch_run_id.outputs.ready == 'true'", "env.DRY_RUN != 'true'"):
        assert clause in step["if"]
    run = step["run"]
    assert "${{" not in run
    assert EPISODE_RE in run
    assert "gh workflow run publish_sns.yml" in run
    assert "-f trigger=chain" in run and "-f channels=all" in run
    assert "confirm" not in run  # chain 은 confirm 대신 발행 코드 가드를 받는다
    assert wf["permissions"]["actions"] == "write"


# ── DN2026_0143 B-2: Publish 가드 이관 ──────────────────────────────────────
def test_publish_guards_follow_trigger_not_event():
    wf = _load("publish_sns.yml")
    text = (WF / "publish_sns.yml").read_text(encoding="utf-8")
    assert "github.event_name" not in text
    assert "EVENT_NAME" not in text
    code_guard = _step(wf, "pre-check", "Publish code change guard")
    assert code_guard["if"].startswith("inputs.trigger == 'chain'")
    assert code_guard["run"] == "python -m scripts.publish_code_guard"
    confirm = _step(wf, "pre-check", "Confirm guard")
    assert confirm["if"].startswith("inputs.trigger != 'chain'")
    resolve = next(s for s in _steps(wf, "pre-check") if s.get("id") == "resolve")
    assert 'if [ "$TRIGGER" = "chain" ] && [ -z "$INPUT_EPISODE_ID" ]' in resolve["run"]
    for name in ("Read-only publish readiness", "STEP 8 — Publish SNS"):
        step = _step(wf, "publish", name)
        assert step["env"]["TRIGGER"] == "${{ inputs.trigger }}"
        assert '"$TRIGGER" = "chain"' in step["run"]


def test_watchdog_still_watches_chained_workflows():
    wf = _load("notify_watchdog.yml")
    watched = wf["on"]["workflow_run"]["workflows"]
    for name in ("📊 Run Market", "🔄 Resume Episode", "🚀 Publish SNS"):
        assert name in watched


# ── DN2026_0143: Resume 원본 run 대조 ───────────────────────────────────────
def _target_table(monkeypatch, rows):
    import sys
    table = Mock()
    for method in ("select", "eq", "limit"):
        getattr(table, method).return_value = table
    table.execute.return_value = SimpleNamespace(data=rows)
    monkeypatch.setattr(sys.modules["engine.common.supabase_client"], "icg_table", lambda _: table)
    return table


def test_resume_accepts_matching_chain_source(monkeypatch):
    _target_table(monkeypatch, [{"status": "image_generated", "artifact_run_id": "50153131629"}])
    result = run_resume.prepare_resume_target(
        "ICG-2026-12-18-001", scheduled=True, expected_artifact_run_id="50153131629")
    assert result["ready"] is True and result["run_id"] == "50153131629"


def test_resume_rejects_other_runs_artifact(monkeypatch):
    _target_table(monkeypatch, [{"status": "image_generated", "artifact_run_id": "49545307765"}])
    with pytest.raises(RuntimeError, match="does not match"):
        run_resume.prepare_resume_target(
            "ICG-2026-12-18-001", scheduled=True, expected_artifact_run_id="50153131629")


def test_resume_manual_path_unchanged_without_expected(monkeypatch):
    _target_table(monkeypatch, [{"status": "image_generated", "artifact_run_id": "1"}])
    result = run_resume.prepare_resume_target("ICG-2026-12-18-001")
    assert result == {"status": "ready", "ready": True,
                      "episode_id": "ICG-2026-12-18-001", "run_id": "1"}


def test_resume_cli_declares_expected_artifact_option():
    assert re.search(r'"--expected-artifact-run-id"', Path("scripts/run_resume.py").read_text())
    assert run_resume.VERSION == "1.1.0"


# ── DN2026_0144: 반복 판정 기준 = 직전 발행 회차 ────────────────────────────
class _Query:
    """episode_assets / daily_snapshots 조회를 기록하는 최소 가짜 테이블."""

    def __init__(self, name, data, calls):
        self.name, self.data, self.calls = name, data, calls

    def __getattr__(self, method):
        def chain(*args, **kwargs):
            self.calls.append((self.name, method, args))
            return self
        return chain

    def execute(self):
        result = self.data[self.name]
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(data=result)


def _install(monkeypatch, data):
    from engine.common import supabase_client
    calls: list = []
    monkeypatch.setattr(supabase_client, "icg_table", lambda name: _Query(name, data, calls))
    return calls


def _quality(session):
    return {"market_session": {"effective_session_date": session}}


def test_previous_session_comes_from_last_published_episode(monkeypatch):
    calls = _install(monkeypatch, {
        "episode_assets": [{"episode_date": "2026-12-11"}],
        "daily_snapshots": [{"snapshot_date": "2026-12-11", "data_quality": _quality("2026-12-10")}],
    })
    assert run_market._previous_market_session("2026-12-16", MagicMock()) == "2026-12-10"
    assert ("episode_assets", "eq", ("status", "published")) in calls
    assert ("episode_assets", "lt", ("episode_date", "2026-12-16")) in calls
    assert ("daily_snapshots", "eq", ("snapshot_date", "2026-12-11")) in calls


def test_unpublished_snapshot_no_longer_marks_repeat(monkeypatch):
    """12-16 형: 직전 스냅샷(12-15, 미발행)이 같은 세션이어도 직전 발행(12-11) 기준이면 반복 아님."""
    _install(monkeypatch, {
        "episode_assets": [{"episode_date": "2026-12-11"}],
        "daily_snapshots": [{"snapshot_date": "2026-12-11", "data_quality": _quality("2026-12-10")}],
    })
    previous = run_market._previous_market_session("2026-12-16", MagicMock())
    status = {field: {"market_session_date": "2026-12-14",
                      "completed_session": {"market_session_date": "2026-12-14"}}
              for field in market_session.EQUITY_FIELDS}
    record = market_session.evaluate(status, mode="enforce", previous_session=previous,
                                     now=datetime(2026, 12, 16, 7, 45, tzinfo=timezone.utc))
    assert record["repeat_of_previous"] is not True
    # DN2026_0146: 12-16 에 있어야 할 세션은 12-15 이므로 12-14 세션은 생략이 아니라 중단 대상이다.
    assert record["expected_session_date"] == "2026-12-15" and record["would_block"] is True


def test_published_same_session_still_repeats(monkeypatch):
    """이미 발행한 세션의 재발행은 여전히 막는다 (DN2026_0138 유지)."""
    _install(monkeypatch, {
        "episode_assets": [{"episode_date": "2026-12-17"}],
        "daily_snapshots": [{"snapshot_date": "2026-12-17", "data_quality": _quality("2026-12-16")}],
    })
    previous = run_market._previous_market_session("2026-12-18", MagicMock())
    assert previous == "2026-12-16"
    status = {field: {"market_session_date": "2026-12-16",
                      "completed_session": {"market_session_date": "2026-12-16"}}
              for field in market_session.EQUITY_FIELDS}
    record = market_session.evaluate(status, mode="enforce", previous_session=previous,
                                     now=datetime(2026, 12, 17, 20, 44, tzinfo=timezone.utc))
    assert record["repeat_of_previous"] is True


@pytest.mark.parametrize("data", [
    {"episode_assets": [], "daily_snapshots": []},
    {"episode_assets": [{"episode_date": "2026-12-11"}], "daily_snapshots": []},
    {"episode_assets": ConnectionError("outage"), "daily_snapshots": []},
])
def test_previous_session_unknown_is_none(monkeypatch, data):
    _install(monkeypatch, data)
    assert run_market._previous_market_session("2026-12-16", MagicMock()) is None


def test_run_market_declares_version():
    # STD-CI-07: 버전 문자열을 고정하지 않고 하한만 본다.
    assert tuple(map(int, run_market.VERSION.split("."))) >= (1, 30, 0)
