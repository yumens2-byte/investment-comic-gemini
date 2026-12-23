"""ICG 잔여 과제 E: 당일 미발행 점검 (DN 번호는 결정 레지스터 등재 시 부여).

배경: Watchdog(`notify_watchdog.yml`)은 "실행된 run 중 실패"에만 반응한다.
  - 예약(cron)이 늦게 발화하거나 아예 발화하지 않은 날 (12-19 +3h16m, 12-22 +2h 이상)
  - 실행은 success 인데 같은 세션 반복으로 회차가 생략된 날 (12-14·12-16·12-17)
  에는 알림이 없었다. 이 스크립트는 KST 당일 발행 여부를 조회해 미발행 사유를 분류하고,
  점검 시각(slot) 규칙에 맞을 때만 Telegram 내부 채널로 알린다.

원칙:
  - 조회 전용. DB 쓰기 0건, 재실행·발행 호출 없음(알림만).
  - 조회 실패·자격 증명 누락은 숨기지 않고 실패 종료한다 → Watchdog 이 점검기 실패를 알린다.
  - 판정은 순수 함수 `classify` 한 곳, 알림 여부는 `should_alert` 한 곳.

사용:
  python -m scripts.check_daily_publish --slot first|mid|final|manual [--date YYYY-MM-DD] [--notify]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "1.0.1"
KST = ZoneInfo("Asia/Seoul")
GITHUB_API = "https://api.github.com"

# Run Market 예약(cron '37 21 * * 1-5')은 KST 날짜 D 의 전날 21:37Z 에 걸린다.
# 그보다 이른 시각부터 D 가 끝날 때(KST 자정)까지 생성된 run 을 D 의 run 으로 본다.
WINDOW_START_UTC = time(21, 0)
RUN_MARKET_WORKFLOW = "run_market.yml"
DOWNSTREAM_WORKFLOWS = ("resume_episode.yml", "publish_sns.yml")
ACTIVE_RUN_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})

# 사유 코드 (설계서 §2)
PUBLISHED = "published"
IN_PROGRESS = "in_progress"
NOT_FIRED = "not_fired"
RUN_FAILED = "run_failed"
STALLED = "stalled"
SKIPPED_SAME_SESSION = "skipped_same_session"
NO_EPISODE_UNKNOWN = "no_episode_unknown"
CODES = (PUBLISHED, IN_PROGRESS, NOT_FIRED, RUN_FAILED, STALLED,
         SKIPPED_SAME_SESSION, NO_EPISODE_UNKNOWN)

# 점검 시각별 알림 대상. 상태를 저장하지 않으므로 시각 규칙으로 중복을 줄인다.
SLOT_ALERT_CODES: dict[str, frozenset[str]] = {
    "first": frozenset({NOT_FIRED}),
    "mid": frozenset({NOT_FIRED, STALLED, SKIPPED_SAME_SESSION, NO_EPISODE_UNKNOWN}),
    "final": frozenset(set(CODES) - {PUBLISHED}),
    "manual": frozenset(set(CODES) - {PUBLISHED}),
}

REASON_TEXT = {
    PUBLISHED: "발행 완료",
    IN_PROGRESS: "Run Market·Resume·Publish 진행 중",
    NOT_FIRED: "Run Market 예약 실행 없음 (예약 06:37 KST)",
    RUN_FAILED: "Run Market 예약 실행 실패 (Watchdog 알림 확인)",
    STALLED: "회차는 있으나 발행 전 단계에서 멈춤",
    SKIPPED_SAME_SESSION: "직전 발행 회차와 같은 미국 세션 → 유료 단계 생략 (휴장일 또는 이미 발행한 세션)",
    NO_EPISODE_UNKNOWN: "실행 성공, 생략 기록 없음, 회차 없음",
}

ACTION_TEXT = {
    IN_PROGRESS: "진행 중 run 완료 여부 확인",
    NOT_FIRED: "Run Market 수동 실행 여부 판단",
    RUN_FAILED: "실패 run 로그 확인",
    STALLED: "회차 상태와 Resume·Publish 로그 확인",
    SKIPPED_SAME_SESSION: "조치 불필요. 공급사 지연은 run_failed 로 구분됨 (DN2026_0146)",
    NO_EPISODE_UNKNOWN: "Run Market 로그(gate·preflight) 확인",
}


@dataclass(frozen=True)
class RunInfo:
    workflow: str
    event: str
    status: str
    conclusion: str | None
    created_at: str
    html_url: str = ""


@dataclass
class Observation:
    """판정 입력. 조회 결과만 담는다."""

    target_date: str
    episode_statuses: list[str] = field(default_factory=list)
    market_session: dict | None = None
    run_market_runs: list[RunInfo] = field(default_factory=list)
    downstream_runs: list[RunInfo] = field(default_factory=list)


def kst_today(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("kst_today requires a timezone-aware datetime")
    return now.astimezone(KST).date().isoformat()


def run_window(target_date: str) -> tuple[datetime, datetime]:
    """KST 날짜 D 의 Run Market 예약 run 이 생성될 수 있는 UTC 구간 [start, end)."""
    day = date.fromisoformat(target_date)
    if day.isoformat() != target_date:
        raise ValueError("Date must use YYYY-MM-DD")
    start = datetime.combine(day - timedelta(days=1), WINDOW_START_UTC, tzinfo=timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=KST).astimezone(timezone.utc)
    return start, end


def _is_active(run: RunInfo) -> bool:
    return run.status in ACTIVE_RUN_STATUSES


def classify(obs: Observation) -> str:
    """미발행 사유를 하나의 코드로 판정한다 (설계서 §2 순서)."""
    if "published" in obs.episode_statuses:
        return PUBLISHED
    scheduled = [r for r in obs.run_market_runs if r.event == "schedule"]
    if any(_is_active(r) for r in obs.run_market_runs + obs.downstream_runs):
        return IN_PROGRESS
    if not scheduled:
        return NOT_FIRED
    latest = max(scheduled, key=lambda r: r.created_at)
    if latest.conclusion != "success":
        return RUN_FAILED
    if obs.episode_statuses:
        return STALLED
    session = obs.market_session if isinstance(obs.market_session, dict) else {}
    if session.get("mode") == "enforce" and session.get("repeat_of_previous") is True:
        return SKIPPED_SAME_SESSION
    return NO_EPISODE_UNKNOWN


def should_alert(code: str, slot: str) -> bool:
    if slot not in SLOT_ALERT_CODES:
        raise ValueError(f"unknown slot: {slot}")
    return code in SLOT_ALERT_CODES[slot]


def build_message(obs: Observation, code: str, slot: str, actions_url: str) -> str:
    weekday = "월화수목금토일"[date.fromisoformat(obs.target_date).weekday()]
    icon = "ℹ️" if code == SKIPPED_SAME_SESSION else "🚨"
    lines = [
        f"{icon} ICG 당일 미발행 — {obs.target_date} ({weekday})",
        f"사유: {code} — {REASON_TEXT[code]}",
        f"점검: {slot} · {datetime.now(KST).strftime('%H:%M KST')}",
    ]
    session = obs.market_session if isinstance(obs.market_session, dict) else {}
    if session:
        lines.append(
            "세션: effective={} previous={}".format(
                session.get("effective_session_date"), session.get("previous_session_date")
            )
        )
    if obs.episode_statuses:
        lines.append("회차 상태: " + ", ".join(obs.episode_statuses))
    if code in ACTION_TEXT:
        lines.append(f"조치: {ACTION_TEXT[code]}")
    if actions_url:
        lines.append(f"로그: {actions_url}")
    return "\n".join(lines)


# ── 조회 (I/O) ────────────────────────────────────────────────────────────────
def _github_runs(session, repo: str, workflow: str, start: datetime, end: datetime) -> list[RunInfo]:
    created = f"{start.strftime('%Y-%m-%dT%H:%M:%SZ')}..{end.strftime('%Y-%m-%dT%H:%M:%SZ')}"
    resp = session.get(
        f"{GITHUB_API}/repos/{repo}/actions/workflows/{workflow}/runs",
        params={"created": created, "per_page": 50},
        timeout=20,
    )
    resp.raise_for_status()
    body = resp.json()
    runs = body.get("workflow_runs")
    if not isinstance(runs, list):
        raise RuntimeError(f"Invalid workflow runs response for {workflow}")
    return [
        RunInfo(
            workflow=workflow,
            event=str(r.get("event") or ""),
            status=str(r.get("status") or ""),
            conclusion=r.get("conclusion"),
            created_at=str(r.get("created_at") or ""),
            html_url=str(r.get("html_url") or ""),
        )
        for r in runs
    ]


def observe(target_date: str) -> Observation:
    import requests

    from engine.common.supabase_client import icg_table
    from scripts.check_major_event_gate import _load_market_session

    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repo:
        raise RuntimeError("GITHUB_TOKEN 또는 GITHUB_REPOSITORY 미설정")

    rows = (
        icg_table("episode_assets")
        .select("episode_date, episode_no, status")
        .eq("episode_date", target_date)
        .execute()
    ).data
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise RuntimeError("Invalid episode_assets response")
    statuses = [str(r.get("status") or "") for r in rows]

    start, end = run_window(target_date)
    with requests.Session() as http:
        http.headers["Authorization"] = f"Bearer {token}"
        http.headers["Accept"] = "application/vnd.github+json"
        http.headers["X-GitHub-Api-Version"] = "2022-11-28"
        run_market_runs = _github_runs(http, repo, RUN_MARKET_WORKFLOW, start, end)
        downstream = [
            run for wf in DOWNSTREAM_WORKFLOWS for run in _github_runs(http, repo, wf, start, end)
        ]

    return Observation(
        target_date=target_date,
        episode_statuses=statuses,
        market_session=_load_market_session(icg_table, target_date),
        run_market_runs=run_market_runs,
        downstream_runs=downstream,
    )


def send_telegram(text: str) -> None:
    import requests

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_INTERNAL_CHAT_ID", "")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN 또는 TELEGRAM_INTERNAL_CHAT_ID 미설정")
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        timeout=20,
    )
    resp.raise_for_status()
    if resp.json().get("ok") is not True:
        raise RuntimeError("Telegram API response did not contain ok=true")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ICG 당일 미발행 점검")
    parser.add_argument("--slot", required=True, choices=sorted(SLOT_ALERT_CODES))
    parser.add_argument("--date", default="", help="KST 날짜 YYYY-MM-DD (기본: 오늘)")
    parser.add_argument("--notify", action="store_true", help="알림 대상이면 Telegram 발송")
    parser.add_argument("--report", default="", help="판정 결과 JSON 저장 경로")
    args = parser.parse_args(argv)

    target_date = args.date or kst_today()
    obs = observe(target_date)
    code = classify(obs)
    alert = should_alert(code, args.slot)
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    actions_url = f"https://github.com/{repo}/actions" if repo else ""

    report = {
        "version": VERSION,
        "target_date": target_date,
        "slot": args.slot,
        "code": code,
        "alert": alert,
        "episode_statuses": obs.episode_statuses,
        "market_session_repeat": (obs.market_session or {}).get("repeat_of_previous")
        if isinstance(obs.market_session, dict) else None,
        "run_market_runs": [asdict(r) for r in obs.run_market_runs],
        "downstream_runs": [asdict(r) for r in obs.downstream_runs],
    }
    print(f"[check_daily_publish] date={target_date} slot={args.slot} code={code} alert={alert}")
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### 당일 발행 점검 {target_date} ({args.slot})\n\n"
                     f"- 판정: `{code}` — {REASON_TEXT[code]}\n- 알림: {alert}\n")

    if alert and args.notify:
        send_telegram(build_message(obs, code, args.slot, actions_url))
        print("[check_daily_publish] Telegram 알림 발송")
    return 0


if __name__ == "__main__":
    sys.exit(main())
