"""
scripts/resolve_episode.py
publish_sns.yml pre-check job에서 사용.

Supabase icg.episode_assets에서 발행 대상 에피소드를 결정하고,
episode_id + slides_run_id + video_run_id를 GITHUB_OUTPUT으로 출력.

사용법:
  python -m scripts.resolve_episode                              # KST 당일 assembled 자동 선택
  python -m scripts.resolve_episode --scheduled                  # 예약 실행: 대상 없으면 성공 종료
  python -m scripts.resolve_episode --episode-id ICG-2026-04-22-001

DN2026_0134: 자동 선택은 KST 당일 회차로 제한한다. 과거 날짜 회차는 --episode-id 로만 발행한다.

출력 (stdout, GITHUB_OUTPUT):
  episode_id=ICG-2026-04-22-001
  slides_run_id=24732746246
  video_run_id=24732749999
  reason=today_assembled
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "1.0.0"


def _ensure_repo_root_on_path() -> None:
    """Allow this script to import project packages when run as a file."""
    repo_root = Path(__file__).resolve().parents[1]
    repo_root_text = str(repo_root)
    if repo_root_text not in sys.path:
        sys.path.insert(0, repo_root_text)


_ensure_repo_root_on_path()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
logger = logging.getLogger("icg.resolve_episode")

# 주의: image_generated 상태는 slides_run_id가 null일 수 있음 → 발행 불가
# 따라서 자동 선택 시에는 assembled만 허용
RESOLVABLE_STATUSES = ("assembled",)

# DN2026_0134: 자동 선택 단일 진입점(select_today_target). run_publish·publish_preflight 는 위임만 한다.
KST = ZoneInfo("Asia/Seoul")
# 예약 실행에서 실패가 아닌 "할 일 없음"으로 처리하는 사유.
IDLE_REASONS = frozenset({"no_episode_today", "already_published_today"})
_TODAY_ROW_LIMIT = 50


def kst_today(now: datetime | None = None) -> str:
    """KST 오늘 날짜(YYYY-MM-DD). 프로세스 TZ 환경변수에 의존하지 않는다."""
    if now is None:
        now = datetime.now(KST)
    elif now.tzinfo is None:
        raise ValueError("kst_today requires a timezone-aware datetime")
    return now.astimezone(KST).date().isoformat()


def select_today_target(today: str | None = None) -> dict:
    """KST 당일 회차 중 발행 대상을 고른다 (DN2026_0134).

    Returns:
        {"episode_id": str, "slides_run_id": str, "reason": str}
        대상이 없으면 episode_id 는 빈 문자열이고 reason 에 사유 코드가 들어간다.
        조회 실패·형식 오류는 숨기지 않고 예외로 올린다.
    """
    from engine.common.supabase_client import icg_table

    today = today or kst_today()
    if date.fromisoformat(today).isoformat() != today:
        raise ValueError("Date must use YYYY-MM-DD")
    rows = (
        icg_table("episode_assets")
        .select("episode_date, episode_no, status, slides_run_id")
        .eq("episode_date", today)
        .order("episode_no", desc=True)
        .limit(_TODAY_ROW_LIMIT)
        .execute()
    ).data
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RuntimeError("Invalid publish target query response")
    for row in rows:
        ep_no = row.get("episode_no")
        if (str(row.get("episode_date")) != today or type(ep_no) is not int
                or not 1 <= ep_no <= 999 or not row.get("status")):
            raise RuntimeError("Invalid stored episode identity")
    if not rows:
        return {"episode_id": "", "slides_run_id": "", "reason": "no_episode_today"}
    for row in rows:  # episode_no 내림차순 — 가장 큰 assembled 번호
        if row["status"] in RESOLVABLE_STATUSES:
            ep_id = f"ICG-{today}-{row['episode_no']:03d}"
            logger.info("자동 선택: %s (status=%s)", ep_id, row["status"])
            return {"episode_id": ep_id, "slides_run_id": str(row.get("slides_run_id") or ""),
                    "reason": "today_assembled"}
    latest_status = str(rows[0]["status"])
    reason = ("already_published_today" if latest_status == "published"
              else f"today_episode_not_ready:{latest_status}")
    return {"episode_id": "", "slides_run_id": "", "reason": reason}


def _parse_episode_id(episode_id: str) -> tuple[str, int]:
    """ICG-YYYY-MM-DD-NNN → (YYYY-MM-DD, NNN)"""
    m = re.fullmatch(r"ICG-(\d{4}-\d{2}-\d{2})-(\d{3})", episode_id)
    if not m or int(m.group(2)) < 1:
        raise ValueError(f"잘못된 episode_id 형식: {episode_id}")
    date.fromisoformat(m.group(1))
    return m.group(1), int(m.group(2))


def _lookup_video_run_id(episode_id: str) -> str:
    """Return the explicitly stored video artifact run id for this episode.

    Security note: do not scan/download arbitrary repository artifacts here.  The
    publish workflow should only download a video artifact when the video pipeline
    stored the exact GitHub Actions run id in icg.video_assets.
    """
    try:
        from engine.common.supabase_client import icg_table

        rows = (
            icg_table("video_assets")
            .select("*")
            .eq("episode_id", episode_id)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if rows.data:
            row = rows.data[0]
            for key in ("artifact_run_id", "video_run_id", "run_id", "github_run_id"):
                value = row.get(key)
                if value:
                    return str(value)
    except Exception as exc:  # noqa: BLE001 - optional video table/schema must not block publishing
        logger.info("video_assets run id lookup skipped: %s", exc)
    return ""


def resolve(episode_id_input: str) -> dict:
    """
    episode_id 입력 시: 해당 에피소드 조회
    미입력 시: KST 당일 assembled 에피소드 자동 선택 (DN2026_0134)

    Returns:
        {"episode_id": str, "slides_run_id": str, "video_run_id": str, "reason": str}
        slides_run_id/video_run_id는 없으면 빈 문자열 ("")
        미입력이고 당일 대상이 없으면 episode_id 도 빈 문자열 — 종료 여부는 호출부가 정한다.
    """
    from engine.common.supabase_client import icg_table

    if episode_id_input:
        # 명시적 지정 — 해당 row 조회
        try:
            episode_date, episode_no = _parse_episode_id(episode_id_input)
        except ValueError as exc:
            logger.error("%s", exc)
            sys.exit(1)

        rows = (
            icg_table("episode_assets")
            .select("episode_date, episode_no, status, slides_run_id")
            .eq("episode_date", episode_date)
            .eq("episode_no", episode_no)
            .limit(1)
            .execute()
        )
        if not rows.data:
            logger.error("episode_assets 없음: %s", episode_id_input)
            sys.exit(1)

        row = rows.data[0]
        status = row.get("status", "")
        if status not in ("assembled", "image_generated", "published"):
            logger.warning(
                "발행 가능 상태 아님: %s (status=%s) — 계속 진행",
                episode_id_input,
                status,
            )

        return {
            "episode_id": episode_id_input,
            "slides_run_id": row.get("slides_run_id") or "",
            "video_run_id": _lookup_video_run_id(episode_id_input),
            "reason": "explicit_episode_id",
        }

    # 미입력 — KST 당일 회차만 자동 선택 (DN2026_0134: 과거 assembled 행은 대상이 아니다)
    target = select_today_target()
    video_run_id = _lookup_video_run_id(target["episode_id"]) if target["episode_id"] else ""
    return {**target, "video_run_id": video_run_id}


def _mode_label() -> str:
    """시작 로그용 모드 라벨. 판정은 publish_preflight.parse_dry_run 단일 파서에 위임한다."""
    from scripts.publish_preflight import parse_dry_run

    try:
        return "dry_run" if parse_dry_run(os.environ.get("DRY_RUN", "true")) else "live"
    except ValueError:
        return "invalid"


def _write_summary(reason: str, episode_id: str) -> None:
    """공개 화면에는 사유 코드와 회차 ID만 남긴다 (STD-OBS-07)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"Publish target: {episode_id or 'none'} / reason: {reason}\n\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="ICG 에피소드 + slides_run_id 결정")
    parser.add_argument("--episode-id", default="", help="에피소드 ID (미입력 시 당일 자동 선택)")
    parser.add_argument("--scheduled", action="store_true",
                        help="예약 실행: 당일 대상이 없으면 빈 출력으로 성공 종료")
    args = parser.parse_args()

    logger.info(
        "[resolve_episode] v%s 시작 | mode=%s | run_id=%s | sha=%s",
        VERSION, _mode_label(), os.environ.get("GITHUB_RUN_ID", "local"),
        os.environ.get("GITHUB_SHA", "local")[:12],
    )

    episode_id_input = args.episode_id.strip()
    result = resolve(episode_id_input)
    reason = result.get("reason", "")
    _write_summary(reason, result["episode_id"])

    # DN2026_0134: 당일 대상 없음 — 예약 실행의 idle 사유만 성공 종료, 그 외는 실패.
    if not result["episode_id"]:
        if not (args.scheduled and reason in IDLE_REASONS):
            logger.error("발행 대상 없음 (reason=%s) — 과거 회차는 --episode-id 로 지정", reason)
            sys.exit(1)
        logger.info("예약 실행 idle (reason=%s) — 발행 job 생략", reason)

    # stdout에 GITHUB_OUTPUT 형식으로 출력
    # publish_sns.yml: `python -m scripts.resolve_episode ... >> $GITHUB_OUTPUT`
    print(f"episode_id={result['episode_id']}")
    print(f"slides_run_id={result['slides_run_id']}")
    print(f"video_run_id={result.get('video_run_id', '')}")
    print(f"reason={reason}")

    logger.info(
        "episode_id=%s slides_run_id=%s video_run_id=%s",
        result["episode_id"],
        result["slides_run_id"] or "(없음 — 슬라이드 아티팩트 다운로드 skip)",
        result.get("video_run_id") or "(없음 — 비디오 아티팩트 다운로드 skip)",
    )


if __name__ == "__main__":
    main()
