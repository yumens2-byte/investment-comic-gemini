"""
engine/analysis/reader.py
icg.daily_snapshots에서 최근 N일 데이터 로드.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def get_latest(n: int = 2) -> list[dict]:
    """
    icg.daily_snapshots에서 최신 N개 row를 내림차순으로 반환.

    Returns:
        row 딕셔너리 목록 (최신 → 과거 순서).
    """
    from engine.common.supabase_client import icg_table

    rows = (
        icg_table("daily_snapshots")
        .select("*")
        .order("snapshot_date", desc=True)
        .limit(n)
        .execute()
    )
    data = rows.data or []
    logger.info("[reader] daily_snapshots %d행 로드", len(data))
    return data


# DN2026_0141: 시장 강도 계산에 쓰는 컬럼만 읽는다.
MARKET_HISTORY_COLUMNS = (
    "snapshot_date,spy_change,nasdaq_change,vix,us10y,oil_wti,btc_usd,data_quality"
)


def get_market_history(n: int) -> list[dict]:
    """최근 N개 스냅샷의 시장 지표와 세션 기록을 내림차순으로 반환 (DN2026_0141)."""
    from engine.common.supabase_client import icg_table

    rows = (
        icg_table("daily_snapshots")
        .select(MARKET_HISTORY_COLUMNS)
        .order("snapshot_date", desc=True)
        .limit(n)
        .execute()
    )
    data = rows.data or []
    logger.info("[reader] daily_snapshots 시장 이력 %d행 로드", len(data))
    return data


def get_by_date(snapshot_date: str) -> dict | None:
    """특정 날짜 snapshot row 반환."""
    from engine.common.supabase_client import icg_table

    rows = (
        icg_table("daily_snapshots")
        .select("*")
        .eq("snapshot_date", snapshot_date)
        .limit(1)
        .execute()
    )
    return rows.data[0] if rows.data else None
