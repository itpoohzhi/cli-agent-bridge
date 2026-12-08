# AGENTS.md — cli-agent-bridge

Проектные правила для агентов. Общие правила владельца — канон `~/Мой диск/Context/AGENTS.md` (здесь не дублируются).

## ⭐ Главный архитектурный принцип: универсальность и независимость от вендоров
1. **Максимальная универсальность:** все доработки делаются максимально универсальными, чтобы не зависеть от вендоров и сторонних сред исполнения.
2. **Запрет на правку вендорского исходного кода:** категорически запрещено модифицировать, патчить или внедрять оверлеи в исходный код и бинарные сборки внешних вендорских приложений и сред (включая DeepSeek Harness, Claude Code, Cursor, Factory Droid и др.) — ни напрямую в исходники/бинари/asar, ни через подмену исполняемых модулей. **Правка пользовательских конфигураций и профилей РАЗРЕШЕНА:** редактирование пользовательских настроек, профилей интеграции и переменных окружения (например, `~/.dsh/profiles/*/cordis.patch.yml`, `~/.dsh/.env`, `~/.dsh/.credentials.yaml`) является штатным методом настройки и полностью разрешено.
3. **Реализация только на нашем универсальном слое:** любые исправления дефектов интеграции, нормализация протоколов, санитизация параметров вызова инструментов (tool calls), эмуляция API и адаптация форматов выполняются **только в нашем собственном коде (`cli-agent-bridge`)** на том слое абстракции (фасад, ядро эмуляции, адаптеры), где решение работает единообразно и универсально для всех потребителей.
4. **Запрет на хардкод параметров (полная конфигурируемость):** категорически запрещено зашивать в коде константами любые эксплуатационные параметры — таймауты, интервалы опроса, пороги активности, лимиты шагов и размеры буферов памяти (текста ответа, reasoning и т.д.). Любые такие параметры просто переносим в настройки: они должны быть полностью настраиваемыми через переменные окружения и конфигурационные файлы с безопасными значениями по умолчанию в качестве fallback.
5. **Системное, агент-агностическое решение по умолчанию:** все архитектурные задачи, расхождения форматов сообщений, санитизация вызовов инструментов (tool calls), дефекты стриминга, управление сессиями, восстановление контекста и протокольные краевые случаи решаются **на системном (агент-агностик) уровне шлюза** — в универсальном ядре (`core/`) и общих механизмах эмуляции API, а не на уровне конкретного агента. Решение должно опираться на семантику протокола и контракт шлюза, а не на имя подключаемого агента.
   - **Запрещено переносить общую логику на уровень конкретного агента:** если проблему можно решить агент-агностически, категорически недопустимы отдельные заплатки, хаки, ветвления по имени агента и дублирование исправлений для Droid, Muse, Codex, Claude Code и других подключаемых CLI-бэкендов. Системное исправление реализуется один раз в модулях ядра (`core/`) и работает единообразно для всех интеграций.
   - **Адаптеры агентов — только тонкие трансляторы транспорта:** их ответственность ограничивается управлением жизненным циклом CLI-процесса, подключением к транспорту и двусторонней трансляцией специфичного CLI-ввода/вывода в единый внутренний контракт шлюза. Общая нормализация, санитизация, управление контекстом, восстановление после сбоев и протокольная эмуляция не должны оседать в адаптерах в виде ad-hoc логики.
   - **Специфичная логика допускается только как доказанное исключение:** прежде чем добавлять частную обработку в адаптер, необходимо доказать невозможность системного решения в общем слое и зафиксировать непреодолимое ограничение внешнего CLI-транспорта. Такая логика должна быть строго изолирована внутри адаптера и не нарушать инварианты универсального ядра.

## О проекте cli-agent-bridge
Универсальный шлюз (мост/фасад), объединяющий CLI-агентов и LLM различных провайдеров в единый OpenAI-совместимый эндпоинт (`POST /v1/chat/completions`, `GET /v1/models`, SSE-стриминг, `tools`/`tool_calls`).

### Архитектурные слои
- `server.py` — единый HTTP-фасад (OpenAI-compatible API, маршрутизация запросов, управление подключениями).
- `core/` — универсальное ядро:
  - `core/tool_emulation.py` — протокол и эмуляция function calling, парсинг и санитизация `\\<tool_call>`.
  - `core/backend_adapter.py` — базовые абстракции и контракты адаптеров бэкендов.
  - `core/turn_session_manager.py` — управление сессиями, контекстом и процессами.
  - `core/context_resilience.py` — устойчивость к переполнению контекста и сжатие.
- `adapters/` — адаптеры к конкретным CLI-транспортам и средам (Droid, Muse, Codex и др.).
- `bridges/` — специализированные мосты (`agy-bridge`, `muse-bridge`, `opencode-zen-bridge`).

## Верификация и тесты
Перед фиксацией любых изменений запускать набор тестов:
```bash
pytest tests/ -v
```
Код должен следовать правилам строгой типизации, не ломать обратную совместимость API и изолировать особенности конкретных вендоров внутри соответствующих адаптеров.

## Локальный Docker-гейт тестов и управляемые хуки $WORK
Локальный Docker-гейт обязателен перед коммитом и пушем. Он дополняет удалённый CI, а не заменяет его.

- **Единый универсальный фасад:** `~/work/ai_harness/skils/tools/docker-test-gate/run_docker_test_gate.py --repo <WORK> --tier {pre-commit,pre-push,full}`. Согласно Gate 18 дублировать движок гейта в этом репозитории запрещено: репозиторий хранит только корневой маркер.
- **Корневой маркер:** `.docker-test-gate.json` (`schema: "docker-test-gate-repo/v1"`, `profile: "cli-agent-bridge"`). Схема строгая (`additionalProperties: false`), других полей добавлять нельзя.
- **Управляемые хуки:** `work_sandbox.py init` автоматически ставит хуки в `$WORK/.git/hooks/{pre-commit,pre-push}`. `core.hooksPath` не используется, хуки никогда не ставятся в `<дом>`, результат не зависит от стартового CWD.
- **Профиль `py313`** (образ `ai-harness-test-gate:py313`):
  - `/repo:ro`, `--tmpfs /tmp:rw,exec`, `CLAUDE_P_BRIDGE_WORKSPACE=/tmp/claude-p-workspace`, `AGY_BRIDGE_WORKSPACE=/tmp/agy-workspace`. Writable sub-mounts внутри `/repo:ro` отсутствуют (ноль).
  - Постоянный volume `/cache`.
  - `pre-commit` (`--cpus=8`): быстрый `ruff` по staged-файлам, `basedpyright` и затронутые unit-тесты.
  - `pre-push` (`--cpus=14`): 9 Linux `BASE_TESTS`, изменённые `tests/test_*.py`, прогон `kill_switch` с `BRIDGE_DRAIN_POLICY_ENABLED=0`, а также `ruff`, `basedpyright` и `fleet_compile.py --check`.
- **Remote CI:** job `drain-macos` сохраняется без изменений (`OPEN-16`).

## Регламент комплексного тестирования мостов и стриминга (L1 / L2 / L3)
Каждая доработка мостов обязана сопровождаться трехуровневым контролем качества:

1. **Уровень L1 (Детерминированные Unit-тесты):**
   - Все изменения логики дедупликации (`_ContentArbiter`), сканирования префиксов (`_scan`) и разбора рантайм-флагов (`_parse_runtime_flags`) покрываются тестами в `tests/test_agy_bridge_resilience.py`.
   - Запрещено сдавать код, если хотя бы один тест арбитража или graceful-таймаута завершается с ошибкой.
   - Инвариант `_scan`: входящий фрагмент другого шага сопоставляется со старым шагом ТОЛЬКО при условии `text == candidate` или `text.startswith(candidate)`. Короткий префикс нового шага с валидным индексом (`idx is not None`) никогда не должен становиться алиасом длинного старого шага.

2. **Уровень L2 (Сквозные синтетические E2E-тесты и валидация протокола SSE):**
   - Набор `tests/test_stream_formatting_and_subagents.py` обязателен к прогону перед любым мержем.
   - **Инвариант разграничения строк Markdown:** любые последовательные шаги в потоке `content` обязаны разделяться переводом строки `\n\n`. Склейка слов на границах шагов (паттерн `[а-яёa-z]\.[А-ЯЁA-Z]`) категорически запрещена.
   - **Инвариант защиты от циклов префиксов:** многократная смена статусов агента и скиллов оркестрации (`[гейт оркестрации: активен...`) не должна вызывать лавину повторов префикса и `content-divergence`.
   - **Инвариант изоляции блока мышления (<Think>):** при наличии вызовов инструментов (`tool_calls`) сервисные преамбулы шагов направляются в `choices[0].delta.reasoning_content`. В `choices[0].delta.content` разрешается отдавать только финальный ответ пользователю (шаг без инструментов) либо результат реконсиляции, предотвращая досрочное закрытие аккордеона мышления в UI DeepSeek Harness.
   - **Мультиагентный цикл:** обязательна эмуляция сессий с порождением сабагентов (`invoke_subagent` / `launch_seat.py`) с контролем непрерывности стрима родительского агента.
   - **Инвариант скользящего окна активности (Sliding Activity Window):** любой стрим и адаптер обязан сбрасывать таймер неактивности при получении каждого полезного чанка (`content`, `reasoning_content`, `tool_calls`) и сдвигать дедлайн вперёд (`deadline = now + idle_timeout_s`). Категорически запрещено обрывать активный поток по статическому настенному таймеру при наличии входящих данных; аварийный `safety_cap_s` допустим только как предохранитель от бесконечного зацикливания.

3. **Уровень L3 (Универсальный смоук-раннер моделей):**
   - Для валидации готовности моделей и транспортов из `~/Мой диск/Context/models.md` используется скрипт `scripts/smoke_models.py`.
   - Проверка конфигурации: `python3 scripts/smoke_models.py --dry-run`.
   - Сквозной смоук-тест реальных бэкендов: `python3 scripts/smoke_models.py --live --hub-url http://127.0.0.1:9882/v1`.
   - Санитизация: все токены и секреты в смоук-логах и отчётах обязательно маскируются.

## Храповик инвариантов agy
- **RATCHET-EFFORT-001** — физическая поддержка `--effort` определяется только каталогом исполнителя (`effort_supported`); CLI не получает `--effort` при `effort_supported:false`; requested/effective/stripped/degraded пишутся явно; `off` не засчитывается как запрошенный уровень (`tests/test_agy_effort_capability.py`, `tests/test_effort_catalog_parity.py`).
- **RATCHET-DEADLINE-001** — `first_event`/`idle`/`safety_cap` разрешаются одним контрактом (заголовок -> конфиг) без литералов; admission сокращает попытки без молчаливого обрезания `first_event` (единственный кламп `first_event > T_total - reserve` с `reason="first_event_exceeds_total"`); причина — `timeout_phase` (`tests/test_stream_deadline_contract.py`, `tests/test_stream_admission_window.py`, `tests/test_agy_deadline_ingress.py`).
- **RATCHET-TOKEN-001** — канонический OAuth-токен слота публикуется атомарно под общим flock владельца; контейнер получает read-only снимок (HOME read-only, writable только `.gemini/antigravity-cli`); `AGY_DOCKER_TOKEN_GUARD=check_only|off` — только аварийный kill-switch; токен не логируется и не бэкапится (`tests/docker_launcher/test_token_guard.py`, `tests/docker_launcher/test_slot_publish_atomic.py`, `tests/docker_launcher/test_sync_slots_atomic.py`).
- **RATCHET-STATE-001** — общее долговечное состояние `runtime_state/` (`BRIDGE_RUNTIME_STATE_ENABLED`, дефолт `false`) монтирует RW только `conversations`/`brain`/`implicit` в `.gemini/antigravity-cli`, оставляя `HOME` и `token_snapshot` `:ro`; `fd_walk` от `/` (`O_NOFOLLOW`, `(st_mode & 0o022)==0`) + `.lock` `0600` + `flock` обязательны до запуска и чтения без fallback на host (`tests/test_runtime_state_contract.py`, `tests/test_runtime_state_security.py`, `tests/test_agy_runtime_resume.py`, `tests/docker_launcher/test_mmod_deploy.py`).
- **RATCHET-CONV-001** — в persistent Docker-режиме `conv_dir` и `brain_dir` слота проверяются под коротким setup-flock (`scan_runtime_dir`) и монтируются `:rw` поверх эфемерного `.gemini`, сохраняя `slot_home` и OAuth-токен `:ro`; неполная пара или unsafe-каталог дают `126` до Docker; в ephemeral/seat режиме (`ephemeral_ro` / `AGY_DOCKER_EPHEMERAL_STATE=1`) каталоги не монтируются (`tests/docker_launcher/test_conv_persistence.py`).
- **RATCHET-SEAT-ISO-001** — при `AGY_DOCKER_REQUIRE_SLOT=1` любой `DecisionKind.HOST` отказывается fail-closed с кодом `126` (`seat_host_refused`) без `os.execv(host_cli)`; допустимые read-only эфемерные CWD (`cel-runs/<slug>/...`, `zc-agy-*/clean-cwd`, `light-loop-*/cwd`) классифицируются только через `ephemeral_cwd.py` без расширения на произвольные non-git каталоги (`tests/docker_launcher/test_ephemeral_cwd_and_seat.py`).
- **RATCHET-NO-RECURSE-001** — при `AGY_DOCKER_FROM_CLI=1` и `host_cli.name == "agy-cli.sh"` (или симлинк на `agy-cli.sh`) диспетчер всегда отказывает с кодом `126` (`recursion_refused`) до любого `exec` независимо от `AGY_DOCKER_REQUIRE_SLOT` (`tests/docker_launcher/test_ephemeral_cwd_and_seat.py`).
- **RATCHET-ZC-HOME-001** — `_real_home` игнорирует подменённые Zero-Canon/light-loop `HOME` под любым `$TMPDIR` (`/agy-home`, `/tmp/zc-`, `/zc-agy-`, `/light-loop-`), сохраняя приоритет явного `AGY_REAL_HOME` (`tests/docker_launcher/test_ephemeral_cwd_and_seat.py`).
- **RATCHET-CTX-OVERFLOW-001** — все отказы переполнения контекста (`HTTP 413`) admission-гардов `muse-bridge`, `agy-bridge`, `claude-p-bridge` и резидентного `agy_driver` формируются через единый zero-I/O фасад `core/context_overflow_wire.py` (`code="context_length_exceeded"`, префикс `"Prompt is too long: exceeds the context window"`, `x_bridge_loss/v2` с явным boolean `"truncated": False`); изменения wire-формата или ёмкостей каталога (`providers.d/` -> `fleet_compile.py --write`) требуют зелёных регрессий `tests/unit/test_context_overflow_wire.py`, `tests/unit/test_agy_driver_frame_guard.py`, `tests/unit/test_muse_lossless_policy.py` и строгого preflight `capacity_ssot_check.py --strict`.
- **RATCHET-STDIO-ISOLATION-CANCEL-001** — при `BRIDGE_STDIO_SUPPRESS_BUILTIN_TOOLS_ENABLED=1` любой resident-ход с `execution_mode != "server"` (`emulate_tools=False|True`) получает `slot_profile="tools-suppressed"` в `core/resident_turn_envelope.py` (сохраняя явный override `suppress_builtin_tools=False` в `base_options`); возврат `False` от `sse_writer` или `keepalive`, а также выставленный `cancel_event` на очередном тике `checked_now()`/`_stream_with_mcp` прерывают ход через `core/stdio_resident/disconnect_guard.py` с `ResidentStreamError(code="client_disconnected")`, а `core/stdio_resident/sse_error_bridge.py` выставляет `_client_write_dead=True`, вызывает `record_discard("client_disconnected")` и возвращает `True` без `record_failure`/`502` и без правок `server.py` (`tests/test_resident_tool_suppression_policy.py`, `tests/test_resident_disconnect_propagation.py`).
- **RATCHET-STDIO-MCP-SESSION-001** — при `BRIDGE_STDIO_PERSISTENT_MCP_GATEWAY_ENABLED=1` (дефолт `False`, Zero-Canon `is_zc=True` всегда исключён) `SlotMcpGatewayRegistry` (`core/stdio_resident/slot_mcp_gateway.py`) удерживает стабильный loopback URL и 256-бит `bearer_token` на слот, закрывая их в `process_pool._terminate` (`close_slot_mcp_gateway`), возвращает JSON-RPC `-32000` (`"no active turn capture session"`) и помечает слот аномальным при незабинженном `tools/call`; `QoderSessionStore` (`adapters/stdio_drivers/qoder_session_cache.py`) сохраняет lookup-ключ `(id(handle), pid)`, переиспользует `session_id` только при `not is_zc and not state.is_zero_canon` и совпадении `(model_id, effort, cwd, mcp_url, tool_schemas_digest)`, перерегистрирует `cancel_builder` на каждом ходе и подставляет `_full_prompt_fallback` в `encode_turn` при вынужденном `session/new` на тёплом слоте (`tests/test_slot_mcp_gateway.py`, `tests/test_qoder_acp_provider.py`).
- **RATCHET-CLAUDE-PROXY-001** — активный thinking-rewriter разрешает upstream proxy единым core-контрактом: trusted explicit env -> settings.json через O_NOFOLLOW + S_ISREG -> generic env только по явному opt-in; внешний HTTP/HTTPS без разрешённого proxy отказывает fail-closed (direct только по явной политике, loopback exempt, ro explicit-only); битый/неподдерживаемый/вне allowlist URL не даёт fallback; credentials не выводятся и не уходят origin; keyed registry revalidates до reuse, изолирует effective config, bounded без eviction и гасится через shutdown; порты и таймеры конфигурируемы; cold/HTTP ingress parity вынесена в OPEN-01 (`tests/test_claude_rewriter_uz_proxy.py`, `tests/architecture/test_claude_rewriter_proxy_boundaries.py`).
