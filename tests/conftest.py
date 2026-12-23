"""
tests/conftest.py
ICG character 엔진 전용 mock — engine.common.supabase_client만 모킹
engine.common.notion_loader 등 무거운 의존 없음
"""
from __future__ import annotations

import sys
from unittest.mock import MagicMock

import pytest

# ── engine.common.supabase_client mock ───────────────────
_mock_table = MagicMock()
_mock_table.select.return_value = _mock_table
_mock_table.update.return_value = _mock_table
_mock_table.eq.return_value = _mock_table
_mock_table.limit.return_value = _mock_table
_mock_table.execute.return_value = MagicMock(data=[])

_mock_sb_module = MagicMock()
_mock_sb_module.icg_table = lambda table_name: _mock_table
sys.modules["engine.common.supabase_client"] = _mock_sb_module


@pytest.fixture(autouse=True)
def _no_live_market_quote(monkeypatch):
    """STD-TEST-14: 종가 보정(DN2026_0146·0147)이 테스트에서 실제 외부 채널을 부르지 않게 한다."""
    from engine.data import secondary_close, yfinance_client

    monkeypatch.setattr(secondary_close, "dated_close", lambda *args, **kwargs: None)

    monkeypatch.setattr(yfinance_client, "regular_market_quote",
                        lambda *args, **kwargs: {"price": None, "time": None})
    monkeypatch.setattr(yfinance_client, "previous_close_quote",
                        lambda *args, **kwargs: {"price": None, "time": None,
                                                 "intraday_close": None})
