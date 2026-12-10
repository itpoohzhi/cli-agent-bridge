"""Минимальные пробы GigaChat без инструментов и длительных таймаутов GoPro."""

from core.sq_probe_contract import ProbeBackendAdapter, ProbeTarget
from core.sq_probe_http import (
    ProbeSender,
    execute_probe_request,
    unconfigured_probe_sender,
)
from core.sq_types import ProbeResult


def build_gigachat_probe_request(target: ProbeTarget) -> dict[str, object]:
    """Строит короткую нестриминговую пробу с выключенным рассуждением."""
    return {
        "model": target.pair.model_id,
        "max_tokens": target.max_tokens,
        "messages": [{"role": "user", "content": "OK"}],
        "stream": False,
        "reasoning_effort": "off",
    }


class GigaChatProbeAdapter(ProbeBackendAdapter):
    """Однократная проба с общим HTTP-контрактом классификации и таймаута."""

    def __init__(self, sender: ProbeSender | None = None) -> None:
        """Подключает отправитель, принимающий явный короткий таймаут открытия."""
        self._sender: ProbeSender = (
            unconfigured_probe_sender if sender is None else sender
        )

    def probe(self, target: ProbeTarget, now_s: float) -> ProbeResult:
        """Передаёт opener_timeout_s через общий вызов с пределом deadline_s и 5 с."""
        return execute_probe_request(
            target, now_s, build_gigachat_probe_request(target), self._sender
        )
