"""
scripts/run_market.py
ICG 파이프라인 메인 진입점 — STEP 2~6.

사용법:
  python -m scripts.run_market --stage all --date 2026-04-14
  python -m scripts.run_market --stage data
  python -m scripts.run_market --stage analysis
  python -m scripts.run_market --stage narrative
  python -m scripts.run_market --stage persist
  python -m scripts.run_market --stage image

v2.0 변경사항 (2026-04-18):
  - step_analysis(): SCENARIO_V2_ENABLED flag 기반 Scenario × Outcome 분기 추가
    (NO_BATTLE / ALLIANCE / ONE_VS_ONE 3종 시나리오 + EndingTone 결정)
  - SCENARIO_V2_ENABLED=false (기본값): 기존 로직 100% 유지
  - SCENARIO_V2_ENABLED=true: v2.0 로직 적용

v1.29.1 (2026-04-22 — episode_id 불일치 + 로그 통일):
  - _make_episode_id(): 미발행 에피소드가 있으면 재사용 (별도 프로세스 실행 대응)
  - step_analysis() Step 3-Story: logger.info/warning → logger_inst.info/warning
    (run.log NDJSON 기록 보장, StepLogger 통일)
  - main() Step 3-Story-Save: logger.warning → sl.warning 통일

v1.29.0 (2026-04-22 — Step 3-Story 보정):
  - step_analysis(): SCENARIO_V2 분기 내부에 STEP 3-Story 블록 추가
    → engine.character.* 엔진 활성화 (character_engine/story_state_manager/prompt_builder)
    → ctx["guest_character_prompt"], ctx["_story_state"], ctx["_guest_characters"] 주입
  - step_narrative(): generate_episode 호출에 guest_character_prompt 전달
  - main(): persist 완료 후 _save_story_state() 호출로 다음 날 에피소드 상태 저장
  - Feature flag: 기존 SCENARIO_V2_ENABLED에 편입 (별도 STEP3_STORY_ENABLED 없음)
  - 후방 호환: SCENARIO_V2_ENABLED=false 시 ctx에 빈 값 주입, 기존 로직 그대로
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date
from pathlib import Path

# DN2026_0144: 세션 반복 판정 기준을 직전 발행 회차로 변경.
# 1.31.2: 이미지 원장에 같은 회차의 Gemini 한도 소진 기록이 있으면 OpenAI로 재개.
VERSION = "1.31.2"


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
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("icg.run_market")


def _today() -> str:
    """KST 오늘 날짜 (YYYY-MM-DD)."""
    return date.today().strftime("%Y-%m-%d")


def _latest_date(stage: str, *, strict: bool = False) -> str:
    """
    날짜 미입력 시 기준 날짜 결정.
    - stage=all/data: 오늘 날짜 (신규 수집)
    - stage=analysis/narrative/persist/image: Supabase 최신 daily_snapshots 날짜
      → 없으면 오늘 날짜 fallback.
    """
    if stage in ("all", "data"):
        return _today()
    try:
        from engine.common.supabase_client import icg_table

        rows = (
            icg_table("daily_snapshots")
            .select("snapshot_date")
            .order("snapshot_date", desc=True)
            .limit(1)
            .execute()
        )
        if rows.data:
            return str(rows.data[0]["snapshot_date"])
    except Exception:
        if strict:
            raise
    return _today()


def _make_episode_id(episode_date: str) -> str:
    """
    에피소드 ID 생성/재사용 (ICG-YYYY-MM-DD-NNN).

    Hybrid 멀티-스테이지 패턴 대응:
      - 해당 날짜에 아직 published 되지 않은 에피소드가 있으면 → 해당 ID 재사용
      - published도 ID 재사용 후 생성 가드로 차단; 빈 날짜만 001 생성
    이렇게 하지 않으면 image stage 등 후속 stage가 별도 프로세스로
    실행될 때 +1 증가한 ID를 반환하여 episode_id 불일치가 발생함.

    v1.29.1 (2026-04-22): episode_id 불일치 버그 수정.
    """
    from engine.common.supabase_client import icg_table

    try:
        rows = (
            icg_table("episode_assets")
            .select("episode_no, status")
            .eq("episode_date", episode_date)
            .order("episode_no", desc=True)
            .limit(1)
            .execute()
        )
        if not isinstance(rows.data, list):
            raise RuntimeError("invalid episode identity response")
        if rows.data:
            last_no = rows.data[0].get("episode_no")
            last_status = rows.data[0].get("status")
            if type(last_no) is not int or last_no < 1 or not last_status:
                raise RuntimeError("invalid stored episode identity")
            # 진행 중인 에피소드 (미발행) → 재사용
            if last_status != "published":
                episode_id = f"ICG-{episode_date}-{last_no:03d}"
                logger.info(
                    "[pipeline] 기존 episode_id 재사용: %s (status=%s)",
                    episode_id,
                    last_status,
                )
                return episode_id
            # Published IDs remain stable: a repeat must hit the generation guard.
            no = last_no
        else:
            no = 1
    except Exception as _exc:
        raise RuntimeError("episode identity lookup failed; generation blocked") from _exc

    return f"ICG-{episode_date}-{no:03d}"


class GenerationBlocked(RuntimeError):
    """A known completed/held episode; database failures remain errors."""

    def __init__(self, episode_id: str, reason: str):
        self.reason = reason
        super().__init__(f"generation safety check failed: {episode_id} ({reason})")


def _assert_generation_allowed(episode_date: str, episode_id: str) -> None:
    """Exact identity guard; FORCE_RUN never bypasses terminal image states."""
    from engine.common.supabase_client import icg_table

    episode_no = int(episode_id.rsplit("-", 1)[1])
    try:
        response = (
            icg_table("episode_assets")
            .select("episode_no,status,error_message")
            .eq("episode_date", episode_date)
            .eq("episode_no", episode_no)
            .execute()
        )
        rows = response.data
        if not isinstance(rows, list):
            raise RuntimeError("invalid episode status response")
        if len(rows) > 1:
            raise RuntimeError("ambiguous episode identity")
        if rows and str(rows[0].get("error_message") or "").startswith("PUBLISH_HOLD:"):
            raise GenerationBlocked(episode_id, "unresolved_publication_hold")
        if rows and rows[0].get("status") in {"published", "assembled", "image_generated"}:
            raise GenerationBlocked(episode_id, "already_" + rows[0]["status"])
        if rows and not rows[0].get("status"):
            raise RuntimeError("missing episode status")
    except GenerationBlocked:
        raise
    except Exception as exc:
        raise RuntimeError(f"generation safety check failed: {episode_id} (status lookup failed)") from exc


def _assert_image_stage_inputs(episode_date: str, episode_id: str, ctx: dict) -> dict:
    """Use the exact persisted narrative that authorizes the image revision."""
    from engine.common.supabase_client import icg_table
    from engine.image.generation_guard import GenerationHold, generation_revision
    from engine.narrative.thread_contracts import validate_thread_transitions

    rows = icg_table("episode_assets").select("script_json,status").eq(
        "episode_date", episode_date
    ).eq("episode_no", int(episode_id.rsplit("-", 1)[1])).execute().data
    if not isinstance(rows, list) or len(rows) != 1:
        raise GenerationHold("image requires one persisted episode; run persist first")
    script = rows[0].get("script_json")
    if not isinstance(script, dict) or not script.get("panels"):
        raise GenerationHold("image requires a persisted narrative; run persist first")
    if script.get("episode_id") != episode_id or script.get("date") != episode_date:
        raise GenerationHold("persisted narrative episode identity mismatch")
    revision = generation_revision()
    stored_revision = script.get("_generation_revision", 1)
    if type(stored_revision) is not int or stored_revision != revision:
        raise GenerationHold(
            f"image revision {revision} differs from persisted revision {stored_revision}; "
            "run persist with the selected generation_revision before image"
        )
    if revision > 1 and (script.get("_state_candidate") or {}).get("version") != "state-candidate-1":
        raise GenerationHold("image revision requires current narrative persistence; run recovery")
    previous = ctx.get("previous_episode") or (ctx.get("narrative_context_pack") or {}).get("previous_episode") or {}
    errors = validate_thread_transitions(script, previous, script.get("_resolution_review"))
    if errors:
        raise GenerationHold(
            "cached narrative predates current thread contract; run recovery: " + ",".join(errors)
        )
    return script


def _env_flag_enabled(name: str) -> bool:
    """Return True for boolean feature flags represented as strings."""
    return os.environ.get(name, "false").strip().lower() == "true"


def _production_quality_strict_enabled(*, continuity_strict: bool | None = None) -> bool:
    """Production violations are fail-closed whenever continuity is strict."""
    if continuity_strict is None:
        continuity_strict = _env_flag_enabled("CONTINUITY_STRICT_ENABLED")
    return bool(continuity_strict) or _env_flag_enabled("SERIAL_NARRATIVE_P0_ENABLED")


def _quality_attempt_limit(*, continuity_strict: bool, production_strict: bool) -> int:
    """Give independent strict gates one repair opportunity apiece.

    A shared two-attempt loop lets a continuity repair consume the only retry,
    even when that response still has a production-only violation.  The third
    attempt is only a ceiling: the loop still exits as soon as both gates pass.
    """
    return 1 + int(continuity_strict) + int(production_strict)


_CONTINUITY_FLAG_NAMES = (
    "NARRATIVE_CONTEXT_ENABLED",
    "STORY_PLANNER_ENABLED",
    "CONTINUITY_STRICT_ENABLED",
    "ARC_STATE_V3_ENABLED",
    "EPISODE_TYPE_V3_ENABLED",
    "SERIAL_NARRATIVE_P0_ENABLED",
)

# scenario/battle 파이프라인 플래그 (관측성 확장 2026-06-30):
# run_market.yml env 블록에 매핑된 6개. continuity/serial 6개와 합쳐 12개를 audit.
_SCENARIO_BATTLE_FLAG_NAMES = (
    "SCENARIO_V2_ENABLED",
    "NARRATIVE_DEPTH_ENABLED",
    "PAIR_TENSION_ENABLED",
    "CROWD_MODIFIER_ENABLED",
    "VILLAIN_SIGNATURE_BONUS_ENABLED",
    "EMERGENCE_DEFICIT_ENABLED",
)

# 전체 12개 플래그 (rollout audit). 기존 키는 모두 보존(상위호환).
_ALL_FEATURE_FLAG_NAMES = _CONTINUITY_FLAG_NAMES + _SCENARIO_BATTLE_FLAG_NAMES


def _feature_flag_snapshot() -> dict[str, bool]:
    """Capture all 12 feature flags for cross-stage diagnostics and rollout audit.

    확장: continuity/serial 6개 + scenario/battle 6개의 전체 12개를 기록한다.
    기존 키는 모두 보존하므로 상위호환이며, analysis_ctx_json(JSONB)에 저장되어
    DB 스키마 변경은 없다. '전부-true' 운영을 데이터로 검증하기 위한 관측성 확장.
    """
    return {name: _env_flag_enabled(name) for name in _ALL_FEATURE_FLAG_NAMES}


def _record_context_error(ctx: dict, feature: str, exc: Exception, *, strict: bool) -> None:
    """Attach recoverable context-generation errors to analysis_ctx_json."""
    ctx.setdefault("context_errors", []).append(
        {
            "feature": feature,
            "error_type": exc.__class__.__name__,
            "error_message": str(exc),
            "strict": strict,
        }
    )


def _quality_gate_context(ctx: dict) -> str:
    flags = ctx.get("feature_flags_snapshot") or _feature_flag_snapshot()
    errors = ctx.get("context_errors") or []
    return (
        f" flags={flags}; context_errors={errors}; "
        "stage가 all이 아니면 analysis stage를 동일 flag로 재실행하세요."
    )


def _validate_narrative_quality_inputs(ctx: dict) -> dict[str, int | bool]:
    """Fail fast when enabled narrative-quality pilot inputs were lost between stages."""
    narrative_enabled = _env_flag_enabled("NARRATIVE_CONTEXT_ENABLED")
    planner_enabled = _env_flag_enabled("STORY_PLANNER_ENABLED")
    context_pack = ctx.get("narrative_context_pack") or {}
    story_plan = ctx.get("story_beat_plan") or {}

    if narrative_enabled and not context_pack:
        raise RuntimeError(
            "NARRATIVE_CONTEXT_ENABLED=true 이지만 analysis_ctx_json에 "
            "narrative_context_pack이 없습니다." + _quality_gate_context(ctx)
        )
    if planner_enabled and not story_plan:
        raise RuntimeError(
            "STORY_PLANNER_ENABLED=true 이지만 analysis_ctx_json에 story_beat_plan이 없습니다."
            + _quality_gate_context(ctx)
        )

    evidence_count = len(context_pack.get("top_evidence") or [])
    beat_count = len(story_plan.get("panel_beats") or [])
    if narrative_enabled and evidence_count == 0:
        raise RuntimeError(
            "Narrative Context Pack은 생성됐지만 top_evidence가 0개입니다. "
            "시장 데이터 품질을 확인하세요." + _quality_gate_context(ctx)
        )
    if planner_enabled and beat_count != 8:
        raise RuntimeError(
            f"Story Beat Plan panel_beats는 8개여야 합니다. 현재 {beat_count}개입니다."
            + _quality_gate_context(ctx)
        )

    return {
        "narrative_enabled": narrative_enabled,
        "planner_enabled": planner_enabled,
        "evidence_count": evidence_count,
        "beat_count": beat_count,
    }


def _ensure_narrative_quality_inputs(ctx: dict) -> dict:
    """Rebuild enabled narrative-quality inputs when a restored analysis ctx lacks them.

    Multi-stage GitHub Actions runs persist ``analysis_ctx_json`` in STEP 3 and restore it
    in STEP 4.  If pilot flags are enabled after STEP 3, or if STEP 3 saved a legacy ctx,
    the strict STEP 4 quality gate used to fail even though the core market data needed to
    build the pack is already present in ctx.  Rebuilding here keeps optional data gaps
    (for example crypto basis/social sentiment outages) from being misreported as missing
    required story inputs.
    """
    narrative_enabled = _env_flag_enabled("NARRATIVE_CONTEXT_ENABLED")
    planner_enabled = _env_flag_enabled("STORY_PLANNER_ENABLED")
    if not narrative_enabled and not planner_enabled:
        return ctx

    rebuilt_ctx = dict(ctx)
    if narrative_enabled and not rebuilt_ctx.get("narrative_context_pack"):
        from engine.analysis.story_context_builder import build_narrative_context_pack

        rebuilt_ctx["narrative_context_pack"] = build_narrative_context_pack(
            delta=rebuilt_ctx.get("delta") or {},
            battle_result=rebuilt_ctx.get("battle_result") or {},
            event_type=str(rebuilt_ctx.get("event_type") or "NORMAL"),
            scenario_type=str(rebuilt_ctx.get("scenario_type") or "ONE_VS_ONE"),
            ending_tone=str(rebuilt_ctx.get("ending_tone") or "TENSE"),
            arc_context=rebuilt_ctx.get("arc_context") or {},
            previous_episode=rebuilt_ctx.get("previous_episode"),
        )

    if planner_enabled and not rebuilt_ctx.get("story_beat_plan"):
        from engine.narrative.story_planner import build_story_beat_plan

        if not rebuilt_ctx.get("narrative_context_pack"):
            raise RuntimeError(
                "STORY_PLANNER_ENABLED=true 이지만 Story Beat Plan을 만들 "
                "narrative_context_pack이 없습니다."
            )
        hero_id = str(rebuilt_ctx.get("hero_id") or "")
        villain_id = str(rebuilt_ctx.get("villain_id") or "")
        rebuilt_ctx["story_beat_plan"] = build_story_beat_plan(
            narrative_context_pack=rebuilt_ctx["narrative_context_pack"],
            hero_id=hero_id,
            villain_id=villain_id,
            battle_result=rebuilt_ctx.get("battle_result") or {},
            scenario_type=str(rebuilt_ctx.get("scenario_type") or "ONE_VS_ONE"),
            hero_ids=rebuilt_ctx.get("heroes") or ([hero_id] if hero_id else []),
            villain_ids=rebuilt_ctx.get("villain_ids") or ([villain_id] if villain_id else []),
            neutral_guest_ids=[
                str(item[0]) for item in rebuilt_ctx.get("_guest_characters") or [] if item
            ],
        ).model_dump()

    return rebuilt_ctx


def _load_recent_scenarios(episode_date: str, limit: int = 7) -> list[str]:
    """
    최근 에피소드 시나리오 타입 목록 조회.

    중복 방지용 참고 데이터로만 사용하므로, 실패 시 빈 리스트 반환(진행).
    """
    try:
        from engine.common.supabase_client import icg_table

        rows = (
            icg_table("episode_assets")
            .select("scenario_type")
            .eq("status", "published")
            .lt("episode_date", episode_date)
            .order("episode_date", desc=True)
            .order("episode_no", desc=True)
            .limit(limit)
            .execute()
        )
        return [str(r.get("scenario_type") or "").upper() for r in (rows.data or []) if r]
    except Exception as exc:
        logger.warning("[step_analysis] 최근 시나리오 조회 실패 (진행): %s", exc)
        return []


def _load_recent_outcomes(episode_date: str, limit: int = 3) -> list[str]:
    """
    최근 에피소드 battle_json.outcome 목록 조회.

    episode_type_engine CONFLICT 3-AND 조건 판정용.
    실패 시 빈 리스트 반환 (파이프라인 중단 안 함).
    """
    try:
        from engine.common.supabase_client import icg_table

        rows = (
            icg_table("episode_assets")
            .select("battle_json")
            .eq("status", "published")
            .lt("episode_date", episode_date)
            .order("episode_date", desc=True)
            .order("episode_no", desc=True)
            .limit(limit)
            .execute()
        )
        outcomes = []
        for r in rows.data or []:
            bj = r.get("battle_json") or {}
            outcome = bj.get("outcome") or ""
            if outcome:
                outcomes.append(str(outcome))
        return outcomes
    except Exception as exc:
        logger.warning("[step_analysis] 최근 outcome 조회 실패 (진행): %s", exc)
        return []


def _story_direction_shadow(ctx: dict, logger_inst) -> dict:
    """DN2026_0141: 스토리 방향 shadow 기록. 실패해도 회차 진행을 막지 않는다.

    ctx 의 다른 값(회차 종류·빌런·전투 결과)은 읽기만 하고 바꾸지 않는다.
    """
    try:
        from engine.analysis.reader import get_market_history
        from engine.narrative import story_direction

        battle_result = ctx.get("battle_result") or {}
        record = story_direction.evaluate(
            get_market_history(story_direction.HISTORY_ROWS),
            mode=story_direction.direction_mode(),
            snapshot_date=str((ctx.get("_snapshot_row") or {}).get("snapshot_date") or "")[:10]
            or None,
            legacy={
                "event_type": ctx.get("event_type"),
                "episode_type": ctx.get("episode_type_v3"),
                "scenario_type": ctx.get("scenario_type"),
                "villain_id": ctx.get("villain_id"),
                "outcome": battle_result.get("outcome"),
                "balance": battle_result.get("balance"),
            },
        )
        logger_inst.info(
            "STEP_3",
            f"[StoryDirection] v{story_direction.VERSION} mode={record['mode']} "
            f"status={record['status']} kind={record.get('kind')} "
            f"driver={record.get('driver')} intensity={record.get('intensity')} "
            f"reason={record.get('programming_reason')} applied={record['applied']}",
        )
        return record
    except Exception as exc:  # shadow 기록은 본 흐름을 막지 않는다
        # 예외 원문은 DB 오류 문구를 담을 수 있어 형식 이름만 남긴다.
        logger_inst.warning(
            "STEP_3", f"[StoryDirection] shadow 기록 실패 (진행): {type(exc).__name__}"
        )
        return {"status": "error", "applied": False, "error": type(exc).__name__}


def _previous_market_session(episode_date: str, logger_inst) -> str | None:
    """직전 **발행** 회차의 기준 세션 (DN2026_0138, DN2026_0144).

    DN2026_0144: 비교 대상을 "직전 스냅샷"에서 "episode_date 이전 마지막 published 회차의
    스냅샷"으로 바꾼다. 발행되지 않은 회차(discarded·assembled 잔류)가 같은 세션을 먼저 썼다는
    이유로 다음 회차의 유료 단계가 생략되지 않게 한다 (2026-12-16 사례).
    발행 회차가 없거나 조회에 실패하면 판정 불가(None)로 두고 진행한다.
    """
    try:
        from engine.common.supabase_client import icg_table
        from engine.data import market_session

        published = (
            icg_table("episode_assets")
            .select("episode_date")
            .eq("status", "published")
            .lt("episode_date", episode_date)
            .order("episode_date", desc=True)
            .limit(1)
            .execute()
        ).data
        if not (isinstance(published, list) and published and isinstance(published[0], dict)):
            logger_inst.info("STEP_2", "[MarketSession] 직전 발행 회차 없음 — 반복 판정 생략")
            return None
        published_date = str(published[0].get("episode_date") or "")
        rows = (
            icg_table("daily_snapshots")
            .select("snapshot_date,data_quality")
            .eq("snapshot_date", published_date)
            .limit(1)
            .execute()
        ).data
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            session = market_session.previous_session_from_quality(rows[0].get("data_quality"))
            logger_inst.info(
                "STEP_2",
                f"[MarketSession] 직전 발행 회차={published_date} 기준 세션={session}",
            )
            return session
        logger_inst.warning(
            "STEP_2", f"[MarketSession] 직전 발행 회차 {published_date} 스냅샷 없음 — 반복 판정 생략",
        )
    except Exception as exc:
        logger_inst.warning(
            "STEP_2", f"[MarketSession] 직전 세션 조회 실패 — 반복 판정 생략: {type(exc).__name__}",
        )
    return None


def step_data(episode_date: str, logger_inst) -> None:
    """STEP 2: 시장 데이터 수집 → icg.daily_snapshots."""
    ts = logger_inst.step_start("STEP_2", "데이터 수집")
    try:
        from engine.data import (
            crypto_fetcher,
            feargreed_fetcher,
            fred_fetcher,
            market_fetcher,
            market_session,
            sentiment_fetcher,
        )
        from engine.data.critical_fallback_resolver import resolve_critical_fallbacks
        from engine.data.snapshot_writer import (
            build_snapshot_payload,
            enforce_critical_quality,
            upsert_payload,
        )

        # DN2026_0138: 미국 정규장 세션 가드. shadow 는 판정만 기록하고 값은 기존 방식 그대로다.
        _session_mode = market_session.guard_mode()
        _session_enforce = _session_mode == "enforce"
        logger_inst.info(
            "STEP_2",
            f"[MarketSession] v{market_session.VERSION} mode={_session_mode}",
        )

        source_status: dict = {}
        fred = fred_fetcher.fetch_all(episode_date, source_status=source_status)
        market = market_fetcher.fetch_all(
            episode_date, source_status=source_status, completed_only=_session_enforce,
        )
        if _session_enforce:
            _alignment = market_fetcher.align_equity_sessions(market, source_status)
            logger_inst.info(
                "STEP_2",
                f"[MarketSession] equity alignment aligned={_alignment.get('aligned')} "
                f"expected={_alignment.get('target_session')} "
                f"refetches={_alignment.get('refetches')} "
                f"mismatched={','.join(_alignment.get('mismatched', [])) or 'none'}",
            )

        # 실시간 매크로 오버라이드: FRED 발표 지연(1~수영업일) 보정.
        # yfinance 값이 있으면 우선, 실패 시 FRED 값 유지 (fallback 체인 유지).
        try:
            _override_status: dict = {}
            _macro_overrides = market_fetcher.fetch_macro_overrides(
                source_status=_override_status,
                vix_session=market_fetcher.matched_equity_session(source_status),
                fill_blank=_session_enforce,
            )
        except Exception as _ov_exc:
            _macro_overrides = {}
            logger_inst.warning("STEP_2", f"[MacroOverride] 수집 실패 — FRED 값 유지: {_ov_exc}")
        for _col, _val in _macro_overrides.items():
            if _val is None:
                continue
            _old = fred.get(_col)
            fred[_col] = _val
            source_status[_col] = _override_status[_col]
            if _old is not None and abs(float(_old) - _val) > 1e-9:
                logger_inst.info(
                    "STEP_2",
                    f"[MacroOverride] {_col}: FRED {float(_old):.4f} → yfinance {_val:.4f}",
                )

        if _session_enforce:
            # VIX 는 주식 지수와 같은 세션일 때만 쓴다. yfinance 가 그 세션을 못 주면
            # 지연 발표되는 FRED 값이 남는데, 세션이 다르면 결측으로 돌려 게이트에서 멈춘다.
            _equity_session = market_fetcher.matched_equity_session(source_status)
            _vix_session = market_session.session_of(source_status.get("vix"), completed=False)
            if _equity_session is not None and _vix_session != _equity_session:
                logger_inst.warning(
                    "STEP_2",
                    f"[MarketSession] vix 세션 불일치 — 결측 처리 "
                    f"(기준 {_equity_session}, 보유 {_vix_session})",
                )
                fred["vix"] = None
                source_status["vix"] = {
                    **(source_status.get("vix") or {}), "status": "session_mismatch",
                    "value": None, "required_session_date": _equity_session,
                }

        fg = feargreed_fetcher.fetch_all(episode_date, source_status=source_status)
        crypto = crypto_fetcher.fetch_all(episode_date)
        sentiment = sentiment_fetcher.fetch_all(episode_date)

        extended_data: dict = {}
        if os.environ.get("MARKET_DATA_EXTENDED_ENABLED", "false").lower() == "true":
            try:
                from engine.data import sector_fetcher

                extended_data.update(
                    sector_fetcher.fetch_all(
                        episode_date,
                        spy_change=market.get("spy_change"),
                    )
                )
                logger_inst.info(
                    "STEP_2",
                    "[MarketDataExtended] sector_heatmap 수집 완료 "
                    f"coverage={extended_data.get('sector_heatmap', {}).get('coverage', 0):.0%}",
                )
            except Exception as _ext_exc:
                logger_inst.warning(
                    "STEP_2",
                    f"[MarketDataExtended] 확장 데이터 수집 실패 (파이프라인 계속): {_ext_exc}",
                )

        snapshot_payload = build_snapshot_payload(
            fred,
            market,
            fg,
            crypto,
            sentiment,
            extended_data or None,
        )

        resolved_payload, data_quality = resolve_critical_fallbacks(
            snapshot_date=episode_date,
            payload=snapshot_payload,
            source_status=source_status,
            no_fallback_fields=(
                market_session.NO_STALE_FALLBACK_FIELDS if _session_enforce else frozenset()
            ),
        )
        data_quality["market_session"] = market_session.evaluate(
            source_status,
            mode=_session_mode,
            previous_session=_previous_market_session(episode_date, logger_inst),
        )
        _ms = data_quality["market_session"]
        logger_inst.info(
            "STEP_2",
            f"[MarketSession] session={_ms['effective_session_date']} "
            f"completed={_ms['completed_session_date']} "
            f"expected={_ms['expected_session_date']} "
            f"dropped_in_progress={_ms['in_progress_bar_dropped']} "
            f"match={_ms['equity_session_match']} repeat={_ms['repeat_of_previous']} "
            f"would_block={_ms['would_block']} would_skip={_ms['would_skip']} "
            f"filled={','.join(sorted(k for k, v in source_status.items() if v.get('close_source') or v.get('previous_close_source'))) or 'none'}",
        )
        resolved_payload["data_quality"] = data_quality

        if os.environ.get("CRITICAL_DATA_GATE_ENABLED", "true").lower() == "true":
            quality = enforce_critical_quality(
                resolved_payload,
                context=f"STEP_2 date={episode_date} "
                        f"expected_session={_ms['expected_session_date']}",
            )
            logger_inst.info(
                "STEP_2",
                "[CriticalDataGate] 통과 "
                f"missing={len(quality['missing'])} "
                f"optional={len(quality['optional_missing'])} "
                f"fallback={len(data_quality.get('fallbacks', []))} "
                f"status={data_quality.get('status')}",
            )
        else:
            data_quality["critical_gate_override"] = True
            data_quality["override_reason"] = "env CRITICAL_DATA_GATE_ENABLED=false"
            data_quality["missing_at_override"] = data_quality.get("missing_after", [])
            resolved_payload["data_quality"] = data_quality
            logger_inst.warning("STEP_2", "[CriticalDataGate] 비활성화 — 운영 override 적용")

        upsert_payload(episode_date, resolved_payload)

        logger_inst.step_done("STEP_2", ts, "daily_snapshots upsert 완료")
    except Exception as exc:
        logger_inst.step_fail("STEP_2", ts, exc)
        raise


def _compute_signal_and_risk(
    delta: dict, curr_row: dict, logger_inst
) -> tuple[dict | None, dict | None]:
    """SIGNAL_PACK_V1 / RISK_SCORE_V3 옵션 계산. 비활성/실패 시 (None, None).

    step_analysis에서 추출(2026-06-30). 동작 보존: 원본 인라인 로직과 동일.
    """
    signal_pack: dict | None = None
    risk_trace_v3: dict | None = None
    if os.environ.get("SIGNAL_PACK_V1_ENABLED", "false").lower() == "true":
        try:
            from engine.analysis.signal_pack_builder import build_signal_pack

            signal_pack = build_signal_pack(delta, curr_row)
            logger_inst.info(
                "STEP_3",
                "[SignalPack] 생성 완료 "
                f"signals={len(signal_pack.get('signals', []))} "
                f"confidence={signal_pack.get('data_confidence', 0):.2f}",
            )
        except Exception as _sig_exc:
            logger_inst.warning(
                "STEP_3",
                f"[SignalPack] 생성 실패 (파이프라인 계속): {_sig_exc}",
            )
            signal_pack = None

    if (
        signal_pack is not None
        and os.environ.get("RISK_SCORE_V3_ENABLED", "false").lower() == "true"
    ):
        try:
            from engine.analysis.risk_score_engine import compute as compute_risk_score

            risk_trace_v3 = compute_risk_score(signal_pack)
            logger_inst.info(
                "STEP_3",
                "[RiskScoreV3] "
                f"risk={risk_trace_v3.get('risk_level')} "
                f"score={risk_trace_v3.get('risk_score', 0):.2f} "
                f"dominant={risk_trace_v3.get('dominant_domain')}",
            )
        except Exception as _risk_exc:
            logger_inst.warning(
                "STEP_3",
                f"[RiskScoreV3] 계산 실패 (legacy risk 유지): {_risk_exc}",
            )
            risk_trace_v3 = None
    return signal_pack, risk_trace_v3


def _load_arc_context(logger_inst) -> tuple[dict | None, dict]:
    """ARC_STATE_V3 활성 시 arc_state/arc_context 로드, 비활성 시 기본 arc_context.

    step_analysis에서 추출(2026-06-30). 동작 보존.
    """
    if os.environ.get("ARC_STATE_V3_ENABLED", "false").lower() == "true":
        from engine.arc.arc_state_engine import build_arc_context as _build_arc_ctx
        from engine.arc.arc_state_engine import load_arc_state

        arc_state_loaded = load_arc_state()
        arc_context = _build_arc_ctx(arc_state_loaded)
        logger.info(
            "[Step 3-ARC_V3] arc_context 로드 (tension=%d arc_day=%d sig=%d crowd=%d)",
            arc_context["tension"],
            arc_context["days_since_last"],
            arc_context["villain_signature"],
            arc_context["crowd_momentum"],
        )
        return arc_state_loaded, arc_context
    return None, {"tension": 40, "days_since_last": 0, "yesterday_type": "NORMAL"}


def _resolve_base_power(canon: dict, hero_id: str, villain_id: str) -> tuple[int, int]:
    """Notion battle_constants 우선, 실패/누락 시 characters.yaml base_power fallback.

    step_analysis에서 추출(2026-06-30). 동작 보존.
    """
    try:
        from engine.common.notion_loader import load_battle_constants

        _bp_tbl = load_battle_constants().get("CHARACTER_BASE_POWER", {})
        hero_base = _bp_tbl.get(hero_id, canon["heroes"].get(hero_id, {}).get("base_power", 75))
        villain_base = _bp_tbl.get(
            villain_id, canon["villains"].get(villain_id, {}).get("base_power", 72)
        )
    except Exception:
        hero_base = canon["heroes"].get(hero_id, {}).get("base_power", 75)
        villain_base = canon["villains"].get(villain_id, {}).get("base_power", 72)
    return hero_base, villain_base


def _build_sector_rank(
    signal_pack: dict | None,
) -> tuple[list[dict] | None, list[str] | None, list[str] | None]:
    """signal_pack의 sector 도메인에서 sector_rank / watch / caution 산출.

    step_analysis에서 추출(2026-06-30). 동작 보존: 데이터 없으면 (None, None, None).
    """
    if signal_pack is None:
        return None, None, None
    _sector_signals = signal_pack.get("by_domain", {}).get("sector", [])
    _ranked_sectors = sorted(
        [s for s in _sector_signals if s.get("change_pct") is not None],
        key=lambda s: float(s.get("change_pct") or 0),
        reverse=True,
    )
    if not _ranked_sectors:
        return None, None, None
    sector_rank = [
        {
            "symbol": s.get("symbol"),
            "name": s.get("name"),
            "change_pct": s.get("change_pct"),
            "relative_pct": s.get("relative_pct"),
            "state": s.get("state"),
        }
        for s in _ranked_sectors
    ]
    watch_areas = [str(s.get("name") or s.get("symbol")) for s in _ranked_sectors[:3]]
    caution_areas = [
        str(s.get("name") or s.get("symbol")) for s in list(reversed(_ranked_sectors[-3:]))
    ]
    return sector_rank, watch_areas, caution_areas


def _resolve_guest_block(
    episode_date: str,
    curr_row: dict,
    character_selection_trace: dict,
    logger_inst,
) -> tuple[str, dict, list]:
    """STEP 3-Story: 게스트 캐릭터 판단. 실패 시 ('', {}, []).

    step_analysis에서 추출(2026-06-30). 동작 보존(try/except 격리).
    """
    try:
        from engine.character.character_engine import resolve_guest_characters
        from engine.character.prompt_builder import build_guest_character_prompt
        from engine.character.story_state_manager import load_story_state

        story_state = load_story_state(episode_date)
        guest_characters = resolve_guest_characters(curr_row, story_state)
        guest_prompt = build_guest_character_prompt(curr_row, story_state, guest_characters)
        # sl 사용 → run.log NDJSON 기록 보장 (logger.info는 StepLogger 미기록)
        if os.environ.get(
            "NEUTRAL_GUEST_SCORING_ENABLED", "false"
        ).lower() == "true" and character_selection_trace.get("neutral_guests"):
            guest_characters = [
                (g["char_id"], g["role"])
                for g in character_selection_trace.get("neutral_guests", [])
                if g.get("appear")
            ]
            guest_prompt = build_guest_character_prompt(curr_row, story_state, guest_characters)
        _guest_names = [f"{c}({r})" for c, r in guest_characters] or ["없음"]
        logger_inst.info(
            "STEP_3",
            f"[Step 3-Story] 게스트 {len(guest_characters)}명: {_guest_names}",
        )
        return guest_prompt, story_state, guest_characters
    except Exception as _exc:
        logger_inst.warning(
            "STEP_3",
            f"[Step 3-Story] 실패 (파이프라인 계속): {_exc}",
        )
        return "", {}, []


def _load_reusable_analysis(episode_date: str) -> dict | None:
    from engine.common.supabase_client import icg_table
    from engine.narrative.episode_decision import validate_saved_decision
    from engine.persist.asset_writer import load_analysis_ctx

    ctx = load_analysis_ctx(episode_date)
    if ctx and "episode_decision" in ctx and ctx["episode_decision"] is not None:
        validate_saved_decision(ctx)
        return ctx
    rows = icg_table("episode_assets").select("id").eq(
        "episode_date", episode_date).limit(1).execute().data
    if rows:
        if not ctx:
            raise ValueError("Existing episode has no analysis context; refusing reanalysis")
        return ctx  # Legacy generated episodes retain their original decision.
    return None


def step_analysis(episode_date: str, logger_inst) -> dict:
    """STEP 3: 분석 + Battle → icg.daily_analysis. context dict 반환.

    v2.0 (SCENARIO_V2_ENABLED=true):
        3-1. 기존 1:1 캐릭터 선정 (기반값)
        3-2. risk_level 산출 (delta 기반 자체 계산)
        3-3. scenario 결정 (ONE_VS_ONE / NO_BATTLE / ALLIANCE)
        3-4. 캐릭터 재선정 (scenario별 분기)
        3-5. battle 계산 (scenario별 분기)
        3-6/7. outcome + ending_tone 결정
        3-8. ctx에 v2.0 필드 주입 + daily_analysis 별도 업데이트
    """
    existing = _load_reusable_analysis(episode_date)
    if existing is not None:
        logger_inst.info("STEP_3", "Stored analysis reused; no episode reclassification")
        return existing
    ts = logger_inst.step_start("STEP_3", "분석/Battle 계산")
    try:
        import yaml

        from engine.analysis.analysis_writer import upsert as analysis_upsert
        from engine.analysis.delta_engine import compute
        from engine.analysis.event_classifier import classify, get_market_context_for_battle
        from engine.analysis.reader import get_latest
        from engine.narrative.battle_calc import (
            battle,
            select_characters_for_event,
        )

        rows = get_latest(2)
        if not rows:
            raise RuntimeError("daily_snapshots에 데이터 없음 — STEP 2 먼저 실행")

        curr_row = rows[0]
        prev_row = rows[1] if len(rows) > 1 else None

        delta = compute(curr_row, prev_row)

        signal_pack, risk_trace_v3 = _compute_signal_and_risk(delta, curr_row, logger_inst)

        # -- ARC_STATE_V3: arc_context 동적 로드 (2026-05-02) ----------------
        _arc_state_loaded, arc_context = _load_arc_context(logger_inst)

        event_type = classify(delta, arc_context)

        # ── STEP 3-1: 기존 1:1 캐릭터 선정 (기반값, v2.0 분기 전) ─────────────
        hero_id_base, villain_id_base = select_characters_for_event(event_type, delta)

        # ── SCENARIO_V2 Feature Flag 확인 ─────────────────────────────────────
        _scenario_v2 = os.environ.get("SCENARIO_V2_ENABLED", "false").lower() == "true"

        # v2.0 작업 변수 초기값 (flag OFF 시 기존 로직 그대로)
        risk_level_v2 = "MEDIUM"
        scenario_type_v2 = "ONE_VS_ONE"
        ending_tone_v2 = "TENSE"
        heroes_v2: list[str] = [hero_id_base]
        villain_ids_v2: list[str] = [villain_id_base]
        character_selection_trace: dict = {}
        hero_id = hero_id_base
        villain_id = villain_id_base
        # ARC_STATE_V3 + EPISODE_TYPE_V3 초기값 (2026-05-02)
        _episode_type_v3: str | None = None
        _form_bonus_v3: int = 0

        if _scenario_v2:
            # ── STEP 3-2: risk_level 산출 (delta 기반 자체 계산) ──────────────
            from engine.narrative.scenario_selector import compute_risk_level_from_delta

            risk_level_v2 = (
                str(risk_trace_v3.get("risk_level"))
                if risk_trace_v3 is not None and risk_trace_v3.get("risk_level")
                else compute_risk_level_from_delta(delta)
            )
            logger.info("[Step 3-2] risk_level=%s", risk_level_v2)

            # ── STEP 3-3: scenario 결정 ────────────────────────────────────────
            from engine.narrative.scenario_selector import select_scenario

            scenario_type_v2 = select_scenario(risk_level_v2, event_type)
            logger.info("[Step 3-3] scenario=%s", scenario_type_v2)

            # Published history is newest first. Resolve diversity after v3.
            recent_scenarios = _load_recent_scenarios(episode_date, limit=7)
            episode_decision = None

            # -- STEP 3-3c: EPISODE_TYPE_V3 결정 (2026-05-02) ----------------
            _ep_v3 = os.environ.get("EPISODE_TYPE_V3_ENABLED", "false").lower() == "true"
            # ARC_STATE_V3 데이터 없으면 episode_type_engine 스킵 (arc_day=0 오판정 방지)
            if _ep_v3 and _arc_state_loaded is not None:
                try:
                    from engine.narrative.episode_type_engine import (
                        determine_episode_type as _det_ep_type,
                    )

                    _prev_villain = (_arc_state_loaded or {}).get("active_villain", "")
                    _villain_changed = _prev_villain != "" and _prev_villain != villain_id_base
                    _recent_outcomes = _load_recent_outcomes(episode_date, limit=3)
                    _ep_result = _det_ep_type(
                        arc_state=_arc_state_loaded or {},
                        delta=delta,
                        risk_level=risk_level_v2,
                        recent_outcomes=_recent_outcomes,
                        villain_changed=_villain_changed,
                    )
                    _episode_type_v3 = _ep_result.episode_type
                    _form_bonus_v3 = _ep_result.form_bonus
                    from engine.narrative.episode_decision import resolve_episode_decision
                    from engine.narrative.path_readiness import combat_path_ready

                    episode_decision = resolve_episode_decision(
                        _ep_result, risk_level=risk_level_v2, event_type=event_type,
                        recent_scenarios=recent_scenarios,
                        has_market_evidence=prev_row is not None,
                        combat_path_ready=lambda: combat_path_ready(episode_date),
                    )
                    _episode_type_v3 = episode_decision["episode_type"]
                    _form_bonus_v3 = episode_decision["form_bonus"]
                    scenario_type_v2 = episode_decision["scenario_type"]
                    logger.info("[FinalEpisodeDecision] %s", episode_decision)
                    logger.info(
                        "[Step 3-3c] episode_type_v3=%s scenario=%s form_bonus=%d",
                        _episode_type_v3,
                        scenario_type_v2,
                        _form_bonus_v3,
                    )
                except Exception as _ep_exc:
                    logger.error("[Step 3-3c] final episode decision failed: %s", _ep_exc)
                    raise

            if episode_decision is None:
                from engine.narrative.storyline_guard import choose_scenario_with_diversity
                _base_scenario = scenario_type_v2
                scenario_type_v2, diversity_reason = choose_scenario_with_diversity(
                    base_scenario=scenario_type_v2, risk_level=risk_level_v2,
                    event_type=event_type, recent_scenarios=recent_scenarios,
                    max_same_streak=2)
                if _base_scenario == "NO_BATTLE" and scenario_type_v2 == "ONE_VS_ONE":
                    from engine.narrative.path_readiness import combat_path_ready

                    _ready, _evidence = combat_path_ready(episode_date)
                    if not _ready:
                        scenario_type_v2 = _base_scenario
                        diversity_reason = f"dormant_path_unverified:{_evidence}"
                logger.info("[LegacyScenarioDiversity] %s", diversity_reason)

            # -- STEP 3-4: 캐릭터 재선정 (scenario별 분기) --------------------
            if scenario_type_v2 == "NO_BATTLE":
                from engine.narrative.character_selector import select_for_no_battle

                _serial_p0 = (
                    os.environ.get("SERIAL_NARRATIVE_P0_ENABLED", "false").lower() == "true"
                )
                _cast_history = None
                if _serial_p0:
                    from engine.narrative.continuity import load_continuity_window

                    _cast_history = load_continuity_window(episode_date, limit=10).get(
                        "cast_history"
                    )
                if _cast_history:
                    hero_id, _no_villain, _cast_trace = select_for_no_battle(
                        delta, cast_history=_cast_history, return_trace=True
                    )
                    character_selection_trace = {
                        "version": "serial-casting-p0",
                        **_cast_trace,
                    }
                else:
                    hero_id, _no_villain = select_for_no_battle(delta)
                villain_id = villain_id_base  # analysis_upsert용 유지 (None 방어)
                heroes_v2 = [hero_id]
                villain_ids_v2 = []
                logger.info("[Step 3-4] NO_BATTLE hero=%s", hero_id)

            elif scenario_type_v2 == "ALLIANCE":
                from engine.narrative.character_selector import select_for_alliance

                heroes_v2, villain_id = select_for_alliance(event_type, delta, villain_id_base)
                villain_ids_v2 = [villain_id]
                hero_id = heroes_v2[0]
                logger.info("[Step 3-4] ALLIANCE heroes=%s villain=%s", heroes_v2, villain_id)

            else:
                # ONE_VS_ONE — 기존 캐릭터 그대로
                hero_id = hero_id_base
                villain_id = villain_id_base
                villain_ids_v2 = [villain_id]
                heroes_v2 = [hero_id]

            # -- STEP 3-4b: Character Appearance v2 점수 기반 재선정 ----------
            if os.environ.get("CHARACTER_APPEARANCE_V2_ENABLED", "false").lower() == "true":
                try:
                    from engine.narrative.character_appearance_engine import (
                        resolve_character_selection,
                    )

                    _selection = resolve_character_selection(
                        delta=delta,
                        event_type=event_type,
                        scenario_type=scenario_type_v2,
                        risk_level=risk_level_v2,
                        base_hero_id=hero_id_base,
                        base_villain_id=villain_id_base,
                        arc_context=arc_context,
                        curr_row=curr_row,
                        recent_outcomes=_load_recent_outcomes(episode_date, limit=3),
                    )
                    character_selection_trace = _selection.to_dict()
                    hero_id = _selection.primary_hero
                    heroes_v2 = _selection.heroes
                    if scenario_type_v2 == "NO_BATTLE":
                        # legacy persistence compatibility: battle_json still carries a villain_id,
                        # while character_selection.primary_villain explicitly records None.
                        villain_id = villain_id_base
                        villain_ids_v2 = []
                    else:
                        villain_id = _selection.primary_villain or villain_id_base
                        villain_ids_v2 = _selection.villains or [villain_id]
                    logger.info(
                        "[Step 3-4b] character_appearance_v2 hero=%s heroes=%s villain=%s reason=%s",
                        hero_id,
                        heroes_v2,
                        villain_id,
                        _selection.selection_reason,
                    )
                except Exception as _sel_exc:
                    logger.warning(
                        "[Step 3-4b] character_appearance_v2 실패 (기존 선택 유지): %s",
                        _sel_exc,
                    )

        # ── characters.yaml base_power 로드 (공통) ─────────────────────────────
        canon = yaml.safe_load(Path("config/characters.yaml").read_text(encoding="utf-8"))
        hero_base, villain_base = _resolve_base_power(canon, hero_id, villain_id)

        market_ctx = get_market_context_for_battle(delta, curr_row)
        if signal_pack is not None and signal_pack.get("data_confidence") is not None:
            market_ctx["data_confidence"] = signal_pack.get("data_confidence")
        if risk_trace_v3 is not None and risk_trace_v3.get("data_confidence") is not None:
            market_ctx["data_confidence"] = risk_trace_v3.get("data_confidence")

        # ── STEP 3-5: battle 계산 (scenario별 분기) ───────────────────────────
        if _scenario_v2 and scenario_type_v2 == "NO_BATTLE":
            # 전투 없음 — 더미 BattleResult 생성 (analysis_upsert 시그니처 유지)
            from engine.narrative.battle_calc import BattleResult

            battle_result = BattleResult(
                hero_id=hero_id,
                villain_id=villain_id,  # 기존 villain_id_base 유지
                hero_power=0,
                villain_power=0,
                balance=0,
                outcome="OBSERVATION",
                hero_power_breakdown={},
                villain_power_breakdown={},
            )
            logger.info("[Step 3-5] NO_BATTLE → OBSERVATION (전투 스킵)")

        elif _scenario_v2 and scenario_type_v2 == "ALLIANCE":
            from engine.narrative.battle_calc import battle_alliance, battle_multi_villain

            # 각 히어로 base_power 수집
            hero_bases: list[int] = []
            for h_id in heroes_v2:
                try:
                    from engine.common.notion_loader import load_battle_constants as _lbc

                    _bp = _lbc().get("CHARACTER_BASE_POWER", {})
                    hero_bases.append(
                        _bp.get(h_id, canon["heroes"].get(h_id, {}).get("base_power", 75))
                    )
                except Exception:
                    hero_bases.append(canon["heroes"].get(h_id, {}).get("base_power", 75))

            if len(villain_ids_v2) > 1:
                villain_bases = [
                    canon["villains"].get(v_id, {}).get("base_power", 72) for v_id in villain_ids_v2
                ]
                battle_result = battle_multi_villain(
                    hero_ids=heroes_v2,
                    hero_bases=hero_bases,
                    villain_ids=villain_ids_v2,
                    villain_bases=villain_bases,
                    market_context=market_ctx,
                    arc_context=arc_context,
                )
            else:
                battle_result = battle_alliance(
                    hero_ids=heroes_v2,
                    hero_bases=hero_bases,
                    villain_id=villain_id,
                    villain_base=villain_base,
                    market_context=market_ctx,
                    arc_context=arc_context,
                )
            logger.info(
                "[Step 3-5] ALLIANCE balance=%d outcome=%s",
                battle_result.balance,
                battle_result.outcome,
            )

        else:
            # ONE_VS_ONE — 기존 로직 그대로
            # ARC_STATE_V3: form_bonus를 arc_context에 주입 (battle_calc T3 연동 준비)
            if _form_bonus_v3:
                arc_context = {**arc_context, "form_bonus": _form_bonus_v3}
            battle_result = battle(
                hero_id=hero_id,
                hero_base=hero_base,
                villain_id=villain_id,
                villain_base=villain_base,
                market_context=market_ctx,
                arc_context=arc_context,
                form_bonus=(
                    _form_bonus_v3
                    if os.environ.get("FORM_BONUS_PIPELINE_ENABLED", "false").lower() == "true"
                    else 0
                ),
            )

        # ── STEP 3-5b: Phase 2.3 Battle Modifier 파이프라인 연결 ─────────────
        if (
            os.environ.get("BATTLE_V23_PIPELINE_ENABLED", "false").lower() == "true"
            and scenario_type_v2 != "NO_BATTLE"
        ):
            try:
                from engine.narrative.battle_calc import apply_v23_modifiers

                _episode_for_modifier = _episode_type_v3 or event_type
                before_balance = battle_result.balance
                battle_result = apply_v23_modifiers(
                    battle_result,
                    {**arc_context, "data_confidence": market_ctx.get("data_confidence")},
                    _episode_for_modifier,
                )
                logger.info(
                    "[Step 3-5b] battle_v23 modifiers episode=%s balance=%d→%d outcome=%s",
                    _episode_for_modifier,
                    before_balance,
                    battle_result.balance,
                    battle_result.outcome,
                )
            except Exception as _mod_exc:
                logger.warning("[Step 3-5b] battle_v23 modifier 실패 (원본 유지): %s", _mod_exc)

        # ── STEP 3-6/7: outcome + ending_tone 결정 ────────────────────────────
        if _scenario_v2:
            from engine.narrative.scenario_selector import select_ending_tone

            ending_tone_v2 = select_ending_tone(
                scenario=scenario_type_v2,
                outcome=battle_result.outcome,
                risk_level=risk_level_v2,
            )
            logger.info(
                "[Step 3-6/7] outcome=%s ending_tone=%s",
                battle_result.outcome,
                ending_tone_v2,
            )

        # ── analysis_upsert (기존 시그니처 유지 + v3 관측성 옵션) ─────────────
        _sector_rank, _watch_areas, _caution_areas = _build_sector_rank(signal_pack)

        analysis_upsert(
            episode_date,
            event_type,
            battle_result.to_dict(),
            delta,
            arc_context,
            formula_trace=risk_trace_v3,
            risk_drivers=(risk_trace_v3 or {}).get("risk_drivers") if risk_trace_v3 else None,
            sector_rank=_sector_rank,
            watch_areas=_watch_areas,
            caution_areas=_caution_areas,
        )

        # ── STEP 3-Story: 게스트 캐릭터 판단 (2026-04-22 보정) ─────────────────
        # SCENARIO_V2_ENABLED=true 일 때만 실행. engine.character.* 엔진 활성화.
        # 실패해도 파이프라인은 계속 (try/except로 격리).
        _guest_prompt: str = ""
        _story_state: dict = {}
        _guest_characters: list = []
        if _scenario_v2:
            _guest_prompt, _story_state, _guest_characters = _resolve_guest_block(
                episode_date, curr_row, character_selection_trace, logger_inst
            )

        # ── STEP 3-8: v2.0 필드 daily_analysis 별도 업데이트 ─────────────────
        if _scenario_v2:
            try:
                from engine.common.supabase_client import icg_table

                _da_payload: dict = {
                    "scenario_type": scenario_type_v2,
                    "ending_tone": ending_tone_v2,
                }
                if _episode_type_v3:
                    _da_payload["episode_type_v3"] = _episode_type_v3
                icg_table("daily_analysis").update(_da_payload).eq(
                    "analysis_date", episode_date
                ).execute()
                logger.info(
                    "[Step 3-8] daily_analysis v2.0 업데이트 완료 (scenario=%s tone=%s)",
                    scenario_type_v2,
                    ending_tone_v2,
                )
            except Exception as _exc:
                logger.warning("[Step 3-8] v2.0 필드 DB 업데이트 실패 (진행): %s", _exc)

        if (
            not character_selection_trace
            and os.environ.get("CHARACTER_RULE_TRACE_ENABLED", "true").lower() == "true"
        ):
            character_selection_trace = {
                "version": "legacy-trace",
                "scenario_type": scenario_type_v2,
                "event_type": event_type,
                "risk_level": risk_level_v2,
                "primary_hero": hero_id,
                "support_heroes": [h for h in heroes_v2 if h != hero_id],
                "heroes": heroes_v2,
                "primary_villain": None if scenario_type_v2 == "NO_BATTLE" else villain_id,
                "support_villains": [v for v in villain_ids_v2 if v != villain_id],
                "villains": villain_ids_v2,
                "villain_roles": (
                    {}
                    if scenario_type_v2 == "NO_BATTLE"
                    else {
                        **({villain_id: "PRIMARY_THREAT"} if villain_id else {}),
                        **{v: "SECONDARY_THREAT" for v in villain_ids_v2 if v != villain_id},
                    }
                ),
                "neutral_guests": [
                    {"char_id": c, "role": r, "faction": "NEUTRAL", "appear": True}
                    for c, r in _guest_characters
                ],
                "selection_reason": (
                    "legacy selector trace; enable CHARACTER_APPEARANCE_V2_ENABLED "
                    "for scored candidate breakdown"
                ),
            }

        # ── ctx 조립 ────────────────────────────────────────────────────────────
        ctx = {
            "event_type": event_type,
            "delta": delta,
            "battle_result": battle_result.to_dict(),
            "hero_id": hero_id,
            "villain_id": villain_id,
            "villain_ids": villain_ids_v2,
            "arc_context": arc_context,
            # v2.0 신규 필드 (SCENARIO_V2_ENABLED=false 시 기본값 유지)
            "scenario_type": scenario_type_v2,
            "risk_level": risk_level_v2,
            "ending_tone": ending_tone_v2,
            "heroes": heroes_v2,
            # Step 3-Story 신규 필드 (2026-04-22 보정)
            "guest_character_prompt": _guest_prompt,
            "_story_state": _story_state,
            "_guest_characters": _guest_characters,
            # ARC_STATE_V3 신규 필드 (2026-05-02)
            "_arc_state": _arc_state_loaded,
            "_snapshot_row": curr_row,
            # EPISODE_TYPE_V3 신규 필드 (2026-05-02)
            "episode_type_v3": _episode_type_v3,
            "form_bonus": _form_bonus_v3,
            "episode_decision": episode_decision if _scenario_v2 else None,
            "character_selection": character_selection_trace,
            "signal_pack": signal_pack,
            "risk_trace_v3": risk_trace_v3,
        }

        ctx["feature_flags_snapshot"] = _feature_flag_snapshot()

        if os.environ.get("CHARACTER_CANON_PROMPT_V2_ENABLED", "false").lower() == "true":
            try:
                from engine.narrative.prompt_tpl import build_active_character_cards

                ctx["active_character_cards"] = build_active_character_cards(
                    canon=canon,
                    hero_ids=heroes_v2,
                    villain_id=(None if scenario_type_v2 == "NO_BATTLE" else villain_id),
                    villain_ids=villain_ids_v2,
                    neutral_guest_ids=[c for c, _ in _guest_characters][
                        : (1 if len(villain_ids_v2) > 1 else None)
                    ],
                )
            except Exception as _card_exc:
                logger.warning(
                    "[step_analysis] active character cards 생성 실패 (진행): %s", _card_exc
                )

        # ── Narrative Context Pilot: 데이터/스토리 고도화 컨텍스트 생성 ─────────
        if os.environ.get("NARRATIVE_CONTEXT_ENABLED", "false").lower() == "true":
            try:
                from engine.analysis.story_context_builder import (
                    build_narrative_context_pack,
                )
                from engine.narrative.continuity import (
                    detect_arc_pivot,
                    load_continuity_window,
                    load_previous_continuity,
                )

                _extended_context = (
                    os.environ.get("STORY_CONTEXT_EXTENDED_ENABLED", "false").lower() == "true"
                )
                _continuity_window = load_continuity_window(episode_date)
                ctx["continuity_window"] = _continuity_window
                _previous_episode = _continuity_window.get(
                    "primary_previous"
                ) or load_previous_continuity(episode_date)
                _arc_pivot = detect_arc_pivot(_previous_episode, arc_context)
                ctx["arc_pivot"] = _arc_pivot
                if _previous_episode:
                    ctx["previous_episode"] = _previous_episode
                    logger_inst.info(
                        "STEP_3",
                        "[Continuity] previous_episode=%s hook=%s"
                        % (
                            _previous_episode.get("source_episode_id"),
                            bool(_previous_episode.get("next_hook")),
                        ),
                    )
                _context_pack = build_narrative_context_pack(
                    delta=delta,
                    battle_result=battle_result.to_dict(),
                    event_type=event_type,
                    scenario_type=scenario_type_v2,
                    ending_tone=ending_tone_v2,
                    arc_context=arc_context,
                    previous_episode=_previous_episode,
                    news_items=(curr_row.get("news_items") if _extended_context else None),
                    economic_events=(curr_row.get("event_calendar") if _extended_context else None),
                    sector_heatmap=(curr_row.get("sector_heatmap") if _extended_context else None),
                )
                if _continuity_window.get("recent_threads"):
                    _context_pack["continuity_window"] = _continuity_window
                if os.environ.get("SERIAL_NARRATIVE_P0_ENABLED", "false").lower() == "true":
                    from engine.narrative.serial_contracts import (
                        build_villain_reader_card,
                        validate_canon_mirrors,
                    )

                    _mirror_errors = validate_canon_mirrors(canon)
                    if _mirror_errors:
                        logger_inst.warning(
                            "STEP_3",
                            "[SerialP0] canon mirror warnings: " + "; ".join(_mirror_errors),
                        )
                    _recent_villains = _continuity_window.get("recurring_villains") or []
                    _context_pack["villain_reader_card"] = build_villain_reader_card(
                        canon,
                        None if scenario_type_v2 == "NO_BATTLE" else villain_id,
                        recently_seen=villain_id in _recent_villains,
                    )
                    _context_pack["continuity_window"] = _continuity_window
                if _arc_pivot.get("pivot_required"):
                    _context_pack["arc_pivot"] = _arc_pivot
                    _context_pack.setdefault("continuity_directives", []).append(
                        _arc_pivot["instruction"]
                    )
                ctx["narrative_context_pack"] = _context_pack

                if os.environ.get("STORY_PLANNER_ENABLED", "false").lower() == "true":
                    from engine.narrative.story_planner import build_story_beat_plan

                    ctx["story_beat_plan"] = build_story_beat_plan(
                        narrative_context_pack=_context_pack,
                        hero_id=hero_id,
                        villain_id=villain_id,
                        battle_result=battle_result.to_dict(),
                        scenario_type=scenario_type_v2,
                        hero_ids=heroes_v2,
                        villain_ids=villain_ids_v2,
                        neutral_guest_ids=[c for c, _ in _guest_characters],
                    ).model_dump()
                logger_inst.info(
                    "STEP_3",
                    "[NarrativeContext] context_pack 생성 완료 "
                    f"evidence={len(_context_pack.get('top_evidence', []))} "
                    f"planner={'story_beat_plan' in ctx}",
                )
            except Exception as _ctx_exc:
                _record_context_error(
                    ctx,
                    "narrative_context_pack",
                    _ctx_exc,
                    strict=_env_flag_enabled("CONTINUITY_STRICT_ENABLED")
                    or _env_flag_enabled("NARRATIVE_CONTEXT_ENABLED")
                    or _env_flag_enabled("STORY_PLANNER_ENABLED"),
                )
                logger_inst.warning(
                    "STEP_3",
                    f"[NarrativeContext] 생성 실패 (파이프라인 계속): {_ctx_exc}",
                )

        # ── DN2026_0141: 스토리 방향 shadow 기록 (기존 결정은 바꾸지 않는다) ──────
        ctx["story_direction"] = _story_direction_shadow(ctx, logger_inst)

        # ── Hybrid 설계: ctx를 DB에 저장 (narrative/persist/image 독립 실행 대비) ──
        try:
            from engine.persist.asset_writer import save_analysis_ctx

            save_analysis_ctx(episode_date, event_type, ctx)
        except Exception as _exc:
            if ctx.get("episode_decision"):
                raise
            logger.warning("[step_analysis] ctx DB 저장 실패 (진행): %s", _exc)

        logger_inst.step_done(
            "STEP_3",
            ts,
            f"event={event_type} scenario={scenario_type_v2} "
            f"outcome={battle_result.outcome} tone={ending_tone_v2}",
        )
        return ctx
    except Exception as exc:
        logger_inst.step_fail("STEP_3", ts, exc)
        raise


def _save_failed_narrative(
    episode_date: str, episode_id: str, script_dict: dict | None, exc: BaseException,
    logger_inst, *, quality_attempt: int | None = None,
) -> None:
    """Persist the last generated script when STEP 4 fails (artifact only, no DB write).

    output/episodes/ is uploaded by run_market.yml with if: always(), so the failed
    script becomes inspectable evidence. Saving must never mask the original error.
    """
    if not script_dict:
        return
    try:
        import json

        ep_dir = Path("output") / "episodes" / episode_date
        ep_dir.mkdir(parents=True, exist_ok=True)
        path = ep_dir / f"{episode_id}_script_failed.json"
        from engine.common.logger import mask_secret

        payload = dict(script_dict)
        payload["_failure"] = {
            "error_type": type(exc).__name__,
            "error": mask_secret(str(exc)),
            # The saved script is the LAST SUCCESSFULLY GENERATED one (this quality-loop
            # attempt). If a later generate_episode call raised, the error belongs to that
            # later attempt, not to this script.
            "script_quality_attempt": quality_attempt,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                        encoding="utf-8")
        logger_inst.warning("STEP_4", f"[FailedScript] 실패 대본 저장: {path}")
    except Exception as save_exc:  # noqa: BLE001 — evidence only
        logger.warning("[step_narrative] 실패 대본 저장 실패 (무시): %s", save_exc)


def step_narrative(episode_date: str, episode_id: str, ctx: dict, logger_inst) -> dict:
    """STEP 4: Claude 스토리 생성 → EpisodeScript."""
    ts = logger_inst.step_start("STEP_4", "Claude 내러티브 생성")
    # 2026-10-05: 품질 게이트 실패 시에도 마지막 생성 대본을 남겨 원인 분석이 가능하게 한다.
    last_generated: dict = {}
    try:
        from engine.narrative.claude_client import generate_episode

        ctx = _ensure_narrative_quality_inputs(ctx)

        # ── Gate precedence: production(사실성) > continuity(연속성) ──────────
        # 이전 회차 hook/beat plan이 evidence 미지원 알고리즘 인과 문구를 담고
        # 있으면 프롬프트·연속성 스코어러·재시도 피드백에 도달하기 전에 중립화.
        # (2026-08-29: strict continuity가 금지 문구 인용을 강제하여 strict
        # production과 데드락 → 3회 소진 후 파이프라인 실패 재발 방지)
        from engine.narrative.production_quality import sanitize_continuity_context

        _s_pack, _s_plan, _sanitize_changes = sanitize_continuity_context(
            ctx.get("narrative_context_pack"), ctx.get("story_beat_plan")
        )
        if _sanitize_changes:
            ctx["narrative_context_pack"] = _s_pack
            ctx["story_beat_plan"] = _s_plan
            logger_inst.warning(
                "STEP_4",
                "[ContinuitySanitizer] evidence 미지원 알고리즘 인과 문구 중립화: %s"
                % ",".join(_sanitize_changes),
            )

        quality = _validate_narrative_quality_inputs(ctx)
        logger_inst.info(
            "STEP_4",
            "[QualityGate] narrative_context=%s evidence=%d story_planner=%s beats=%d"
            % (
                quality["narrative_enabled"],
                quality["evidence_count"],
                quality["planner_enabled"],
                quality["beat_count"],
            ),
        )

        from engine.narrative.story_quality import (
            build_continuity_quality_payload,
            build_continuity_retry_feedback,
            validate_story_continuity,
            validate_story_grounding,
        )

        strict_continuity = _env_flag_enabled("CONTINUITY_STRICT_ENABLED")
        # Continuity strict is the production rollout's fail-closed umbrella.
        # The 2026-08-28 run had continuity strict enabled but omitted the new
        # serial flag from workflow env, so five production violations were
        # logged and then persisted.  Never downgrade them to warnings in a
        # strict continuity run.
        strict_production = _production_quality_strict_enabled(continuity_strict=strict_continuity)
        # Serial fields are a separate rollout contract. Continuity strict keeps
        # factual/action quality fail-closed, but must not silently enable P0.
        serial_required = _env_flag_enabled("SERIAL_NARRATIVE_P0_ENABLED")
        max_quality_attempts = _quality_attempt_limit(
            continuity_strict=strict_continuity,
            production_strict=strict_production,
        )
        from engine.narrative.production_quality import (
            build_required_cast_instruction,
            build_serial_contract_instruction,
            collect_required_cast,
        )

        serial_base_instruction: str | None = (
            build_serial_contract_instruction() if serial_required else None
        )
        # Cast 계약도 상시 주입: REQUIRED_CAST_MISSING 3연속×2일(9/3·9/4) 재발 방지.
        # 피드백만으로는 모델이 정확한 char_id/role 형식을 알 수 없었다.
        cast_base_instruction: str | None = build_required_cast_instruction(
            collect_required_cast(ctx.get("story_beat_plan"))
        )
        continuity_retry_feedback: str | None = (
            "\n\n".join(item for item in (serial_base_instruction, cast_base_instruction) if item)
            or None
        )
        script_dict: dict | None = None
        continuity_warnings: list[str] = []

        def _narrative_attempt_observer(level: str, message: str, meta: dict) -> None:
            log_fn = logger_inst.warning if level == "warning" else logger_inst.info
            log_fn("STEP_4", message, meta=meta)

        for continuity_attempt in range(1, max_quality_attempts + 1):
            script = generate_episode(
                date=episode_date,
                episode_id=episode_id,
                event_type=ctx["event_type"],
                delta=ctx["delta"],
                battle_result=ctx["battle_result"],
                hero_id=ctx["hero_id"],
                villain_id=ctx["villain_id"],
                arc_context=ctx["arc_context"],
                # v2.0 신규 파라미터 (기존 generate_episode가 **kwargs 수용 시 자동 전달)
                scenario_type=ctx.get("scenario_type", "ONE_VS_ONE"),
                ending_tone=ctx.get("ending_tone", "TENSE"),
                heroes=ctx.get("heroes", [ctx["hero_id"]]),
                # Step 3-Story 신규 파라미터 (2026-04-22 보정)
                guest_character_prompt=ctx.get("guest_character_prompt", ""),
                # Narrative Context Pilot (2026-06-01)
                narrative_context_pack=ctx.get("narrative_context_pack"),
                story_beat_plan=ctx.get("story_beat_plan"),
                active_character_cards=ctx.get("active_character_cards"),
                villain_ids=ctx.get("villain_ids"),
                continuity_retry_feedback=continuity_retry_feedback,
                episode_decision=ctx.get("episode_decision"),
                # P2(2026-10-05): 내부 재시도 실패·범위 보정을 run.log에 기록
                attempt_observer=_narrative_attempt_observer,
            )
            script_dict = script.model_dump()
            if os.environ.get('ICG_VISUAL_QUALITY_MODE', 'off') == 'enforce':
                from engine.image.scene_performance import normalize_drafts
                script_dict = normalize_drafts(script_dict)
            else:
                script_dict.pop('scene_performance', None)
            if ctx.get("episode_decision"):
                script_dict["_episode_decision"] = ctx["episode_decision"]
            last_generated["script"] = script_dict
            last_generated["quality_attempt"] = continuity_attempt

            # 2026-10-05 gate rebalance: 근거 없는 PROGRESSED는 실패 대신 OPEN으로
            # 결정론적 강등 + 감사 기록(_thread_downgrades). RESOLVED는 강등하지 않는다.
            from engine.narrative.thread_contracts import downgrade_unverified_progress

            for record in downgrade_unverified_progress(
                script_dict,
                (ctx.get("narrative_context_pack") or {}).get("previous_episode") or {},
            ):
                logger_inst.warning(
                    "STEP_4",
                    "[ThreadDowngrade] %s PROGRESSED→OPEN reasons=%s"
                    % (record["thread_id"], ",".join(record["reasons"])),
                    meta=record,
                )

            grounding_warnings = validate_story_grounding(
                script_dict,
                ctx.get("narrative_context_pack"),
                strict=_env_flag_enabled("NARRATIVE_CONTEXT_ENABLED"),
            )
            for warning in grounding_warnings:
                logger_inst.warning("STEP_4", f"[StoryGrounding] {warning}")

            script_dict["_continuity_quality"] = build_continuity_quality_payload(
                script_dict,
                ctx.get("narrative_context_pack"),
                ctx.get("story_beat_plan"),
                strict_enabled=strict_continuity,
            )
            continuity_warnings = validate_story_continuity(
                script_dict,
                ctx.get("narrative_context_pack"),
                ctx.get("story_beat_plan"),
                strict=False,
            )
            from engine.narrative.production_quality import validate_production_episode

            production_violations = validate_production_episode(
                script_dict,
                delta=ctx.get("delta"),
                context_pack=ctx.get("narrative_context_pack"),
                story_beat_plan=ctx.get("story_beat_plan"),
                scenario_type=str(ctx.get("scenario_type") or "ONE_VS_ONE"),
                serial_required=serial_required,
            )
            script_dict["_production_quality"] = {
                "version": "production-quality-3",
                "strict_enabled": strict_production,
                "status": "pass" if not production_violations else "fail",
                "violation_codes": [item.code for item in production_violations],
                "violations": [
                    {"code": item.code, "detail": item.detail} for item in production_violations
                ],
            }
            logger_inst.info(
                "STEP_4",
                "[StoryContinuity] previous=%s score=%.1f status=%s strict=%s attempt=%d/%d "
                "warnings=%d advisories=%s"
                % (
                    script_dict["_continuity_quality"].get("previous_source_episode_id"),
                    script_dict["_continuity_quality"].get("total_score", 0),
                    script_dict["_continuity_quality"].get("status"),
                    strict_continuity,
                    continuity_attempt,
                    max_quality_attempts,
                    len(continuity_warnings),
                    ",".join(script_dict["_continuity_quality"].get("advisories") or [])
                    or "none",
                ),
            )
            logger_inst.info(
                "STEP_4",
                "[ProductionQuality] strict=%s attempt=%d/%d status=%s violations=%s"
                % (
                    strict_production,
                    continuity_attempt,
                    max_quality_attempts,
                    script_dict["_production_quality"]["status"],
                    ",".join(script_dict["_production_quality"]["violation_codes"]) or "none",
                ),
            )

            if not (
                (strict_continuity and continuity_warnings)
                or (strict_production and production_violations)
            ):
                break
            if continuity_attempt >= max_quality_attempts:
                break

            continuity_retry_feedback = build_continuity_retry_feedback(
                script_dict,
                ctx.get("narrative_context_pack"),
                ctx.get("story_beat_plan"),
            )
            from engine.narrative.production_quality import build_production_retry_feedback

            production_feedback = (
                build_production_retry_feedback(
                    production_violations, serial_required=serial_required
                )
                or ""
            )
            continuity_retry_feedback = (
                "\n\n".join(
                    item
                    for item in (
                        continuity_retry_feedback,
                        production_feedback,
                        serial_base_instruction,
                        cast_base_instruction,
                    )
                    if item
                )
                or None
            )
            if not continuity_retry_feedback:
                break
            continuity_reasons = list(
                script_dict["_continuity_quality"].get("missing_requirements") or []
            )
            if strict_continuity and continuity_warnings and not continuity_reasons:
                continuity_reasons.append("continuity_score_below_threshold")
            retry_reasons = continuity_reasons + [item.code for item in production_violations]
            logger_inst.warning(
                "STEP_4",
                "[QualityRetry] strict retry requested: %s"
                % (",".join(dict.fromkeys(retry_reasons)) or "unspecified_quality_failure"),
            )

        if script_dict is None:
            raise RuntimeError("Episode script generation returned no script")

        continuity_warnings = validate_story_continuity(
            script_dict,
            ctx.get("narrative_context_pack"),
            ctx.get("story_beat_plan"),
            strict=strict_continuity,
        )
        for warning in continuity_warnings:
            logger_inst.warning("STEP_4", f"[StoryContinuity] {warning}")

        from engine.narrative.production_quality import validate_production_episode

        production_violations = validate_production_episode(
            script_dict,
            delta=ctx.get("delta"),
            context_pack=ctx.get("narrative_context_pack"),
            story_beat_plan=ctx.get("story_beat_plan"),
            scenario_type=str(ctx.get("scenario_type") or "ONE_VS_ONE"),
            serial_required=serial_required,
            strict=strict_production,
        )
        for violation in production_violations:
            logger_inst.warning(
                "STEP_4", f"[ProductionQuality] {violation.code}: {violation.detail}"
            )

        # 에피소드 JSON 파일 저장 (로그 아카이브)
        ep_dir = Path("output") / "episodes" / episode_date
        ep_dir.mkdir(parents=True, exist_ok=True)
        ep_json_path = ep_dir / f"{episode_id}_script.json"
        ep_json_path.write_text(
            __import__("json").dumps(script_dict, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger_inst.step_done(
            "STEP_4",
            ts,
            f"대본 패널 {len(script_dict.get('panels', []))}개 준비 (이미지 생성 전) | JSON 저장: {ep_json_path}",
        )
        return script_dict
    except Exception as exc:
        _save_failed_narrative(episode_date, episode_id, last_generated.get("script"), exc,
                               logger_inst, quality_attempt=last_generated.get("quality_attempt"))
        logger_inst.step_fail("STEP_4", ts, exc)
        raise


def _build_episode_asset_payload(episode_id: str, ctx: dict, script_dict: dict) -> dict:
    """Build episode_assets payload with optional character selection snapshots."""
    script_for_asset = dict(script_dict)
    try:
        from engine.narrative.continuity import build_continuity_bundle

        script_for_asset["_continuity"] = build_continuity_bundle(
            episode_id,
            str(script_dict.get("date") or episode_id[4:14]),
            ctx,
            script_dict,
        )
        if script_dict.get("_continuity_quality"):
            script_for_asset["_continuity_quality"] = script_dict["_continuity_quality"]
    except Exception as _cont_exc:
        logger.warning("[step_persist] continuity bundle 생성 실패 (진행): %s", _cont_exc)

    from engine.narrative.state_candidate import build_state_candidate
    from engine.narrative.thread_contracts import validate_thread_transitions

    contract_errors = validate_thread_transitions(
        script_dict, ctx.get("previous_episode") or (ctx.get("narrative_context_pack") or {}).get("previous_episode") or {},
        ctx.get("_resolution_review"))
    if contract_errors:
        raise ValueError("narrative thread contract failed: " + ",".join(contract_errors))

    script_for_asset["_state_candidate"] = build_state_candidate(
        episode_id[4:14], ctx, script_dict)
    from engine.image.generation_guard import generation_revision

    script_for_asset["_generation_revision"] = generation_revision()
    if ctx.get("episode_decision"):
        script_for_asset["_episode_decision"] = ctx["episode_decision"]
    if ctx.get("_resolution_review"):
        script_for_asset["_resolution_review"] = ctx["_resolution_review"]
    payload = {
        "episode_no": int(episode_id.split("-")[-1]),
        "title": script_dict.get("title", ""),
        "script_json": script_for_asset,
        "battle_json": ctx["battle_result"],
        "status": "narrative_done",
        "scenario_type": ctx.get("scenario_type", "ONE_VS_ONE"),
        "heroes_json": ctx.get("heroes", [ctx["hero_id"]]),
    }
    if os.environ.get("CHARACTER_SELECTION_ASSET_SNAPSHOT_ENABLED", "false").lower() == "true":
        payload["character_selection_json"] = ctx.get("character_selection", {})
        payload["active_character_cards_json"] = ctx.get("active_character_cards", [])
    return payload


def step_persist(
    episode_date: str, episode_id: str, ctx: dict, script_dict: dict, logger_inst
) -> None:
    """STEP 5: Supabase + Notion 적재."""
    ts = logger_inst.step_start("STEP_5", "Supabase/Notion 적재")
    try:
        from engine.persist.asset_writer import upsert as asset_upsert
        from engine.persist.notion_mirror import create_or_update
        from engine.quality.visual import policy_for_new_episode
        pending_policy = policy_for_new_episode()
        if pending_policy is not None and not script_dict.get('_visual_policy'):
            script_dict['_visual_policy_intent'] = pending_policy

        asset_upsert(
            episode_date,
            ctx["event_type"],
            _build_episode_asset_payload(episode_id, ctx, script_dict),
        )
        from engine.quality.visual import freeze_initial_inputs, policy_for_new_episode
        if policy_for_new_episode() is not None:
            from engine.common.supabase_client import icg_table
            rows = icg_table('episode_assets').select('script_json').eq('episode_date', episode_date).eq(
                'episode_no', int(episode_id.rsplit('-', 1)[1])).limit(2).execute().data
            if not isinstance(rows, list) or len(rows) != 1:
                raise RuntimeError('VISUAL_EXACT_PERSISTED_SOURCE_REQUIRED')
            frozen = freeze_initial_inputs(rows[0]['script_json'], actor='run-market',
                note='Initial immutable input registration; no visual approval is granted.')
            script_dict.clear()
            script_dict.update(frozen)

        create_or_update(
            episode_date=episode_date,
            episode_id=episode_id,
            title=script_dict.get("title", ""),
            event_type=ctx["event_type"],
            status="narrative_done",
            hero_id=ctx["hero_id"],
            villain_id=ctx["villain_id"],
            outcome=ctx["battle_result"].get("outcome", "DRAW"),
            balance=ctx["battle_result"].get("balance", 0),
            panel_count=len(script_dict.get("panels", [])),
            log_path=f"output/episodes/{episode_date}/run.log",
        )

        logger_inst.step_done("STEP_5", ts, "적재 완료")
    except Exception as exc:
        logger_inst.step_fail("STEP_5", ts, exc)
        raise


def step_image(
    episode_date: str, episode_id: str, ctx: dict, script_dict: dict, logger_inst
) -> list:
    """STEP 6: Gemini 이미지 생성."""
    ts = logger_inst.step_start("STEP_6", "Gemini 이미지 생성")
    try:
        from engine.image.gemini_client import generate_episode as gemini_generate
        from engine.image.prompt_builder import build_for_episode

        if ctx.get("episode_decision"):
            script_dict = dict(script_dict, _episode_decision=ctx["episode_decision"])

        output_dir = Path("output") / "episodes" / episode_date / "panels"
        output_dir.mkdir(parents=True, exist_ok=True)

        performance_specs = None
        performance_quality = None
        if any(key in script_dict for key in ('_visual_policy_intent', '_visual_policy', '_visual_policy_sha256')):
            from engine.quality.visual import require_inputs
            require_inputs(script_dict)
        if (os.environ.get("PERFORMANCE_SPEC_ENABLED", "false").lower() == "true"
                and "_reviewed_image_inputs" not in script_dict
                and not script_dict.get("_scene_performance_v2")):
            from engine.image.performance_compiler import compile_episode_performance
            from engine.image.performance_validator import validate_episode_performance

            performance_specs = compile_episode_performance(script_dict)
            performance_quality = validate_episode_performance(script_dict, performance_specs)
            mode = os.environ.get("PERFORMANCE_QUALITY_MODE", "shadow").lower()
            if mode not in {"shadow", "warning", "strict"}:
                raise ValueError(f"invalid PERFORMANCE_QUALITY_MODE: {mode}")
            logger_inst.info(
                "STEP_6",
                "[PerformanceQuality] "
                f"mode={mode} status={performance_quality.status} "
                f"score={performance_quality.score} "
                f"issues={[issue.code for issue in performance_quality.issues]}",
            )
            if mode == "strict" and performance_quality.status == "FAIL":
                raise RuntimeError(
                    "performance quality strict gate failed: "
                    + ",".join(issue.code for issue in performance_quality.issues)
                )

        from engine.image.action_safety import check_observation_actions, check_script_actions
        from engine.image.generation_guard import GenerationHold

        unsafe_actions = check_script_actions(script_dict) + check_observation_actions(script_dict)
        if unsafe_actions:
            # Stop before any reservation or paid provider call; narrative must be revised.
            raise GenerationHold(
                "action safety precheck failed; revise narrative before image: "
                + "; ".join(f"P{v.panel_idx} {v.rule}" for v in unsafe_actions)
            )

        from engine.image.reviewed_inputs import reviewed_panel_prompts
        from engine.image.scene_contract import validate_scene_contracts

        validate_scene_contracts(script_dict)
        from engine.image.scene_performance import episode_specs
        dynamic_specs = episode_specs(script_dict)

        panel_prompts = reviewed_panel_prompts(script_dict, performance_specs=performance_specs)
        if panel_prompts is None:
            panel_prompts = build_for_episode(
                script_dict,
                performance_specs=performance_specs,
                battle_outcome=(ctx.get("battle_result") or {}).get("outcome"),
            )
        panels_input = [
            {
                "panel_idx": pp.panel_idx,
                "prompt_text": pp.prompt_text,
                "ref_image_paths": pp.ref_image_paths,
                "retry_plan": (script_dict.get("_reviewed_image_retry_plans") or {}).get(str(pp.panel_idx)),
            }
            for pp in panel_prompts
            if script_dict["panels"][pp.panel_idx - 1].get("panel_type")
            not in {"TEXT_CARD", "DISCLAIMER"}
        ]

        fixed_inputs = {item["idx"]: item for item in
                        (script_dict.get("_reviewed_image_inputs") or {}).get("panels", [])}
        for item in panels_input:
            if fixed_inputs.get(item["panel_idx"], {}).get("reuse_only") is True:
                item["reuse_only"] = True

        logger_inst.info("STEP_6", f"대본 {len(panel_prompts)}개 / 생성 대상 이미지 {len(panels_input)}개 / "
                         f"조립 전용 카드 {len(panel_prompts) - len(panels_input)}개. "
                         "콘텐츠 거절 재시도는 검토된 패널별 계획이 있을 때만 허용.")

        if dynamic_specs:
            for item in panels_input:
                item["aspect_ratio"] = "4:5"

        panel_paths, total_cost = (gemini_generate(panels_input, output_dir)
                                   if panels_input else ([], 0.0))
        if (
            not panel_prompts
            or len(panel_paths) != len(panels_input)
            or any(path is None for path in panel_paths)
        ):
            raise RuntimeError("incomplete image generation; image_generated status forbidden")

        # episode_assets 업데이트 — patch 사용 (기존 script_json 등 보존)
        from engine.persist.asset_writer import patch_by_episode as asset_patch

        path_by_idx = {p["panel_idx"]: path for p, path in zip(panels_input, panel_paths)}
        panels_json = [
            {"panel_idx": pp.panel_idx,
             "path": str(path_by_idx[pp.panel_idx]) if pp.panel_idx in path_by_idx else None}
            for pp in panel_prompts
        ]
        image_asset_payload = {
            "panels_json": panels_json,
            "image_prompts_json": [
                {"idx": pp.panel_idx, "prompt": pp.prompt_text} for pp in panel_prompts
            ],
            "gemini_cost_usd": total_cost,
            "status": "image_generated",
            # GitHub Actions run_id → resume_episode.yml 아티팩트 다운로드용
            "artifact_run_id": os.environ.get("GITHUB_RUN_ID"),
        }
        # Disabled performance validation must not require its optional DB column.
        if performance_quality is not None:
            image_asset_payload["performance_quality_json"] = performance_quality.model_dump()

        asset_patch(
            episode_date,
            int(episode_id.rsplit("-", 1)[1]),
            image_asset_payload,
            optional_fields=frozenset({"performance_quality_json"}),
        )

        # OpenAI 최종 폴백 기록 (Gemini 한도 소진 시 패널별 공급자)
        provider_map = {}
        provider_map_path = output_dir / "image-providers.json"
        if provider_map_path.exists():
            try:
                provider_map = __import__("json").loads(provider_map_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                logger_inst.info("STEP_6", "image-providers.json 읽기 실패 — 공급자 기록 생략")
            fallback = provider_map.get("fallback")
            if fallback:
                logger_inst.info(
                    "STEP_6",
                    f"IMAGE_PROVIDER_FALLBACK from=P{fallback.get('from_panel')} "
                    f"reason={fallback.get('reason')} style_anchor={fallback.get('style_anchor')}",
                )

        # 이미지 경로 로그 출력
        success_paths = [str(p) for p in panel_paths if p]
        fallback_count = sum(1 for p in panel_paths if not p)
        for panel_input, p in zip(panels_input, panel_paths):
            if p:
                logger_inst.info("STEP_6", f"  P{panel_input['panel_idx']}: {p}")
            else:
                logger_inst.info("STEP_6", f"  P{panel_input['panel_idx']}: [missing image]")

        # 이미지 경로 목록 파일 저장
        ep_dir = Path("output") / "episodes" / episode_date
        ep_dir.mkdir(parents=True, exist_ok=True)
        img_log_path = ep_dir / f"{episode_id}_images.json"
        img_log_path.write_text(
            __import__("json").dumps(
                {"episode_id": episode_id, "panels": panels_json, "cost_usd": total_cost,
                 "image_provider_fallback": provider_map.get("fallback"),
                 "provider_by_panel": {k: v.get("provider") for k, v in
                                       (provider_map.get("panels") or {}).items()}},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        logger_inst.step_done(
            "STEP_6",
            ts,
            f"이미지 {len(success_paths)}/{len(panels_input)}개 완료 / 누락 {fallback_count}개"
            f" (cost=${total_cost:.4f}) | 로그: {img_log_path}",
        )
        return [path_by_idx.get(pp.panel_idx) for pp in panel_prompts]
    except Exception as exc:
        # A failed paid image run still owns recoverable PNGs. Preserve its exact
        # artifact pointer without marking an incomplete episode image_generated.
        from engine.image.generation_guard import GenerationHold

        if isinstance(exc, GenerationHold):
            artifact_run_id = os.environ.get("GITHUB_RUN_ID")
            try:
                import json

                summary = json.loads((Path("output") / "episodes" / episode_date / "panels" /
                                      "generation-summary.json").read_text(encoding="utf-8"))
                recoverable = (summary.get("run_id") == artifact_run_id
                               and summary.get("run_attempt") == os.environ.get("GITHUB_RUN_ATTEMPT", "1")
                               and type(summary.get("successful_images")) is int
                               and summary["successful_images"] > 0)
            except (OSError, ValueError, AttributeError):
                recoverable = False
            if recoverable and artifact_run_id and artifact_run_id.isascii() and artifact_run_id.isdigit():
                try:
                    from engine.persist.asset_writer import patch_by_episode

                    patch_by_episode(episode_date, int(episode_id.rsplit("-", 1)[1]),
                                     {"artifact_run_id": artifact_run_id})
                except Exception:
                    logger_inst.info("STEP_6", "복구 아티팩트 run ID 저장 실패 — 원래 이미지 오류 유지")
        logger_inst.step_fail("STEP_6", ts, exc)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="ICG 파이프라인 실행")
    parser.add_argument(
        "--stage",
        default="all",
        choices=["all", "data", "analysis", "narrative", "persist", "image", "recovery"],
    )
    parser.add_argument("--date", default=None, help="대상 날짜 (YYYY-MM-DD, 기본: 오늘)")
    parser.add_argument("--dry-run", action="store_true", help="읽기 전용 입력·상태 점검")
    parser.add_argument("--preflight-only", action="store_true", help="운영 실행 전 상태 점검")
    parser.add_argument("--report", type=Path, default=Path("output/run-market-preflight.json"))
    args = parser.parse_args()
    print(f"[run_market] v{VERSION} 시작 | stage={args.stage}", file=sys.stderr)
    dry_value = os.environ.get("DRY_RUN", "false").strip().lower()
    if dry_value not in {"true", "false"}:
        parser.error("DRY_RUN must be true or false")
    dry_run = args.dry_run or dry_value == "true"

    episode_date = args.date

    if dry_run or args.preflight_only:
        from scripts.market_preflight import emit_report, inspect_market
        try:
            episode_date = episode_date or _latest_date(args.stage, strict=True)
            report = inspect_market(episode_date, args.stage, dry_run=dry_run)
        except Exception as exc:
            # No provider URLs, raw payloads or secrets in public reports.
            emit_report({"status": "failed", "mode": "dry_run" if dry_run else "live_preflight",
                         "error_type": type(exc).__name__, "allowed": False}, args.report)
            raise SystemExit(1) from exc
        emit_report(report, args.report)
        return

    episode_date = episode_date or _latest_date(args.stage)
    try:
        if date.fromisoformat(episode_date).isoformat() != episode_date:
            raise ValueError("Noncanonical date")
    except ValueError:
        parser.error("--date must be a valid YYYY-MM-DD date")

    # StepLogger 초기화
    from engine.common.logger import StepLogger, get_run_id

    run_id = get_run_id(episode_date)
    output_dir = Path("output") / "episodes" / episode_date
    sl = StepLogger(run_id=run_id, episode_date=episode_date, output_dir=output_dir)

    _scenario_v2_log = os.environ.get("SCENARIO_V2_ENABLED", "false")
    sl.info(
        "PIPELINE",
        f"ICG 파이프라인 시작 run_id={run_id} date={episode_date} "
        f"stage={args.stage} SCENARIO_V2={_scenario_v2_log}",
    )

    try:
        ctx: dict = {}
        script_dict: dict = {}
        episode_id = _make_episode_id(episode_date)
        if args.stage in ("all", "narrative", "persist", "image", "recovery"):
            _assert_generation_allowed(episode_date, episode_id)
            from scripts.market_preflight import assert_image_ledger_allowed

            assert_image_ledger_allowed(episode_date, episode_id, args.stage)

        if args.stage in ("all", "data"):
            step_data(episode_date, sl)

        if args.stage in ("all", "analysis"):
            ctx = step_analysis(episode_date, sl)

        if args.stage in ("all", "narrative", "recovery"):
            if not ctx:
                # ── Hybrid: 단독 실행 시 DB에서 ctx 복원 ────────────────
                from engine.persist.asset_writer import load_analysis_ctx

                ctx = load_analysis_ctx(episode_date)
                if not ctx:
                    raise RuntimeError(
                        f"narrative 단계 실행 불가 — episode_date={episode_date}의 "
                        "analysis_ctx_json 없음. analysis stage를 먼저 실행하세요."
                    )
                sl.info("STEP_4", f"[Hybrid] ctx DB 복원 완료 event_type={ctx.get('event_type')}")
            script_dict = step_narrative(episode_date, episode_id, ctx, sl)

            # ── Hybrid: script_dict를 DB에 저장 (persist/image 독립 실행 대비) ──
            try:
                from engine.persist.asset_writer import save_narrative_script

                save_narrative_script(episode_date, script_dict)
            except Exception as _exc:
                logger.warning("[step_narrative] script DB 저장 실패 (진행): %s", _exc)

        if args.stage in ("all", "persist", "recovery"):
            if not ctx:
                from engine.persist.asset_writer import load_analysis_ctx

                ctx = load_analysis_ctx(episode_date)
                if not ctx:
                    raise RuntimeError(
                        "persist 단계 실행 불가 — analysis_ctx_json 없음. "
                        "analysis stage를 먼저 실행하세요."
                    )
            if not script_dict:
                from engine.persist.asset_writer import load_narrative_script

                script_dict = load_narrative_script(episode_date)
                if not script_dict:
                    raise RuntimeError(
                        "persist 단계 실행 불가 — script_json 없음. "
                        "narrative stage를 먼저 실행하세요."
                    )
                sl.info("STEP_5", "[Hybrid] narrative_script_json DB 복원 완료")
            step_persist(episode_date, episode_id, ctx, script_dict, sl)

            sl.info("STEP_5", "후보 서사 상태 저장 — 발행 확정 전 story/arc 시계는 갱신하지 않음")

        if args.stage in ("all", "image", "recovery"):
            if not ctx:
                from engine.persist.asset_writer import load_analysis_ctx

                ctx = load_analysis_ctx(episode_date)
                if not ctx:
                    raise RuntimeError(
                        "image 단계 실행 불가 — analysis_ctx_json 없음. "
                        "analysis stage를 먼저 실행하세요."
                    )
            if not script_dict:
                script_dict = _assert_image_stage_inputs(episode_date, episode_id, ctx)
                sl.info("STEP_6", "[Hybrid] exact persisted episode script_json 복원 완료")
            step_image(episode_date, episode_id, ctx, script_dict, sl)

        sl.info("PIPELINE", f"완료 episode_id={episode_id}")

    except Exception as exc:
        sl.error("PIPELINE", f"파이프라인 실패: {exc}", exc=exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
