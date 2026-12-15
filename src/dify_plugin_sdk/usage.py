import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Self, TypedDict

import tiktoken
from pydantic import BaseModel

from .model_schema import PriceInfo, PriceType
from .workers import run_blocking


class TokenCounts(TypedDict, total=False):
    prompt_tokens: int
    completion_tokens: int


def token_counts(raw: object) -> TokenCounts:
    counts: TokenCounts = {}
    if isinstance(raw, dict):
        prompt = raw.get("prompt_tokens")
        completion = raw.get("completion_tokens")
        if type(prompt) is int and prompt >= 0:
            counts["prompt_tokens"] = prompt
        if type(completion) is int and completion >= 0:
            counts["completion_tokens"] = completion
    return counts


def _combined_currency(
    currency: str, amount: Decimal, other_currency: str, other_amount: Decimal
) -> str:
    if not other_amount:
        return currency
    if amount and currency != other_currency:
        msg = "Cannot combine model prices in different currencies"
        raise ValueError(msg)
    return other_currency


class Usage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    prompt_unit_price: Decimal
    prompt_price_unit: Decimal
    prompt_price: Decimal
    completion_unit_price: Decimal
    completion_price_unit: Decimal
    completion_price: Decimal
    total_price: Decimal
    currency: str
    latency: float

    @classmethod
    def empty(cls) -> Self:
        zero = PriceInfo.from_pricing(None, PriceType.INPUT, 0)
        return cls.from_prices(0, 0, zero, zero, latency=0)

    def accumulate(self, usage: "Usage") -> None:
        """Add token counts and charges from one model call."""
        self.currency = _combined_currency(
            self.currency,
            self.total_price or self.prompt_price or self.completion_price,
            usage.currency,
            usage.total_price or usage.prompt_price or usage.completion_price,
        )
        self.prompt_tokens += usage.prompt_tokens
        self.completion_tokens += usage.completion_tokens
        self.total_tokens += usage.total_tokens
        self.prompt_price += usage.prompt_price
        self.completion_price += usage.completion_price
        self.total_price += usage.total_price

    @classmethod
    def from_prices(
        cls,
        prompt_tokens: int,
        completion_tokens: int,
        prompt: PriceInfo,
        completion: PriceInfo,
        latency: float,
    ) -> Self:
        currency = _combined_currency(
            prompt.currency,
            prompt.total_amount,
            completion.currency,
            completion.total_amount,
        )
        return cls(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            prompt_unit_price=prompt.unit_price,
            prompt_price_unit=prompt.unit,
            prompt_price=prompt.total_amount,
            completion_unit_price=completion.unit_price,
            completion_price_unit=completion.unit,
            completion_price=completion.total_amount,
            total_price=prompt.total_amount + completion.total_amount,
            currency=currency,
            latency=latency,
        )


_TOKEN_CHUNK_CHARS = 100_000


def _count_chunk(encoding: tiktoken.Encoding, chunk: str) -> int:
    try:
        return len(encoding.encode_ordinary(chunk))
    except UnicodeEncodeError:
        safe = chunk.encode("utf-8", errors="replace").decode("utf-8")
        return len(encoding.encode_ordinary(safe))


def count_text_tokens(value: str, *, encoding: tiktoken.Encoding | None = None) -> int:
    if not value:
        return 0
    enc = tiktoken.get_encoding("gpt2") if encoding is None else encoding
    if len(value) <= _TOKEN_CHUNK_CHARS:
        return _count_chunk(enc, value)
    return sum(
        _count_chunk(enc, value[start : start + _TOKEN_CHUNK_CHARS])
        for start in range(0, len(value), _TOKEN_CHUNK_CHARS)
    )


def _text_tokens(value: object, encoding: tiktoken.Encoding) -> int:
    return count_text_tokens(
        value if isinstance(value, str) else str(value), encoding=encoding
    )


def _function_tokens(function: object, encoding: tiktoken.Encoding) -> int:
    if not isinstance(function, dict):
        return 0
    return sum(
        _text_tokens(k, encoding) + _text_tokens(v, encoding)
        for k, v in function.items()
    )


def _call_tokens(call: object, encoding: tiktoken.Encoding) -> int:
    if not isinstance(call, dict):
        return 0
    return (
        count_text_tokens("function", encoding=encoding)
        + _function_tokens(call.get("function"), encoding)
        + sum(
            2 * _text_tokens(key, encoding) + _text_tokens(value, encoding)
            for key, value in call.items()
            if key != "function"
        )
    )


def _block_text(blocks: Sequence[object], *fields: str) -> str:
    parts = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        for field in fields:
            if isinstance(value := block.get(field), str):
                parts.append(value)
                break
    return "".join(parts)


def _prompt_tokens(
    payload: Mapping[str, Any],
    tools: Sequence[Mapping[str, object]] | None,
    encoding: tiktoken.Encoding,
) -> int:
    if "messages" in payload:
        prompt = 3
        messages = payload["messages"]
        for message in messages if isinstance(messages, list) else ():
            if not isinstance(message, dict):
                continue
            prompt += 3 + int("name" in message)
            for key, value in message.items():
                if key == "tool_calls":
                    prompt += (
                        sum(_call_tokens(call, encoding) for call in value)
                        if isinstance(value, list)
                        else 0
                    )
                elif isinstance(value, list):
                    prompt += _text_tokens(_block_text(value, "text"), encoding)
                else:
                    prompt += _text_tokens(value, encoding)
    else:
        raw_prompt = payload.get("prompt")
        prompt = count_text_tokens(
            raw_prompt if isinstance(raw_prompt, str) else "", encoding=encoding
        )
    if not isinstance(tools, list) or not tools:
        return prompt
    overhead = 2 * _text_tokens("function", encoding) + sum(
        _text_tokens(field, encoding)
        for field in ("type", "name", "description", "parameters")
    )
    for function in tools:
        if not isinstance(function, dict):
            continue
        prompt += overhead
        prompt += _text_tokens(function.get("name") or "", encoding)
        prompt += _text_tokens(function.get("description") or "", encoding)
        params = function.get("parameters", {})
        try:
            serialized = json.dumps(
                params, ensure_ascii=False, allow_nan=True, default=str
            )
        except (TypeError, ValueError):
            serialized = repr(params)
        prompt += _text_tokens(serialized, encoding)
    return prompt


async def response_tokens(
    payload: Mapping[str, Any],
    counts: TokenCounts,
    text: object,
    calls: Sequence[object],
    call_mode: str | None = None,
) -> tuple[int, int]:
    prompt = counts.get("prompt_tokens")
    completion = counts.get("completion_tokens")
    if prompt is not None and completion is not None:
        return prompt, completion

    def estimate() -> tuple[int, int]:
        encoding = tiktoken.get_encoding("gpt2")
        prompt_count, completion_count = prompt, completion
        if prompt_count is None:
            tools = payload.get("functions")
            if not isinstance(tools, list) and isinstance(
                raw := payload.get("tools"), list
            ):
                tools = [tool.get("function") for tool in raw if isinstance(tool, dict)]
            prompt_count = _prompt_tokens(payload, tools, encoding)
        if completion_count is None:
            content = (
                _block_text(text, "data", "text") if isinstance(text, list) else text
            )
            completion_count = count_text_tokens(
                content if isinstance(content, str) else "", encoding=encoding
            ) + sum(
                _function_tokens(call.get("function"), encoding)
                if call_mode == "function_call" and isinstance(call, dict)
                else _call_tokens(call, encoding)
                for call in calls
            )
        return prompt_count, completion_count

    return await run_blocking(estimate)


async def prompt_tokens(
    payload: Mapping[str, Any], tools: Sequence[Mapping[str, object]] | None
) -> int:
    return await run_blocking(
        lambda: _prompt_tokens(payload, tools, tiktoken.get_encoding("gpt2"))
    )
