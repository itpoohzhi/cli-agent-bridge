# architecture-packet — telemetry-db-store (волна 1: мосты)

> Роль: architect-software-product (preset analyst-teamlead, ai-sdlc). Критичность S2.
> Проверка: answer-review-loop (лёгкий луп, R1→D1, Fast-3). Артефакт намеренно без чисел в теле: замеры — в $RUN/evd/ (r1-claims-log.jsonl + сырые файлы телеметрии).
> Пакет проходит ARCH_GATE: drivers, decisions с альтернативами, quality-сценарии, границы/контракты, риски/угрозы, evolution, verification surface (frozen).

## 1. Drivers
- DR-1: writer телеметрии моста живёт в случайном sqlite-фолбэке (duckdb-файл мёртв с начала декабря; причина фолбэка не логировалась — наблюдаемость даёт ADR-2).
- DR-2: требование владельца «два места записи + фича-флаг, по умолчанию в два места»; выбор движка по измеренным объёмам (исследование: объём строк/день, архив МБ/мес, топ-роли 850М токенов, p95 мс со срезами).
- DR-3: токен-менеджмент нуждается в SQL: sum(total_tokens), доли кэша, error-rate, p95 — в duckdb/story, не в jsonl-файлах.
- DR-4: транскрипты сессий (zstd-файлы, источник правды для GUI) дают ноль usage-событий — текст в стор не даёт токен-чисел; SQL-доступ к тексту нужен без хранения (индексатор).
- DR-5: data-quality: ts 1970-01-01 строки, NULL total_tokens доля, hash-покрытие, 502-класс недельного лимита, p95 поток×статус.
- DR-6: spool (ino/offset чекпойнт) уже есть — gauge spool_lag и rows-per-flush ненаблюдаемы сегодня.

## 2. Decisions (с альтернативами)
- ADR-1 (было R1): движок по умолчанию duckdb (путь уже сконфигурирован, lib установлена, единая 45-колонная SCHEMA + агрегаты для duckdb/sqlite, ноль операций). Альтернативы: sqlite как первичный (отклонено: row-store на аггрегатах токенов/p95, уже виден результат «случайного sqlite» — файл жив, duckdb мёртв); clickhouse сейчас (отклонено: сервис не установлен, один хост, один писатель, 0 читателей — триггеры не достигнуты; объём МБ/мес не оправдывает ops).
- ADR-2: BRIDGE_TELEMETRY_DB_BACKEND=duckdb, sqlite только force_sqlite/ошибка _connect; ошибка логируется на старте (engine + причина) — фолбэк перестаёт быть молчаливым (чинит DR-1 наблюдаемость).
- ADR-3 (R2/«два места»): sink-список BRIDGE_TELEMETRY_SINKS по умолчанию usage_jsonl,duckdb; master-флаг BRIDGE_TELEMETRY_ENABLED default ON после верификации волны 1 (env-перезапись); spool НЕ в списке sink-ов, всегда пишется при master-флаге ON; удаление sink-а из списка никогда не отключает spool (тест DoD-1).
- ADR-4: транскрипты = файлы + session_index (метаданные-строки, байты в файлах). Альтернатива — строки текста в стор (отклонено: дубликат источника правды, zstd сильнее колонного сжатия на JSON-тексте, prune-конфликт 500k/14д, write-path mismatch блоб vs мелкие строки, fail-open риск). SQL-доступ: zstd -dc файл | duckdb read_json_auto('/dev/stdin') в индексаторе.
- ADR-5: session_index DDL (session_id, path, mtime, ino, bytes, turns, steps, tool_calls, first_ts, last_ts) + ротационный индексатор: mtime/ino чекпойнт, один проход по новым/изменённым, текст не хранится (проверка: ноль текстовых строк в таблицах стора).
- ADR-6: data-quality фиксы (ts-коэрсия по явному списку форматов; hash-покрытие ≥95% саб-мосты / ≥80% все строки с SQL-проверкой; usage_missing_ratio по причинам; 502-класс недельного лимита отдельным классом; p95 мс поток×статус срезами) — в единой SCHEMA-агрегатной функции, duckdb и sqlite одинаково.
- ADR-7: gauges spool_lag (ino/offset чекпойнт → дельта к max(ino,offset) в спуле) и rows-per-flush (счётчик на flush-batch), экспозиция через существующий metrics-путь моста (не новый контур).
- ADR-8 (R5/волна 2 не кодом волны 1): cli_usage_jsonl sink + transport_kind в схеме — это DoD-5, не «второй стор»; отдельный sink-список для скилов появится после нахождения точки эмиссии (OPEN-03).

## 3. Quality-сценарии (как проверять)
- Q-1: при отказе duckdb-sink (путь недоступен) spool растёт, usage_jsonl растёт, агент не блокируется (fail-open), в логе engine/reason — не молча. Измерение: строки сплава за окно, тайминг агента без sink-ошибки (DoD-2).
- Q-2: duckdb открыт r/o индексатором/аналитикой при живом writer — запись не ломается, r/o чтение работает (lsof: один writer-хендл, читателей индексатор не держит после прохода).
- Q-3: prune (500k/14д) не удаляет session_index-строки живых файлов (ротация по mtime/ino файлов, не по строкам хот-стора); тест: файл старше 14д, строка в индексе есть, в хот-сторе pruned.
- Q-4: индексатор после 3-дневного пропуска: один проход каталогизирует только новые/изменённые (mtime/ino чекпойнт), повторный запуск — 0 новых строк (идемпотентность).
- Q-5: p95 мс срез поток×статус не маскирует ≥400 хвост (измерено: 612 786 при status=200 vs 296 512 при ≥400 — в quote-логе; срез обязателен, общий p95 не годится как «норма»).
- Q-6: 18 строк ts 1970-01-01 после коэрсии: либо валидный ts из вторичного поля, либо маркированная причина (не «тихо 0»).
- Q-7: sink-список пуст (BRIDGE_TELEMETRY_SINKS=) — spool продолжает писаться (DoD-1, fail-open на уровне списка, не только бэкенда).

## 4. Границы/контракты (frozen для Coder)
- Контракт A «два места»: единственная точка выбора «куда» — sink-список post-spool. spool: всегда, вне списка. Ни один код-путь не пишет «в стор» кроме sink-ов из списка. Транскрипты: ни одного INSERT строк текста в стор (запрещено ADR-4; нарушение = красный).
- Контракт B fail-open: любая ошибка sink-а → лог + продолжение; агент не ждёт sink; spool-строка не теряется (повтор/перенос в dead-letter — решение реализации, обязательный Q-1 тест).
- Контракт C backend: duckdb первичный; sqlite только force/ошибка + стартовый лог engine+reason; открытие r/o duckdb при живом writer не ломает запись (Q-2, тест).
- Контракт D индексатор: r/o к файлам, чекпойнт mtime/ino, идемпотент (Q-4), текст не хранится (ADR-5), никогда не пишет в транскрипт-файлы.
- Контракт E schema: единая 45-колонная SCHEMA для duckdb+sqlite; расширения (transport_kind для cli-usage sink) добавляются в конец, обе бэкенд-функции — паритет (SQL-проверка в DoD-5).
- Контракт F gauges: spool_lag и rows-per-flush — значения, не счётчики «было/стало»; экспозиция тем же путём, что текущие метрики моста (ADR-7, без новых контуров/портов/env).
- Контракт G флаги: master-флаг + BRIDGE_TELEMETRY_BRIDGES (какие мосты) + BRIDGE_TELEMETRY_SINKS + BRIDGE_TELEMETRY_DB_BACKEND — все в defaults.py (GigaRC не требуется для волны 1: filepath/env; AGENTS.md: runtime settings через GigaRC — это про webaccess-репо, не про cli-agent-bridge; env-путь мастера сохраняется).
- Граница объёма: волна 1 правит только core/ в <repo> (write-set Coder-а: core/request_telemetry.py, core/telemetry_sql.py, core/defaults.py, core/telemetry_spool_ingest.py, + новые core/telemetry_sinks.py, core/telemetry_session_index.py, тесты tests/). bridges/*, adapters/* — не трогать (волна 2 эмиссия скилов — там, после разведки).

## 5. Риски/угрозы
- RSK-1: частичный отказ dual-sink (один sink упал, второй жив) — теряется порядок flush? Порядок: spool → sink-и по списку; отказ не должен терять spool-строку (dead-letter/retry в фоне) → Q-1 тест обязателен.
- RSK-2: duckdb file lock при живом writer + втором процессе записи — запрет: индексатор/аналитика открывают r/o (ADR-5, Q-2); только writer пишет.
- RSK-3: prune vs index: ротация индекса по жизни файла, не по строкам хот-стора (Q-3).
- RSK-4: 18 «1970-01-01» строк отравляют аггрегаты по дням → коэрсия до аггрегации (Q-6), причина в usage_missing_ratio.
- RSK-5: пороги hash-покрытия (95/80) без SQL-проверки = заявка, не факт: проверка исполняемая (DoD-4).
- RSK-6: «0 readers» — один момент lsof (не статистика); «Grafana-коннектор» — не проверялся, не заявлять «отсутствует». Оба — в OPEN, не в решения.
- RSK-7: волна 2 может упереться в ту же точку эмиссии (session_id в usage-строках нет в транскриптах) — OPEN-03, один поиск в bridge-core, не в sessions.

## 6. Evolution
- Волна 2 (отдельный заход): найти эмиссию скилов (bridge-core; в telemetry-dir ничего скилового не пишется — проверено ls/grep 08.12), измерить строки/день ×3, схема (model/token/ms есть?); если step/tool-события без токенов → session_index-стиль, не стор; свой sink-список под флагом.
- Per-session token-суммы: когда session_id появится в usage-строках (эмиссия bridge-core) — колонка session_index + join, не отдельная таблица агрегатов.
- ClickHouse deferred: триггеры на АРХИВЕ (>2 ГБ или >100 000 000 строк архива), ≥2 хостов, ≥2 постоянных readers, server-side TTL или Grafana-need (R5, владелец подтверждает). Цепочка: duckdb COPY TO parquet PARTITION BY month → clickhouse-local (эпхемерный локальный прогон) → clickhouse-client в удалённый CH; sqlite-история — тем же clickhouse-local (500k строк).
- Grafana: только по подтверждению владельца (R5-триггер); «не проверялся» — статус, не «нет».

## 7. Verification surface (frozen — что чем проверяется)
- DoD-1: unit-тест sink-списка (пустой список → spool растёт; master-флаг OFF → ничего не пишется; env-перезапись списка).
- DoD-2: unit+интеграция: недоступный duckdb-путь → стартовый лог engine+reason, sqlite-фолбэк виден в логе, spool/usage_jsonl растут, агент не блокируется (тайминг окна).
- DoD-3: DDL факт (CREATE TABLE session_index), индексатор: чекпойнт mtime/ino, idempotent re-run (0 новых строк), read_json_auto('/dev/stdin') путь, ноль текстовых строк в сторе (SQL-проверка таблиц).
- DoD-4: SQL-проверки покрытия 95/80, usage_missing_ratio по причинам, 502-класс отличим в error-rate, p95 поток×статус срезами (значения в quote-логе evd).
- DoD-5: cli_usage_jsonl sink (файл растёт, ротация как usage_jsonl), transport_kind в схеме обеих бэкенд-функций (паритет).
- DoD-6: gauges значения (spool_lag после чекпойнта, rows-per-flush на flush-batch).
- DoD-7: лёгкий луп: pre-r1-check PASS на артефактах аналитика и архитектора; R1→D1 тройка; числа — только в $RUN/evd quote-логе, тела без чисел.
- ARCH_GATE self-check: drivers ✓, decisions с альтернативами (ADR-1..8 «Альтернативы:» у каждого), quality-сценарии Q-1..7 исполняемые, границы/контракты A-G заморожены (write-set Coder-а = ядро core/ + tests/), риски RSK-1..7 с контр-мерами (не «будет сделано», а тест/сценарий), evolution отделено от волны 1 (контур G: флаги — env, не GigaRC), verification surface маппит DoD-1..7 на тесты/SQL. Инвариант «не ослаблять Слой 1-2»: границы write-set не расширяются брифом (fail-closed validate_brief_scope.py на этапе Coder).

## 8. Handoff Coder-у (бриф-сокращённо; полный бриф — на этапе dev-волны)
- Файлы: core/defaults.py (флаги: SINKS default, DB_BACKEND default, стартовый лог), core/request_telemetry.py (_connect: duckdb→sqlite фолбэк с логом, _persist_batch: sink-список вместо жёсткой пары, gauges), core/telemetry_sql.py (SCHEMA + транспорт_kind, паритет), core/telemetry_spool_ingest.py (spool_lag gauge, rows-per-flush), core/telemetry_sinks.py (новый: sink-и usage_jsonl/duckdb/cli_usage_jsonl + dead-letter/retry), core/telemetry_session_index.py (новый: DDL + индексатор), tests/ (DoD-1..7).
- Запрещено: bridges/*, adapters/* (волна 2), строки транскриптов в стор (ADR-4), GigaRC/env-новые переменные вне defaults.py, порты/контуры (ADR-7), писать в транскрипт-файлы (контракт D).
- Не «причинность фолбэка»: причина не установлена в скоупе; лог делает её видимой (DoD-2), не «объясняет» её.