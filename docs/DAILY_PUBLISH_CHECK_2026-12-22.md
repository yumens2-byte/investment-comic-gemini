# 당일 미발행 점검 (2026-12-22, ICG 잔여 과제 E)

마스터 결정: 2026-12-22 "E 먼저, D는 다음" · "설계대로 개발 시작". DN 번호는 결정 레지스터 등재 시 부여.

## 1. 배경 (실측)

| 항목 | 내용 |
|---|---|
| Watchdog 범위 | `workflow_run` 완료 이벤트 중 `conclusion != success` 만 알림. 예약 미발화는 감지 불가 |
| 12-19 예약 | cron 21:37Z → 실제 시작 00:53Z (+3시간 16분), 체인 성공·발행 |
| 12-22 예약 | cron 21:37Z → 12-22 00:15Z 확인 시점까지 미발화 |
| 생략 회차 | 12-14·12-16·12-17 예약 실행 success, gate=`same_session_as_previous` → 회차 없음, 알림 없음 |

## 2. 판정 (`scripts/check_daily_publish.classify`)

대상 날짜 D = KST 당일. 조회: `episode_assets`(episode_date=D), `daily_snapshots.data_quality.market_session`(snapshot_date=D),
GitHub Actions run 목록(생성 시각 D-1 21:00Z ~ D KST 자정; Run Market·Resume·Publish).

| 순서 | 코드 | 조건 |
|---|---|---|
| 1 | `published` | D 회차 중 status=published |
| 2 | `in_progress` | Run Market·Resume·Publish 중 진행 중(queued 등) run 있음 |
| 3 | `not_fired` | 구간 안 Run Market 예약(schedule) run 0건 (수동 실행은 세지 않음) |
| 4 | `run_failed` | 마지막 예약 run conclusion≠success (Watchdog 이 이미 알림) |
| 5 | `stalled` | 회차 행 있음, 미발행, 진행 중 run 없음 |
| 6 | `skipped_same_session` | market_session mode=enforce, repeat_of_previous=true, 회차 없음 |
| 7 | `no_episode_unknown` | 그 외 (실행 성공, 생략 기록 없음, 회차 없음) |

## 3. 점검 시각과 알림 규칙 (`should_alert`)

| cron (UTC) | KST | slot | 알림 코드 |
|---|---|---|---|
| `30 1 * * 2-6` | 화~토 10:30 | first | not_fired |
| `30 4 * * 2-6` | 화~토 13:30 | mid | not_fired · stalled · skipped_same_session · no_episode_unknown |
| `30 9 * * 2-6` | 화~토 18:30 | final | published 외 전부 |
| workflow_dispatch | — | manual | published 외 전부 (`notify=true` 일 때만 발송, 기본 false) |

상태를 저장하지 않으므로 같은 사유가 시각마다 반복 알림될 수 있다(하루 최대 3회).

## 4. 구성

- `.github/workflows/daily_publish_check.yml` — 권한 `contents: read`, `actions: read`. 알림은 Watchdog 과 같은 내부 채널(`TELEGRAM_PAID_CHANNEL_ID`).
- `scripts/check_daily_publish.py` — 조회 전용(DB 쓰기 0건). 조회 실패·자격 증명 누락은 실패 종료 → Watchdog 알림.
- `notify_watchdog.yml` 감시 목록에 `🔎 Daily Publish Check` 추가.
- 발행 경로(`engine/publish/`, `run_publish.py`, `publish_preflight.py`, 발행 SQL) 변경 없음 → 발행 코드 가드 해제 불필요.
- 자동 재실행 없음(알림만). 재실행은 유료 단계 비용이 들어 별도 결정 사항.

## 5. 한계

- 점검기도 cron 이라 지연·미발화될 수 있다. 3회 모두 미발화되면 감지 불가.
- (2026-12-23 DN2026_0146 해소: 공급사 지연은 STEP 2 실패 → `run_failed`, `skipped_same_session`은 휴장일·이미 발행한 세션만) 거래소 달력이 없어 미국 휴장일 생략과 D형(yfinance 직전 봉) 생략을 구분하지 못한다 → `skipped_same_session` 알림(ℹ️)을 보고 마스터가 판단. 잔여 과제 D 착수 시 보완.

## 6. 시험

- `tests/test_daily_publish_check.py`: 판정 7개 코드·경계, 시각 규칙, 날짜 구간, 워크플로 계약, DB 쓰기 금지.
- 운영 재생(GitHub run 목록 부분만 실제 API): 12-17 → skipped_same_session, 12-19 → published, 12-22 → not_fired.
- 병합 후 첫 확인: `workflow_dispatch`(notify=false)로 오늘 날짜 판정 확인.
