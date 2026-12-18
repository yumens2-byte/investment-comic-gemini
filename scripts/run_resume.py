"""
scripts/run_resume.py
Dialog 주입 후 PIL 조립 재개 (STEP 7).

사용법:
  python -m scripts.run_resume --episode ICG-2026-04-14-001
  python -m scripts.run_resume --episode ICG-2026-04-14-001 --force
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
from datetime import date
from pathlib import Path

# DN2026_0143: 예약 체인(Run Market → Resume → Publish) 원본 run 대조 추가.
VERSION = "1.1.0"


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
logger = logging.getLogger("icg.run_resume")


def _parse_date(episode_id: str) -> str:
    """ICG-YYYY-MM-DD-NNN → YYYY-MM-DD."""
    m = re.match(r"ICG-(\d{4}-\d{2}-\d{2})-\d{3}", episode_id)
    if not m:
        raise ValueError(f"잘못된 episode_id 형식: {episode_id}")
    return m.group(1)


def _latest_episode_id(
    *,
    include_assembled: bool = False,
    allow_narrative_only: bool = False,
) -> str | None:
    """
    Supabase에서 가장 최신의 재처리 가능한 에피소드 ID 반환.

    기본 자동 선택은 image_generated만 허용한다. assembled 재조립은
    명시적 --force/--include-assembled 또는 --episode 지정 시 status guard를
    통과해야 하며, narrative_done 조립은 --allow-narrative-only가 필요하다.
    """
    try:
        from engine.common.supabase_client import icg_table

        statuses = ["image_generated"]
        if include_assembled:
            statuses.append("assembled")
        if allow_narrative_only:
            statuses.append("narrative_done")

        for status in statuses:
            rows = (
                icg_table("episode_assets")
                .select("episode_date, episode_no")
                .eq("status", status)
                .order("episode_date", desc=True)
                .order("episode_no", desc=True)
                .limit(1)
                .execute()
            )
            if (not isinstance(rows.data, list) or len(rows.data) > 1
                    or any(not isinstance(row, dict) for row in rows.data)):
                raise ValueError("Invalid Resume target query response")
            if rows.data:
                row = rows.data[0]
                ep_date = str(row["episode_date"])
                if date.fromisoformat(ep_date).isoformat() != ep_date:
                    raise ValueError("Invalid Resume date")
                ep_no = row.get("episode_no")
                if type(ep_no) is not int or not 1 <= ep_no <= 999:
                    raise ValueError("Invalid Resume episode number")
                logger.info(
                    "[run_resume] 자동 선택: %s (status=%s)", f"ICG-{ep_date}-{ep_no:03d}", status
                )
                return f"ICG-{ep_date}-{ep_no:03d}"
    except Exception as exc:
        raise RuntimeError("Resume target lookup failed") from exc
    return None


def prepare_resume_target(episode_id=None, *, force=False, allow_narrative_only=False,
                          scheduled=False, quality_selection_version=None,
                          expected_artifact_run_id=None) -> dict:
    """Resolve once for both artifact download and assembly; never hide DB failures.

    DN2026_0143: expected_artifact_run_id 가 주어지면(예약 체인) DB 의 artifact_run_id 가
    호출한 Run Market run 과 정확히 같아야 한다. 다르면 다른 실행의 산출물이므로 중단한다.
    """
    from engine.common.supabase_client import icg_table

    episode_id = (episode_id or "").strip()
    episode_id = episode_id or _latest_episode_id(allow_narrative_only=allow_narrative_only)
    if not episode_id:
        if scheduled:
            return {"status": "idle", "ready": False, "reason": "no_image_generated_episode"}
        raise RuntimeError("No eligible Resume episode")
    if not re.fullmatch(r"ICG-\d{4}-\d{2}-\d{2}-[0-9]{3}", episode_id):
        raise ValueError("Invalid Resume episode identity")
    date.fromisoformat(_parse_date(episode_id))
    if int(episode_id.rsplit("-", 1)[1]) <= 0:
        raise ValueError("Invalid Resume episode number")
    rows = (icg_table("episode_assets").select("status,artifact_run_id,script_json")
            .eq("episode_date", _parse_date(episode_id))
            .eq("episode_no", int(episode_id.rsplit("-", 1)[1])).limit(1).execute()).data
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise RuntimeError("Exact Resume episode unavailable")
    row = rows[0]
    script = row.get("script_json")
    recovery_review = script.get("_image_recovery_review") if isinstance(script, dict) else None
    if (scheduled and isinstance(recovery_review, dict)
            and recovery_review.get("require_manual_resume") is True):
        return {"status": "idle", "ready": False,
                "reason": "reviewed_recovery_requires_manual_resume"}
    from engine.image.quality_candidates import load_selection, pending_human_gate
    if quality_selection_version is not None:
        load_selection(_parse_date(episode_id), quality_selection_version)
    elif pending_human_gate(_parse_date(episode_id)):
        if scheduled:
            return {"status": "idle", "ready": False, "reason": "quality_human_gate_pending"}
        raise RuntimeError("Quality human gate pending; select a candidate or cancel the draft, then use explicit quality selection version")
    guard_resume_status(row.get("status", ""), force=force,
                        allow_narrative_only=allow_narrative_only)
    artifact = row.get("artifact_run_id")
    if not isinstance(artifact, (str, int)) or isinstance(artifact, bool):
        raise RuntimeError("Resume source artifact run ID required")
    artifact = str(artifact)
    if not artifact.isascii() or not artifact.isdigit() or int(artifact) <= 0:
        raise RuntimeError("Invalid Resume source artifact run ID")
    expected = str(expected_artifact_run_id or "").strip()
    if expected and expected != artifact:
        raise RuntimeError("Resume source artifact run ID does not match the chained Run Market run")
    return {"status": "ready", "ready": True, "episode_id": episode_id,
            "run_id": artifact}


def emit_resume_target(target: dict) -> None:
    """Only validated identities enter Actions outputs; no scripts or credentials."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(f"ready={'true' if target['ready'] else 'false'}\n")
            stream.write(f"episode_id={target.get('episode_id', '')}\n")
            stream.write(f"run_id={target.get('run_id', '')}\n")
    print(json.dumps(target, ensure_ascii=False))


COMPOSITOR_PANEL_TYPES = frozenset({"TEXT_CARD", "DISCLAIMER"})


def count_missing_paid_sources(panels: list[dict], panel_images: list) -> int:
    """Count missing generated sources; compositor-rendered cards never have one."""
    missing = 0
    for i, panel in enumerate(panels):
        if panel.get("panel_type") in COMPOSITOR_PANEL_TYPES:
            continue
        source = panel_images[i] if i < len(panel_images) else None
        if source is None or not source.exists():
            missing += 1
    return missing


def guard_resume_status(status: str, *, force: bool, allow_narrative_only: bool) -> None:
    """Resume 대상 status 검증.

    - image_generated: 정상 조립 허용
    - assembled: --force가 있을 때만 재조립 허용
    - narrative_done: --allow-narrative-only가 있을 때만 text-card 가능성을 감수하고 허용
    - published/failed/aborted 등은 기본 차단
    """
    status = status or ""
    if status == "image_generated":
        return
    if status == "assembled" and force:
        return
    if status == "narrative_done" and allow_narrative_only:
        return
    if status == "published":
        raise RuntimeError("published 에피소드는 Resume Episode로 재조립할 수 없습니다.")
    if status == "assembled":
        raise RuntimeError("assembled 에피소드 재조립은 --force가 필요합니다.")
    if status == "narrative_done":
        raise RuntimeError("narrative_done 에피소드 조립은 --allow-narrative-only가 필요합니다.")
    raise RuntimeError(f"Resume Episode 실행 불가 status={status!r}")


def _get_artifact_run_id(episode_date: str, event_type: str) -> str | None:
    """episode_assets에서 artifact_run_id 조회."""
    try:
        from engine.common.supabase_client import icg_table

        rows = (
            icg_table("episode_assets")
            .select("artifact_run_id")
            .eq("episode_date", episode_date)
            .eq("event_type", event_type)
            .limit(1)
            .execute()
        )
        if rows.data:
            return rows.data[0].get("artifact_run_id")
    except Exception:
        pass
    return None


def restore_panel_source(path_str: str | None, episode_date: str) -> Path | None:
    """Restore only this episode's exact legacy nested artifact path."""
    if not path_str:
        return None
    path = Path(path_str)
    root = Path("output/episodes") / episode_date / "panels"
    if path.parent != root or not re.fullmatch(r"P[1-9][0-9]*\.png", path.name):
        raise ValueError("Invalid episode panel source path")
    if not path.is_file():
        legacy = Path("output/episodes/episodes") / episode_date / "panels" / path.name
        if legacy.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(legacy, path)
            logger.info("[run_resume] restored legacy artifact panel %s", path.name)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="ICG 에피소드 재개 (STEP 7 PIL 조립)")
    parser.add_argument(
        "--episode",
        default=None,
        help="에피소드 ID (ICG-YYYY-MM-DD-001). 미입력 시 최신 image_generated 에피소드 자동 선택.",
    )
    parser.add_argument("--force", action="store_true", help="assembled 상태 재조립 허용")
    parser.add_argument("--prepare-only", action="store_true",
                        help="다운로드·조립에 사용할 동일 대상을 읽기 전용으로 확정")
    parser.add_argument("--scheduled", action="store_true", help="예약 실행: 대상 없음은 정상 건너뛰기")
    parser.add_argument(
        "--allow-narrative-only",
        action="store_true",
        help="narrative_done 조회 허용 (모든 필수 원본 이미지 검증은 유지)",
    )
    parser.add_argument("--quality-selection-version", type=int)
    parser.add_argument("--quality-artifact-root", type=Path)
    parser.add_argument("--expected-artifact-run-id", default="",
                        help="예약 체인: 호출한 Run Market run ID 와 DB artifact_run_id 대조")
    args = parser.parse_args()
    print(f"[run_resume] v{VERSION} 시작", file=sys.stderr)

    if args.prepare_only:
        emit_resume_target(prepare_resume_target(
            args.episode, force=args.force, allow_narrative_only=args.allow_narrative_only,
            scheduled=args.scheduled, quality_selection_version=args.quality_selection_version,
            expected_artifact_run_id=args.expected_artifact_run_id))
        return

    # 빈 문자열("") 입력 시 None으로 처리 (yml에서 미입력 시 "" 전달되는 경우)
    episode_id = (args.episode or None) and args.episode.strip() or None
    explicit_episode = bool(episode_id)
    episode_id = episode_id or _latest_episode_id(
        include_assembled=False,
        allow_narrative_only=args.allow_narrative_only,
    )
    if not episode_id:
        if args.scheduled and not explicit_episode:
            logger.info("Resume IDLE: image_generated 대상 없음 — 조립 건너뛰기")
            return
        logger.error("❌ 실행 가능한 에피소드 없음 (image_generated 상태 없음)")
        sys.exit(1)
    logger.info("[run_resume] 대상 에피소드: %s", episode_id)
    episode_date = _parse_date(episode_id)

    from engine.assembly.pil_composer import compose_episode
    from engine.common.logger import StepLogger, get_run_id
    from engine.common.supabase_client import icg_table
    from engine.persist.asset_writer import patch_by_episode as asset_patch_by_episode

    run_id = get_run_id(episode_date)
    output_dir = Path("output") / "episodes" / episode_date
    sl = StepLogger(run_id=run_id, episode_date=episode_date, output_dir=output_dir)

    sl.info("STEP_7", f"PIL 조립 시작 episode_id={episode_id}")

    # episode_assets 로드 — episode_id로 직접 조회 (event_type None 회피)
    episode_no = int(episode_id.split("-")[-1])
    rows = (
        icg_table("episode_assets")
        .select("*")
        .eq("episode_date", episode_date)
        .eq("episode_no", episode_no)
        .limit(1)
        .execute()
    )
    row = rows.data[0] if rows.data else None

    if not row:
        sl.error("STEP_7", f"episode_assets row 없음: episode_id={episode_id}")
        sys.exit(1)

    status = row.get("status", "")
    from engine.image.quality_candidates import pending_human_gate
    if args.quality_selection_version is None and pending_human_gate(episode_date):
        raise RuntimeError("Quality human gate pending; explicit quality selection version required")
    try:
        guard_resume_status(
            status,
            force=args.force,
            allow_narrative_only=args.allow_narrative_only,
        )
    except RuntimeError as exc:
        sl.error("STEP_7", str(exc))
        sys.exit(1)

    if explicit_episode and status == "assembled" and args.force:
        sl.info("STEP_7", "assembled 에피소드 강제 재조립 허용 (--force)")
    if status == "narrative_done" and args.allow_narrative_only:
        sl.warning("STEP_7", "narrative_done 상태 조회 허용 — 필수 원본 이미지 없으면 조립 차단")

    script_dict = row.get("script_json", {})
    from engine.quality.content_qc import require_content_ready

    require_content_ready(script_dict, row)
    dialog_edits = row.get("dialog_edits_json", {})

    # artifact_run_id 출력 (yml의 다운로드 step에서 활용)
    artifact_run_id = row.get("artifact_run_id")
    if artifact_run_id:
        sl.info("STEP_7", f"artifact_run_id={artifact_run_id}")
        # GitHub Actions 출력 변수로 설정 (워크플로우에서 참조 가능)
        import os as _os

        gha_output = _os.environ.get("GITHUB_OUTPUT", "")
        if gha_output:
            with open(gha_output, "a") as f:
                f.write(f"artifact_run_id={artifact_run_id}\n")
    else:
        sl.info("STEP_7", "artifact_run_id 없음 — 아티팩트 없이 진행 (text_card fallback 가능)")

    # dialog edits 적용
    if dialog_edits and dialog_edits.get("edits"):
        panels = script_dict.get("panels", [])
        edits_map = {e["idx"]: e for e in dialog_edits["edits"]}
        for panel in panels:
            idx = panel.get("idx", 0)
            if idx in edits_map:
                edit = edits_map[idx]
                if "key_text" in edit:
                    panel["key_text"] = edit["key_text"]
                if "narration" in edit:
                    panel["narration"] = edit["narration"]
        sl.info("STEP_7", f"dialog edits 적용: {len(edits_map)}개 패널 수정")

    # 패널 이미지 경로 복원
    panels_json = row.get("panels_json", [])
    panel_images = []
    for p in panels_json:
        path_str = p.get("path") if isinstance(p, dict) else None
        panel_images.append(restore_panel_source(path_str, episode_date))

    from engine.quality.content_qc import require_reviewed_sources

    if args.quality_selection_version is not None:
        from engine.image.quality_candidates import selected_sources
        if args.quality_artifact_root is None:
            raise ValueError("Quality artifact root required")
        panel_images, marker = selected_sources(
            script_dict, args.quality_artifact_root, args.quality_selection_version,
            output_dir / f"quality-selected-{args.quality_selection_version}"
        )
        script_dict["_image_quality_selection"] = marker
    elif script_dict.get("_image_quality_selection"):
        raise ValueError("Explicit quality selection version required for reassembly")

    require_reviewed_sources(script_dict, panel_images)

    # PIL 조립
    ts = sl.step_start("STEP_7_PIL", "슬라이드 조립")
    try:
        slides_dir = output_dir / "slides"
        panels = script_dict.get("panels", [])
        from engine.quality.visual import policy_present, prepare_assembly
        if policy_present(script_dict, row):
            slides, script_dict = prepare_assembly(script_dict, panel_images, slides_dir)
        else:
            slides = compose_episode(panels, panel_images, slides_dir, strict=True)

        # slides_json 업데이트
        import os as _os

        slides_json = [{"idx": i + 1, "path": str(s)} for i, s in enumerate(slides)]
        slides_run_id = _os.environ.get("GITHUB_RUN_ID")  # publish_sns.yml 아티팩트 다운로드용
        from engine.publish.manifest import build_manifest

        if script_dict.get("_image_quality_selection"):
            from engine.image.quality_candidates import require_current_selection
            require_current_selection(script_dict["_image_quality_selection"])
        script_dict["_assembly_manifest"] = build_manifest(script_dict, slides)

        fallback_count = count_missing_paid_sources(panels, panel_images)

        # episode_no 기준 patch — script_json 등 기존 컬럼 보존, 동일 event_type row 덮어쓰기 방지
        asset_patch_by_episode(
            episode_date,
            episode_no,
            {
                "slides_json": slides_json,
                "script_json": script_dict,
                "dialog_edited": bool(dialog_edits),
                "status": "assembled",
                "slides_run_id": slides_run_id,  # 슬라이드 아티팩트 run_id 저장
            },
        )
        if fallback_count:
            sl.warning(
                "STEP_7_PIL",
                f"패널 이미지 {fallback_count}개 누락/미존재 — text_card fallback 포함",
            )

        if slides_run_id:
            sl.info("STEP_7_PIL", f"slides_run_id={slides_run_id} → DB 저장 완료")
            # GITHUB_OUTPUT에도 출력 (publish_sns.yml에서 참조 가능)
            gha_output = _os.environ.get("GITHUB_OUTPUT", "")
            if gha_output:
                with open(gha_output, "a") as f:
                    f.write(f"slides_run_id={slides_run_id}\n")

        sl.step_done("STEP_7_PIL", ts, f"슬라이드 {len(slides)}개 조립 완료")
        logger.info("✅ 조립 완료: %s", slides_dir)
        logger.info("📤 다음 단계: run_publish.py --episode %s", episode_id)

    except Exception as exc:
        sl.step_fail("STEP_7_PIL", ts, exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
