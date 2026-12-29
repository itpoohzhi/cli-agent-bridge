"""Регрессии восстановления кавычек в нескольких аргументах вызова."""

import json
from time import perf_counter
from typing import cast

import pytest

from core.tool_block_parsing import loads_tolerant_json
from core.tool_emulation import LiveParserError, StreamNormalizer
from core.tool_json_multi_quote_repair import (
    MAX_MULTI_QUOTE_FIELDS,
    repair_multi_field_unescaped_quotes,
)
from core.tool_json_repair import repair_unescaped_json_quotes
from core.tool_post_call_policy import PostCallPolicy

EDIT_REQUIRED = frozenset({'path', 'oldString', 'newString'})
EDIT_ALLOWED = EDIT_REQUIRED | {'replaceAll', 'count'}
EDIT_SCHEMAS: dict[str, object] = {
    'edit': {
        'type': 'function',
        'function': {
            'name': 'edit',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string'},
                    'oldString': {'type': 'string'},
                    'newString': {'type': 'string'},
                    'replaceAll': {'type': 'boolean'},
                    'count': {'type': 'integer'},
                },
                'required': ['path', 'oldString', 'newString'],
                'additionalProperties': False,
            },
        },
    },
}
OC2_RAW = (
    '{"name": "edit", "arguments": {"newString": "def foo():\n\tx = "a"\n'
    '\ty = "b"\n\treturn x + y", "oldString": "def foo():\n\tz = "c"\n'
    '\treturn z", "path": "src/task_ledger/store.py"}}'
)
OC2_ARGS: dict[str, object] = {
    'newString': 'def foo():\n\tx = "a"\n\ty = "b"\n\treturn x + y',
    'oldString': 'def foo():\n\tz = "c"\n\treturn z',
    'path': 'src/task_ledger/store.py',
}
TRAILING_RAW = (
    '{"name":"edit","arguments":'
    '{"newString":"val = "b"","oldString":"val = "a"","path":"a.py"}}'
)
TRAILING_ARGS: dict[str, object] = {
    'newString': 'val = "b"',
    'oldString': 'val = "a"',
    'path': 'a.py',
}


def _repair(
    raw: str, *, allowed: frozenset[str] | None = EDIT_ALLOWED
) -> str | None:
    """Восстанавливает вызов с заданным набором ключей схемы."""
    return repair_multi_field_unescaped_quotes(
        raw, allowed_arg_keys=allowed, required_arg_keys=EDIT_REQUIRED
    )


def _arguments(repaired: str | None) -> dict[str, object]:
    """Извлекает аргументы только после строгого разбора JSON."""
    assert repaired is not None
    payload = cast('dict[str, object]', json.loads(repaired, strict=True))
    assert payload['name'] == 'edit'
    assert isinstance(payload['arguments'], dict)
    return cast('dict[str, object]', payload['arguments'])


def _normalize(
    raw: str, *, chunk_size: int | None = None, repair_enabled: bool = True
) -> list[tuple[str, dict[str, object]]]:
    """Передаёт обёрнутый вызов нормализатору порциями заданного размера."""
    normalizer = StreamNormalizer(strict_live=True, tool_schemas=EDIT_SCHEMAS)
    normalizer.configure_post_call_policy(PostCallPolicy(json_repair_enabled=repair_enabled))
    block = f'<tool_call>{raw}</tool_call>'
    size = len(block) if chunk_size is None else chunk_size
    for offset in range(0, len(block), size):
        normalizer.feed_text(block[offset : offset + size])
    normalizer.finish()
    return [
        (str(call['name']), cast('dict[str, object]', call['arguments']))
        for call in normalizer.tool_calls
    ]


def test_exact_oc2_live_shape() -> None:
    """Сохраняет кавычки, переводы строк и табуляцию исходного вызова OC2."""
    assert _arguments(_repair(OC2_RAW)) == OC2_ARGS
    parsed: object = loads_tolerant_json(
        OC2_RAW,
        json_repair_enabled=True,
        allowed_arg_keys=EDIT_ALLOWED,
        required_arg_keys=EDIT_REQUIRED,
    )
    assert isinstance(parsed, dict)
    assert parsed == {'name': 'edit', 'arguments': OC2_ARGS}
    with pytest.raises(ValueError):
        loads_tolerant_json(
            OC2_RAW,
            json_repair_enabled=False,
            allowed_arg_keys=EDIT_ALLOWED,
            required_arg_keys=EDIT_REQUIRED,
        )


@pytest.mark.parametrize('with_id', [False, True], ids=['no-id', 'with-id'])
def test_order_b_is_chunk_boundary_invariant(*, with_id: bool) -> None:
    """Находит имя после длинных аргументов независимо от нарезки потока."""
    new = 'def foo():\n' + '    result += "changed"\n' * 40 + '    return result'
    old = 'def foo():\n    return "original"'
    suffix = ', "id": "call_1"' if with_id else ''
    raw = (
        f'{{"arguments": {{"newString": "{new}", "oldString": "{old}", '
        f'"path": "a.py"}}, "name": "edit"{suffix}}}'
    )
    assert len(new) > 600
    assert raw.index('"name": "edit"') >= 512
    assert raw.isascii()
    expected = [('edit', {'newString': new, 'oldString': old, 'path': 'a.py'})]
    whole = _normalize(raw)
    assert whole == expected
    assert _normalize(raw, chunk_size=1) == whole
    assert _normalize(raw, chunk_size=7) == whole


@pytest.mark.parametrize('path_last', [True, False], ids=['before-comma', 'before-brace'])
def test_trailing_unescaped_quote(*, path_last: bool) -> None:
    """Сохраняет кавычку значения перед запятой и перед закрывающей скобкой."""
    raw = TRAILING_RAW if path_last else (
        '{"name":"edit","arguments":'
        '{"path":"a.py","newString":"val = "b"","oldString":"val = "a""}}'
    )
    assert _arguments(_repair(raw)) == TRAILING_ARGS


def test_mixed_field_types() -> None:
    """Не превращает логический и целочисленный аргументы в строки."""
    raw = TRAILING_RAW.replace('"path":', '"replaceAll":true,"count":2,"path":')
    args = _arguments(_repair(raw))
    assert args == {**TRAILING_ARGS, 'replaceAll': True, 'count': 2}
    assert type(args['replaceAll']) is bool
    assert type(args['count']) is int


def test_backslash_before_raw_newline() -> None:
    """Сохраняет обратную косую черту и следующий за ней перевод строки."""
    new = 'a = "x"' + '\\' + '\nb = "y"'
    raw = (
        f'{{"name":"edit","arguments":{{"newString":"{new}",'
        '"oldString":"c = "z"","path":"a.py"}}'
    )
    assert _arguments(_repair(raw)) == {
        'newString': new,
        'oldString': 'c = "z"',
        'path': 'a.py',
    }


@pytest.mark.parametrize('allowed', [None, frozenset()], ids=['none', 'empty'])
def test_refuses_to_repair_without_schema(allowed: frozenset[str] | None) -> None:
    """Не восстанавливает неоднозначный текст без разрешённых ключей."""
    assert _repair(OC2_RAW, allowed=allowed) is None


def test_leaves_valid_strict_json_untouched() -> None:
    """Возвращает None, если исходный JSON уже валиден."""
    raw = json.dumps({'name': 'edit', 'arguments': OC2_ARGS})
    assert _repair(raw) is None


@pytest.mark.parametrize(
    'raw',
    [
        '{"name":"edit","arguments":{"newString":"x = "a"'
        '", "oldString": "fake"\ncontinued", "oldString": "real", "path": "a.py"}}',
        TRAILING_RAW.replace('"path":', '"oldString":"duplicate","path":'),
        TRAILING_RAW.replace('"name":', '"name":"edit","name":', 1),
        TRAILING_RAW.replace('"path":', '"undeclared":0,"path":'),
        TRAILING_RAW.replace(',"path":"a.py"', ''),
        TRAILING_RAW.replace('"path":', '"count":NaN,"path":'),
        TRAILING_RAW.replace('"path":', '"count":Infinity,"path":'),
        TRAILING_RAW.replace('"edit"', '"../edit"', 1),
        TRAILING_RAW.replace('"name":', '"extra":1,"name":', 1),
        TRAILING_RAW + '</tool_call>',
        TRAILING_RAW + '</tool>',
        TRAILING_RAW + '<tool_call>',
    ],
    ids=[
        'ambiguous-boundary',
        'duplicate-argument',
        'duplicate-envelope-key',
        'undeclared-argument',
        'missing-required-path',
        'nan',
        'infinity',
        'path-like-name',
        'extra-envelope-key',
        'tool-call-close',
        'tool-close',
        'tool-call-open',
    ],
)
def test_repair_fails_closed(raw: str) -> None:
    """Отклоняет неоднозначный вызов и нарушения схемы или структуры."""
    assert _repair(raw) is None


@pytest.mark.parametrize(('key', 'raw'), [
    ('id', TRAILING_RAW[:-1] + ',"id":"call_1"}'),
    ('name', TRAILING_RAW.replace('"path":', '"name":"bash","path":')),
])
def test_envelope_keys_cannot_conflict_with_arguments(key: str, raw: str) -> None:
    """Отклоняет конфликт ключей оболочки id/name с аргументами вызова."""
    assert _repair(raw, allowed=EDIT_ALLOWED | {key}) is None


def test_broken_field_limit() -> None:
    """Разрешает четыре сломанных поля, но отказывается чинить пять."""
    assert MAX_MULTI_QUOTE_FIELDS == 4
    allowed = EDIT_ALLOWED | {'first', 'second', 'third'}
    four = TRAILING_RAW.replace('"path":', '"first":"v = "1"","second":"v = "2"","path":')
    five = four.replace('"path":', '"third":"v = "3"","path":')
    assert _arguments(_repair(four, allowed=allowed)) == {
        **TRAILING_ARGS,
        'first': 'v = "1"',
        'second': 'v = "2"',
    }
    assert _repair(five, allowed=allowed) is None


def test_case_6_single_field_guard_still_rejects_multiple_fields() -> None:
    """Старый механизм не берётся за два одновременно сломанных поля."""
    raw = '{"name":"bash","arguments":{"command":"echo "hi"","description":"run "task""}}'
    assert repair_unescaped_json_quotes(
        raw, allowed_arg_keys=frozenset({'command', 'description'})
    ) is None


def test_stream_repair_disabled_rejects_oc2() -> None:
    """Строгий поток отклоняет OC2 при отключённом восстановлении."""
    with pytest.raises(LiveParserError):
        _normalize(OC2_RAW, repair_enabled=False)


def test_repair_20_kib_with_many_quotes() -> None:
    """Проверяет время восстановления длинного аргумента с сотнями кавычек."""
    line = '    out += "abcdefghij" + "klmnopqrst"\n'
    new = (line * 600)[: 20 * 1024]
    old = 'out = "before"\nreturn out'
    raw = (
        f'{{"name":"edit","arguments":{{"newString":"{new}",'
        f'"oldString":"{old}","path":"a.py"}}}}'
    )
    started = perf_counter()
    repaired = _repair(raw)
    elapsed = perf_counter() - started
    assert elapsed < 0.5, f'Восстановление заняло {elapsed:.3f} с'
    assert _arguments(repaired) == {'newString': new, 'oldString': old, 'path': 'a.py'}
