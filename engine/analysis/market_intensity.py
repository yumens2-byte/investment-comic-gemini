"""
engine/analysis/market_intensity.py
DN2026_0141: 시장 강도 — 그날의 움직임이 최근 흐름에 비해 얼마나 컸는지를 잰다.

절대 임계값(10년물 4.7 등)은 수준이 높아지면 매일 켜진다(STD-DATA-06). 여기서는 각 지표의
당일 변화를 직전 60세션 표준편차로 나눠 본다. 지표 중 가장 큰 값이 그 세션의 강도이고,
그 지표가 주도 지표다.

순수 계산 모듈이다. DB·네트워크를 쓰지 않는다.
"""

from __future__ import annotations

import math
import statistics
from datetime import date
from typing import Any

VERSION = "1.0.1"

WINDOW = 60  # 비교 기준이 되는 직전 세션 수
MIN_HISTORY = 20  # 지표별 표본이 이보다 적으면 그 지표는 판정하지 않는다
BATTLE_AT = 2.5
SKIRMISH_AT = 1.5

TIER_BATTLE = "BATTLE"
TIER_SKIRMISH = "SKIRMISH"
TIER_OBSERVE = "OBSERVE"

# 주도 지표 → (스냅샷 컬럼, 변화 계산 방식). equity 는 이미 일간 등락률이라 따로 다룬다.
_LEVEL_DRIVERS = {
    "vol": ("vix", "pct"),
    "rates": ("us10y", "bp"),
    "oil": ("oil_wti", "pct"),
    "crypto": ("btc_usd", "pct"),
}
_COLUMNS = ("spy_change", "nasdaq_change", "vix", "us10y", "oil_wti", "btc_usd")


def _num(value: Any) -> float | None:
    """숫자가 아니거나 NaN 이면 결측이다. 결측을 0 으로 바꾸지 않는다(STD-DATA-02)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _session_date(row: dict) -> str | None:
    """세션 가드 기록이 있으면 그 세션, 없는 과거 행은 SPY 세션 날짜(없으면 None)."""
    from engine.data.market_session import previous_session_from_quality

    return previous_session_from_quality(row.get("data_quality"))


def build_sessions(rows: list[dict]) -> list[dict]:
    """
    스냅샷 행을 미국 세션 단위로 묶는다(과거 → 최신 순으로 반환).

    같은 세션이 두 번 들어온 경우(월요일 실행 등)를 한 세션으로 본다. 세션 날짜가 양쪽에
    있으면 그것으로, 세션 날짜가 없는 과거 행은 SPY·Nasdaq 등락률이 직전과 같으면 같은
    세션으로 판단한다. 한 세션에 스냅샷이 여럿이면 지표 값은 가장 나중 것을 쓴다.
    SPY 등락률이 없는 행은 세션으로 세지 않는다.
    """
    ordered = sorted(
        (r for r in rows if r.get("snapshot_date")), key=lambda r: str(r["snapshot_date"])
    )
    sessions: list[dict] = []
    for row in ordered:
        values = {col: _num(row.get(col)) for col in _COLUMNS}
        if values["spy_change"] is None:
            continue
        snapshot_date = str(row["snapshot_date"])[:10]
        session_date = _session_date(row)
        if sessions:
            prev = sessions[-1]
            if session_date and prev["session_date"]:
                same = session_date == prev["session_date"]
            elif not session_date:
                same = (
                    values["spy_change"] == prev["spy_change"]
                    and values["nasdaq_change"] == prev["nasdaq_change"]
                )
            else:
                same = False
            if same:
                # 같은 세션의 나중 스냅샷이 더 확정된 값이다(먼저 온 값은 장중 수집일 수 있다).
                # 결측으로는 덮어쓰지 않는다.
                prev["snapshot_dates"].append(snapshot_date)
                prev.update({col: val for col, val in values.items() if val is not None})
                continue
        sessions.append({"snapshot_dates": [snapshot_date], "session_date": session_date, **values})
    return sessions


def _relative(value: float | None, history: list[float | None]) -> float | None:
    sample = [h for h in history if h is not None]
    if value is None or len(sample) < MIN_HISTORY:
        return None
    spread = statistics.pstdev(sample)
    return abs(value) / spread if spread > 0 else None


def _change(curr: float | None, prev: float | None, how: str) -> float | None:
    if curr is None or prev is None:
        return None
    if how == "bp":
        return (curr - prev) * 100
    return (curr / prev - 1) * 100 if prev else None


def tier_of(intensity: float) -> str:
    if intensity >= BATTLE_AT:
        return TIER_BATTLE
    if intensity >= SKIRMISH_AT:
        return TIER_SKIRMISH
    return TIER_OBSERVE


def score(sessions: list[dict], index: int) -> dict | None:
    """
    sessions[index] 의 강도를 계산한다. 판정할 수 있는 지표가 하나도 없으면 None.

    Returns:
        intensity, driver, tier, components(지표별 상대 강도), changes(지표별 당일 변화),
        spy_z(SPY 등락률의 부호 있는 상대 강도), history_sessions.
    """
    current = sessions[index]
    history = sessions[max(0, index - WINDOW) : index]
    previous = sessions[index - 1] if index else None

    components: dict[str, float] = {}
    changes: dict[str, float] = {}
    # SPY·Nasdaq 중 상대 강도가 큰 쪽이 주식 지표를 대표한다. 변화 값도 그쪽 것을 쓴다
    # (둘이 반대로 움직인 날 방향이 뒤바뀌지 않도록, PR #146 리뷰).
    equity = [
        (rel, current[column])
        for column in ("spy_change", "nasdaq_change")
        if (rel := _relative(current[column], [h[column] for h in history])) is not None
    ]
    if equity:
        components["equity"], changes["equity"] = max(equity, key=lambda pair: pair[0])

    for driver, (column, how) in _LEVEL_DRIVERS.items():
        if previous is None:
            continue
        today = _change(current[column], previous[column], how)
        past = [_change(b[column], a[column], how) for a, b in zip(history[:-1], history[1:])]
        rel = _relative(today, past)
        if rel is not None:
            components[driver] = rel
            changes[driver] = today

    if not components:
        return None

    driver = max(components, key=components.get)
    intensity = components[driver]
    spy_spread = statistics.pstdev([h["spy_change"] for h in history]) if len(history) > 1 else 0
    return {
        "intensity": round(intensity, 4),
        "driver": driver,
        "tier": tier_of(intensity),
        "components": {k: round(v, 4) for k, v in components.items()},
        "changes": {k: round(v, 4) for k, v in changes.items()},
        "spy_z": round(current["spy_change"] / spy_spread, 4) if spy_spread > 0 else None,
        "history_sessions": len(history),
    }


def score_all(sessions: list[dict]) -> list[dict]:
    """판정 가능한 세션만 과거 → 최신 순으로 돌려준다. 각 항목에 세션 정보가 함께 들어 있다."""
    scored = []
    for index, session in enumerate(sessions):
        result = score(sessions, index)
        if result is not None:
            scored.append({**session, **result})
    return scored


def week_key(session: dict) -> tuple[int, int]:
    """주 단위 집계 키. 첫 스냅샷 날짜의 ISO 연도·주차를 쓴다."""
    iso = date.fromisoformat(session["snapshot_dates"][0]).isocalendar()
    return (iso[0], iso[1])
