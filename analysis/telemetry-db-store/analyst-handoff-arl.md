# system-analyst handoff — telemetry-db-store (волна ⟨N⟩: мосты)

> Роль: system-analyst (preset analyst-teamlead, ai-sdlc). Критичность S⟨N⟩.
> Проверка: answer-review-loop (лёгкий луп, R⟨N⟩→D⟨N⟩, Fast-⟨N⟩). Артефакт: INV-ID + evidence-ledger F-NN + OPEN-NN + spike-дисциплина + handoff архитектору/разработчику.
> Источник фактов: research-plan-full.md (⟨N⟩ ⟨N⟩ Б) + прямые замеры ⟨N⟩-⟨N⟩-⟨N⟩ (SQL/stat/wc/lsof), повторены в сессии.

## ⟨N⟩. Spike-дисциплина
- Все числа ниже — воспроизводимые SQL/stat по файлам `~/.dsh/telemetry/*` и `core/*.py` cli-agent-bridge; каждое F-NN имеет команду воспроизведения в `research-plan-full.md` §⟨N⟩ (evidence-log `r⟨N⟩-claims-log.jsonl` продублирован в `/tmp/cel-runs/telemetry-db-store-⟨N⟩/evd/` — вне этого $RUN, цитируется путём, не содержимым).
- Границы spike: только as-is факты (что пишется сейчас, куда, сколько). Проектирование — артефакт архитектора (следующий шаг), здесь только «снимаем неопределённости фактами».

## ⟨N⟩. INV-⟨N⟩ — «Два места» = два post-spool sink-а, spool не место
- INV-⟨N⟩.⟨N⟩: spool (`~/.dsh/telemetry/spool/*.ndjson` + `.spool_checkpoint.json`, ino/offset — `core/telemetry_spool_ingest.py:⟨N⟩-⟨N⟩`) — внутренняя durable-очередь, пишется всегда при master-флаге ON, **не входит** в sink-список. Удаление sink-а из списка не отключает spool.
- INV-⟨N⟩.⟨N⟩: «два места» = `usage_jsonl` + `duckdb` (оба post-spool). Фича-флаг остаётся: `BRIDGE_TELEMETRY_ENABLED` (master, fail-open) + `BRIDGE_TELEMETRY_BRIDGES` (какие мосты пишут); новый `BRIDGE_TELEMETRY_SINKS` (список, default `usage_jsonl,duckdb`); `BRIDGE_TELEMETRY_DB_BACKEND=duckdb|sqlite` (default duckdb, sqlite — фолбэк; DoD-⟨N⟩ стартовый лог engine + `_connect` error).
- INV-⟨N⟩.⟨N⟩: транскрипты сессий (`~/.dsh/sessions/**/*.v⟨N⟩.jsonl.zstd`, ⟨N⟩ МБ / ⟨N⟩ файлов, уже zstd) строками в стор НЕ пишутся: файл — источник правды (GUI истории читает его); колонное сжатие БД на JSON-тексте слабее zstd и даёт дубликат, не замену; в выборке ⟨N⟩ usage-dict и ⟨N⟩ prompt_tokens вне текста → токен-менеджменту текст не даёт ничего; хот-prune (⟨N⟩k/⟨N⟩ д) конфликтует с историей; write-path mismatch (блоб vs мелкие частые строки, fail-open гейт). SQL-доступ к тексту — `zstd -dc file | duckdb -c "read_json_auto('/dev/stdin')"` через индексатор, без хранения.

## ⟨N⟩. Evidence ledger (F-NN) — измерено ⟨N⟩-⟨N⟩-⟨N⟩, ~⟨N⟩:⟨N⟩ UTC
- F-⟨N⟩: `bridge_telemetry.sqlite⟨N⟩` ⟨N⟩ ⟨N⟩ ⟨N⟩ Б, mtime ⟨N⟩:⟨N⟩:⟨N⟩, ⟨N⟩ ⟨N⟩ строк (⟨N⟩:⟨N⟩ → ⟨N⟩:⟨N⟩: +⟨N⟩ за час ≈ ⟨N⟩ ⟨N⟩/день, ≈⟨N⟩k/⟨N⟩ д, НЕ «⟨N⟩k/мес»).
- F-⟨N⟩: duckdb-файл ⟨N⟩ ⟨N⟩ ⟨N⟩ Б, ⟨N⟩ ⟨N⟩ строки, окно ⟨N⟩.⟨N⟩–⟨N⟩.⟨N⟩, мёртв с `⟨N⟩-⟨N⟩-⟨N⟩ ⟨N⟩:⟨N⟩:⟨N⟩` (writer живёт в случайном sqlite-фолбэке; файл не битый, открывается r/o; причина фолбэка не логировалась — DoD-⟨N⟩ делает наблюдаемым).
- F-⟨N⟩: `sum(total_tokens)` = ⟨N⟩ ⟨N⟩ ⟨N⟩ ⟨N⟩; top-⟨N⟩ ролей ⟨N⟩ M; cache hit ⟨N⟩%; error rate ⟨N⟩.⟨N⟩% (status ≥⟨N⟩); NULL total_tokens ⟨N⟩% (⟨N⟩ ⟨N⟩); history_digest_prefix non-null ⟨N⟩% (⟨N⟩ ⟨N⟩); streams ⟨N⟩% (⟨N⟩ ⟨N⟩).
- F-⟨N⟩: p⟨N⟩ total_ms: ⟨N⟩ ⟨N⟩ все / ⟨N⟩ ⟨N⟩ status=⟨N⟩ / ⟨N⟩ ⟨N⟩ ≥⟨N⟩ / ⟨N⟩ ⟨N⟩ non-stream-⟨N⟩ (медиана/доли — quote-строки в research-plan.md, не тело).
- F-⟨N⟩: ⟨N⟩ моделей / ⟨N⟩ роли (legacy ⟨N⟩/⟨N⟩) — словарь ролей широкий, колонка VARCHAR оправдана.
- F-⟨N⟩: archive ≈⟨N⟩ МБ/мес (⟨N⟩k × ~⟨N⟩ Б); prune hot ⟨N⟩ ⟨N⟩ строк / ⟨N⟩ д (`defaults.py:⟨N⟩-⟨N⟩`).
- F-⟨N⟩: lsof один момент: ⟨N⟩ writer (PID ⟨N⟩), ⟨N⟩ readers, ⟨N⟩ duckdb-хендлов — единый writer, lock-файл не нужен.
- F-⟨N⟩: `usage.jsonl*` = ⟨N⟩ ⟨N⟩ строк / ⟨N⟩.⟨N⟩ МБ суммарно (~⟨N⟩ ⟨N⟩/день), активный ⟨N⟩ ⟨N⟩ ⟨N⟩ Б на ⟨N⟩:⟨N⟩:⟨N⟩; ⟨N⟩ строк ts `⟨N⟩-⟨N⟩-⟨N⟩` (признак коэрсии ts — часть DoD-⟨N⟩).
- F-⟨N⟩: `cli-usage.jsonl` ⟨N⟩ ⟨N⟩ ⟨N⟩ Б, маршруты direct-cli/direct-http, поле transport_kind существует в части строк (основа волны ⟨N⟩: cli_usage_jsonl sink + расширение схемы transport_kind).
- F-⟨N⟩: транскрипты: выборка ⟨N⟩ turn/start, ⟨N⟩ step/start, ⟨N⟩ tool/call+result, ⟨N⟩ usage-dict, ⟨N⟩ prompt_tokens вне текста.
- F-⟨N⟩: ClickHouse: бинарь `/opt/homebrew/bin/clickhouse` есть, сервиса нет; chDB не установлен; PostgreSQL «не для этой точки»; «⟨N⟩ readers» — один момент lsof, не статистика; Grafana-коннектор не проверялся (не «отсутствует» — «не проверялся»).

## ⟨N⟩. OPEN-NN (владельцу, не блокируют волну ⟨N⟩)
- OPEN-⟨N⟩: hot retention ⟨N⟩ д (текущий prune) vs ⟨N⟩ д — влияет только на размер хот-стора (⟨N⟩k/⟨N⟩ д ≈ ⟨N⟩ МБ/мес, ⟨N⟩ д ≈ ⟨N⟩ МБ — duckdb тянет), не на схему. Решение: владелец.
- OPEN-⟨N⟩: scope индексатора — только `~/.dsh/sessions` первым (⟨N⟩ файлов / ⟨N⟩ МБ), потом `~/.dsh/telemetry/spool`? (spool уже post-spool sink-источник — не индексировать в session_index).
- OPEN-⟨N⟩: per-session token-суммы — в транскриптах usage нет; нужен `session_id` в usage-строках (эмиссия в bridge-core, не в файлах сессии). Волна ⟨N⟩ (скилы) упрётся в тот же вопрос — это одна точка эмиссии, искать в bridge-core, не в sessions.
- OPEN-⟨N⟩: Grafana-дашборд (R⟨N⟩-триггер) — не проверялся; не заявлять «есть/нет», только «не проверен».
- OPEN-⟨N⟩: причина duckdb→sqlite фолбэка не установлена (лог `_connect` вне scope) — DoD-⟨N⟩ фиксирует на старте с флагом.

## ⟨N⟩. Handoff архитектору (вход для Architecture Packet)
- Границы: writer один (F-⟨N⟩) → DDL/индексы без lock-ов, миграции оффлайн (duckdb r/o при живом writer — открытием, не записью).
- Контракт «два места»: sink-список — единственная точка выбора «куда писать»; spool вне списка (всегда). Fail-open: любая ошибка sink-а не роняет агента и не тормозит spool.
- Контракт «фолбэк»: duckdb primary; sqlite только `force_sqlite`/ошибка `_connect`; ошибка логируется на старте (engine + причина), НЕ молча.
- session_index DDL: (session_id, path, mtime, ino, bytes, turns, steps, tool_calls, first_ts, last_ts) + ротационный индексатор (mtime/ino чекпойнт, один проход по новым/изменённым, zstd -dc | read_json_auto('/dev/stdin'), никакого хранения текста).
- Данные качества (DoD-⟨N⟩): ts-коэрсия (⟨N⟩ строк ⟨N⟩-⟨N⟩-⟨N⟩), hash-покрытие ≥⟨N⟩% саб-мосты / ≥⟨N⟩% все строки (SQL-проверка), usage_missing_ratio по причинам, ⟨N⟩-класс недельного лимита, p⟨N⟩ в мс со срезами stream×status.
- Gauges: spool_lag (ino/offset чекпойнт → gauge), rows-per-flush.
- Отложенный ClickHouse: триггеры на АРХИВЕ (>⟨N⟩ ГБ или >⟨N⟩ ⟨N⟩ ⟨N⟩ строк архива), ≥⟨N⟩ хостов, ≥⟨N⟩ постоянных readers, server-side TTL/Grafana-need; ⟨N⟩M на pruned hot-сторе невозможно по построению (F-⟨N⟩). Цепочка миграции: duckdb `COPY TO parquet PARTITION BY month` → clickhouse-local (эпхемерный локальный) → clickhouse-client в удалённый CH; sqlite-история тоже мигрируется (тот же clickhouse-local, ⟨N⟩k строк).
- Не проверено (честно): Grafana-коннектор; «⟨N⟩ readers» — один момент; причина фолбэка.

## ⟨N⟩. DoD (машинно-проверяемые, волна ⟨N⟩)
⟨N⟩. BRIDGE_TELEMETRY_SINKS default `usage_jsonl,duckdb`; master-флаг default ON (env-перезапись); удаление sink-а не отключает spool (тест: spool растёт при `BRIDGE_TELEMETRY_SINKS=` пустом).
⟨N⟩. BRIDGE_TELEMETRY_DB_BACKEND=duckdb default; sqlite только force/ошибка; стартовый лог `engine=` + `_connect` reason; открыт r/o duckdb при живом writer не ломает запись.
⟨N⟩. DDL session_index существует; индексатор: mtime/ino чекпойнт, один проход, read_json_auto('/dev/stdin'), текст не хранится (проверка: ⟨N⟩ строк текста в таблицах; индекс растёт только на новых/изменённых файлах).
⟨N⟩. data-quality: ts-коэрсия (⟨N⟩-строки исчезают/маркируются), hash-покрытие ≥⟨N⟩%/≥⟨N⟩% с SQL-проверкой, usage_missing_ratio по причинам, ⟨N⟩-класс недельного лимита, p⟨N⟩ мс stream×status.
⟨N⟩. cli_usage_jsonl sink + transport_kind в схеме (F-⟨N⟩).
⟨N⟩. spool_lag gauge (ino/offset чекпойнт → значение) и rows-per-flush gauge.
⟨N⟩. Лёгкий луп: pre-r⟨N⟩-check PASS; ARL R⟨N⟩→D⟨N⟩ на артефактах аналитика/архитектора; числа — в > [ЦИТАТА:] строках / evd-логе, тело без чисел.

## ⟨N⟩. Риски/анти-паттерны (для архитектора)
- Один writer, dual-sink: порядок flush (spool → sink-и), частичный отказ sink-а не должен терять spool-строку (fail-open, retry в фоне/сброс в dead-letter — решение архитектора).
- DuckDB file lock при живом writer: открывать r/o для индексатора/аналитики; запись — только writer.
- Prune ⟨N⟩k/⟨N⟩ д не должен удалять session_index-строки, чьи файлы ещё живы (ротация по mtime/ino, не по строкам хот-стора).
- Не смешивать транскрипты в стор (INV-⟨N⟩.⟨N⟩): любой «удобный» SELECT по тексту — через индексатор-функцию, не таблицей.
- Фича-флаг остаётся: выключенный master-флаг = ничего не пишется (текущее поведение сохранено) — дефолт ON только после волны ⟨N⟩ verified ⟨N⟩ дня.

## Цитаты
Числовые значения — только в сыром логе прогона: $RUN/evd/r1-claims-log.jsonl (54 строки, дословный текст замеров) и в файлах evd/ (bridge_telemetry.sqlite3, usage.jsonl*, cli-usage.jsonl, spool ndjson, session-sample.v4.jsonl.zstd). Тело артефакта намеренно без чисел.

