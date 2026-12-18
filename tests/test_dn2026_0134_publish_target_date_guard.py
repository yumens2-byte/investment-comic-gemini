"""DN2026_0134: 발행 대상 자동 선택은 KST 당일 회차로 제한한다.

재현: 당일 회차가 없을 때 과거의 assembled 행(예: 6주 전 회차)이 자동 선택되던 결함.
"""
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts import publish_preflight, resolve_episode, run_publish

TODAY = "2026-12-03"
STALE = dict(episode_date="2026-10-20", episode_no=1, status="assembled", slides_run_id="111")


def _row(status, no=1, day=TODAY, slides="222"):
    return dict(episode_date=day, episode_no=no, status=status, slides_run_id=slides)


@pytest.fixture
def db(monkeypatch):
    from engine.common import supabase_client

    rows: list[dict] = []

    class Query:
        def __init__(self, name):
            self.name, self.filters, self.orders, self.cap = name, [], [], None

        def select(self, *_):
            return self

        def eq(self, column, value):
            self.filters.append((column, value))
            return self

        def order(self, column, desc=False):
            self.orders.append((column, desc))
            return self

        def limit(self, count):
            self.cap = count
            return self

        def execute(self):
            if self.name != "episode_assets":
                return SimpleNamespace(data=[])
            found = [r for r in rows if all(str(r.get(c)) == str(v) for c, v in self.filters)]
            for column, desc in reversed(self.orders):
                found.sort(key=lambda r: r[column], reverse=desc)
            return SimpleNamespace(data=found[: self.cap] if self.cap else found)

    monkeypatch.setattr(supabase_client, "icg_table", Query)
    monkeypatch.setattr(resolve_episode, "kst_today", lambda now=None: TODAY, raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return rows


def _main(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["resolve_episode", *argv])
    code = 0
    try:
        resolve_episode.main()
    except SystemExit as exc:
        code = exc.code
    return code, capsys.readouterr().out


# T-01
def test_today_assembled_is_selected(db):
    db.extend([STALE, _row("assembled")])
    result = resolve_episode.resolve("")
    assert result["episode_id"] == f"ICG-{TODAY}-001"
    assert result["slides_run_id"] == "222"
    assert result["reason"] == "today_assembled"


# T-02 (재현 테스트: 수정 전 코드는 ICG-2026-10-20-001 을 선택한다)
def test_stale_assembled_is_never_auto_selected(db):
    db.append(STALE)
    result = resolve_episode.resolve("")
    assert result["episode_id"] == ""
    assert result["reason"] == "no_episode_today"


# T-03
@pytest.mark.parametrize("status", ["narrative_done", "image_generated", "failed"])
@pytest.mark.parametrize("argv", [(), ("--scheduled",)])
def test_today_unfinished_episode_fails_for_schedule_and_manual(db, monkeypatch, capsys,
                                                                status, argv):
    db.extend([STALE, _row(status)])
    code, out = _main(monkeypatch, capsys, *argv)
    assert code == 1
    assert "episode_id=ICG" not in out
    assert resolve_episode.resolve("")["reason"] == f"today_episode_not_ready:{status}"


# T-04
def test_today_published_is_idle_on_schedule_and_error_on_manual(db, monkeypatch, capsys):
    db.extend([STALE, _row("published")])
    code, out = _main(monkeypatch, capsys, "--scheduled")
    assert code == 0
    assert "episode_id=\n" in out and "reason=already_published_today" in out
    code, _ = _main(monkeypatch, capsys)
    assert code == 1


# T-05
def test_schedule_without_today_row_is_idle_with_empty_outputs(db, monkeypatch, capsys):
    db.append(STALE)
    code, out = _main(monkeypatch, capsys, "--scheduled")
    assert code == 0
    assert out.splitlines()[:3] == ["episode_id=", "slides_run_id=", "video_run_id="]
    assert "reason=no_episode_today" in out


def test_manual_without_today_row_fails(db, monkeypatch, capsys):
    db.append(STALE)
    code, out = _main(monkeypatch, capsys)
    assert code == 1
    assert "episode_id=ICG" not in out


# T-06
def test_explicit_past_episode_id_keeps_existing_behaviour(db, monkeypatch, capsys):
    db.append(STALE)
    code, out = _main(monkeypatch, capsys, "--episode-id", "ICG-2026-10-20-001", "--scheduled")
    assert code == 0
    assert "episode_id=ICG-2026-10-20-001" in out and "slides_run_id=111" in out


# T-07
@pytest.mark.parametrize("utc, expected", [
    (datetime(2026, 12, 2, 14, 59, tzinfo=timezone.utc), "2026-12-02"),
    (datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc), "2026-12-03"),
    (datetime(2026, 12, 2, 21, 6, tzinfo=timezone.utc), "2026-12-03"),
    (datetime(2026, 12, 3, 5, 18, tzinfo=timezone.utc), "2026-12-03"),
])
@pytest.mark.parametrize("tz", [None, "UTC", "America/New_York"])
def test_kst_today_ignores_process_timezone(monkeypatch, utc, expected, tz):
    monkeypatch.undo()
    if tz is None:
        monkeypatch.delenv("TZ", raising=False)
    else:
        monkeypatch.setenv("TZ", tz)
    assert resolve_episode.kst_today(utc) == expected


def test_kst_today_rejects_naive_datetime():
    with pytest.raises(ValueError):
        resolve_episode.kst_today(datetime(2026, 12, 3, 0, 0))


# T-08
def test_highest_assembled_number_wins_within_today(db):
    db.extend([_row("published", no=1, slides="1"), _row("assembled", no=2, slides="2"),
               _row("assembled", no=3, slides="3"), _row("narrative_done", no=4, slides=None)])
    result = resolve_episode.resolve("")
    assert result["episode_id"] == f"ICG-{TODAY}-003"
    assert result["slides_run_id"] == "3"


def test_malformed_today_row_blocks_selection(db):
    db.append(dict(episode_date=TODAY, episode_no="1", status="assembled", slides_run_id="9"))
    with pytest.raises(RuntimeError):
        resolve_episode.resolve("")


# T-09
def test_run_publish_delegates_auto_selection(db, monkeypatch):
    db.extend([STALE, _row("image_generated")])
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setattr(sys, "argv", ["run_publish", "--channels", "telegram"])
    with pytest.raises(SystemExit) as exc:
        run_publish.main()
    assert exc.value.code == 1
    source = Path("scripts/run_publish.py").read_text(encoding="utf-8")
    assert "select_today_target" in source
    assert '("assembled", "image_generated")' not in source


# T-10
def test_inspect_publish_without_target_raises(db):
    db.append(STALE)
    with pytest.raises(ValueError, match="No publishable episode for today"):
        publish_preflight.inspect_publish(None, None, "telegram", dry_run=True)


# T-11
def test_workflow_passes_schedule_flag_without_inline_inputs():
    # DN2026_0143: 예약 실행 규칙은 trigger=chain 이 이어받는다 (cron 제거).
    workflow = yaml.safe_load(Path(".github/workflows/publish_sns.yml").read_text())
    pre = workflow["jobs"]["pre-check"]
    step = next(s for s in pre["steps"] if s.get("id") == "resolve")
    assert step["env"]["TRIGGER"] == "${{ inputs.trigger }}"
    assert step["env"]["INPUT_EPISODE_ID"] == "${{ inputs.episode_id }}"
    assert "--scheduled" in step["run"] and '"$TRIGGER" = "chain"' in step["run"]
    assert "${{" not in step["run"]
    assert workflow["jobs"]["publish"]["if"] == (
        "needs.pre-check.outputs.episode_id != '' && needs.pre-check.outputs.execution_mode != ''")


def test_modules_declare_version_and_single_entry():
    for module in (resolve_episode, run_publish, publish_preflight):
        major = int(module.VERSION.split(".")[0])
        assert major >= 1
    assert resolve_episode.IDLE_REASONS == {"no_episode_today", "already_published_today"}
