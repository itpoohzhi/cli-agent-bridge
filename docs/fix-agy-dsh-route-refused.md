# W10: исправление route_refused (D1–D4)

## Назначение

Исправление убирает ложный `route_refused` из клиентского SSE, выравнивает бюджет проб Smart Queue, унифицирует учёт исходов и делает отказы карантина предсказуемыми для клиентов.

## D1 — управляющие SSE-кадры

- `RequestAttemptSink` буферизует управляющие кадры `event: error` и `data:` с полем `error` до первого пользовательского токена.
- После фиксации ошибки поток превращается в `UpstreamStreamRefusal`; транспортные сбои, при которых безопасен retry, отделяются от клиентских ошибок `invalid_request_error`, `context_length_exceeded` и других non-retryable случаев.
- Внутренний `RefusalErrorView.error_type` отображается в wire-поле `error.type`; `RouteRefusal.__str__() == "route_refused"` остаётся внутренним строковым представлением (AC-04). Публичная wire-проекция `error.{message,type,code}` содержит только `message`, `type`, `code`. Секреты редактируются, размер JSON с обёрткой `error` ограничен 4096 байтами; голый `route_refused` наружу не выдаётся.

## D2 — бюджет пробы Smart Queue

- `DEFAULT_PROBE_DEADLINE_S = 45.0` — значение из квантилей живых проб.
- Значение задаётся конфигом `deploy/sq-probe-budget.dynamic_config.json` и переменной `BRIDGE_SQ_PROBE_DEADLINE_S=45.0`.
- Проба завершается по полному ответу; отмена освобождает слоты без утечек.
- Горячий откат бюджета — `5.0`.

## D3 — единая классификация исходов

- Классификация вынесена в `core/sq_outcome_classify.py` и используется всеми путями учёта.
- Локальные `SQGateRefusal` со статусом `503` и кодом `model_penalized` не записываются как новые failures: это защищает карантин от самоподпитки.

## D4 — заголовок отказа шлюза

- На обоих путях допуска `core/sq_route_gate.py` (`aggregate_route_allowed`, `selected_pair_allowed`) возвращается `503 model_penalized` с `Retry-After`.
- Задержка лежит в диапазоне `1..ceil(probe_interval_s)` секунд и передаётся через `route.handler._reject(..., extra_headers=...)` в `core/sq_route_gate.py`, либо через gate-owned адаптер `route.handler._send(..., extra_headers=...)`, если `_reject` не принимает `extra_headers`; если оба пути не поддерживают `extra_headers`, поднимается `RuntimeError` без эмиссии headerless-503. `core/http_post_routing.py` не изменяется.
- Формирование отказа не мутирует окно SQ.

## Выкатка и наблюдение

1. **Config-first:** сначала опубликовать dynamic config и проверить `BRIDGE_SQ_PROBE_DEADLINE_S=45.0`, затем выкатывать код.
2. **Blue-green на `:9882`:** кандидат получает минимальный canary-трафик; сравнение с текущим слотом по частоте отказов и задержкам.
3. **Метрики canary:** доля `upstream_turn_failed`, retryable transport failures, `invalid_request_error` и `context_length_exceeded`, timeout и p95/p99 проб, занятые слоты после отмены, размер карантина, число `503 model_penalized`, наличие и диапазон `Retry-After`, размер SSE JSON и срабатывания редакции секретов.
4. **Быстрый откат:** вернуть бюджет `5.0` в dynamic config и env, переключить blue-green на предыдущий слот; убедиться, что отменённые пробы не удерживают слоты, а окно SQ не изменилось из-за отказа шлюза.
