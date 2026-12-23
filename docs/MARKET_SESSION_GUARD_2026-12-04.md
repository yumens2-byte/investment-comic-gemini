# 시장 데이터 세션 가드 (2026-12-04, DN2026_0138)

반영: PR #143 → main `d153856` (2026-12-04 11:26 KST). 기본 모드는 shadow다.

## 1. 배경 (운영 실측 2026-10-21 ~ 12-04, 39회차)

| 문제 | 실측 |
|---|---|
| 지수 간 세션 혼합 | 11-25 회차: SPY는 11-23 세션(+4.71%), Nasdaq·VIX는 11-24 세션. 실제 SPY 11-24 종가 변화는 −0.49% |
| 장중 수집 | 12-04 회차: 뉴욕 목요일 13:26 수집. 진행 중인 12-03 봉이 종가로 저장됨 |
| 같은 세션 반복 | 월요일 6회와 11-27(추수감사절 다음 날)이 직전 회차와 같은 세션으로 발행됨 |
| 전날 등락률 복사 | 결측 시 fallback이 전날 스냅샷의 `spy_change`·`nasdaq_change`를 그대로 복사 |

수집은 일봉의 마지막 행을 종가로 썼고, 필수값 게이트는 값의 존재만 확인했다.

## 2. 규칙

1. **완료 세션만 종가로 쓴다.** 뉴욕 시각으로 당일 날짜의 봉이고 16:15 이전이면 진행 중으로 본다.
2. **SPY·Nasdaq·VIX는 있어야 할 세션이어야 한다 (2026-12-23 DN2026_0146 변경).** 기준은 미국 거래일로
   계산한 가장 최근 완료 세션이다(이전: 두 지수 중 더 최근 세션). 등락률은 바로 앞 거래일 종가 대비여야 한다.
   - 최신 봉의 종가가 비었거나 봉이 없으면 yfinance 메타데이터의 정규장 가격(`regularMarketPrice`)으로 채운다.
     그 가격의 시각이 해당 세션의 정규장 마감(16:00, 조기 폐장일 13:00, VIX는 14분 뒤) 이후일 때만 쓴다.
     채운 값은 `source_status.*.close_source=regular_market_price`로 남는다.
   - VIX는 뉴욕 새벽에도 거래돼 정규장 가격이 다음 세션으로 넘어간다. 이때는 1일 조회의 전일 종가를 쓴다
     (`chart_previous_close`). 가격 시각이 바로 다음 거래일이고 그 세션 마지막 5분봉과 1% 이내일 때만 인정한다.
   - 최신 봉은 있는데 바로 앞 거래일 봉이 빠졌으면 1일 조회의 전일 종가로 채운다(2026-12-24 추가). 가격 시각이
     최신 세션이고 직전 세션 마지막 5분봉과 0.1% 이내일 때만 인정하며 `previous_close_source`로 남는다.
   - **종가 이중화 (DN2026_0147, `engine/data/secondary_close.py`)**: 공급사가 다른 채널에서 같은 날짜의 종가를 얻는다.

     | 종목 | 직전 세션 종가 | 최신 세션 종가 |
     |---|---|---|
     | Nasdaq | Yahoo 전일 종가 ↔ FRED NASDAQCOM | Yahoo 일봉 → 정규장 가격 → FRED(다음 날 13:40 KST 이후) |
     | VIX | (사용 안 함) | Yahoo 일봉 → 정규장 가격 → 전일 종가 → Cboe 공식 파일 → FRED |
     | SPY | Yahoo 전일 종가 ↔ FMP | Yahoo 일봉 → 정규장 가격 → FMP(5분봉과 0.1% 이내일 때만) |

     직전 세션 종가는 두 채널 값이 모두 있으면 0.1% 이내로 맞아야 하고, 다르면 쓰지 않는다. 한쪽만 있으면 그 값을 쓴다.
     SPY 둘째 채널은 Secret `FMP_API_KEY`가 있을 때만 동작한다(없으면 조회하지 않음).
     FMP 나스닥 값은 마감 뒤 장중 값에 멈춘 사례(12-23)가 있어 쓰지 않는다.
     전일 종가는 배당 조정 전 값이라 SPY 배당락일에 보정되면 등락률이 배당만큼 낮게 나온다.
   - 맞지 않는 종목은 20초 간격으로 2회 다시 받고, 끝까지 다르면 결측으로 돌려 CriticalDataGate가 STEP 2를 중단한다.
3. **`spy_change`·`nasdaq_change`·`vix`는 전날 스냅샷에서 복사하지 않는다.**
4. **직전 회차와 같은 세션이면 유료 단계를 생략한다.** STEP 3.5 게이트가
   `gate_source=same_session_as_previous`로 `should_run_expensive=false`를 낸다.
   수동 실행은 기존처럼 게이트를 거치지 않는다.

적용 대상은 미국 주식 지수(SPY, ^IXIC)와 VIX다. 유가·BTC·환율은 24시간 가까이 거래되어 대상이 아니다.

## 3. 모드

Variable `MARKET_SESSION_GUARD_MODE`로 정한다. `run_market.yml`은
`${{ vars.MARKET_SESSION_GUARD_MODE || 'shadow' }}`로 받는다.

| 값 | 동작 |
|---|---|
| `shadow` (미등록·빈 값·알 수 없는 값 포함) | 기존 값으로 진행한다. 2절 규칙의 판정만 기록한다 |
| `enforce` | 2절 규칙을 적용한다 |

모드 판정은 `engine/data/market_session.guard_mode` 한 곳에서 한다.
비용 게이트는 환경변수가 아니라 스냅샷에 기록된 모드를 읽는다.

## 4. 기록

`icg.daily_snapshots.data_quality.market_session` (기존 JSONB 컬럼, DDL 없음)

| 키 | 의미 |
|---|---|
| `mode` | 이 스냅샷을 만든 모드 |
| `run_time_new_york` | 수집 시각(뉴욕) |
| `legacy_sessions` | 마지막 봉 기준 세션(SPY, Nasdaq) |
| `completed_sessions` | 완료 세션 기준 세션 |
| `in_progress_bar_dropped` | 진행 중 봉이 있었는지 |
| `equity_session_match` | 완료 세션 기준으로 SPY·Nasdaq이 일치하는지 |
| `expected_session_date` | 수집 시각에 종가가 있어야 할 세션 (DN2026_0146) |
| `effective_session_date` | 이 스냅샷의 값이 실제로 속한 세션. enforce에서는 있어야 할 세션일 때만 기록 |
| `previous_session_date` | episode_date 이전 마지막 `published` 회차의 스냅샷 세션 (2026-12-19 DN2026_0144 변경, 이전: 직전 스냅샷의 세션) |
| `repeat_of_previous` | 직전 회차와 같은 세션인지 |
| `would_block`, `would_skip` | enforce였다면 중단·생략됐을지 (shadow 관찰용) |

`data_quality.source_status.spy_change.completed_session`과 `nasdaq_change`의 같은 키에는
완료 세션 기준 값이 함께 남는다. 불일치로 결측 처리된 항목은 `status=session_mismatch`가 된다.

STEP 2 로그:

```
[MarketSession] v1.0.0 mode=shadow
[MarketSession] session=... completed=... dropped_in_progress=... match=... repeat=... would_block=... would_skip=...
```

## 5. enforce 전환

1. shadow로 2~3회 실행해 `would_block`·`would_skip`과 저장값을 외부 종가와 대조한다.
2. 실행 일정을 먼저 정한다. 현재 예약 시각(UTC 16:36)은 미국 정규장 중이다.
   39회차의 실제 수집 시각을 재생하면 현재 일정에서 enforce는 생략 8회, 중단 1회를 낸다.
3. 저장소 Variables에 `MARKET_SESSION_GUARD_MODE=enforce`를 등록한다.
4. 전환 뒤 첫 3회 실행 로그와 스냅샷 기록을 확인한다.

enforce에서는 공급사 지연으로 세션이 맞지 않는 날 Run Market이 STEP 2에서 멈춘다.
수동으로 다시 실행한다.

## 6. 되돌리기

Variable을 `shadow`로 바꾸거나 삭제하면 다음 실행부터 기존 동작으로 돌아간다.
코드를 되돌릴 때는 병합 커밋 `d153856`을 revert한다.

## 7. 한계

- 거래일은 pandas 휴장일 규칙으로 계산한다(NYSE 2026~2028 공식 일정과 대조, DN2026_0146). 임시 휴장은 담지 않아
  그날은 STEP 2가 중단된다. 사람이 확인한 뒤 Variable을 `shadow`로 바꿔 실행한다.
- SPY·Nasdaq의 정규장 가격 보정은 다음 정규장이 열리기 전까지만 가능하다. 그 뒤에는 가격 시각이 새 세션으로 넘어가 중단된다.
- 조기 폐장일(13:00)에 13:00 ~ 16:15 사이 실행되면 직전 세션을 쓴다.
  틀린 값은 아니고 한 세션 늦은 값이다.
- 대본의 기준일 표기와 대본 수치의 원 데이터 대조는 다루지 않는다.
- `--date`로 과거 날짜를 지정해도 yfinance 수집은 현재 값을 받는다(기존 동작).

## 8. 구성

| 파일 | 역할 |
|---|---|
| `engine/data/market_session.py` | 모드 파서, 진행 중 봉 판정, 판정 요약 |
| `engine/data/market_fetcher.py` | 완료 세션 값 계산, `align_equity_sessions` |
| `engine/data/critical_fallback_resolver.py` | `no_fallback_fields` 인자 |
| `scripts/run_market.py` | STEP 2에서 모드 적용·VIX 세션 대조·기록 |
| `scripts/check_major_event_gate.py` | `apply_session_repeat` |
| `tests/test_dn2026_0138_market_session_guard.py` | 53건 |

반영 시점 전체 회귀: `ruff check . --line-length=100` 0건, `pytest tests/` 2057 passed × 2.
