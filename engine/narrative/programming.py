"""
engine/narrative/programming.py
DN2026_0141: 주간 편성 — 시장 강도 등급에 주간 상한·하한을 적용해 회차 종류를 정한다.

강도만으로 정하면 변동이 큰 주에는 전투가 몰리고, 조용한 주에는 액션이 사라진다.
편성 규칙은 그 두 경우만 손본다. 순수 계산 모듈이다.
"""

from __future__ import annotations

from datetime import date

from engine.analysis.market_intensity import (
    TIER_BATTLE,
    TIER_OBSERVE,
    TIER_SKIRMISH,
    week_key,
)

VERSION = "1.0.0"

WEEKLY_BATTLE_CAP = 3
CONSECUTIVE_BATTLE_CAP = 2
# 대응하는 빌런이 없는 주도 지표. 전투로 올리지 않는다(회장 확인 전 잠정, DN2026_0141).
DRIVERS_WITHOUT_VILLAIN = frozenset({"crypto"})

REASON_INTENSITY = "intensity"
REASON_NO_VILLAIN = "no_villain_for_driver"
REASON_WEEKLY_CAP = "weekly_battle_cap"
REASON_CONSECUTIVE_CAP = "consecutive_battle_cap"
REASON_ACTION_FLOOR = "weekly_action_floor"


def is_week_close(session: dict) -> bool:
    """
    그 주의 마지막 세션인지. 세션 날짜가 있으면 금요일, 없으면 첫 스냅샷이 토요일(KST)인지로 본다.

    금요일이 휴장인 주에는 실시간으로 마지막 세션을 알 수 없어 액션 하한이 걸리지 않는다.
    """
    if session.get("session_date"):
        return date.fromisoformat(session["session_date"]).weekday() == 4
    return date.fromisoformat(session["snapshot_dates"][0]).weekday() == 5


def program(scored: list[dict]) -> list[dict]:
    """
    강도가 매겨진 세션 목록(과거 → 최신)에 편성 규칙을 순서대로 적용한다.

    지난 세션은 다음 세션이 다른 주인지로 주의 끝을 알 수 있고, 가장 최근 세션은
    is_week_close 로 판단한다.

    Returns:
        세션마다 kind(BATTLE·SKIRMISH·OBSERVE), reason, week_battles, week_actions,
        previous_kind.
    """
    programmed: list[dict] = []
    consecutive = 0
    week: tuple[int, int] | None = None
    week_battles = week_actions = 0
    previous_kind: str | None = None

    for index, session in enumerate(scored):
        key = week_key(session)
        if key != week:
            week, week_battles, week_actions = key, 0, 0

        kind, reason = session["tier"], REASON_INTENSITY
        if kind == TIER_BATTLE and session["driver"] in DRIVERS_WITHOUT_VILLAIN:
            kind, reason = TIER_SKIRMISH, REASON_NO_VILLAIN
        if kind == TIER_BATTLE and week_battles >= WEEKLY_BATTLE_CAP:
            kind, reason = TIER_SKIRMISH, REASON_WEEKLY_CAP
        if kind == TIER_BATTLE and consecutive >= CONSECUTIVE_BATTLE_CAP:
            kind, reason = TIER_SKIRMISH, REASON_CONSECUTIVE_CAP

        following = scored[index + 1] if index + 1 < len(scored) else None
        closes_week = is_week_close(session) if following is None else week_key(following) != key
        if kind == TIER_OBSERVE and closes_week and week_actions == 0:
            kind, reason = TIER_SKIRMISH, REASON_ACTION_FLOOR

        consecutive = consecutive + 1 if kind == TIER_BATTLE else 0
        if kind == TIER_BATTLE:
            week_battles += 1
        if kind != TIER_OBSERVE:
            week_actions += 1
        programmed.append(
            {
                "kind": kind,
                "reason": reason,
                "week_battles": week_battles,
                "week_actions": week_actions,
                "previous_kind": previous_kind,
            }
        )
        previous_kind = kind
    return programmed
