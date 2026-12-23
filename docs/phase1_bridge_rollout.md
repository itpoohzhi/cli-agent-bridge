# Phase 1 — Рантайм-cutover тонкого blue/green (runbook)

> **HOST_AUTHORIZATION_REQUIRED.** Этот документ описывает живой (production) переключатель
> хоста владельца. Ни один из описанных шагов не выполняется автоматически и не запускается
> без явной авторизации владельца на каждой стадии. До явного «да» все команды —
> dry-run/`--plan-only`.

Документ описывает доведение офлайн-подготовки Фазы 1 (`deploy/phase1_preparation.py`,
`deploy/phase1_rollback.py`, `deploy/rollout_driver.py` / фасад `deploy/blue_green_rollout.py`)
до живого хоста: перевод Universal Hub (`:9882`) и `agy-bridge` (`:9887`) на тонкую
blue/green-генерацию и вывод из эксплуатации дублирующих standalone-сервисов.

## Предусловия

- Репозиторий чист на коммите, прошедшем Council/ACCEPT, CI зелёный.
- Локальные проверки (`AGENTS.md`, раздел «Локальные проверки перед коммитом и пушем») зелёные: затронутый `pytest`, `fleet_compile.py --check`, `fleet_check.py`, `ruff`, `basedpyright`.
- `~/work/backups/` смонтирован и доступен на запись.
- Владелец явно подтвердил начало cutover (см. §«Owner ack»).

## Owner ack (авторизация хоста)

`deploy/phase1_preparation.py` и `deploy/phase1_rollback.py` по умолчанию **fail-closed**:
любая цель внутри `~/Library/LaunchAgents`, `~/.dsh` или `~/.config/cli-agent-bridge`
(`protected_live_host_paths`) отклоняется кодом `HOST_AUTHORIZATION_REQUIRED`, пока не передан
`--allow-live-host-with-owner-ack <путь к receipt>` с валидным JSON-подтверждением владельца.
Без receipt — только `--sandbox-root` вне защищённых путей (план на песочнице).

## Стадия A — Backup + общий `common.env`

1. Бэкап текущих live-plist и конфигов **до** любой правки:
   `~/work/backups/<YYYY-MM-DD>-phase1-thin-bg/` (один каталог на попытку, без перезаписи
   предыдущих бэкапов).
2. Рендер общего `common.env` для профиля `hub` (`:9882`) и профиля `agy` (`:9887`)
   отдельно — `core/bridge_env_schema.py` трактует `hub`/`agy` как разные
   `BridgeProfileName`, ledger-пространства имён профилей не пересекаются
   (`default_profile_layout` отклоняет общий `operation_ledger_path` между профилями).
3. Права файла — `0600` (`write_atomic_nofollow` пишет атомарно через `O_NOFOLLOW` + `os.replace`,
   без races и без symlink-подмены).
4. Обязательные ключи в `common.env` каждого профиля:
   - `BRIDGE_OPERATION_LEDGER_PATH` — собственный путь на профиль (`hub` ≠ `agy`).
   - `BRIDGE_DURABLE_RETRY_LEDGER="false"` — фиксируется явно; `true` на этой стадии
     отклоняется кодом `LEDGER_MIGRATION_REQUIRED` (миграция долговечного ledger — отдельный
     трек, OPEN-03).
   - `BRIDGE_EXIT_TIMEOUT_S` — дефолт `300` для `hub`, `180` для `agy`.
   - Профиль `hub`: `BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB` (дефолт `1024`).
   - Профиль `agy`: `AGY_RESIDENT_MAX_RSS_MB` (дефолт `512`).

**Rollback-триггер Стадии A:** несовпадение `sha256` записанного файла с планом,
отказ `write_atomic_nofollow`, обнаружение symlink на целевом пути — немедленный стоп,
правка не применяется (atomic write не оставляет частичного состояния).

## Стадия B — Тонкая генерация `blue`/`green`

1. Раскладка путей — `core/bridge_layout.ProfileLayout`: `blue_workspace`/`green_workspace`
   и `blue_state_dir`/`green_state_dir` каждого профиля **строго раздельны**
   (`paths_overlap` отклоняет пересечение `workspace`/`BRIDGE_STATE_DIR` между поколениями
   и между профилями `hub`/`agy`).
2. Выкладка выполняется через `deploy/blue_green_rollout.py` (тонкий фасад над
   `deploy/rollout_driver.py` + `deploy/rollout_transaction.py`); CLI-вход и FSM переключения
   поколений не меняются.
3. `ExitTimeOut` генерации (значение в самом plist, должно совпадать с
   `BRIDGE_EXIT_TIMEOUT_S` — иначе `RolloutError`): `300` сек для `hub` (`:9882`),
   `180` сек для `agy` (`:9887`).
4. Guard памяти перед переключением активной генерации (`deploy/rollout_checks.py`):
   `BRIDGE_DEMAND_STANDBY_MAX_TOTAL_RSS_MB=1024` (hub), `AGY_RESIDENT_MAX_RSS_MB=512` (agy) —
   суммарный RSS standby-генерации выше порога блокирует переключение.

**Rollback-триггеры Стадии B:**
- Таймаут готовности нового поколения > 30 сек (readiness).
- Нарушение guard памяти (суммарный RSS standby выше `*_MAX_*_RSS_MB`).
- `BRIDGE_EXIT_TIMEOUT_S` файла не совпадает с `ExitTimeOut` plist (`RolloutError` до любого
  запуска процесса).

## Стадия C — Верификация hard-way

Только после Стадии B и до Стадии D обязателен живой прогон на `:9882`:

1. `GET /health` — строго 7-ключевой JSON-контракт (`ok`, `transport`, `model`, `active`,
   `max_concurrent`, `tool_emulation`, `uptime_s`); расширять контракт запрещено. `ok` —
   AND по всем обязательным (`required=True`) бэкендам; невалидный receipt обязательного
   бэкенда → `ok=false`.
2. Заголовок `X-Bridge-Git-Head-Sha` в ответе `/health` должен совпадать с ожидаемым SHA
   развёрнутого поколения (сверка — как в `deploy/rollout_driver.py`).
3. `GET /v1/models` — каталог моделей отвечает без ошибок.
4. Реальный chat-probe (не health-пинг) по резидентным маршрутам `claude-p` и `muse`
   через `:9882` — полный `POST /v1/chat/completions` с реальным ответом модели.
5. Runtime-receipt (owner ack / подтверждение успешного прогона) сохраняется с правами `0600`.

**Rollback-триггеры Стадии C (жёсткое правило — без автоматического восстановления):**
- Любой HTTP 5xx на `/health`, `/v1/models` или chat-probe.
- Таймаут готовности > 30 сек.
- Несовпадение `X-Bridge-Git-Head-Sha` с ожидаемым поколением.
- Нарушение guard памяти, обнаруженное постфактум.
- **Правило «no-auto-recovery» для Фазы C:** `deploy/phase1_rollback.py` (`decide_recovery`,
  `enforce_recovery_boundary`) **категорически запрещает** автоматический откат на стадии `C`
  без явного владельческого решения — любая ошибка Стадии C останавливает процесс и требует
  ручного запуска `phase1_rollback.py` с owner ack, авто-rollback не выполняется.

## Стадия D — Вывод standalone-дублей

Выполняется **только** после подтверждённых receipt-ов внешних потребителей (см.
[`docs/phase1_caller_migration.md`](phase1_caller_migration.md)) о переходе на резидентные
маршруты `:9882`:

1. Остановить и выгрузить `com.user.dsh-muse-bridge` (`:9886`).
2. Остановить и выгрузить `com.user.dsh-claude-p-bridge` (`:9881`).
3. Подтвердить отсутствие активных подключений к `:9881`/`:9886` (оба порта уже выведены из
   `core/defaults.py` и `core/stdio_resident/zero_canon_router.py` как активные — повторное
   обращение к ним — структурная ошибка клиента, не повод откладывать Стадию D).

**Rollback-триггер Стадии D:** обнаружение непогашенного внешнего потребителя порта
`:9881`/`:9886` без receipt миграции — остановка выгрузки, возврат к Стадии C до получения
receipt.

## Общий принцип отката

Откат на стадиях A/B — атомарный (`deploy/phase1_rollback.py` восстанавливает из
`manifest.json` бэкапа, защищённые ledger-файлы — `.sqlite3`/`.sqlite3-wal`/`.sqlite3-shm` —
никогда не затираются). Откат на стадии C **не автоматизирован по контракту** — только ручное
решение владельца после анализа причины сбоя.
