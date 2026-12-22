# Publish SNS 발행 대상 날짜 가드 (2026-12-03, DN2026_0134)

반영: PR #142 → main `fab0e9c` (2026-12-03 21:47 KST)

## 1. 배경

발행 대상 자동 선택 3곳 모두 날짜 조건이 없었다. 당일 회차가 `assembled`가 아닌 날에는
가장 최근의 과거 `assembled` 행이 발행 대상이 될 수 있었고, 운영 DB에는 2026-04-16 ~ 10-20의
미발행 `assembled` 행 5건이 남아 있었다.

## 2. 규칙

> **2026-12-19 변경 (DN2026_0143)**: Publish SNS 예약(cron)은 제거되었다. 예약 회차는 Resume 가
> `trigger=chain` 과 `episode_id` 를 넘겨 호출하며, chain 은 `episode_id` 가 없으면 실패한다
> (날짜 자동 선택 없음). 아래 표의 "예약 실행" 열은 chain 이 `--scheduled` 로 호출될 때의
> 판정 규칙으로 남아 있고, "예약 시각(UTC 21:06)" 설명은 변경 전 기록이다.

자동 선택은 **KST 당일 회차만** 대상으로 한다. 선택 로직은
`scripts/resolve_episode.select_today_target` 한 곳이며 `run_publish`·`publish_preflight`는 위임만 한다.

| 당일 회차 상태 | 예약 실행(`--scheduled`) | 수동 실행(`episode_id` 미입력) |
|---|---|---|
| `assembled` | 선택 (`today_assembled`) | 선택 |
| 행 없음 | 성공 종료 (`no_episode_today`), publish job 생략 | 실패 종료 |
| `published` | 성공 종료 (`already_published_today`), publish job 생략 | 실패 종료 |
| 그 외(`narrative_done` 등) | 실패 종료 (`today_episode_not_ready:<상태>`) | 실패 종료 |

- 같은 날짜에 회차 번호가 여러 개면 `assembled` 중 번호가 가장 큰 것을 고른다.
- KST 날짜는 `zoneinfo`의 `Asia/Seoul`로 계산한다. `publish_sns.yml`에는 `TZ` 설정이 없고,
  예약 시각(UTC 21:06)의 UTC 날짜는 KST 날짜보다 하루 앞선다.
- 사유 코드는 `reason=` 출력과 job summary에 남는다.

## 3. 과거 회차 발행

과거 날짜 회차는 자동으로 선택되지 않는다. Publish SNS를 수동 실행하면서
`episode_id`(예: `ICG-2026-12-02-001`)를 직접 입력한다. 이 경로의 동작은 변경 전과 같다.

`run_publish`를 `--episode`·`--date` 없이 직접 실행할 때의 `image_generated` 자동 선택은 제거했다.

## 4. 운영 유의

- **발행 코드 가드**: `scripts/run_publish.py`, `scripts/publish_preflight.py`, `engine/publish/`,
  `docs/sql/narrative-publication-state.sql`을 바꾸면 병합 뒤 첫 예약 발행이
  `Publish code change guard`에서 차단된다. 수동 발행(`confirm=YES`) 1회로 기준이 갱신된다.
  2026-12-04 예약 발행이 이 가드로 차단됐고 같은 날 수동 발행으로 해소됐다.
- **알림 공백**: Run Market이 실행되지 않은 날은 "행 없음"으로 성공 종료되어 알림이 없다.
  당일 미발행 감시는 후속 과제다.
- **`discarded` 상태**: 2026-12-04에 과거 미발행 `assembled` 5건의 `status`를 `discarded`로 바꿨다
  (DN2026_0137). 코드가 쓰지 않는 값이며, 본편 경로는 `published`·당일 `assembled`·`image_generated`만 조회한다.

## 5. 워크플로 호출 형태

`publish_sns.yml`의 Resolve 스텝은 옵션을 명령과 같은 줄에 둔다.
`tests/test_deployment_cli_contract.py`가 워크플로의 `python -m scripts.*` 줄을 읽어 실제 CLI 옵션과
대조하므로, 옵션을 배열 변수나 다른 줄로 옮기면 해당 모듈이 검사에서 빠진다.

## 6. 검증

- 테스트: `tests/test_dn2026_0134_publish_target_date_guard.py` (31건)
- 반영 시점 전체 회귀: `ruff check . --line-length=100` 0건, `pytest tests/` 2004 passed × 2
- 첫 실행: dry_run 47109480534, live 47241905257(12-04 회차 자동 선택·발행)
