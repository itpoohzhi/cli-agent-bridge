"""Admission headers preserve narrow legacy handler compatibility."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bridges" / "agy-bridge"))
from agy_runtime.lossless_prompt_facade import send_rejection_response  # noqa: E402
from agy_runtime.process_admission_guard import AdmissionOverloadError  # noqa: E402


def test_admission_headers_and_legacy_handler() -> None:
    calls: list[Any] = []

    class Wide:
        def _send(self, code: int, body: object, extra_headers: object = None) -> None:
            calls.append((code, body, extra_headers))

    class Narrow:
        def _send(self, code: int, body: object) -> None:
            calls.append((code, body, None))

    error = AdmissionOverloadError("admission_queue_full", retry_after_s=7)
    send_rejection_response(Wide(), error)
    send_rejection_response(Narrow(), error)
    assert calls[0][:2] == calls[1][:2]
    assert calls[0][0] == 429
    assert calls[0][2] == {"Retry-After": "7", "X-Bridge-Error-Scope": "local_backpressure"}


def test_admission_headers_with_var_keyword_handler() -> None:
    calls: list[dict[str, object]] = []

    class VarKw:
        def _send(self, code: int, body: object, **kwargs: object) -> None:
            calls.append(kwargs)

    error = AdmissionOverloadError("admission_queue_full", retry_after_s=7)
    send_rejection_response(VarKw(), error)
    assert len(calls) == 1
    assert calls[0]["extra_headers"] == {
        "Retry-After": "7",
        "X-Bridge-Error-Scope": "local_backpressure",
    }
