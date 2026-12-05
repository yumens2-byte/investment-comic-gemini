"""
engine/narrative/story_direction.py
DN2026_0141: 스토리 방향 — 시장 강도·주간 편성·빌런·결과를 한 기록으로 묶는다.

1단계는 shadow 다. 회차 종류·빌런·전투 결과는 기존 방식이 그대로 정하고, 이 모듈은
"새 규칙이었다면 무엇이 나왔을지"만 analysis_ctx_json.story_direction 에 남긴다.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable

from engine.analysis import market_intensity
from engine.analysis.market_intensity import TIER_BATTLE, TIER_OBSERVE, TIER_SKIRMISH
from engine.narrative import programming

VERSION = "1.0.0"

logger = logging.getLogger(__name__)

MODE_ENV = "STORY_DIRECTION_MODE"
MODES = ("shadow", "enforce")
_PLACEHOLDERS = {"", "-", "—", "none", "null"}

# 60세션 기준선 + 주간 편성 재생에 필요한 여유. 같은 세션이 두 번 들어온 행을 감안한 행 수.
HISTORY_ROWS = 130

DRIVER_VILLAIN = {
    "rates": "CHAR_VILLAIN_001",  # 데트 타이탄
    "oil": "CHAR_VILLAIN_002",  # 오일 쇼크 타이탄
    "vol": "CHAR_VILLAIN_004",  # 볼래틸리티 하이드라
    "equity": "CHAR_VILLAIN_005",  # 알고리즘 리퍼
}
# SPY 상대 강도 1.0 = balance 20. 기존 결과 구간(30·10·−5·−10·−30)에 그대로 넣는다.
BALANCE_PER_Z = 20
SKIRMISH_LEAN_AT = 0.5


def direction_mode(raw: str | None = None) -> str:
    """빈 값·자리표시자·미설정은 shadow, 그 외 알 수 없는 값은 shadow + WARNING (STD-CFG-01)."""
    value = (os.environ.get(MODE_ENV, "") if raw is None else raw).strip().lower()
    if value in MODES:
        return value
    if value not in _PLACEHOLDERS:
        logger.warning("[StoryDirection] %s 값이 올바르지 않아 shadow 로 처리합니다", MODE_ENV)
    return "shadow"


def episode_type_for(kind: str, previous_kind: str | None) -> str:
    """기존 회차 유형 어휘로 옮긴다. 교전은 전투 판정 없는 행동 회차(TACTICAL)다."""
    if kind == TIER_BATTLE:
        return "BATTLE"
    if kind == TIER_SKIRMISH:
        return "TACTICAL"
    return "AFTERMATH" if previous_kind == TIER_BATTLE else "INTEL"


def balance_from_spy(spy_z: float | None) -> int | None:
    return None if spy_z is None else round(spy_z * BALANCE_PER_Z)


def _default_outcome_resolver(balance: int) -> str:
    from engine.narrative.battle_calc import resolve_outcome

    return resolve_outcome(balance)


def _skirmish_lean(spy_z: float | None) -> str | None:
    if spy_z is None:
        return None
    if spy_z >= SKIRMISH_LEAN_AT:
        return "hero"
    if spy_z <= -SKIRMISH_LEAN_AT:
        return "villain"
    return "even"


def evaluate(
    rows: list[dict],
    *,
    mode: str,
    snapshot_date: str | None = None,
    legacy: dict | None = None,
    outcome_resolver: Callable[[int], str] | None = None,
) -> dict:
    """
    최근 스냅샷 행으로 가장 최근 세션의 스토리 방향을 계산한다.

    Args:
        rows: daily_snapshots 행(순서 무관). 가장 최근 행이 이번 회차다.
        mode: shadow | enforce. 1단계는 어느 쪽이든 기존 결정을 바꾸지 않는다(applied=False).
        snapshot_date: 이번 회차의 스냅샷 날짜. 주면 가장 최근 세션에 포함되는지 대조한다.
        legacy: 기존 방식이 정한 값(비교용으로 함께 저장).
        outcome_resolver: balance → 결과. 기본은 기존 battle_calc.resolve_outcome.
    """
    record: dict = {
        "version": VERSION,
        "intensity_version": market_intensity.VERSION,
        "programming_version": programming.VERSION,
        "mode": mode,
        "applied": False,
        "snapshot_date": snapshot_date,
        "legacy": legacy or {},
    }
    sessions = market_intensity.build_sessions(rows)
    record["sessions_available"] = len(sessions)
    if not sessions:
        return {**record, "status": "no_sessions"}

    latest = sessions[-1]
    if snapshot_date and snapshot_date not in latest["snapshot_dates"]:
        # 이번 스냅샷이 세션으로 잡히지 않았다(SPY 등락률 결측 등). 지난 세션 값으로 대신하지 않는다.
        return {**record, "status": "current_snapshot_not_scored"}

    scored = market_intensity.score_all(sessions)
    if not scored or scored[-1]["snapshot_dates"] != latest["snapshot_dates"]:
        return {**record, "status": "insufficient_history"}

    current = scored[-1]
    slot = programming.program(scored)[-1]
    kind = slot["kind"]
    balance = balance_from_spy(current["spy_z"])
    outcome = None
    if kind == TIER_BATTLE and balance is not None:
        outcome = (outcome_resolver or _default_outcome_resolver)(balance)

    record.update(
        status="ok",
        session_date=current["session_date"],
        snapshot_dates=current["snapshot_dates"],
        repeat_of_previous_session=len(current["snapshot_dates"]) > 1,
        history_sessions=current["history_sessions"],
        intensity=current["intensity"],
        driver=current["driver"],
        components=current["components"],
        changes=current["changes"],
        tier=current["tier"],
        kind=kind,
        programming_reason=slot["reason"],
        week_battles=slot["week_battles"],
        week_actions=slot["week_actions"],
        episode_type=episode_type_for(kind, slot["previous_kind"]),
        villain_id=None if kind == TIER_OBSERVE else DRIVER_VILLAIN.get(current["driver"]),
        spy_z=current["spy_z"],
        balance=balance if kind == TIER_BATTLE else None,
        outcome=outcome,
        skirmish_lean=_skirmish_lean(current["spy_z"]) if kind == TIER_SKIRMISH else None,
    )
    return record
