# 🍌 Investment Comic Gemini (ICG)

미국 시장·매크로·암호화폐 데이터 → 결정론 분석 → Claude 서사 → Gemini 이미지 → PIL 조립 → X/Telegram 자동 발행 파이프라인.

## 문서

상세 시스템 문서, 환경변수 목록, 설계 원칙, Supabase 스키마는 Notion에서 관리합니다.

📖 **[ICG 시스템 상세 문서 (Notion)](https://www.notion.so/3439208cbdc381f29dede581caaa12f8)**

레포 안의 운영 문서:

- [Publish SNS 발행 대상 날짜 가드](docs/PUBLISH_TARGET_DATE_GUARD_2026-12-03.md) — 자동 선택은 KST 당일 회차만
- [시장 데이터 세션 가드](docs/MARKET_SESSION_GUARD_2026-12-04.md) — 완료 세션·세션 일치·같은 세션 반복 (기본 shadow)
- [당일 미발행 점검](docs/DAILY_PUBLISH_CHECK_2026-12-22.md) — 미발행 사유 분류·점검 시각별 알림 (조회 전용)
- [스토리 방향 1단계](docs/STORY_DIRECTION_SHADOW_2026-12-05.md) — 시장 강도·주간 편성 판정 기록 (shadow, 발행물 변화 없음)
- [CRITICAL 데이터 fallback 설계](docs/RUN_MARKET_CRITICAL_DATA_FALLBACK_DESIGN_2026-06-20.md)
- [Publish SNS dry-run 안전장치](docs/webtoon-quality/publish-sns-dry-run-v3.md)
- [미국시장 Invest Universe 스토리·캐릭터 동작 품질 고도화 상세 분석](docs/US_INVEST_UNIVERSE_STORY_ACTION_QUALITY_AUDIT_2026-08-23.md)
- [미국시장 Invest Universe 스토리·퍼포먼스 품질 고도화 상세 설계](docs/US_INVEST_UNIVERSE_STORY_PERFORMANCE_DETAILED_DESIGN_2026-08-23.md)

`docs/`의 나머지 문서는 작성일 기준의 설계·분석 기록입니다. 변경 이력은 [CHANGELOG.md](CHANGELOG.md)를 봅니다.

## 빠른 실행

```bash
# 전체 파이프라인
python -m scripts.run_market --stage all

# CI와 같은 검사 (Python 3.11)
ruff check . --line-length=100
python -m pytest tests/ -v
```

## GitHub Actions (본편)

| 워크플로우 | 역할 | 예약 (UTC) | KST |
|-----------|------|-----------|-----|
| `📊 Run Market` | 일일 파이프라인 (STEP 2~6) | `37 21 * * 1-5` | 화~토 06:37 |
| `🔄 Resume Episode` | PIL 조립 (STEP 7) | 예약 없음 — Run Market 성공 시 체인 호출 | — |
| `🚀 Publish SNS` | SNS 발행 (STEP 8) | 예약 없음 — Resume 성공 시 체인 호출 | — |
| `🔎 Daily Publish Check` | 당일 미발행 점검·알림 (조회 전용) | `30 1,4,9 * * 2-6` (3개 cron) | 화~토 10:30·13:30·18:30 |
| `🐕‍🦺 Watchdog` | 위 워크플로우 실패 알림 | workflow_run | — |
| `✅ CI` | 코드 품질 검사 | push·PR | — |

GitHub 예약 실행은 수 시간 늦게 시작되거나 발화하지 않을 수 있습니다(실측 12-19 +3시간 16분). 예약 시각은 시작 보장 시각이 아닙니다.
예약 체인(DN2026_0143): Run Market(예약·live·유료 단계 성공) → Resume(`trigger=chain`) → Publish SNS(`trigger=chain`, `channels=all`).

## 운영 규칙 요약

- **발행 대상**: 체인(`trigger=chain`)은 Resume가 넘긴 `episode_id`만 발행합니다. 수동 실행에서 `episode_id`를 비우면 KST 당일 `assembled` 회차만 고릅니다. 과거 회차는 `episode_id`를 직접 입력합니다.
- **당일 미발행 알림**: `🔎 Daily Publish Check`가 KST 당일 발행 여부를 조회해 미발행 사유(예약 미발화·생략·멈춤 등)를 Watchdog과 같은 내부 채널로 알립니다. 재실행은 하지 않습니다.
- **발행 코드 가드**: `engine/publish/`, `scripts/run_publish.py`, `scripts/publish_preflight.py`, `docs/sql/narrative-publication-state.sql`을 바꾸면 병합 뒤 첫 회차는 수동 발행(`confirm=YES`)이 필요합니다.
- **시장 세션 가드**: `MARKET_SESSION_GUARD_MODE`(Variable)가 `shadow`(기본)면 판정만 기록하고, `enforce`면 있어야 할 완료 세션 값만 씁니다. 최신 일봉이 비면 정규장 가격으로 보정하고, 보정하지 못하면 STEP 2에서 중단합니다(DN2026_0146).
- **실행 모드**: Run Market·Publish SNS의 `dry_run` 입력은 `auto`·`true`·`false`입니다. 시험 실행은 `true`를 명시합니다.
