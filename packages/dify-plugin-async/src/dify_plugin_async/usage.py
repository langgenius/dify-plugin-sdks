import json
from decimal import Decimal
from typing import Self

import tiktoken
from pydantic import BaseModel

from .model_schema import PriceInfo
from .workers import run_blocking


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
        zero = Decimal("0.0")
        return cls(
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            prompt_unit_price=zero,
            prompt_price_unit=zero,
            prompt_price=zero,
            completion_unit_price=zero,
            completion_price_unit=zero,
            completion_price=zero,
            total_price=zero,
            currency="USD",
            latency=0,
        )

    @classmethod
    def from_prices(
        cls,
        prompt_tokens: int,
        completion_tokens: int,
        prompt: PriceInfo,
        completion: PriceInfo,
        latency: float,
    ) -> Self:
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
            currency=prompt.currency,
            latency=latency,
        )


def count_text_tokens(value: str) -> int:
    encoding = tiktoken.get_encoding("gpt2")
    return sum(
        len(encoding.encode_ordinary(value[start : start + 100_000]))
        for start in range(0, len(value), 100_000)
    )


def _estimate(
    payload: dict,
    text: str,
    calls: list[dict],
    counts: dict,
    tools: list[dict] | None,
    call_mode: str | None = None,
) -> None:
    def function_tokens(function: dict) -> int:
        return sum(
            count_text_tokens(k) + count_text_tokens(v) for k, v in function.items()
        )

    def call_tokens(call: dict) -> int:
        return (
            count_text_tokens("function")
            + function_tokens(call["function"])
            + sum(
                2 * count_text_tokens(key) + count_text_tokens(value)
                for key, value in call.items()
                if key != "function"
            )
        )

    if counts.get("prompt_tokens") is None:
        prompt = 0
        if "messages" in payload:
            prompt = 3
            for message in payload["messages"]:
                prompt += 3 + int("name" in message)
                for key, value in message.items():
                    if key == "tool_calls":
                        prompt += sum(call_tokens(call) for call in value)
                    elif isinstance(value, list):
                        prompt += count_text_tokens(
                            "".join(
                                block["text"]
                                for block in value
                                if block["type"] == "text"
                            )
                        )
                    else:
                        prompt += count_text_tokens(str(value))
        else:
            prompt = count_text_tokens(payload["prompt"] or "")
        for function in tools or []:
            prompt += count_text_tokens("type") + 2 * count_text_tokens("function")
            prompt += count_text_tokens("name") + count_text_tokens(function["name"])
            prompt += count_text_tokens("description") + count_text_tokens(
                function.get("description") or ""
            )
            prompt += count_text_tokens("parameters") + count_text_tokens(
                json.dumps(
                    function.get("parameters", {}), ensure_ascii=False, allow_nan=False
                )
            )
        counts["prompt_tokens"] = prompt
    if counts.get("completion_tokens") is None:
        counts["completion_tokens"] = count_text_tokens(text) + sum(
            function_tokens(call["function"])
            if call_mode == "function_call"
            else call_tokens(call)
            for call in calls
        )


async def response_tokens(
    payload: dict,
    counts: dict,
    text: str | list[dict] | None,
    calls: list[dict],
    call_mode: str | None = None,
) -> tuple[int, int]:
    if counts.get("prompt_tokens") is None or counts.get("completion_tokens") is None:
        completion = (
            "".join(
                block.get("data", block.get("text", ""))
                for block in text
                if block.get("type") == "text"
            )
            if isinstance(text, list)
            else text or ""
        )
        tools = payload.get("functions") or [
            tool["function"] for tool in payload.get("tools", [])
        ]
        await run_blocking(
            lambda: _estimate(payload, completion, calls, counts, tools, call_mode)
        )
    return counts["prompt_tokens"], counts["completion_tokens"]


async def prompt_tokens(payload: dict, tools: list[dict] | None) -> int:
    counts = {"completion_tokens": 0}
    await run_blocking(lambda: _estimate(payload, "", [], counts, tools))
    return counts["prompt_tokens"]
