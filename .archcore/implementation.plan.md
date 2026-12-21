---
title: "План реализации Macro Event Alerts"
status: draft
tags:
  - "macro-alerts"
---

## Goal

Довести опубликованные контракты до первого запускаемого Docker-релиза с проверенными API-адаптерами и Telegram-доставкой. P1 и live-ядро P2–P5 реализованы и проверены; расширение покрытия, operator tooling и релиз P6 остаются дальнейшей работой. Готовность offline replay не означает готовность live API и Telegram sender.

## Declared Delta

- create — требования нового сервиса: product.prd.md.
- create — контракт наблюдений и событий: events.spec.md и JSON Schema.
- create — контракт адаптеров и подписок: providers-and-rules.spec.md и пример конфигурации.
- create — контракт outbox и Telegram: telegram-delivery.spec.md.
- create — фазовый backlog реализации, критерии приёмки и ограничения источников.
- create — P1 runtime: `@src/macro_event_alerts/`, `@tests/`, `@config.replay.yaml`, `@examples/replay/`.
- create — Docker/Compose и runtime CI: `@Dockerfile`, `@compose.yaml`, `@.github/workflows/runtime.yml`.
- amend — shared validation, timestamp consistency, документация статуса и проверок P1.

## Tasks

### P0 — План и контракты (подготовлены)

- [x] Зафиксировать scope и границы готовности: `@README.md`, `@docs/architecture.md`.
- [x] Сохранить матрицу доступа и ограничений: `@docs/sources.md`.
- [x] Подготовить JSON Schema и синтетические fixtures: `@contracts/v1/`, `@examples/`.
- [x] Добавить конфигурационный пример и локальную/CI проверку: `@config.example.yaml`, `@scripts/validate_contracts.py`, `@.github/workflows/contracts.yml`.
- [x] Создать личный публичный репозиторий и issues P1–P6; факт публикации проверяется отдельно от runtime.

### P1 — Сквозной replay и Docker

- [x] Worker/replay, migrations, detector, rules и dry-run: `@src/macro_event_alerts/`; verification: `@tests/`.
- [x] Docker replay, non-root, read-only FS, state volume: `@Dockerfile`, `@compose.yaml`.
- [x] Fixtures и границы контрактов связаны: `@examples/replay/demo.jsonl`, `@config.replay.yaml`, `@tests/test_replay.py`, `@tests/test_runtime_boundaries.py`; evidence: `@docs/p1-verification.md`.

### P2 — Бесплатные результаты макростатистики

- [x] Проведена проверка XOOMAR, добавлены адаптер, fixtures и mapping: `@src/macro_event_alerts/providers.py`, `@tests/fixtures/providers/xoomar_calendar.json`.
- [x] Реализованы общий request budget, scheduler, freshness и provider checkpoint: `@src/macro_event_alerts/live.py`, `@src/macro_event_alerts/storage.py`.
- [ ] Добавить FXMacroData USD как дополнительный adapter с подтверждённой задержкой/квотой из `@docs/sources.md`.
- [x] Подключены официальные BLS, BEA, Federal Reserve, Eurostat и ЦБ РФ (29 canonical rows); дальнейшее расширение (US retail/claims, Китай, PMI, решения ЕЦБ) — по подтверждённым источникам.

### P3 — Обновления прогнозов

- [x] Проверен экспериментальный MQL5 web endpoint и timezone, реализован opt-in adapter: `@src/macro_event_alerts/providers.py`, `@config.live.yaml`.
- [x] Сохраняются forecast snapshots, origin и fixtures по `@contracts/v1/observation.schema.json`.
- [ ] Официальный MT5 bridge оценить отдельной задачей; не добавлять скрытую зависимость Windows в Linux Docker MVP.

### P4 — Изменения рыночных сценариев

- [x] Выбран конкретный Polymarket outcome с сохранением resolution criteria (актуальный контракт: январь 2027, `3215013`).
- [x] Реализованы public metadata/price adapter и фильтры качества/окна: `@src/macro_event_alerts/polymarket.py`, `@src/macro_event_alerts/engine.py`.
- [x] Проверены placeholder, stale last trade и пустой book: `@tests/test_polymarket.py`.
- [ ] Kalshi и CME оставить расширениями после первого релиза; доступ/лицензию CME проверить отдельно.

### P5 — Telegram sender и эксплуатация

- [x] Реализованы renderer, durable outbox, retry и dead_letter: `@src/macro_event_alerts/render.py`, `@src/macro_event_alerts/telegram.py`, `@src/macro_event_alerts/live.py`.
- [x] Проверены Telegram failures fake transport, crash/restart и миграции: `@tests/test_telegram.py`, `@tests/test_live.py`.
- [x] Добавлены health, source freshness, outbox age, redacted logs и retention `state.db`: `@src/macro_event_alerts/storage.py`, `@src/macro_event_alerts/cli.py`.
- [ ] Добавить operator CLI для ручного retry `dead_letter`.

### P6 — Первый релиз и подключение

- [x] Сверены фактические capability включённых адаптеров в `@docs/sources.md`.
- [ ] Провести установку из чистого clone, Docker replay и перезапуск volume.
- [x] Подключены Telegram chat/topic и API credentials; проверен read-only `telegram-check` и live-доставка (`@docs/live-verification.md`).
- [ ] Выпустить tag и опубликованный Docker image digest после сверки implementation с контрактами.

## Acceptance Criteria

| Этап | Проверяемое доказательство закрытия |
| --- | --- |
| P0 | Ссылка GitHub, 6 issues, passing validator и workflow с доступным логом |
| P1 | Записанные Docker replay command/result; состояние SQLite до/после рестарта; список принятых event ID |
| P2 | Raw fixtures, mapping серий, capability report и журнал расхода общего request budget |
| P3 | Fixture последовательности forecast snapshots с origin, периодом и временными метками |
| P4 | Зафиксированный market/outcome и resolution hash; отчёт quality/window проверок |
| P5 | Fake transport transcript с 429/5xx/ok:false/timeout/401/403; журнал восстановления outbox |
| P6 | Чистая установка, release tag, digest образа, перечень поддержанных источников и результат разрешённого smoke test |

P1 выполнен. Live polling XOOMAR/MQL5/Polymarket и Telegram sender работают; полное покрытие всех источников/серий, operator tooling и release packaging продолжаются. Документы draft проходят принятие после рассмотрения владельцем; plan закрывается после проверки всех задач.

## Dependencies

P1 зависит от контрактов P0; P2, P3, P4 зависят от P1 и могут разрабатываться параллельно. P5 зависит от core/outbox P1 и не требует готовности всех адаптеров. P6 зависит от P2/P4/P5; P3 входит в первый релиз только если экспериментальная интеграция прошла проверки, иначе capability forecast явно выключена.

Перед live подключением нужны Telegram token/chat ID и выбранный scenario contract. Доступность MQL5 web, покрытие серий, условия API и фактическая задержка остаются внешними ограничениями. Автоматическая покупка данных не входит в план.

Live-реализация: `@src/macro_event_alerts/live.py`, `@src/macro_event_alerts/providers.py`, `@src/macro_event_alerts/polymarket.py`, `@src/macro_event_alerts/telegram.py`; рабочая конфигурация: `@config.live.yaml`; доказательства: `@docs/live-verification.md`.
