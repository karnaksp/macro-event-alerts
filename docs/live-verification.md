# Live-стек и оптимизация

Проверено 30 октября 2026 и повторно 21 декабря 2026 (миграция на Vultr). Реальные API и Telegram проверялись отдельно от offline tests; credentials и chat ID исключены из этого отчёта.

## Пояснения Gemini для релизов и пересмотров (22 декабря 2026)

- Добавлен модуль `src/macro_event_alerts/llm.py` (`GeminiExplainer`, `build_prompt`, `append_market_impact`), необязательная секция `llm` в `contracts/v1/config.schema.json` и `config.live.yaml`, хелпер `llm_explainer()` в `config.py` (в `dry_run`/replay всегда возвращает `None`) и fail-open обогащение в `deliver_outbox()` (`live.py`) с сохранением `message_text` + `llm_status`/`llm_model` в outbox до отправки в Telegram.
- Аутентификация через заголовок `x-goog-api-key` (ключ не попадает в URL, ошибки и логи); резервная модель `gemini-2.5-flash` на случай сбоя `gemini-flash-lite-latest`.
- Локальные проверки: `uv run --locked pytest -q` — **406 passed**; `scripts/validate_contracts.py` — PASS (`4 schemas, 6 positive fixtures, 1 config, 23 negative cases`); `validate-config --config config.live.yaml` — `{"valid": true, "dry_run": false}`; `git diff --check` — чисто.
- На Vultr (`3430abb` → `3156c82`): `GEMINI_API_KEY` перенесён по SSH-пайпу в `/opt/macro-event-alerts/.env` (`chmod 600`, без вывода значения), пересобран образ (`sha256:eb7db0ed…af1d`), контейнер перезапущен.
- Read-only live-превью Gemini из контейнера на примере `US.CB.CONSUMER_CONFIDENCE` (`92,2` vs `111,8`, prev `102,4`, без отправки в Telegram): `EXPLAINER_ACTIVE=True`, `LLM_MODEL=gemini-flash-lite-latest`, `LLM_ERROR=None`, блок `💡 Что это значит для рынков` корректно встроен перед строкой `Период:` с HTML-экранированием.
- Во время деплоя выявлен и исправлен отдельный баг в `Store.prune_history()` (`storage.py`): при суточной очистке 103–107 МБ БД оконные подзапросы `row_number() OVER (...)` переполняли 16 МБ `/tmp` tmpfs (`OperationalError: database or disk is full`). Метод переписан на выборку через индекс `observation_history` и пакетное удаление по 500 строк; в `compose.yaml` добавлен `SQLITE_TMPDIR: /data`.
- Финальная проверка после `3156c82`: контейнер `Up 29 seconds (healthy)`, в логах чистые `live_tick` без ошибок; `validate-config` — `{"valid": true, "dry_run": false}`; `health` — `{"healthy": true, "mode": "live", "heartbeat_age_seconds": 0, "telegram_ready": true, "sources_ready": true}`; все **11 провайдеров** `init=1`, `error=None`, `quarantine=0` (`observations=42160`, `events=437`, `outbox=127`: `delivered=119`, `dead_letter=8`). Живые тестовые сообщения в Telegram не отправлялись.

## Расширение источников для трейдинга (21 декабря 2026)

- Добавлены официальные адаптеры `ecb` (`EA.ECB.DEPOSIT.RATE=2.75%`, `EA.ECB.MAIN_REFINANCING.RATE=2.9%` на `2026-12-17`, 2 запроса) и `boe` (`GB.BOE.BANK_RATE=4%` на `2026-12-17`, 2 запроса) с `deduplicate_releases` и контролем задержки 300 с.
- BLS batch расширен с 11 до 15 рядов (14 уникальных series ID, 1 POST/fetch, бюджет `3/24`): добавлены `US.AHE.MOM` (`2026-11`: `0.2%`), `US.AHE.YOY` (`2026-11`: `3%`), `US.LFPR.RATE` (`2026-11`: `61.8%`), `US.JOLTS.JOB_OPENINGS` (`2026-10`: `7739000` чел./вакансий).
- MQL5 (`1` запрос/fetch) расширен до 5 регионов (`US`, `CN`, `EA`, `GB`, `JP`), включая 16 новых рядов США (ADP, Continuing Claims, Durable Goods, Industrial Production, CB Confidence, Michigan sentiment + 1Y/5Y inflation, Philly Fed, Empire State, Chicago PMI, EIA Crude Oil Stocks Change в `млн барр.`), 10 рядов Великобритании и 9 рядов Японии.
- Добавлен второй контракт Polymarket: `polymarket_fed_hold` (`3215012`, «без изменений ставки ФРС в январе 2027»).
- Локальные проверки: `uv run --locked pytest -q` — **399 passed**; `scripts/validate_contracts.py` — PASS (`4 schemas, 6 positive fixtures, 1 config, 23 negative cases`); `validate-config --config config.live.yaml` — `{"valid": true, "dry_run": false}`; `git diff --check` — чисто.
- На Vultr (`047f0cc`): пересобран `amd64`-образ (`sha256:62f723a6…59cc`), offline `scripts/docker_smoke.py` — PASS (`7 events / 6 dry_run`). После перезапуска с backup БД: все **11 провайдеров** `initialized: 1`, `error: null`, `quarantine: 0` (`bls`: 32 obs, `ecb`: 2 obs, `boe`: 1 obs, `mql5_web`: 23 obs, `polymarket`: 1 obs, `polymarket_fed_hold`: 1 obs; `bea`, `fed`, `eurostat`, `cbr`, `xoomar` — без ошибок). `delivered_attempts=0`, `delivered=117` (тихий baseline без спама историей). Нагрузка: `1.33%` CPU, `24.65 MiB / 256 MiB` RAM, `incy-xray.service` — `active`. Временный backup удалён после проверки.

## Миграция на Vultr и исправление багов (21 декабря 2026)

- Исправлены парсеры `bea.py` (многоколоночные таблицы `Advance`/`Second`/`Third Estimate` — реальный `GDP Second Estimate 2026-Q3 = 4.3%`) и `fed.py` (фраза `by <step> percentage point(s) to <lower> to <upper> percent` — `2026-12-09`, upper `4.25%`, midpoint `4.125%`).
- Оптимизированы чтения истории SQLite: `app.py` запрашивает `store.history()` только для `scenario`-событий в пределах окна сравнения; `release_watch.py` проверяет `already_published`/`already_queued` до обращения к истории и использует ранний выход `Store.has_observation_before()`. Добавлен суточный `Store.prune_history(retention_days=7)` с сохранением `subject_state`, наблюдений из `events`, самого раннего witness для контроля задержек и последнего backfill для сводок.
- В `config.live.yaml` истёкший декабрьский контракт Polymarket (`3215006`) заменён на активный январский (`3215013`, повышение ставки ФРС на 25 б.п., до `2027-01-28T04:59:00Z`).
- Ветка `main` синхронизирована с `feature/official-macro-sources` и merge PR #8 (`origin/main`), исправления запушены в `main` (`80e24b3`).
- Проверки локально: `uv run --locked pytest -q` — **394 passed**; `scripts/validate_contracts.py` — PASS (`4 schemas, 6 positive fixtures, 1 config, 23 negative cases`); `validate-config --config config.live.yaml` и `git diff --check` — PASS.
- На Vultr (`incy-usa-newyork`, Ubuntu 24.04 x86_64) установлены `docker.io 29.1.3`, `docker-compose-v2 2.40.3`, `docker-buildx 0.30.1`. `incy-xray.service` остался `active`. Собран образ `macro-event-alerts:local` (`amd64`, manifest `sha256:1b370d6595527b9ab4c02bf74b6ab9e644ba8a3b79e272aa0b2ccdc40133e0fd`); offline `scripts/docker_smoke.py` — PASS (`UID 10001`, без credentials, `7 events / 6 dry_run`).
- Повреждённая `state.db` (**541 МБ**, `290 735` observations, ошибка `database disk image is malformed` в `raw_responses`) пересобрана в чистую базу (**48 МБ**, `29 678` observations, `661/661` нужных `raw_responses`, `corrupt_skipped=0`, `subject_state=224`, `events=424`, `outbox=124`, `quarantine=0`, `PRAGMA integrity_check=ok`, `PRAGMA foreign_key_check=[]`) и перенесена с проверкой SHA-256 (`3fab1f77…ed3b`). `.env` перенесён по SSH-пайпу (`chmod 600`), read-only `telegram-check` — `ok: true` (`@pump_fond_bot`).
- После `docker compose up --no-build -d alerts` на Vultr: контейнер `healthy` (`1.69%` CPU, `26.38 MiB / 256 MiB` RAM), `health` завершается за ~3 с (`healthy: true, telegram_ready: true, sources_ready: true`). Все 8 провайдеров без ошибок (`error: null`, `quarantine: 0`): `bls` (25 obs, budget `2/24`), `bea` (9 obs), `fed` (2 obs), `mql5_web` (10 obs), `polymarket` (1 obs), `xoomar`, `cbr`, `eurostat`. Старые пропущенные релизы корректно подавлены (`stale_source_timestamp`), доставлена одна актуальная ревизия `US.GDP.QOQ.ANNUALIZED 2026-Q3` (`3.4 → 4.3`, `message_id=5027`).
- Старое развёртывание на локальной QEMU-ВМ (`macro-event-alerts-alerts-1`, образ, `/opt/macro-event-alerts`, `/var/lib/macro-event-alerts`, временные копии) и локальный `.env` удалены.

## Расширение официальных источников после ECI

Проверено 30 октября 2026 в 17:57 CET; совместимость старого state дополнительно проверена в 18:03 CET:

- Финальный `uv run --locked pytest -q`: **388 passed**. Новые проверки покрывают точные source mappings, пропущенные базы/периоды, JSON-stat dimensions, parsing BEA/Fed, первый новый период после тихого baseline, одинаковый факт из derived/reported, несовместимые определения, частично опубликованный BLS batch, предварительное резервирование бюджета при HTTP failure/restart и обновление старых XOOMAR identities.
- `uv run --locked python scripts/validate_contracts.py`: PASS — 4 schemas, 6 positive fixtures, 1 config, 23 negative cases. Live config, Compose и `git diff --check` — PASS.
- Финальный образ прошёл `docker compose build alerts` и offline restart smoke: PASS, UID10001, credentials отсутствуют, два replay-процесса сохраняют 7 events и 6 dry-run jobs. После обнаружения несовместимости старого state добавлена регрессия, выполнены повторные full suite/build/smoke для исправления.
- Реальный read-only fetch нового образа с обычным TLS: BLS — 45 observations / 11 published за один POST; Eurostat — 32 / 9 за пять запросов; BEA — 9 / 5 за три; Fed — 2 / 2 за два. Все 88 observations прошли contract validation. Future schedules учитываются отдельно от опубликованных фактов.
- SQLite backup через штатный read-only backup API, `quick_check=ok`; перед переключением сделан ещё один финальный backup. На финальной копии базы без сети и Telegram credentials загрузка тех же 88 наблюдений сохранила events/outbox/quarantine **23 / 1 / 0**, event IDs не изменились; исторических delay warnings нет.
- После `docker compose up --no-build -d alerts` новые live providers успешно initialized: BLS в 16:57:02 UTC, Eurostat 16:57:04, BEA 16:57:06, Fed 16:57:07. Для всех `error=null`, `quarantine=0`; первый tick `delivered_attempts=0`, `telegram_ready=true`. CBR, MQL5 и Polymarket также продолжили успешные опросы.
- CLI health: `healthy=true`, `telegram_ready=true`, `sources_ready=true`. Events/outbox/quarantine остались **23 / 1 / 0**. Ручного Telegram сообщения не отправляли.
- Диагностические запросы включены в сохранённый расход: BLS 9 (ранние 5, два исследовательских, один container probe, один live); Eurostat 10, BEA 6, Fed 4. Общий BLS budget 24/day сохранён. Предыдущий образ удержан как `macro-event-alerts:before-official-expansion`.

В старом live state оставались два XOOMAR active pointers: NFP в thousands и Fed с текстовым meeting period. Они могли обойти сравнение с canonical units/date и дать ложное ожидание при будущем факте другого источника. Startup теперь убирает только эти obsolete pointers, сохраняя observations/events/outbox/quota; ETag сбрасывается для свежего canonical baseline. Отдельный offline прогон на новой копии production DB сохранил 3115 observations и events/outbox/quarantine23/1/0, убрал ровно два pointers и не изменил расход запросов. Повторный startup идемпотентен. После финального restart в18:03CET XOOMAR прочитал5 observations без304/quarantine/доставок; CLI health healthy=true.

Официальные источники покрывают 29 canonical rows: BLS 11, Eurostat 9, BEA 5, Fed 2, CBR 2. Все правила результатов включают delay 300 и deduplication. Китай, PMI, ECB decisions, retail/claims США остаются на прежнем календарном источнике. Для DOL проверен только opt-in parser: live выключен из-за устаревшего факта. Census требует зарегистрированный ключ, регистрации не выполнялись.

Будущий новый релиз ещё не наблюдался, его фактическая задержка не измерена. BLS/Eurostat расписания являются проверенным снимком и требуют продления. Eurostat API документирует два обновления в сутки; API polling не доказывает мгновенную публикацию. См. [точные mappings и ограничения](sources.md).

## ECI: основной BLS и контроль задержки

Обновлено 30 октября 2026 в 17:35 CET после инцидента: MQL5 вернул пустой ActualValue/Processed=0 в 36 опросах после 13:30 CET, включая 16:30:30. Первый факт 0,8% получен в 16:35:38; единственная попытка Telegram завершилась в том же tick до 16:35:49. Это свидетельство задержки получения ответа MQL5, без доказательства причины его кеширования или времени обновления сайта.

- `uv run --locked pytest -q`: **294 passed**. Проверены BLS series/period/числа, границы 299/300 секунд, restart, отказ HTTP, первый успех нового источника во время активного ожидания, fallback, одинаковые факты, расхождения и последующий официальный пересмотр.
- `uv run --locked python scripts/validate_contracts.py`: PASS, 4 schemas, 6 positive fixtures, 1 config, 23 negative cases.
- `uv run --locked macro-event-alerts validate-config --config config.live.yaml`, `docker compose config --quiet`, `git diff --check`: PASS.
- `docker compose build alerts`: собран один новый образ. Один `docker run --network none ... scripts/docker_smoke.py` подтвердил non-root, отсутствие credentials и сохранность replay после двух процессов.
- SQLite backup сделан штатным backup API с read-only соединения; `PRAGMA quick_check=ok`. На копии существующего live state выполнена offline репетиция с synthetic BLS response: новые BLS baseline не изменили events/outbox и не создали историческое предупреждение.
- Прямые HTML/RSS BLS и зеркало DOL возвращали HTTP 403 из контейнера. Официальный JSON endpoint `https://data.bls.gov/publicAPI/v2/timeseries/data/CIS1010000000000Q` доступен и вернул Q3=0.8, Q2=0.9. Статическое расписание проверено по официальному календарю до 2027-Q3, без вычисления дат по кварталу.
- После `docker compose up --no-build -d alerts` первый live tick **2026-10-30 16:34:35 UTC / 17:34:35 CET**: `bls.observations=5`, `quarantine=0`, `delivered_attempts=0`, `telegram_ready=true`. BLS `initialized=1`, `error=null`; сохранены actual 2026-Q3=0.8 и четыре будущих выпуска.
- Events/outbox/quarantine после подключения остались **22 / 1 / 0**. Ранее отправленный ECI не повторялся. Для консервативного учёта сегодняшних диагностических API-запросов перед стартом зарезервированы 4 запроса в provider_state; первый live запрос довёл счётчик до 5.

Теперь `eci-results` выбирает BLS/MQL5 с сохранением отдельных source records. Одинаковое уже поставленное в очередь значение не дублируется; отличающееся значение помечается расхождением, а не официальным пересмотром другого источника. `macro.delayed` через 300 секунд означает отсутствие полученного факта; предупреждение появляется один раз на заранее наблюдавшийся выпуск. Поздний факт содержит отставание от календарного времени.

Тестового сообщения в live Telegram в этой работе не отправляли. Доставка будущего нового BLS-релиза и фактическая задержка обновления BLS API пока не измерены. Интервал 5 минут действует в течение 90 минут ожидания после настроенного релиза; вне окна — 6 часов с пробуждением к ближайшему релизу. BLS budget 24/сутки соответствует ограничению unregistered API 25/сутки; регистрации, платной подписки и ключа нет. Проверенное расписание необходимо продлевать и сверять при переносах.

## Выполнено

- `uv run --locked pytest -q`: **237 passed**. Включены fake Telegram, HTML templates/escaping, outcome labels, API mapping fixtures, durable retry/restart, quotas и v1→v2 migration.
- Contract validator: 4 schemas, 6 positive fixtures, 1 config, 23 negative cases — PASS.
- Одна Alpine-сборка и один offline smoke container: два replay-процесса сохранили те же 7 event IDs, checkpoint и 6 dry-run jobs.
- `docker compose up --no-build -d alerts`: запущен проверенный image, отдельный live volume.
- Первое live polling: XOOMAR 6, MQL5 13, Polymarket 1 наблюдение; quarantine 0, ошибки источников отсутствуют.
- `telegram-check`: token и доступ к supergroup подтверждены после добавления бота пользователем.
- `telegram-test`: **delivered**, Telegram message ID **2505**. Отправлен один явно обозначенный контрольный снимок реальных сохранённых данных.
- Live health: healthy=true, telegram_ready=true, sources_ready=true.
- После переработки шаблонов тот же message ID 2505 обновлён через editMessageText: API подтвердил HTML entities (bold, italic, text_link) и link_preview_options.is_disabled=true. Проверка через Telegram Desktop подтвердила отдельные блоки и отсутствие превью. Новое сообщение не отправлялось.
- Formatter tests проверяют десятичную запятую, %/п.п./тыс. чел., null и 0, период, CET/CEST, экранирование HTML и цену сценария меньше 1%. Fake sender проверяет plain jobs предыдущей версии и новые HTML jobs; Polymarket сохраняет название выбранного исхода.

На первом проходе domain events/outbox равны нулю: существующие данные загружаются как baseline. Контрольное сообщение не выдаётся за новый macro release. Последующие изменения автоматически проходят detector, rules и durable sender; приход нового релиза в будущем не объявляется уже проверенным фактом.

## Измерение образа

| Версия | Размер Docker image |
| --- | ---: |
| P1 Python slim + format extras | 223 313 483 байт |
| Live Alpine + только нужные зависимости | 86 588 778 байт |
| Снижение | 61,23% |

Это локальный uncompressed image size для Linux arm64. Кросс-платформенные musl wheels подтверждены; GitHub CI выполняет свой smoke на Ubuntu runner. Размер compressed registry layers отличается.

## Сокращение повторов

Раньше два workflow запускались на push ветки и PR: 4 workflow runs, до 4 Python installs и 2 image builds на одном изменении. Теперь один CI на PR, одна установка Python-зависимостей, один image build с BuildKit cache. Изменения документации не требуют тяжёлых jobs; superseded run отменяется. Отдельный main push сохраняет проверку интеграции.

В runtime config проверяется при старте, JSON Schema registry кешируется, external observations валидируются на входе. Health использует ограниченные запросы к schema/heartbeat/provider state вместо `quick_check`, count таблиц и полного списка UUID. Полная диагностика остаётся в явном `status`.

## Границы

MQL5 web экспериментален; reference period отсутствует в listing и не выводится из даты релиза. XOOMAR не предоставляет consensus. Polymarket использует настоящий book timestamp, midpoint и market-aggregate liquidity; цена исхода не является опросом трейдеров. Платные источники и торговые ключи не используются.

Telegram имеет at-least-once semantics: network timeout может дать повтор сообщения после восстановления. Старые chat/topic jobs сохраняются без перенаправления. Dead-letter учитывается и сохраняется, но отдельного operator CLI для retry пока нет.


## Расширенная сводка и новые показатели

- Добавлены 9 MQL5-серий: headline/core PPI MoM/YoY, retail/headline и ex-autos MoM, initial claims, ISM manufacturing/services. Соответствие единиц и названий проверено по первичным страницам MQL5, ссылки — в docs/sources.md. Release/revision и forecast-change правила включены.
- Лимит сводки в 3 значения удалён. Опубликованные результаты/котировки и ещё не опубликованные выпуски выбираются отдельно; источник каждой строки сохраняется целиком, без заимствования forecast/previous из другого наблюдения.
- Одноразовый read-only API запрос MQL5 за 31 день назад/0 вперёд вернул 29 исторических фактов по 21 серии. Единственный запрос предварительно учтён в существующем daily budget. Импорт выполнен в остановленном worker с существующим volume, без Telegram credentials, через _ingest(is_backfill=true).
- Проверены инварианты импорта: live subject_state, events, outbox, subscriptions и polling checkpoints не изменились; после импорта worker запущен снова. Ручная сводка читает latest backfill отдельно от live baseline.
- В момент проверки в базе были все 23 поддерживаемые макросерии, по 22 — опубликованные факты; все 9 новых рядов присутствовали. Quarantine=0, live health healthy=true.
- Сводка доставлена в 3 частях: message2505 обновлён, message2538/2539 отправлены с паузой 3 секунды. API подтвердил delivered, HTML entities и отключённые previews для каждой части. Длины в момент проверки: 3764/2550/3590 UTF-16 units, каждая меньше 4096.
- Новые tests проверяют отображение более3рядов, отдельный будущий forecast без потери прошлого actual, нулевые значения, исключение cancelled, целые HTML-блоки/пагинацию, latest backfill без изменений baseline, остановку ручной отправки при ошибке, PMI в пунктах и claims в людях.


## Китай, Россия и еврозона

Проверено 30 октября 2026:

- Каталог содержит 10 CN и 14 EA серий по первичным MQL5-страницам. Для RU добавлены ключевая ставка и CPI y/y по официальным страницам ЦБ. Число mappings не выдаётся за доступность факта: CN GDP/безработица и 3 EA PMI сейчас отсутствуют в полученном календаре.
- Два публичных запроса MQL5 (история 31 день и обычное окно 2/14) вернули 93 наблюдения:22 US, 7 CN, 11 EA уникальных рядов. Они импортированы как backfill с проверкой неизменности live baseline/events/outbox/checkpoints.
- CBR HTTPS в Docker с обычной проверкой сертификатов вернул 3 валидных наблюдения: текущая ставка, явно датированное следующее заседание, последний месяц CPI. Два ряда RU реально присутствуют. Запросы предварительно учтены; источник initialized=1/error=null после нормального polling.
- Все 4 источника initialized=1/error=null, quarantine 0, health healthy=true. Нет dependency/CA overrides или отключения проверки сертификатов.
- Полная ручная сводка содержит 9 страниц с отдельной нумерацией регионов. Новые 6 страниц доставлены без повторной отправки США:2562/2563 Китай,2564/2565 Россия,2566/2567 еврозона. Каждый API-ответ подтвердил delivered и отключённые previews. Длины всех страниц: 3766/2552/3592/1912/1349/603/436/3061/1936 UTF-16 units, все меньше 4096.
- Новые tests покрывают географию/валюты, общие slug, обычный GDP CN/EA против annualized US, NBS PMI, разные ставки ЕЦБ, изоляцию стран в сводке, CBR parser/timezone, резервирование двух запросов и новый CPI-месяц после live baseline. Полный набор 237 tests и контрактная проверка PASS; финальный image прошёл offline restart smoke.

CBR source_updated_at без явного offset/Z не нормализуется по часам будущего заседания: это разные поля. Исторический footer сохраняется в raw; newest observations используют консервативное неизвестное время. Консенсус, российские GDP/PMI и числовые N/D не синтезируются.
