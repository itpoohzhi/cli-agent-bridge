"""Чистая stateless-трансляция Chat Completions в Responses API."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from typing import Any


class ResponsesRequestError(ValueError):
    """Вход не представим в Responses без потери семантики."""

    status = 400


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ResponsesRequestError(f"{label} must be an object")
    return value


def _items(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise ResponsesRequestError(f"{label} must be a list")
    return value


def _text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for value in content:
            part = _mapping(value, "content part")
            if part.get("type") not in (
                "text",
                "input_text",
                "output_text",
            ) or not isinstance(part.get("text"), str):
                raise ResponsesRequestError("expected a text content part")
            parts.append(part["text"])
        return "".join(parts)
    return json.dumps(content, ensure_ascii=False)


def _user_content(content: Any) -> str | list[dict[str, Any]]:
    if isinstance(content, str):
        return content
    result: list[dict[str, Any]] = []
    for value in _items(content, "user content"):
        part = _mapping(value, "content part")
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            result.append({"type": "input_text", "text": part["text"]})
        elif part.get("type") == "image_url":
            image = part.get("image_url")
            image = (
                {"url": image}
                if isinstance(image, str)
                else _mapping(image, "image_url")
            )
            if not isinstance(image.get("url"), str) or not image["url"]:
                raise ResponsesRequestError("image_url.url must be a nonempty string")
            item = {"type": "input_image", "image_url": image["url"]}
            if image.get("detail") is not None:
                item["detail"] = image["detail"]
            result.append(item)
        else:
            raise ResponsesRequestError("unsupported user content part")
    return result


def _assistant(msg: Mapping[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    text = _text(msg.get("content"))
    if text:
        result.append(
            {"role": "assistant", "content": [{"type": "output_text", "text": text}]}
        )
    if msg.get("tool_calls") is not None:
        for idx, value in enumerate(_items(msg["tool_calls"], "tool_calls")):
            call = _mapping(value, "tool call")
            function = _mapping(call.get("function"), "tool call function")
            name = function.get("name")
            if not isinstance(name, str) or not name:
                raise ResponsesRequestError("function name must be a nonempty string")
            arguments = function.get("arguments", "")
            if isinstance(arguments, Mapping):
                arguments = json.dumps(dict(arguments), ensure_ascii=False)
            if not isinstance(arguments, str):
                raise ResponsesRequestError(
                    "function arguments must be a string or object"
                )
            result.append(
                {
                    "type": "function_call",
                    "call_id": call.get("id") or f"call_{idx}",
                    "name": name,
                    "arguments": arguments,
                }
            )
    return result


def _function(value: Any) -> dict[str, Any]:
    tool = _mapping(value, "tool")
    if tool.get("type") != "function":
        raise ResponsesRequestError("only function tools are supported")
    if "name" in tool:
        result = copy.deepcopy(dict(tool))
    else:
        function = _mapping(tool.get("function"), "tool function")
        result = {
            "type": "function",
            **{
                key: copy.deepcopy(function[key])
                for key in ("name", "description", "parameters", "strict")
                if key in function
            },
        }
    if not isinstance(result.get("name"), str) or not result["name"]:
        raise ResponsesRequestError("tool name must be a nonempty string")
    return result


def _controls(body: Mapping[str, Any], result: dict[str, Any]) -> None:
    n = body.get("n")
    if n is not None and (isinstance(n, bool) or n != 1):
        raise ResponsesRequestError("Responses supports only n=1")
    stop = body.get("stop")
    if isinstance(stop, (str, list, tuple)) and stop:
        raise ResponsesRequestError("stop is not supported by Responses")
    for key in ("logprobs", "logit_bias"):
        if body.get(key):
            raise ResponsesRequestError(f"{key} is not supported by Responses")
    for key in ("top_logprobs", "seed"):
        if body.get(key) is not None:
            raise ResponsesRequestError(f"{key} is not supported by Responses")
    for key in ("presence_penalty", "frequency_penalty"):
        if body.get(key) is not None and body[key] != 0:
            raise ResponsesRequestError(f"{key} is not supported by Responses")
    metadata = body.get("metadata")
    if isinstance(metadata, Mapping):
        result["metadata"] = copy.deepcopy(dict(metadata))
    if isinstance(body.get("service_tier"), str):
        result["service_tier"] = body["service_tier"]
    for key in (
        "parallel_tool_calls",
        "temperature",
        "top_p",
        "prompt_cache_key",
        "user",
    ):
        if body.get(key) is not None:
            result[key] = copy.deepcopy(body[key])
    maximum = body.get("max_completion_tokens")
    if maximum is None:
        maximum = body.get("max_tokens")
    if maximum is not None:
        result["max_output_tokens"] = maximum
    reasoning = body.get("reasoning")
    if reasoning is not None:
        reasoning = dict(_mapping(reasoning, "reasoning"))
    effort = body.get("reasoning_effort", body.get("effort"))
    if "reasoning_effort" in body or "effort" in body:
        effort = str(effort or "").strip().lower()
        reasoning = (
            {**(reasoning or {}), "effort": effort}
            if effort not in ("", "off", "none", "disabled")
            else None
        )
    if reasoning is not None:
        result["reasoning"] = copy.deepcopy(reasoning)
    form = body.get("response_format")
    if form is not None:
        form = _mapping(form, "response_format")
        if form.get("type") == "json_object":
            result["text"] = {"format": {"type": "json_object"}}
        elif form.get("type") == "json_schema":
            schema = _mapping(form.get("json_schema"), "json_schema")
            result["text"] = {
                "format": {"type": "json_schema", **copy.deepcopy(dict(schema))}
            }
        elif form.get("type") != "text":
            raise ResponsesRequestError("unsupported response_format")


def encode_responses_request(
    body: Mapping[str, Any], *, force_stream: bool = False
) -> dict[str, Any]:
    """Создаёт независимое wire-тело; chat-only поля не попадают в апстрим."""
    body = _mapping(body, "request")
    result: dict[str, Any] = {
        "store": False,
        "stream": force_stream or bool(body.get("stream", False)),
    }
    if "model" in body:
        result["model"] = body["model"]
    inputs: list[dict[str, Any]] = []
    instructions: list[str] = []
    for value in _items(body.get("messages"), "messages"):
        msg = _mapping(value, "message")
        role = msg.get("role")
        if role in ("system", "developer"):
            instructions.append(_text(msg.get("content")))
        elif role == "user":
            inputs.append(
                {"role": "user", "content": _user_content(msg.get("content"))}
            )
        elif role == "assistant":
            inputs.extend(_assistant(msg))
        elif role == "tool":
            inputs.append(
                {
                    "type": "function_call_output",
                    "call_id": str(msg.get("tool_call_id") or ""),
                    "output": _text(msg.get("content")),
                }
            )
        else:
            raise ResponsesRequestError("unsupported message role")
    result["input"] = inputs
    if instructions:
        result["instructions"] = "\n\n".join(instructions)
    if body.get("tools") is not None:
        result["tools"] = [_function(tool) for tool in _items(body["tools"], "tools")]
    choice = body.get("tool_choice")
    if choice is not None:
        if isinstance(choice, str):
            if choice not in ("auto", "none", "required"):
                raise ResponsesRequestError("unsupported tool_choice")
            result["tool_choice"] = choice
        else:
            choice = _mapping(choice, "tool_choice")
            function = _function(choice)
            result["tool_choice"] = {"type": "function", "name": function["name"]}
    _controls(body, result)
    return result
