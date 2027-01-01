# 변경 이력

## 2027-01-01 — 이미지 복구 중 Gemini 한도 소진 대응

배경: 01-01 Run Market(run 53073521253)이 패널 5 `PROHIBITED_CONTENT` 거절로 STEP 6 실패. 검토 복구(run 53102265995)는 패널 5 호출이 HTTP 429로 거절됐고, 복구 워크플로에 OpenAI 폴백 설정이 없어 호출이 `unknown`으로 남아 이후 실행이 모두 차단됐다.

- `image_recovery.yml`: Run Market과 같은 OpenAI 폴백 설정 4개 전달
- `run_market` v1.31.2 / `gemini_client`: 같은 회차·revision의 원장에 `QUOTA_EXHAUSTED` 기록이 있으면 Gemini를 다시 부르지 않고 OpenAI로 재개(패널당 3회 한도 보존)
- 폴백을 쓸 수 없을 때의 보류 동작, 콘텐츠 거절 보류 정책, DB 스키마, 발행 경로 파일 변경 없음

## 2026-12-24 — 종가 이중화 (DN2026_0147)

- `secondary_close` v1.0.0 신규: FRED NASDAQCOM·VIXCLS, Cboe VIX 공식 파일, FMP SPY(`FMP_API_KEY` 등록 시). 요청한 날짜 값만 반환
- `market_fetcher` v1.4.0: 직전 세션 종가를 Yahoo와 둘째 채널로 교차 확인(다르면 중단), 최신 종가도 Yahoo 경로가 모두 비면 둘째 채널 사용, 일봉 조회가 통째로 실패해도 복구 시도
- `run_market.yml`·`market_source_probe.yml`: 선택 Secret `FMP_API_KEY` 전달. enforce 모드에만 적용

## 2026-12-24 — 직전 거래일 봉 누락 복구 (DN2026_0146 후속)

배경: 12-24 07:48 KST Run Market(run 51456733385)이 STEP 2 실패. Yahoo 가 12-22 봉을 다음 날에도 채우지 않아 12-23 등락률의 직전 종가가 없었다. 12-23 반영분은 이 경우를 차단만 했다.

- `market_fetcher` v1.3.0: 바로 앞 거래일 봉이 빠지면 1일 조회의 전일 종가로 보정(최신 세션 시각 + 직전 세션 5분봉과 0.1% 이내, enforce만)
- `run_market` v1.31.1: 로그 `filled` 에 직전 종가 보정 포함
- `market_source_probe`: 직전 세션 종가 근거 기록

## 2026-12-23 — 있어야 할 미국 세션 기준 판정·빈 최신 봉 보정 (DN2026_0146)

배경: 12-23 Run Market 1차는 Nasdaq 12-22·SPY 12-21로 STEP 2 실패, 재실행은 둘 다 12-21이라 정렬 통과 후 같은 세션 반복으로 조용히 생략(실행 결과는 success, 회차 없음). 12-16도 같은 형태.

- `market_session` v1.1.0: NYSE 거래일·조기 폐장 계산(기존 의존성 pandas 사용), `expected_session`. 판정에 `expected_session_date` 추가, 있어야 할 세션이 아니면 반복으로 보지 않고 `would_block`
- `market_fetcher` v1.2.0: 정렬 기준을 두 지수의 최댓값 → 있어야 할 세션으로 변경, 직전 거래일 봉 확인, 첫 수집 실패 종목도 재조회, 빈 최신 봉을 정규장 가격으로 보정(SPY·Nasdaq·VIX, enforce만)
- VIX는 새벽 거래로 정규장 가격이 다음 세션으로 넘어가면 전일 종가를 5분봉과 대조해 사용
- VIX 정규장 가격은 VIX 산출 종료(16:15) 기준으로 판정, `requirements.txt` yfinance 하한 1.9.0(운영 설치 버전과 같음)
- `yfinance_client.regular_market_quote`·`previous_close_quote` 추가
- 운영 러너 실측(12-23 20:58 KST, DB 쓰기 없음): SPY·Nasdaq 12-22 일봉 종가 null, VIX 12-22 봉 없음 확인
- `run_market` v1.31.0: 로그와 실패 메시지에 기준 세션·보정 항목 표시
- `check_daily_publish` v1.0.1: 생략 알림 문구 정정
- `market_source_probe`: 최신 봉·정규장 가격 근거(`session_evidence`) 기록, DB 쓰기 없음
- shadow 모드의 발행 값, 워크플로, Variable, 발행 경로 파일 변경 없음

## 2026-12-22 — 당일 미발행 점검 (ICG 잔여 과제 E)

배경: Watchdog 은 실행된 run 의 실패만 알린다. 12-19 예약 +3시간 16분 지연, 12-22 예약 미발화, 12-14·12-16·12-17 같은 세션 생략은 알림이 없었다.

- 신규 `daily_publish_check.yml` (🔎 Daily Publish Check): KST 화~토 10:30·13:30·18:30, 조회 전용, 내부 채널 알림
- 신규 `scripts/check_daily_publish.py` v1.0.0: 미발행 사유 7개 코드 판정(`classify`), 점검 시각별 알림(`should_alert`)
- `notify_watchdog.yml` v1.2.0: 감시 목록에 `🔎 Daily Publish Check` 추가, 한계 주석 갱신
- 문서: README 예약 시간표를 DN2026_0143 기준으로 갱신(Run Market `37 21 * * 1-5`, Resume·Publish 체인), 발행 날짜 가드·세션 가드·Watchdog 문서에 변경 주석, 신규 [docs/DAILY_PUBLISH_CHECK_2026-12-22.md](docs/DAILY_PUBLISH_CHECK_2026-12-22.md)
- 발행 경로 파일 변경 없음 → 발행 코드 가드 수동 해제 불필요. 자동 재실행 없음

## 2026-12-19 — 예약 체인·cron 이동 (DN2026_0143) · 세션 반복 판정 기준 변경 (DN2026_0144)

배경: 2026-12-15~12-18 정상 예약 발행 0건. cron 실행 지연(+4h~+20h)으로 Publish 가 KST 자정을 넘겨 당일 회차 규칙에 걸림(12-15 회차 누락), cron 16:36Z 가 미국 정규장 진행 중이라 지연·수동 실행과 세션이 엇갈려 같은 세션 반복으로 생략(12-18).

- `run_market.yml`: cron `36 16 * * 0-5` → `37 21 * * 1-5`(KST 화~토 06:37, 뉴욕 일봉 확정 뒤). preflight 가 `episode_id` 출력. 예약·live·유료 단계 실행 성공 시 `Chain → Resume` step 이 `resume_episode.yml` 을 `trigger=chain`·`episode_id`·`expected_artifact_run_id` 로 호출
- `resume_episode.yml`: cron 제거. 입력 `trigger`(manual/chain)·`expected_artifact_run_id` 추가. chain 은 idle 규칙(`--scheduled`)과 원본 run 대조 적용, 조립 성공 시 `publish_sns.yml` 을 같은 `episode_id`·`trigger=chain`·`channels=all` 로 호출. permissions `actions: write`
- `publish_sns.yml`: cron 제거. 입력 `trigger` 추가. 발행 코드 가드·channels=all 강제는 `trigger=chain`, confirm=YES 는 `trigger=manual` 이 받음. chain 은 episode_id 필수(날짜 자동 선택 없음)
- `run_resume` v1.1.0: `--expected-artifact-run-id` — DB `artifact_run_id` 가 호출한 Run Market run 과 다르면 중단
- `run_market` v1.30.0: `_previous_market_session` 이 직전 스냅샷 대신 episode_date 이전 마지막 `published` 회차의 스냅샷 세션을 반환(DN2026_0144)
- 운영 DB: `ICG-2026-12-15-001` `assembled` → `discarded`(마스터 결정, 코드 변경 아님)
- 수동 실행 경로는 기존과 동일(수동 Run Market 은 체인 호출 없음, 수동 Publish 는 confirm=YES)
- 발행 경로 파일(`engine/publish/`·`run_publish.py`·`publish_preflight.py`·발행 SQL) 변경 없음 → 발행 코드 가드 수동 해제 불필요
- 테스트: ruff 0건, pytest 2153 passed × 2 (기준 2132, 신규 21건, `test_dn2026_0134` 1건 trigger 계약으로 갱신), actionlint 0건

## 2026-12-05 — 스토리 방향 shadow: 전투 결과 구간 대칭화 (DN2026_0142)

- `story_direction` v1.1.0: 전투 결과를 SPY 상대 강도의 대칭 구간으로 판정(±1.5 승·패, ±0.5 전술 승리·빌런 일시 우세, 붕괴는 −3.0 미만만). Notion 전투 상수를 읽지 않음
- 기록 항목 `driver_adverse` 추가, `balance` 제거
- `market_intensity` 1.0.1: 주식 지표의 변화 값은 SPY·Nasdaq 중 강도가 큰 쪽 것을 기록
- shadow 기록 실패 로그에 예외 원문 대신 형식 이름만 출력
- 기존 회차 결정·전투 결과·발행물 변화 없음(shadow)

## 2026-12-05 — 스토리 방향 1단계: shadow 기록 (DN2026_0141)

- 신규 `engine/analysis/market_intensity.py`: 세션 단위 묶기, 직전 60세션 대비 지표별 상대 강도, 주도 지표, 등급(전투·교전·관측)
- 신규 `engine/narrative/programming.py`: 주간 편성(전투 주 3회·연속 2회 상한, 액션 하한, 암호화폐 주도일은 교전까지)
- 신규 `engine/narrative/story_direction.py`: 주도 지표별 빌런, SPY 방향 기반 결과, 기록 조립
- `engine/analysis/reader.get_market_history`, `scripts/run_market._story_direction_shadow`: STEP 3에서 계산해 `analysis_ctx_json.story_direction`에 기록
- 신규 Variable `STORY_DIRECTION_MODE` (`shadow`·`enforce`, 미등록 시 `shadow`). 1단계는 어느 값이든 기존 회차 결정·전투 결과를 바꾸지 않음
- 테스트: ruff 0건, pytest 2116 passed × 2 (신규 59건, 운영 197행 재생 포함)
- 문서: [docs/STORY_DIRECTION_SHADOW_2026-12-05.md](docs/STORY_DIRECTION_SHADOW_2026-12-05.md)

## 2026-12-04 — 시장 데이터 세션 가드 (DN2026_0138, PR #143, main d153856)

- 신규 `engine/data/market_session.py`: 뉴욕 16:15 전의 당일 봉을 진행 중으로 판정
- `market_fetcher`: 완료 세션 값 계산, SPY·Nasdaq 세션 정렬(`align_equity_sessions`, 재조회 2회 × 20초)
- `critical_fallback_resolver`: `no_fallback_fields` 인자 — `spy_change`·`nasdaq_change`·`vix`는 전날 스냅샷에서 복사하지 않음(enforce)
- `check_major_event_gate`: 직전 회차와 같은 세션이면 `same_session_as_previous`로 유료 단계 생략(enforce)
- 신규 Variable `MARKET_SESSION_GUARD_MODE` (`shadow`·`enforce`, 미등록 시 `shadow`). shadow는 기존 값으로 진행하고 판정만 `data_quality.market_session`에 기록
- 테스트: ruff 0건, pytest 2057 passed × 2 (신규 53건)
- 문서: [docs/MARKET_SESSION_GUARD_2026-12-04.md](docs/MARKET_SESSION_GUARD_2026-12-04.md)

## 2026-12-04 — 운영 DB 정리 (DN2026_0137)

- 과거 미발행 `assembled` 회차 5건(2026-04-16 #3, 05-02, 05-04, 05-10, 10-20)의 `episode_assets.status`를 `discarded`로 변경. 코드 변경 없음

## 2026-12-03 — Publish SNS 발행 대상 날짜 가드 (DN2026_0134, PR #142, main fab0e9c)

- 발행 대상 자동 선택을 KST 당일 회차로 제한. 선택 로직을 `scripts/resolve_episode.select_today_target`으로 통합
- `resolve_episode --scheduled`: 당일 행 없음·당일 발행 완료는 성공 종료, 당일 미완성 상태는 실패 종료
- `run_publish` 무입력 실행의 `image_generated` 자동 선택 제거
- `resolve_episode`·`run_publish`·`publish_preflight`에 `VERSION` 상수와 시작 로그 추가
- 테스트: ruff 0건, pytest 2004 passed × 2 (신규 31건)
- 문서: [docs/PUBLISH_TARGET_DATE_GUARD_2026-12-03.md](docs/PUBLISH_TARGET_DATE_GUARD_2026-12-03.md)

---

# ICG Character Engine v1.0.0 — 릴리즈 노트

## 날짜: 2026-04-22

## 테스트 결과
- ruff check: PASS × 2회 (line-length=100)
- pytest: 46/46 PASS × 2회
- GitHub 실제 레포 크로스 체크 완료 (curr_row 컬럼 정합)

---

## 신규 파일

### engine/character/
| 파일 | 설명 |
|------|------|
| `character_engine.py` | 4종 캐릭터 등장 조건 판단 (curr_row 기반) |
| `story_state_manager.py` | story_state_json 로드/저장 (icg_table() 패턴) |
| `prompt_builder.py` | 게스트 캐릭터 Claude 프롬프트 빌더 |

### scripts/
| 파일 | 설명 |
|------|------|
| `run_market_step3_story.py` | step_analysis() Step 3-Story 삽입 독립 모듈 |

### engine/narrative/
| 파일 | 설명 |
|------|------|
| `prompt_tpl_patch.py` | prompt_tpl.py 수정 가이드 (guest_character_prompt 추가) |

---

## 영역별 캐릭터 지원 현황

| 캐릭터 | 데이터 | 상태 | 트리거 조건 |
|--------|--------|------|------------|
| SENTINEL YIELD | us10y, yield_curve | ✅ 활성 | yield_curve<-0.5 또는 us10y≥4.5% |
| CRYPTO SHADE | crypto_basis_state, btc_sentiment_state | ✅ 활성 | state 불일치 또는 극단 상태 |
| SECTOR PHANTOM | top_etf_ticker, etf_ranks | ⏸️ 대기 | daily_snapshots에 ETF 데이터 없음 |
| MOMENTUM RIDER | spy_sma50, spy_sma200 | ⏸️ 대기 | daily_snapshots에 SMA 데이터 없음 |

---

## GitHub 반영 순서

### Step 1: engine/character/ 신규 파일 3개 업로드
```
engine/character/__init__.py  (빈 파일)
engine/character/character_engine.py
engine/character/story_state_manager.py
engine/character/prompt_builder.py
```

### Step 2: scripts/ 파일 1개 업로드
```
scripts/run_market_step3_story.py
```

### Step 3: engine/narrative/prompt_tpl.py 수정
prompt_tpl_patch.py의 가이드 참조:
- render_user_prompt()에 guest_character_prompt: str = "" 파라미터 추가
- template.render()에 guest_character_prompt=guest_character_prompt 추가

### Step 4: scripts/run_market.py Step 3-Story 삽입
```python
# analysis_upsert() 완료 직후, ctx = {...} 조립 직전
_guest_prompt, _story_state, _guest_characters = ("", {}, [])
try:
    from scripts.run_market_step3_story import run_step3_story
    _guest_prompt, _story_state, _guest_characters = run_step3_story(
        curr_row=curr_row, episode_date=episode_date
    )
except Exception as _e:
    logger.warning("[Step 3-Story] 실패 (계속): %s", _e)

# ctx = { ... } 에 추가:
"guest_character_prompt": _guest_prompt,
"_story_state": _story_state,
"_guest_characters": _guest_characters,
```

### Step 5: step_narrative/persist 완료 후 저장
```python
try:
    from scripts.run_market_step3_story import save_step3_story_state
    save_step3_story_state(
        episode_date=episode_date,
        outcome=ctx["battle_result"].get("outcome", "DRAW"),
        vix=curr_row.get("vix") or 0.0,
        story_state=ctx.get("_story_state", {}),
        guest_characters=ctx.get("_guest_characters", []),
    )
except Exception as _e:
    logger.warning("[Step 3-Story-Save] 실패 (계속): %s", _e)
```

### Step 6: pyproject.toml known-first-party 확인
```toml
[tool.ruff.lint.isort]
known-first-party = ["engine", "scripts"]
```

---

## Supabase (적용 완료)
```sql
-- icg.daily_analysis 컬럼 (이미 적용)
story_state_json JSONB
```
