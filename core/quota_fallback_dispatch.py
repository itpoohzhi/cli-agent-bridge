"""Агент-агностичный выбор модели до первого байта без собственного кэша квот."""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Protocol

from core import fallback_chain_overrides as _ov
from core import model_fallback_chain as _mfc
from core.quota_classifier import QuotaClassification, QuotaRules, classify_429

Payload = Mapping[str, object]

class CandidateSkippedError(Exception):
    """Локальный пропуск кандидата до обращения к upstream без штрафа старта."""

    def __init__(self, reason: str, retry_after_s: float | None = None) -> None:
        super().__init__(reason)
        self.reason: str = reason
        self.retry_after_s: float | None = retry_after_s

def _pos_delay(val: float | None) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val) if math.isfinite(val) and val > 0 else None
    return None

class ChunkStream(Protocol):
    def __aiter__(self) -> ChunkStream: ...
    async def __anext__(self) -> Payload: ...
    async def aclose(self) -> None: ...

@dataclass(frozen=True, slots=True, kw_only=True)
class DispatchResponse:
    """Независимый от HTTP-фреймворка ответ; body сохраняет сырое тело ошибки."""

    status_code: int
    payload: Payload = field(default_factory=dict[str, object])
    headers: Mapping[str, str] = field(default_factory=dict[str, str])
    stream: ChunkStream | None = None
    body: bytes = b""

@dataclass(frozen=True, slots=True, kw_only=True)
class DispatchPorts:
    """Внедряемые транспорт, единый breaker, штрафы и монотонные часы."""

    send: Callable[[Payload, float | None], Awaitable[DispatchResponse]]
    breaker: _mfc.QuotaBreakerPort
    record_start_failure: Callable[[str, str], object]
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    monotonic: Callable[[], float] = time.monotonic

@dataclass(slots=True)
class _ModelStream:
    source: ChunkStream
    model: str
    first: Payload | None = None

    def __aiter__(self) -> _ModelStream:
        return self

    async def __anext__(self) -> Payload:
        try:
            chunk, self.first = self.first, None
            chunk = await anext(self.source) if chunk is None else chunk
            return {**chunk, "model": self.model}
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        self.first = None
        await self.source.aclose()

@dataclass(frozen=True, slots=True)
class _Ready:
    response: DispatchResponse
    first: Payload | None = None

@dataclass(slots=True)
class _Run:
    alias: str
    chain: _mfc.FallbackChain
    deadline: float
    attempts: list[tuple[str, str]] = field(default_factory=list)
    retry_at: list[float] = field(default_factory=list)
    rejections: list[dict[str, object]] = field(default_factory=list)
    provenance: str = "unknown"

def _present(ready: _Ready, public: str, model: str, count: int) -> DispatchResponse:
    r = ready.response
    drop = {"x-bridge-fallback-model", "x-bridge-fallback-attempts"}
    hdrs = {k: v for k, v in r.headers.items() if k.lower() not in drop}
    hdrs |= {"x-bridge-fallback-model": model, "x-bridge-fallback-attempts": str(count)}
    ok, src = 200 <= r.status_code < 300, r.stream
    body = {**r.payload, "model": public} if ok else r.payload
    stream = _ModelStream(src, public, ready.first) if src is not None and ok else src
    return replace(r, headers=hdrs, payload=body, stream=stream)

@dataclass(slots=True)
class FallbackDispatcher:
    """Dispatch принимает исходный запрос; send не должен писать байты клиенту."""

    catalog: _mfc.FallbackCatalog
    ports: DispatchPorts
    env: Mapping[str, str] | None = None

    async def dispatch(self, request: Payload) -> DispatchResponse:
        """Раскрывает алиас; флаг перечитывается на каждом входе, по умолчанию false."""
        alias = request.get("model")
        if not isinstance(alias, str):
            raise ValueError("model must be a string")
        env = os.environ if self.env is None else self.env
        flag = env.get("BRIDGE_MODEL_FALLBACK_ENABLED", "false").strip().lower()
        chain = self.catalog.chains.get(alias)
        if flag != "true" or chain is None:
            return await self._direct(request, chain)
        rules = QuotaRules.from_config(self.catalog.quota_rules, env=env)
        prep = _ov.prepare_alias_request(
            request, alias, chain, chars_per_token=self.catalog.chars_per_token
        )
        dl = self.ports.monotonic() + self.catalog.total_budget_s
        run = _Run(alias, chain, dl, provenance=prep.estimate_provenance)
        for cand in self._select(run, prep):
            if self.ports.monotonic() >= run.deadline:
                break
            req = _ov.apply_fallback_overrides(prep.payload, chain, cand)
            if (resp := await self._candidate(req, run, rules)) is not None:
                return resp
        return self._exhausted(run, rules)

    def _select(
        self, run: _Run, prep: _ov.PreparedAliasRequest
    ) -> tuple[_mfc.FallbackCandidate, ...]:
        brk, ch, cat = self.ports.breaker, run.chain, self.catalog
        blk = [c.model for c in ch.candidates if _mfc.candidate_blocked(brk, c)]
        run.attempts.extend((m, "blocked") for m in blk)
        over = ch.max_images is not None and prep.retained_image_count > ch.max_images
        skip = over or prep.budget_error_code == "context_budget_exhausted"
        sel = () if skip else cat.select_candidates(run.alias, prep.payload, brk)
        sids = {c.model for c in sel}
        rejs = _ov.collect_local_rejections(ch, prep, sids, set(blk), allow_paid=cat.allow_paid)
        run.rejections.extend(rejs)
        return sel

    async def _direct(
        self, request: Payload, chain: _mfc.FallbackChain | None
    ) -> DispatchResponse:
        alias = str(request["model"])
        model = chain.disabled_target if chain else alias
        payload: Payload = request
        if chain is not None:
            cpt = self.catalog.chars_per_token
            prep = _ov.prepare_alias_request(
                request, alias, chain, chars_per_token=cpt, target_model=model
            )
            if prep.budget_error_code == "context_budget_exhausted":
                run = _Run(alias, chain, self.ports.monotonic(), provenance=prep.estimate_provenance)
                run.rejections = _ov.collect_local_rejections(chain, prep, (), ())
                return self._exhausted(run, QuotaRules.from_config(self.catalog.quota_rules, env=self.env))
            payload = prep.payload
        resp = await self.ports.send(_ov.apply_fallback_overrides(payload, chain), None)
        if resp.status_code in (402, 408, 429) or resp.status_code >= 500:
            _ = self.ports.record_start_failure(model, f"http_{resp.status_code}")
        if chain is None:
            return resp
        public = alias if chain.preserve_alias_in_response else model
        return _present(_Ready(resp), public, model, 1)

    async def _open(self, request: Payload, timeout: float) -> _Ready:
        resp = await self.ports.send(request, timeout)
        if resp.stream is None or not 200 <= resp.status_code < 300:
            return _Ready(resp)
        try:
            first = await anext(resp.stream)
        except BaseException as exc:
            await resp.stream.aclose()
            if isinstance(exc, StopAsyncIteration):
                raise OSError("empty upstream stream") from None
            raise
        return _Ready(resp, first)

    async def _attempt(self, request: Payload, run: _Run) -> _Ready | None:
        rem = run.deadline - self.ports.monotonic()
        if rem <= 0:
            return None
        model = str(request["model"])
        tout = min(rem, self.catalog.attempt_first_byte_timeout_s)
        try:
            ready = await asyncio.wait_for(self._open(request, tout), tout)
        except CandidateSkippedError as exc:
            why = exc.reason
            if why in _ov.ADMISSION_REJECTION_REASONS:
                run.rejections.append(
                    {"candidate": model, "reason": why, "local": True}
                )
            else:
                run.attempts.append((model, why))
            if (delay := _pos_delay(exc.retry_after_s)) is not None:
                run.retry_at.append(self.ports.monotonic() + delay)
            return None
        except PermissionError:
            run.attempts.append((model, "permission_denied"))
            return None
        except (TimeoutError, OSError) as exc:
            is_to = isinstance(exc, TimeoutError)
            why = "first_byte_timeout" if is_to else "pre_first_byte_failure"
            run.attempts.append((model, why))
            _ = self.ports.record_start_failure(model, why)
            return None
        return await self._finish_attempt(ready, run, model)

    async def _finish_attempt(
        self, ready: _Ready, run: _Run, model: str
    ) -> _Ready | None:
        st = ready.response.status_code
        if st != 429:
            run.attempts.append((model, "ok" if 200 <= st < 300 else f"http_{st}"))
        if st in (402, 408) or st >= 500:
            _ = self.ports.record_start_failure(model, f"http_{st}")
            if ready.response.stream is not None:
                await ready.response.stream.aclose()
            return None
        return ready

    def _quota(
        self, resp: DispatchResponse, run: _Run, rules: QuotaRules, model: str
    ) -> QuotaClassification:
        raw = resp.body or json.dumps(resp.payload, ensure_ascii=False).encode()
        dec = classify_429(resp.headers, raw, rules)
        why = "429_quota" if dec.is_quota else "http_429"
        run.attempts.append((model, why))
        if dec.is_quota:
            meta = next(c for c in run.chain.candidates if c.model == model)
            pair = _mfc.quota_pair_key(meta)
            self.ports.breaker.record_429(pair or model, ttl_s=dec.reset_s, reason=why)
            if scope := _mfc.scope_key(meta):
                self.ports.breaker.record_429(scope, ttl_s=dec.reset_s, reason=why)
            run.retry_at.append(self.ports.monotonic() + dec.reset_s)
        else:
            _ = self.ports.record_start_failure(model, why)
            if dec.retry_after_s is not None:
                run.retry_at.append(self.ports.monotonic() + dec.retry_after_s)
        return dec

    async def _sleep_retry(
        self, dec: QuotaClassification, run: _Run, retried: bool
    ) -> bool:
        delay, rem = dec.retry_after_s, run.deadline - self.ports.monotonic()
        if retried or not dec.retry_allowed or delay is None or delay >= rem:
            return False
        try:
            await asyncio.wait_for(self.ports.sleep(delay), rem)
        except TimeoutError:
            return False
        return True

    async def _candidate(
        self, request: Payload, run: _Run, rules: QuotaRules
    ) -> DispatchResponse | None:
        model = str(request["model"])
        meta = next(c for c in run.chain.candidates if c.model == model)
        for retried in (False, True):
            if _mfc.candidate_blocked(self.ports.breaker, meta):
                return None
            ready = await self._attempt(request, run)
            if ready is None:
                return None
            if ready.response.status_code != 429:
                pub = run.alias if run.chain.preserve_alias_in_response else model
                cnt = _ov.network_attempt_count(run.attempts)
                return _present(ready, pub, model, cnt)
            dec = self._quota(ready.response, run, rules, model)
            if ready.response.stream is not None:
                await ready.response.stream.aclose()
            if not await self._sleep_retry(dec, run, retried):
                return None
        return None

    def _exhausted(self, run: _Run, rules: QuotaRules) -> DispatchResponse:
        now, dflt = self.ports.monotonic(), rules.cooldown_default_s
        wait = _ov.retry_after_seconds(run.retry_at, now, dflt, rules.cooldown_max_s)
        code, prov = run.chain.exhausted_status_code, run.provenance
        st, net, body = _ov.build_exhausted_result(
            run.alias, run.attempts, run.rejections, exhausted_status_code=code, estimate_provenance=prov
        )
        hdrs = {"Retry-After": str(wait), "x-bridge-fallback-attempts": str(net)}
        return DispatchResponse(status_code=st, headers=hdrs, payload=body)
