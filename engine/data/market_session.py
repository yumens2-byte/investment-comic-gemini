"""US equity session guard: only completed regular sessions count as a "close".

DN2026_0138. 배경 (운영 실측 2026-10-21~12-04):
- 12-04 회차: 미 동부 목 13:26(정규장 중) 수집 — 진행 중인 일봉이 종가로 저장됨.
- 11-25 회차: SPY 는 11-23 세션, Nasdaq 은 11-24 세션 값이 섞여 발행됨.
- 월요일·휴장 다음 날 7회: 직전 회차와 같은 세션으로 다시 발행됨.

이 모듈은 판정만 한다. 적용 여부는 MARKET_SESSION_GUARD_MODE 가 정한다.
  shadow  — 기존 값으로 진행하고 판정만 data_quality.market_session 에 기록 (기본)
  enforce — 완료 세션 값만 사용, 세션 불일치는 결측 처리, 같은 세션 반복은 생성 생략

DN2026_0146: 기준 세션을 "두 지수 중 더 최근 것"이 아니라 미국 거래일로 계산한 "있어야 할 세션"으로
정한다. 두 지수가 함께 뒤처지면 서로 일치해 통과하고 같은 세션 반복으로 생략되던 문제
(12-16, 12-23 2차 실행)를 막는다.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from pandas.tseries.holiday import (
    AbstractHolidayCalendar,
    GoodFriday,
    Holiday,
    USLaborDay,
    USMartinLutherKingJr,
    USMemorialDay,
    USPresidentsDay,
    USThanksgivingDay,
    nearest_workday,
    sunday_to_monday,
)

VERSION = "1.1.0"

logger = logging.getLogger(__name__)

NEW_YORK = ZoneInfo("America/New_York")
# 정규장 16:00 종료 + 공급사 일봉 확정 여유. 이 시각 전의 당일 봉은 진행 중으로 본다.
# 조기 폐장일(13:00)에는 13:00~16:15 사이 실행이 직전 세션을 쓰게 된다(한 세션 늦을 뿐 틀린 값은 아님).
SESSION_SETTLED_AT = time(16, 15)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)

MODE_ENV = "MARKET_SESSION_GUARD_MODE"
MODES = ("shadow", "enforce")
EQUITY_FIELDS = ("spy_change", "nasdaq_change")
# enforce 에서 전날 스냅샷 복사를 금지하는 필드: 등락률·변동성은 이월할 수 있는 값이 아니다.
NO_STALE_FALLBACK_FIELDS = frozenset({"spy_change", "nasdaq_change", "vix"})
_PLACEHOLDERS = {"", "-", "—", "none", "null"}


def guard_mode(raw: str | None = None) -> str:
    """빈 값·자리표시자·미설정은 shadow, 그 외 알 수 없는 값은 shadow + WARNING (STD-CFG-01)."""
    value = (os.environ.get(MODE_ENV, "") if raw is None else raw).strip().lower()
    if value in MODES:
        return value
    if value not in _PLACEHOLDERS:
        logger.warning("[MarketSession] %s 값이 올바르지 않아 shadow 로 처리합니다", MODE_ENV)
    return "shadow"


def new_york_now(now: datetime | None = None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return current.astimezone(NEW_YORK)


def is_in_progress(bar_date: date, now: datetime | None = None) -> bool:
    """당일(뉴욕) 봉이고 확정 시각 전이면 진행 중인 봉이다."""
    ny = new_york_now(now)
    return bar_date == ny.date() and ny.time() < SESSION_SETTLED_AT


class _NyseHolidays(AbstractHolidayCalendar):
    """NYSE 정기 휴장일 (DN2026_0146). 2026~2028 공식 일정과 대조한 테스트로 고정한다.

    임시 휴장(국가 애도일 등)은 담지 않는다. 그날은 STEP 2 가 중단되고 사람이 판단한다.
    """

    rules = [
        # 토요일 1월 1일은 대체 휴장이 없다(2028 공식 일정).
        Holiday("New Year", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr,
        USPresidentsDay,
        GoodFriday,
        USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, observance=nearest_workday),
        Holiday("Independence Day", month=7, day=4, observance=nearest_workday),
        USLaborDay,
        USThanksgivingDay,
        Holiday("Christmas", month=12, day=25, observance=nearest_workday),
    ]


@lru_cache(maxsize=8)
def _holidays(year: int) -> frozenset[date]:
    found = _NyseHolidays().holidays(f"{year}-01-01", f"{year}-12-31")
    return frozenset(stamp.date() for stamp in found)


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in _holidays(day.year)


def previous_trading_day(day: date) -> date:
    current = day - timedelta(days=1)
    while not is_trading_day(current):
        current -= timedelta(days=1)
    return current


def is_early_close(day: date) -> bool:
    """13:00 조기 폐장일: 추수감사절 다음 날, 12-24, 7-04 가 평일일 때의 7-03."""
    if not is_trading_day(day):
        return False
    if (day.month, day.day) == (12, 24):
        return True
    if (day.month, day.day) == (7, 3):
        return date(day.year, 7, 4).weekday() < 5
    return day.month == 11 and day.weekday() == 4 and 23 <= day.day <= 29


def regular_close(day: date) -> datetime:
    """그 거래일 정규장 종료 시각(뉴욕)."""
    return datetime.combine(day, EARLY_CLOSE if is_early_close(day) else REGULAR_CLOSE, NEW_YORK)


def expected_session(now: datetime | None = None) -> date:
    """지금 종가가 있어야 할 가장 최근 완료 세션 (DN2026_0146)."""
    ny = new_york_now(now)
    today = ny.date()
    if is_trading_day(today) and ny.time() >= SESSION_SETTLED_AT:
        return today
    return previous_trading_day(today)


def _iso_date(value: Any) -> str | None:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except (TypeError, ValueError):
        return None


def session_of(meta: dict | None, *, completed: bool) -> str | None:
    """source_status 항목에서 세션 날짜를 읽는다. completed=True 면 완료 세션 기준."""
    if not isinstance(meta, dict):
        return None
    if completed:
        block = meta.get("completed_session")
        return _iso_date(block.get("market_session_date")) if isinstance(block, dict) else None
    return _iso_date(meta.get("market_session_date"))


def previous_session_from_quality(data_quality: dict | None) -> str | None:
    """직전 스냅샷의 기준 세션. 가드 기록이 없던 과거 행은 SPY 세션 날짜로 대신한다."""
    if not isinstance(data_quality, dict):
        return None
    recorded = data_quality.get("market_session")
    if isinstance(recorded, dict):
        resolved = _iso_date(recorded.get("effective_session_date"))
        if resolved:
            return resolved
    status = data_quality.get("source_status")
    if isinstance(status, dict):
        return session_of(status.get("spy_change"), completed=False)
    return None


def evaluate(
    source_status: dict,
    *,
    mode: str,
    previous_session: str | None,
    now: datetime | None = None,
) -> dict:
    """세션 판정 요약. data_quality.market_session 에 그대로 저장한다.

    effective_session_date 는 이번 스냅샷의 값이 실제로 속한 세션이다
    (shadow=기존 방식의 마지막 봉, enforce=완료 세션).
    """
    ny = new_york_now(now)
    legacy = {field: session_of(source_status.get(field), completed=False) for field in EQUITY_FIELDS}
    completed = {field: session_of(source_status.get(field), completed=True) for field in EQUITY_FIELDS}
    dropped = any(
        bool((source_status.get(field) or {}).get("completed_session", {}).get("in_progress_bar_dropped"))
        for field in EQUITY_FIELDS
        if isinstance((source_status.get(field) or {}).get("completed_session"), dict)
    )
    completed_values = set(completed.values())
    completed_match = None not in completed_values and len(completed_values) == 1
    completed_session = next(iter(completed_values)) if completed_match else None
    legacy_values = set(legacy.values())
    legacy_match = None not in legacy_values and len(legacy_values) == 1
    enforce = mode == "enforce"
    # DN2026_0146: 서로 일치해도 있어야 할 세션이 아니면 완료 세션으로 인정하지 않는다.
    expected = expected_session(now).isoformat()
    completed_current = completed_session == expected
    effective = (completed_session if completed_current else None) if enforce else (legacy["spy_change"] if legacy_match else None)
    repeat = None
    completed_repeat = None
    if previous_session:
        repeat = effective == previous_session if effective else None
        completed_repeat = completed_session == previous_session if completed_current else None
    return {
        "guard_version": VERSION,
        "mode": mode,
        "run_time_new_york": ny.strftime("%Y-%m-%d %H:%M"),
        "legacy_sessions": legacy,
        "completed_sessions": completed,
        "in_progress_bar_dropped": dropped,
        "equity_session_match": completed_match,
        "completed_session_date": completed_session,
        "expected_session_date": expected,
        "effective_session_date": effective,
        "previous_session_date": previous_session,
        "repeat_of_previous": repeat,
        # shadow 관찰용: enforce 였다면 일어났을 일
        "would_block": not completed_match or not completed_current,
        "would_skip": bool(completed_repeat),
    }
