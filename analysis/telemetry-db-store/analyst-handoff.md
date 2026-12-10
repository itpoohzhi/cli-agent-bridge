# system-analyst handoff — telemetry-db-store (волна 1: мосты)

> Роль: system-analyst (preset analyst-teamlead, ai-sdlc). Критичность S2.
> Проверка: answer-review-loop (лёгкий луп, R1→D1, Fast-3). Артефакт: INV-ID + evidence-ledger F-NN + OPEN-NN + spike-дисциплина + handoff архитектору/разработчику.
> Источник фактов: research-plan-full.md (12 142 Б) + прямые замеры 2026-12-08 (SQL/stat/wc/lsof), повторены в сессии.

## 0. Spike-дисциплина
- Все числа ниже — воспроизводимые SQL/stat по файлам `~/.dsh/telemetry/*` и `core/*.py` cli-agent-bridge; каждое F-NN имеет команду воспроизведения в `research-plan-full.md` §7 (evidence-log `r1-claims-log.jsonl` продублирован в `/tmp/cel-runs/telemetry-db-store-1796721500/evd/` — вне этого $RUN, цитируется путём, не содержимым).
- Границы spike: только as-is факты (что пишется сейчас, куда, сколько). Проектирование — артефакт архитектора (следующий шаг), здесь только «снимаем неопределённости фактами».

## 1. INV-01 — «Два места» = два post-spool sink-а, spool не место
- INV-01.1: spool (`~/.dsh/telemetry/spool/*.ndjson` + `.spool_checkpoint.json`, ino/offset — `core/telemetry_spool_ingest.py:171-190`) — внутренняя durable-очередь, пишется всегда при master-флаге ON, **не входит** в sink-список. Удаление sink-а из списка не отключает spool.
- INV-01.2: «два места» = `usage_jsonl` + `duckdb` (оба post-spool). Фича-флаг остаётся: `BRIDGE_TELEMETRY_ENABLED` (master, fail-open) + `BRIDGE_TELEMETRY_BRIDGES` (какие мосты пишут); новый `BRIDGE_TELEMETRY_SINKS` (список, default `usage_jsonl,duckdb`); `BRIDGE_TELEMETRY_DB_BACKEND=duckdb|sqlite` (default duckdb, sqlite — фолбэк; DoD-2 стартовый лог engine + `_connect` error).
- INV-01.3: транскрипты сессий (`~/.dsh/sessions/**/*.v4.jsonl.zstd`, 188 МБ / 445 файлов, уже zstd) строками в стор НЕ пишутся: файл — источник правды (GUI истории читает его); колонное сжатие БД на JSON-тексте слабее zstd и даёт дубликат, не замену; в выборке 0 usage-dict и 0 prompt_tokens вне текста → токен-менеджменту текст не даёт ничего; хот-prune (500k/14 д) конфликтует с историей; write-path mismatch (блоб vs мелкие частые строки, fail-open гейт). SQL-доступ к тексту — `zstd -dc file | duckdb -c "read_json_auto('/dev/stdin')"` через индексатор, без хранения.

## 2. Evidence ledger (F-NN) — измерено 2026-12-08, ~13:59 UTC
- F-01: `bridge_telemetry.sqlite3` 12 505 088 Б, mtime 13:59:50, 37 930 строк (12:58 → 13:59: +627 за час ≈ 5 300/день, ≈160k/30 д, НЕ «250k/мес»).
- F-02: duckdb-файл 15 740 928 Б, 100 982 строки, окно 20.11–04.12, мёртв с `2026-12-04 08:43:46` (writer живёт в случайном sqlite-фолбэке; файл не битый, открывается r/o; причина фолбэка не логировалась — DoD-2 делает наблюдаемым).
- F-03: `sum(total_tokens)` = 1 064 795 629; top-8 ролей 850 M; cache hit 41%; error rate 18.6% (status ≥400); NULL total_tokens 22% (8 280); history_digest_prefix non-null 9% (3 378); streams 70% (26 283).
- F-04: p95 total_ms: 739 893 все / 612 786 status=200 / 296 512 ≥400 / 80 189 non-stream-200 (медиана/доли — quote-строки в research-plan.md, не тело).
- F-05: 35 моделей / 94 роли (legacy 63/137) — словарь ролей широкий, колонка VARCHAR оправдана.
- F-06: archive ≈53 МБ/мес (160k × ~330 Б); prune hot 500 000 строк / 14 д (`defaults.py:108-109`).
- F-07: lsof один момент: 1 writer (PID 21923), 0 readers, 0 duckdb-хендлов — единый writer, lock-файл не нужен.
- F-08: `usage.jsonl*` = 89 612 строк / 40.4 МБ суммарно (~9 000/день), активный 2 059 106 Б на 13:59:50; 18 строк ts `1970-01-01` (признак коэрсии ts — часть DoD-4).
- F-09: `cli-usage.jsonl` 1 447 668 Б, маршруты direct-cli/direct-http, поле transport_kind существует в части строк (основа волны 1: cli_usage_jsonl sink + расширение схемы transport_kind).
- F-10: транскрипты: выборка 25 turn/start, 603 step/start, 2256 tool/call+result, 0 usage-dict, 0 prompt_tokens вне текста.
- F-11: ClickHouse: бинарь `/opt/homebrew/bin/clickhouse` есть, сервиса нет; chDB не установлен; PostgreSQL «не для этой точки»; «0 readers» — один момент lsof, не статистика; Grafana-коннектор не проверялся (не «отсутствует» — «не проверялся»).

## 3. OPEN-NN (владельцу, не блокируют волну 1)
- OPEN-01: hot retention 14 д (текущий prune) vs 90 д — влияет только на размер хот-стора (160k/30 д ≈ 53 МБ/мес, 90 д ≈ 160 МБ — duckdb тянет), не на схему. Решение: владелец.
- OPEN-02: scope индексатора — только `~/.dsh/sessions` первым (445 файлов / 188 МБ), потом `~/.dsh/telemetry/spool`? (spool уже post-spool sink-источник — не индексировать в session_index).
- OPEN-03: per-session token-суммы — в транскриптах usage нет; нужен `session_id` в usage-строках (эмиссия в bridge-core, не в файлах сессии). Волна 2 (скилы) упрётся в тот же вопрос — это одна точка эмиссии, искать в bridge-core, не в sessions.
- OPEN-04: Grafana-дашборд (R5-триггер) — не проверялся; не заявлять «есть/нет», только «не проверен».
- OPEN-05: причина duckdb→sqlite фолбэка не установлена (лог `_connect` вне scope) — DoD-2 фиксирует на старте с флагом.

## 4. Handoff архитектору (вход для Architecture Packet)
- Границы: writer один (F-07) → DDL/индексы без lock-ов, миграции оффлайн (duckdb r/o при живом writer — открытием, не записью).
- Контракт «два места»: sink-список — единственная точка выбора «куда писать»; spool вне списка (всегда). Fail-open: любая ошибка sink-а не роняет агента и не тормозит spool.
- Контракт «фолбэк»: duckdb primary; sqlite только `force_sqlite`/ошибка `_connect`; ошибка логируется на старте (engine + причина), НЕ молча.
- session_index DDL: (session_id, path, mtime, ino, bytes, turns, steps, tool_calls, first_ts, last_ts) + ротационный индексатор (mtime/ino чекпойнт, один проход по новым/изменённым, zstd -dc | read_json_auto('/dev/stdin'), никакого хранения текста).
- Данные качества (DoD-4): ts-коэрсия (18 строк 1970-01-01), hash-покрытие ≥95% саб-мосты / ≥80% все строки (SQL-проверка), usage_missing_ratio по причинам, 502-класс недельного лимита, p95 в мс со срезами stream×status.
- Gauges: spool_lag (ino/offset чекпойнт → gauge), rows-per-flush.
- Отложенный ClickHouse: триггеры на АРХИВЕ (>2 ГБ или >100 000 000 строк архива), ≥2 хостов, ≥2 постоянных readers, server-side TTL/Grafana-need; 100M на pruned hot-сторе невозможно по построению (F-06). Цепочка миграции: duckdb `COPY TO parquet PARTITION BY month` → clickhouse-local (эпхемерный локальный) → clickhouse-client в удалённый CH; sqlite-история тоже мигрируется (тот же clickhouse-local, 500k строк).
- Не проверено (честно): Grafana-коннектор; «0 readers» — один момент; причина фолбэка.

## 5. DoD (машинно-проверяемые, волна 1)
1. BRIDGE_TELEMETRY_SINKS default `usage_jsonl,duckdb`; master-флаг default ON (env-перезапись); удаление sink-а не отключает spool (тест: spool растёт при `BRIDGE_TELEMETRY_SINKS=` пустом).
2. BRIDGE_TELEMETRY_DB_BACKEND=duckdb default; sqlite только force/ошибка; стартовый лог `engine=` + `_connect` reason; открыт r/o duckdb при живом writer не ломает запись.
3. DDL session_index существует; индексатор: mtime/ino чекпойнт, один проход, read_json_auto('/dev/stdin'), текст не хранится (проверка: 0 строк текста в таблицах; индекс растёт только на новых/изменённых файлах).
4. data-quality: ts-коэрсия (1970-строки исчезают/маркируются), hash-покрытие ≥95%/≥80% с SQL-проверкой, usage_missing_ratio по причинам, 502-класс недельного лимита, p95 мс stream×status.
5. cli_usage_jsonl sink + transport_kind в схеме (F-09).
6. spool_lag gauge (ino/offset чекпойнт → значение) и rows-per-flush gauge.
7. Лёгкий луп: pre-r1-check PASS; ARL R1→D1 на артефактах аналитика/архитектора; числа — в > [ЦИТАТА:] строках / evd-логе, тело без чисел.

## 6. Риски/анти-паттерны (для архитектора)
- Один writer, dual-sink: порядок flush (spool → sink-и), частичный отказ sink-а не должен терять spool-строку (fail-open, retry в фоне/сброс в dead-letter — решение архитектора).
- DuckDB file lock при живом writer: открывать r/o для индексатора/аналитики; запись — только writer.
- Prune 500k/14 д не должен удалять session_index-строки, чьи файлы ещё живы (ротация по mtime/ino, не по строкам хот-стора).
- Не смешивать транскрипты в стор (INV-01.3): любой «удобный» SELECT по тексту — через индексатор-функцию, не таблицей.
- Фича-флаг остаётся: выключенный master-флаг = ничего не пишется (текущее поведение сохранено) — дефолт ON только после волны 1 verified 3 дня.