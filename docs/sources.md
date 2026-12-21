# Источники и возможности

Проверено по документации поставщиков 30 октября 2026. Реализованы BLS macro API, BEA/Fed publications, Eurostat, XOOMAR, MQL5 web, CBR и Polymarket. Наличие API не означает подтверждённый SLA. Лицензия кода Apache 2.0 не даёт прав на перепубликацию данных поставщиков.

## Официальные источники остальных показателей

Включены 27 рядов BLS/BEA/Fed/Eurostat плюс два ранее включённых ряда Банка России. MQL5/XOOMAR остаются резервами там, где определения совпадают; forecast сохраняет своего поставщика. Все правила результатов имеют один контроль отсутствующего факта через 300 секунд для заранее наблюдавшегося выпуска.

| Источник | Проверенный mapping | Запросов за fetch |
| --- | --- | --- |
| BLS | ECI `CIS1010000000000Q`; CPI `CUSR0000SA0`/`CUSR0000SA0L1E` для SA MoM, `CUUR0000SA0`/`CUUR0000SA0L1E` для NSA YoY | Один POST для всех 11 рядов, общий budget 24/day |
| BLS | PPI final demand `WPSFD4`/`WPUFD4`; core без foods/energy `WPSFD49104`/`WPUFD49104` | В том же batch; `FD49116` исключает также trade и не подставляется |
| BLS | NFP `CES0000000001`: разность соседних уровней ×1000 людей; unemployment `LNS14000000`: опубликованный SA процент | В том же batch |
| BEA | Headline/core PCE MoM/YoY и real GDP QoQ SAAR из актуальных [публикаций](https://www.bea.gov/news/current-releases) | 3: index, PCE, GDP |
| Fed | [FOMC statement](https://www.federalreserve.gov/feeds/press_monetary.xml): upper bound и `(lower+upper)/2`, transformation=`range_to_midpoint` | 2: RSS, statement |
| [ECB](https://www.ecb.europa.eu/rss/press.html) | Решения ЕЦБ по депозитной и основной ставке (MRO), проверка порядка `deposit <= MRO <= MLF` | 2: RSS, press release |
| [Bank of England](https://www.bankofengland.co.uk/rss/news) | Решения BoE по Bank Rate с перекрёстной проверкой заголовка RSS и HTML | 2: RSS, summary |
| Eurostat | EA21: HICP `prc_hicp_minr`, GDP `namq_10_gdp`, unemployment `une_rt_m`, retail `sts_trtu_m`, industrial production `sts_inpr_m` | 5, по одному на dataset |

## Расширение покрытия для трейдинга (21 декабря 2026)

- **BLS batch расширен с 11 до 15 рядов (14 уникальных series ID, по-прежнему 1 POST/fetch и общий лимит 24/сутки):** добавлены `US.AHE.MOM` / `US.AHE.YOY` (`CES0500000003`, `index_to_mom` / `index_to_yoy`), `US.LFPR.RATE` (`LNS11300000`, `reported`) и `US.JOLTS.JOB_OPENINGS` (`JTS000000000000000JOL`, тыс. вакансий × 1000 → `persons`/`units`).
- **Официальные ЦБ:** добавлены адаптеры `ecb` ([RSS](https://www.ecb.europa.eu/rss/press.html)) и `boe` ([RSS](https://www.bankofengland.co.uk/rss/news)), оба резервируют 2 запроса и работают с `deduplicate_releases` + `delay_alert_seconds: 300` совместно с MQL5.
- **MQL5 (тот же 1 запрос/fetch):** добавлены 16 высокозначимых рядов США (`AHE`, `JOLTS`, `ADP`, `Continuing Claims`, `Durable Goods` headline/core, `Industrial Production`, `CB Consumer Confidence`, `Michigan` sentiment + 1Y/5Y inflation, `Philly Fed`, `Empire State`, `Chicago PMI`, `EIA Crude Oil Stocks Change` в `millions` баррелей), 10 рядов Великобритании (`GB`: Bank Rate, CPI/Core CPI, GDP MoM, Retail Sales, S&P Global PMI) и 9 рядов Японии (`JP`: BoJ Policy Rate, National/Tokyo Core CPI, GDP QoQ/YoY, Retail Sales, Industrial Production, Tankan Manufacturing).
- **Polymarket:** добавлен второй высоколиквидный контракт ФРС на январь 2027 — `3215012` («без изменений ставки», `polymarket_fed_hold`) в дополнение к `3215013` («повышение на 25 б.п.»).
- **DOL Claims:** повторная проверка 21.12.2026 из Vultr показала HTTP 403 (`oui.doleta.gov`), поэтому адаптер остаётся opt-in и выключенным; еженедельные заявки продолжают приходить через MQL5.

[BLS API FAQ](https://www.bls.gov/developers/api_faqs.htm) ограничивает anonymous API 25 запросами/сутки и 25 рядами на запрос. Budget общий, включая ошибки; опрос 5 минут ограничен 90 минутами после явно настроенного релиза, вне окна — 6 часов с пробуждением в назначенное время. Следующие три месячных цикла проверены по календарям [jobs](https://www.bls.gov/schedule/news_release/empsit.htm), [CPI](https://www.bls.gov/schedule/news_release/cpi.htm), [PPI](https://www.bls.gov/schedule/news_release/ppi.htm). Проверенный список дат нужно продлевать и сверять при переносах.

CPI/PPI MoM/YoY выводятся из точных индексов как `(current-base)/base*100`, округление half-up до 0.1, с сохранением input rows и transformation. [PPI mapping](https://www.bls.gov/ppi/fd-id/ppi-final-demand-intermediate-demand-aggregation-indexes-by-title-and-series-id.htm) и [правила вычисления](https://www.bls.gov/opub/hom/ppi/calculation.htm) проверены отдельно. В реальном ответе BLS October 2025 CPI отмечен как unavailable: без этой базы October 2026 YoY остаётся пустым, резерв может предоставить самостоятельный факт. Пропуск не заменяется соседним месяцем.

Eurostat использует EA21, а не EA20; с 2026 HICP перешёл на [ECOICOP2](https://ec.europa.eu/eurostat/web/hicp/information-data). Core `TOT_X_NRG_FOOD` исключает energy, food, alcohol, tobacco. GDP/retail/IP используют SCA, unemployment SA, HICP NSA. JSON-stat dimension codes и единицы проверяются; sparse missing не становится нулём. [API](https://ec.europa.eu/eurostat/web/user-guides/data-browser/api-data-access/api-introduction) документирует обновления в 11:00 и 23:00 CET, поэтому доступность API не обещает мгновенный факт. Даты/периоды из [календаря](https://ec.europa.eu/eurostat/news/euro-indicators/release-calendar) заданы явно с [временем 11:00 CET](https://ec.europa.eu/eurostat/about-us/impartiality-protocol); timezone Europe/Luxembourg преобразован в UTC. Flash/final и оценки GDP одного периода сохраняют identity и могут дать revision. [Повторное использование](https://ec.europa.eu/eurostat/web/main/help/copyright-notice) требует attribution.

BEA/Fed читаются через публичный HTML/RSS без регистрации. Embargo/release clock — scheduled_at, время фактического обновления неизвестно. BEA сообщает [следующий PCE-релиз](https://www.bea.gov/news/2026/personal-income-and-outlays-september-2026); новая дата GDP того же квартала не отменяет уже опубликованный факт. Период Fed — явная дата решения, XOOMAR meeting label нормализуется только после совпадения с scheduledAt. BEA/Fed опрашиваются раз в 5 минут; изменившаяся верстка даёт ошибку источника и сохраняет резерв.

Пока остаются MQL5: Китай, ISM/S&P PMI, ECB decisions, retail/claims США. [Census](https://content.govdelivery.com/accounts/USCENSUS/bulletins/41aaf23) требует зарегистрированный ключ; регистрации не выполнялись. DOL XML adapter реализован opt-in, но выключен: [публичная форма](https://oui.doleta.gov/unemploy/claims.asp) на 30.10 вернула последний числовой claims за 03.10. Дневные уровни ECB не идентифицируют неизменившееся решение заседания; неподтверждённые mapping/часы не выдумываются.

| Источник | Доступ | Данные | Место в плане / ограничения |
| --- | --- | --- | --- |
| [XOOMAR](https://xoomar.com/markets/api/calendar) | Без ключа, опубликовано 10 запросов/мин на IP | actual, prior, расписание | Live adapter включён; Consensus отсутствует; обновления могут запаздывать примерно на час и больше. Покрытие каждой серии проверяется отдельно. |
| [FXMacroData](https://fxmacrodata.com/documentation/quickstart) | Без ключа: USD, 90 дней, 100 запросов/сутки | Факт и предыдущий результат | Задержка 15 минут; бесплатные прогнозы отсутствуют. Бюджет делится между всеми сериями, повторами и страницами. |
| [MQL5 Calendar](https://www.mql5.com/en/docs/calendar) | Официальные функции внутри MT5 | actual, forecast, previous, revision | MT5 использует время торгового сервера и scale 10⁶. Это отдельный bridge, а не публичный Linux REST API. |
| [MQL5 web calendar](https://www.mql5.com/en/economic-calendar) | Общедоступный сайт | Поля календаря и прогнозов | Недокументированный HTTP endpoint `/economic-calendar/content`: эксперимент, явно включён в config.live.yaml; квоты/SLA не подтверждены. Web и MT5 timezone нельзя отождествлять. |
| [Polymarket](https://docs.polymarket.com/getting-started/api) | Public market data без credentials | Метаданные исходов, цены, стакан | Live scenario adapter: точный market/outcome ID, правила разрешения, midpoint/last trade, спред и ликвидность. Это рыночная цена отдельного контракта. |
| [Kalshi](https://docs.kalshi.com/getting_started/quick_start_market_data) | Несколько публичных REST endpoints без ключа | events, markets, orderbook | Следующий scenario adapter. Не предполагаем анонимный доступ ко всему API или WebSocket. |
| [BLS macro API](https://data.bls.gov/publicAPI/v2/timeseries/data/) | Без ключа, [25 запросов/сутки](https://www.bls.gov/developers/api_faqs.htm) | ECI, CPI/PPI, NFP, unemployment | Основной источник 11 рядов; общий live budget 24/сутки, календарные источники остаются резервными. API доступен; HTML/RSS BLS из runtime возвращали 403. Самое раннее обновление и SLA не подтверждены. |
| [BEA](https://www.bea.gov/news), [Federal Reserve](https://www.federalreserve.gov/feeds/feeds.htm) | Бесплатные публикации и RSS | Официальные факты, пересмотры, решения | Live HTML/RSS adapters; не дают универсальный consensus; доступность данных отличается от времени пресс-релиза. |
| [FRED](https://fred.stlouisfed.org/docs/api/fred/) | Бесплатный API с ключом | История, vintages, series | История/пересмотры; не обещает самый ранний результат и не даёт consensus. Нужны преобразования series. |
| [CME FedWatch](https://www.cmegroup.com/market-data/market-data-api/fedwatch-api.html) | Платный API | Вероятности ставок по фьючерсам | Опциональное расширение: EOD и intraday — разные продукты. Бесплатную веб-страницу не считаем стабильным бесплатным API. |

## ECI: основной BLS и резервный MQL5

[Руководство по BLS series ID](https://www.bls.gov/eci/factsheets/eci-series-id-guide.htm) задаёт смысл `CIS1010000000000Q`: civilian workers, total compensation, all industries/occupations, сезонная корректировка, изменение за 3 месяца. Это готовый квартальный процентный показатель; адаптер не вычисляет его из уровня индекса и не подменяет годовым ростом или зарплатами без benefits. [Single Series API](https://www.bls.gov/developers/api_signature_v2.htm) возвращает явные `year` и `Q01`–`Q04`. В read-only проверке 30 октября 2026 официальный JSON endpoint вернул III квартал **0,8%** и II квартал **0,9%**; это подтверждает текущие значения и доступность транспорта, а не скорость будущего релиза.

Факт, предыдущий квартал и raw provenance сохраняются от BLS. Forecast остаётся `null`; значения MQL5 не добавляются в наблюдение BLS. API не сообщает время публикации или обновления, поэтому `published_at` и `source_updated_at` остаются неизвестными. `observed_at` означает время запроса приложения. Время из календаря хранится отдельно как `scheduled_at`.

[Официальное расписание](https://www.bls.gov/schedule/news_release/eci.htm) проверено 30 октября 2026 и явно записано в `options.schedule`: III квартал 2026 — 30 октября 2026, IV квартал 2026 — 29 января 2027, I квартал 2027 — 30 апреля, II квартал 2027 — 30 июля, III квартал 2027 — 29 октября. Время — 08:30 America/New_York, с правильным сезонным смещением. Записи требуют проверки переносов и продления после последнего подтверждённого выпуска; отсутствующие даты не угадываются. Из runtime HTML/RSS BLS возвращали HTTP 403, поэтому автоматическое чтение этих страниц не используется для расписания.

[FAQ BLS](https://www.bls.gov/developers/api_faqs.htm) ограничивает незарегистрированное использование 25 запросами/сутки. Настройка сервиса — 24; обычный опрос раз в 6 часов, а в первые 90 минут после назначенного релиза — раз в 5 минут, пока факт отсутствует. Один fetch делает один запрос, бюджет сохраняется между перезапусками. Частота опроса не гарантирует такую же частоту обновления данных BLS.

Правило `eci-results` принимает BLS и MQL5: уведомление создаётся по первому принятому факту. Повтор от второго источника подавляется для того же назначения только при совпадении календарного релиза и определения показателя. Снимки и reference period поставщиков не объединяются; у MQL5 период по-прежнему `unknown`. Контроль `macro.delayed` предупреждает один раз через 300 секунд, если заранее наблюдавшийся релиз не получил факта. Старое расписание при первом старте не вызывает историческую рассылку. Итоговый поздний факт показывает задержку от назначенного времени, не выдавая её за доказанное время обновления первоисточника.

## Календарь и обновления прогноза

В [MQL5 структурах](https://www.mql5.com/en/docs/constants/structures/mqlcalendar) есть `forecast_value` и `revised_prev_value`, но старое значение forecast не передаётся. [CalendarValueLast](https://www.mql5.com/en/docs/calendar/calendarvaluelast) возвращает изменения по `change_id`; изменение прогноза определяется сравнением сохранённых снимков. `revised_prev_value` — пересмотр прошлого факта, а не прошлый прогноз.

Forecast origin хранится как `consensus`, `model`, `official_projection` или `unknown`. Название поля `forecast` само по себе не подтверждает consensus. Разные поставщики сравниваются отдельно. Платный календарь с consensus можно подключить позже после проверки актуальной цены, лицензии, покрытия и обновлений; подписки автоматически не приобретаются.

## Вероятности сценариев

[Polymarket prices/order books](https://docs.polymarket.com/market-data/prices-order-books) различают last trade и midpoint. Last-trade endpoint может вернуть `0.5` с пустой стороной для рынка без сделок: такой placeholder не является измеренной вероятностью. Старый last trade, пустая книга, большой спред, неизвестная ликвидность или смена критериев разрешения подавляют алерт по правилам качества.

Для FedWatch [EOD API](https://cmegroupclientsite.atlassian.net/wiki/spaces/EPICSANDBOX/pages/457320466/CME%2BFedWatch%2BEnd-of-Day%2BAPI) за $25/месяц обновляется в рабочие дни в 01:45 UTC. [Intraday API](https://cmegroupclientsite.atlassian.net/wiki/spaces/EPICSANDBOX/pages/1054343170/CME%2BFedWatch%2BIntraday%2BAPI) имеет частоту 60 секунд и отдельные OAuth/entitlements. В [тарифах июня 2026](https://www.cmegroup.com/market-data/files/analytics-data-fee-list-june-2026.pdf) non-display intraday указан как $280/приложение/месяц с возможными дополнительными connectivity fees. Классификация бота и полная стоимость не подтверждены. Поэтому $25 не закладывается как бюджет intraday.

## Начальное покрытие

Целевые серии: CPI/Core CPI, PCE/Core PCE (MoM и YoY — разные ID), NFP monthly change, unemployment, GDP QoQ annualized, решение FOMC. ECI использует официальный BLS API с резервным MQL5; mapping проверен по руководству BLS и фактическому ответу. NFP total employment не подменяет monthly change; ставка midpoint не подменяет диапазон target rate. Сквозной MVP начинается с 2–3 подтверждённых серий и одного проверенного сценария, остальные добавляются по fixtures.

Все JSON в `examples/` синтетические; они не являются текущими результатами статистики или котировками.

Проверка live от 30 октября 2026: 6 XOOMAR, 13 MQL5, 1 Polymarket observation прошли canonical validation внутри контейнера. MQL5 listing не сообщает period: хранится `unknown` и стабильный vendor release ID. Полный отчёт — `docs/live-verification.md`.


## Расширение покрытия MQL5

Проверено 30 октября 2026 по страницам самого источника. Добавлены 9 серий; вместе с прежними это 22 MQL5-серии и отдельный XOOMAR midpoint ставки ФРС — всего 23 ряда.

| Ряд | Проверенные страницы MQL5 | Единицы |
| --- | --- | --- |
| PPI | [m/m](https://www.mql5.com/en/economic-calendar/united-states/producer-price-index-mm), [y/y](https://www.mql5.com/en/economic-calendar/united-states/producer-price-index-yy) | %; месяц/год отдельно |
| Core PPI без еды и энергии | [m/m](https://www.mql5.com/en/economic-calendar/united-states/producer-price-index-ex-food-energy-mm), [y/y](https://www.mql5.com/en/economic-calendar/united-states/producer-price-index-ex-food-energy-yy) | %; месяц/год отдельно |
| Розничные продажи | [m/m](https://www.mql5.com/en/economic-calendar/united-states/retail-sales-mm), [без автомобилей](https://www.mql5.com/en/economic-calendar/united-states/retail-sales-ex-autos-mm) | % за месяц; ex-autos не равен ex-autos-and-gas |
| Первичные заявки на пособие | [Initial Jobless Claims](https://www.mql5.com/en/economic-calendar/united-states/initial-jobless-claims) | Люди, еженедельно; K/M преобразуются в units |
| ISM Manufacturing PMI | [Промышленность](https://www.mql5.com/en/economic-calendar/united-states/ism-manufacturing-pmi) | Уровень индекса, ежемесячно |
| ISM Non-Manufacturing PMI | [Услуги](https://www.mql5.com/en/economic-calendar/united-states/ism-non-manufacturing-pmi) | Уровень индекса, ежемесячно |

Для всех новых рядов включены release/revision и forecast-change правила MQL5. Synthetic fixtures проверяют mapping и единицы; текущий календарь может содержать не все последние факты одновременно. Исторические наблюдения сохраняются с is_backfill=true без изменения live baseline и очереди, но доступны ручной сводке. Неизвестные периоды MQL5 не восстанавливаются по дате релиза.


## Китай, еврозона и Россия

Проверено 30 октября 2026. MQL5 country156/CNY относится к [Китаю](https://www.mql5.com/en/economic-calendar/china); country999/EUR использует путь european-union, но описания выбранных рядов относятся к еврозоне. [CalendarEventByCurrency](https://www.mql5.com/en/docs/calendar/calendareventbycurrency) подтверждает source country999. Канонический country EA обозначает агрегат еврозоны.

| Регион / canonical series | Первичная страница | Единицы / ограничение |
| --- | --- | --- |
| CN.CPI.HEADLINE.MOM | [cpi-mm](https://www.mql5.com/en/economic-calendar/china/cpi-mm) | % |
| CN.CPI.HEADLINE.YOY | [cpi-yy](https://www.mql5.com/en/economic-calendar/china/cpi-yy) | % |
| CN.PPI.HEADLINE.YOY | [ppi-yy](https://www.mql5.com/en/economic-calendar/china/ppi-yy) | % |
| CN.GDP.QOQ | [gdp-qq](https://www.mql5.com/en/economic-calendar/china/gdp-qq) | %; без annualization |
| CN.GDP.YOY | [gdp-yy](https://www.mql5.com/en/economic-calendar/china/gdp-yy) | %; без annualization |
| CN.NBS.MANUFACTURING.PMI | [manufacturing-pmi](https://www.mql5.com/en/economic-calendar/china/manufacturing-pmi) | уровень индекса; NBS, не Caixin |
| CN.NBS.NON_MANUFACTURING.PMI | [non-manufacturing-pmi](https://www.mql5.com/en/economic-calendar/china/non-manufacturing-pmi) | уровень индекса; NBS, не Caixin |
| CN.INDUSTRIAL.PRODUCTION.YOY | [industrial-production-yy](https://www.mql5.com/en/economic-calendar/china/industrial-production-yy) | % |
| CN.RETAIL.HEADLINE.YOY | [retail-sales-yy](https://www.mql5.com/en/economic-calendar/china/retail-sales-yy) | % |
| CN.UNEMPLOYMENT.RATE | [unemployment-rate](https://www.mql5.com/en/economic-calendar/china/unemployment-rate) | % |
| EA.HICP.HEADLINE.MOM | [consumer-price-index-mm](https://www.mql5.com/en/economic-calendar/european-union/consumer-price-index-mm) | % |
| EA.HICP.HEADLINE.YOY | [consumer-price-index-yy](https://www.mql5.com/en/economic-calendar/european-union/consumer-price-index-yy) | % |
| EA.HICP.CORE.MOM | [consumer-price-index-ex-food-energy-mm](https://www.mql5.com/en/economic-calendar/european-union/consumer-price-index-ex-food-energy-mm) | % |
| EA.HICP.CORE.YOY | [consumer-price-index-ex-food-energy-yy](https://www.mql5.com/en/economic-calendar/european-union/consumer-price-index-ex-food-energy-yy) | % |
| EA.GDP.QOQ | [gross-domestic-product-qq](https://www.mql5.com/en/economic-calendar/european-union/gross-domestic-product-qq) | %; без annualization |
| EA.GDP.YOY | [gross-domestic-product-yy](https://www.mql5.com/en/economic-calendar/european-union/gross-domestic-product-yy) | %; без annualization |
| EA.UNEMPLOYMENT.RATE | [unemployment-rate](https://www.mql5.com/en/economic-calendar/european-union/unemployment-rate) | % |
| EA.RETAIL.HEADLINE.MOM | [retail-sales-mm](https://www.mql5.com/en/economic-calendar/european-union/retail-sales-mm) | % |
| EA.INDUSTRIAL.PRODUCTION.MOM | [industrial-production-mm](https://www.mql5.com/en/economic-calendar/european-union/industrial-production-mm) | % |
| EA.ECB.DEPOSIT.RATE | [ecb-deposit-rate-decision](https://www.mql5.com/en/economic-calendar/european-union/ecb-deposit-rate-decision) | % |
| EA.ECB.MAIN_REFINANCING.RATE | [ecb-interest-rate-decision](https://www.mql5.com/en/economic-calendar/european-union/ecb-interest-rate-decision) | % |
| EA.SP_GLOBAL.MANUFACTURING.PMI | [markit-manufacturing-pmi](https://www.mql5.com/en/economic-calendar/european-union/markit-manufacturing-pmi) | уровень индекса; текущая страница N/D, стадию flash/final не угадываем |
| EA.SP_GLOBAL.SERVICES.PMI | [markit-services-pmi](https://www.mql5.com/en/economic-calendar/european-union/markit-services-pmi) | уровень индекса; текущая страница N/D, стадию flash/final не угадываем |
| EA.SP_GLOBAL.COMPOSITE.PMI | [markit-composite-pmi](https://www.mql5.com/en/economic-calendar/european-union/markit-composite-pmi) | уровень индекса; текущая страница N/D, стадию flash/final не угадываем |

[Россия не представлена в текущем списке MQL5](https://www.mql5.com/en/economic-calendar); ссылки russia/russian-federation возвращали404, RUB отсутствует в фильтре. Поэтому используются официальные источники:

- [Решение Банка России](https://www.cbr.ru/press/keypr/): RU.CBR.KEY_RATE, точная дата решения и явно указанное следующее заседание/время13:30МСК. Timestamp обновления с явным timezone хранится как source_updated_at; timezone-naive footer остаётся неизвестным, дата обновления не считается доказанным временем публикации.
- [Инфляция и ключевая ставка](https://www.cbr.ru/hd_base/infl/): RU.CPI.HEADLINE.YOY, месячный отчётный период MM.YYYY, колонка инфляции y/y. Ставка на конец месяца из соседней колонки не используется как текущее решение.

CBR adapter не предоставляет forecast. В live выдаётся только последний месяц CPI, текущее решение и подтверждённое будущее заседание. Новый месяц CPI после существующего live baseline создаёт release; первая загрузка и backfill остаются тихими. GDP, рынок труда и производство России этим адаптером не покрыты; неподтверждённые mappings не добавлены.
