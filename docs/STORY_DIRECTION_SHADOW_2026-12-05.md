# 스토리 방향 1단계 — shadow 기록 (DN2026_0141)

기준 커밋: `666f69e` · 작성 2026-12-05

## 무엇을 하는가

회차 종류(전투·교전·관측)를 금리 수준 같은 절대 임계값이 아니라 **그날 시장이 최근 흐름에 비해 얼마나 움직였는지**로 정하는 규칙을 계산해, `daily_analysis.analysis_ctx_json.story_direction`에 기록합니다.

1단계는 기록만 합니다. 회차 종류·빌런·전투 결과는 기존 방식이 그대로 정하며, 발행물은 바뀌지 않습니다(`applied: false`).

## 규칙

| 구성 | 모듈 | 내용 |
|---|---|---|
| 시장 강도 | `engine/analysis/market_intensity.py` | 같은 미국 세션의 스냅샷을 하나로 묶고(값은 가장 나중 스냅샷), 지표별 당일 변화를 직전 60세션 표준편차로 나눔. 지표 중 최댓값이 강도, 그 지표가 주도 지표 |
| 등급 | 같은 모듈 | 2.5 이상 전투, 1.5 이상 교전, 미만 관측. 지표별 표본 20 미만이면 그 지표는 판정하지 않음 |
| 주간 편성 | `engine/narrative/programming.py` | 전투 주 3회 상한, 연속 2회 상한, 액션 없는 주는 마지막 세션을 교전으로 올림, 암호화폐 주도일은 교전까지 |
| 빌런·결과 | `engine/narrative/story_direction.py` | 금리 → 데트 타이탄, 유가 → 오일 쇼크 타이탄, 변동성 → 볼래틸리티 하이드라, 주식 → 알고리즘 리퍼. 전투 결과는 SPY 상대 강도 × 20을 기존 `resolve_outcome`에 넣음 |

지표: 주식(SPY·Nasdaq 등락률), 변동성(VIX 변화율), 금리(10년물 변화 bp), 유가(WTI 변화율), 암호화폐(BTC 변화율). 결측은 0으로 바꾸지 않고 그 지표만 뺍니다.

## 기록 항목

`status`(`ok`·`insufficient_history`·`current_snapshot_not_scored`·`no_sessions`·`error`), `mode`, `applied`, `session_date`, `snapshot_dates`, `intensity`, `driver`, `components`, `changes`, `tier`, `kind`, `programming_reason`, `week_battles`, `week_actions`, `episode_type`, `villain_id`, `spy_z`, `balance`, `outcome`, `skirmish_lean`, `legacy`(기존 방식이 정한 값).

실행 로그: `[StoryDirection] v1.0.0 mode=… status=… kind=… driver=… intensity=… reason=… applied=False`

## 설정

| 이름 | 종류 | 값 | 기본 |
|---|---|---|---|
| `STORY_DIRECTION_MODE` | Variable | `shadow` · `enforce` | 미등록 시 `shadow` |

1단계에서는 `enforce`를 넣어도 기존 결정을 바꾸지 않습니다. 적용은 2단계에서 구현합니다.

## 운영 데이터 재생 (2026-04-15 ~ 12-04, 스냅샷 197행)

| 구간 | 전투 | 교전 | 관측 |
|---|---|---|---|
| 전체 154세션 | 22 | 53 | 79 |
| 10-21 이후 31세션 | 9 | 10 | 12 |

편성 조정 10건(암호화폐 주도 8, 액션 하한 2). 주당 전투 최대 3회, 액션 없는 주 0.

## 알려진 한계

- 임계값(2.5·1.5), 결과 환산 계수(20)는 잠정값입니다. shadow 기록을 보고 조정합니다.
- 기존 결과 구간을 그대로 쓰면 SPY 상대 강도 −1.5 미만은 `SYSTEM_COLLAPSE`가 됩니다. 재생에서 전투 22회 중 6회가 해당합니다. 2단계 전에 구간을 다시 정해야 합니다.
- 가장 최근 세션이 주의 마지막인지는 금요일 세션 여부로 봅니다. 금요일이 휴장인 주는 액션 하한이 걸리지 않습니다.
- 세션 가드가 shadow인 동안에는 장중 수집 값이 그대로 들어옵니다.
- 시즌(승점·격파·퇴각)은 3단계 범위입니다.

## 되돌리기

PR 병합 커밋을 revert 합니다. DB 스키마 변경은 없고, 이미 기록된 `story_direction` 키는 다른 코드가 읽지 않습니다.
