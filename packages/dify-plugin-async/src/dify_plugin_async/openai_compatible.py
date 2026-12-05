import json
from codecs import decode, getincrementaldecoder
from collections.abc import AsyncGenerator, Awaitable, Sequence
from contextlib import aclosing, asynccontextmanager, suppress
from http import HTTPStatus
from io import IncrementalNewlineDecoder
from typing import Literal
from urllib.parse import urljoin
from uuid import uuid4

import httpx2

from .config import DifyPluginEnv
from .errors import (
    InvokeAuthorizationError,
    InvokeBadRequestError,
    InvokeConnectionError,
    InvokeError,
    InvokeServerUnavailableError,
)
from .http import request_client, request_headers
from .messages import (
    ImagePromptMessageContent,
    PromptMessage,
    TextPromptMessageContent,
    ToolPromptMessage,
    VideoPromptMessageContent,
    parse_prompt_message,
)
from .model import (
    AssistantMessage,
    Delta,
    LargeLanguageModel,
    LLMResult,
    LLMResultChunk,
)
from .model_schema import ModelSchema
from .session import get_current_session
from .tool_schema import PromptMessageTool
from .usage import Usage, prompt_tokens, response_tokens


class CredentialsValidateFailedError(Exception):
    """Dify's protocol error for a failed credential check."""


_HTTP_ERRORS: dict[type[InvokeError], tuple[type[Exception], ...]] = {
    InvokeBadRequestError: (httpx2.InvalidURL, httpx2.HTTPStatusError),
    InvokeServerUnavailableError: (
        httpx2.NetworkError,
        httpx2.RemoteProtocolError,
        httpx2.ConnectTimeout,
    ),
    InvokeConnectionError: (httpx2.TimeoutException,),
}


def _payload(
    model: str,
    credentials: dict,
    prompt: dict,
    parameters: dict,
    tools: list[dict] | None,
    stop: list[str] | None,
    stream: bool,
    user_id: str,
) -> tuple[str, dict]:
    data = {
        **parameters,
        **prompt,
        "model": credentials.get("endpoint_model_name") or model,
        "stream": stream,
    }
    if isinstance(fmt := data.get("response_format"), str):
        data["response_format"] = {"type": fmt}
        if fmt == "json_schema" and "json_schema" in data:
            schema = data.pop("json_schema")
            if isinstance(schema, str):
                # Preserve malformed input so the provider can explain its rejection.
                with suppress(json.JSONDecodeError):
                    schema = json.loads(schema)
            data["response_format"]["json_schema"] = schema
    call_mode = credentials.get("function_calling_type", "no_call")
    mode = credentials["mode"]
    if mode == "chat":
        path = "chat/completions"
    elif mode == "completion":
        path = "completions"
    else:
        msg = "Expected a chat or text completion request"
        raise ValueError(msg)
    if tools and call_mode == "tool_call":
        data["tools"] = [{"type": "function", "function": tool} for tool in tools]
        data.setdefault("tool_choice", "auto")
    elif tools and call_mode == "function_call":
        data["functions"] = tools
    if stop:
        data["stop"] = stop
    if user_id:
        data["user"] = user_id
    return path, data


async def _body(response: httpx2.Response) -> AsyncGenerator[bytes, None]:
    session = get_current_session()
    config = session.config if session else DifyPluginEnv()
    size = 0
    async for part in response.aiter_bytes():
        size += len(part)
        if size > config.MAX_MODEL_RESPONSE_BYTES:
            msg = "Model response exceeds the configured byte limit"
            raise ValueError(msg)
        yield part


def _model_object(payload: str, error_type: type[Exception] = ValueError) -> dict:
    data = json.loads(payload)
    if not isinstance(data, dict):
        msg = "Expected a JSON object in the model response"
        raise error_type(msg)
    if error_type is CredentialsValidateFailedError and data.get("error") is not None:
        msg = "Provider returned an error in the model response"
        raise error_type(msg)
    return data


async def _text(response: httpx2.Response) -> str:
    async with aclosing(_body(response)) as body:
        raw = b"".join([part async for part in body])
    return raw.decode(response.encoding or "utf-8").removeprefix("\ufeff")


async def _records(
    response: httpx2.Response, delimiter: str
) -> AsyncGenerator[str, None]:
    if not delimiter:
        msg = "Stream delimiter must not be empty"
        raise ValueError(msg)
    delimiter = decode(delimiter, "unicode_escape")
    delimiter = delimiter.replace("\r\n", "\n").replace("\r", "\n")
    newline = IncrementalNewlineDecoder(
        getincrementaldecoder(response.encoding or "utf-8")(), translate=True
    )
    pending = ""
    first = True
    async with aclosing(_body(response)) as body:
        async for part in body:
            text = newline.decode(part)
            if first and text:
                text = text.removeprefix("\ufeff")
                first = False
            pending += text
            while delimiter in pending:
                record, _, pending = pending.partition(delimiter)
                yield record
    pending += newline.decode(b"", final=True)
    for record in pending.split(delimiter):
        if record:
            yield record


def _event(record: str, *, sse: bool) -> dict | Literal["[DONE]"] | None:
    record = record.strip()
    if record and not record.startswith(("{", "[")):
        data_lines = []
        with_continuation = []
        for line in record.split("\n"):
            field, _, value = line.partition(":")
            if field == "data":
                value = value.removeprefix(" ")
                data_lines.append(value)
                with_continuation.append(value)
            elif field in {"", "id", "event", "retry"}:
                sse = True
            elif data_lines:
                with_continuation.append(line)
        if not data_lines and not sse:
            msg = "Invalid JSON in the model stream"
            raise ValueError(msg)
        if data_lines != with_continuation:
            # Some endpoints prefix only the first line of a formatted JSON object.
            try:
                return _model_object("\n".join(with_continuation))
            except json.JSONDecodeError:
                pass  # A conforming SSE consumer ignores unknown fields.
        record = "\n".join(data_lines).strip()
    if record == "[DONE]":
        return "[DONE]"
    return _model_object(record) if record else None


@asynccontextmanager
async def _response(
    path: str,
    payload: dict,
    credentials: dict,
    error_type: type[Exception] = InvokeError,
) -> AsyncGenerator[httpx2.Response, None]:
    url = urljoin(credentials["endpoint_url"].rstrip("/") + "/", path)
    api_key = credentials.get("api_key")
    try:
        headers = request_headers(
            {"Accept-Charset": "utf-8"},
            credentials.get("extra_headers") or {},
            {"Authorization": "Bearer " + api_key} if api_key else {},
        )
    except (ValueError, TypeError) as exc:
        if error_type is CredentialsValidateFailedError:
            raise
        raise InvokeAuthorizationError from exc
    session = get_current_session()
    config = session.config if session else DifyPluginEnv()
    read_timeout = (
        300
        if error_type is CredentialsValidateFailedError
        else config.MAX_REQUEST_TIMEOUT
    )
    async with (
        request_client(target_url=url) as client,
        client.stream(
            "POST",
            url,
            json=payload,
            headers=headers,
            timeout=httpx2.Timeout(read_timeout, connect=10, write=10),
        ) as response,
    ):
        status = response.status_code
        if status != HTTPStatus.OK:
            if error_type is InvokeError:
                body = await _text(response)
                msg = f"API request failed with status code {status}: {body}"
                raise InvokeError(msg)
            msg = f"Model endpoint returned HTTP {status}"
            raise error_type(msg)
        yield response


class OpenAICompatibleLLM(LargeLanguageModel):
    """An async provider for the chat/completions and completions endpoints."""

    async def get_customizable_model_schema(
        self, model: str, credentials: dict
    ) -> ModelSchema:
        mode = credentials.get("mode")
        if mode not in {"chat", "completion"}:
            msg = f"Unknown completion type {mode}"
            raise ValueError(msg)
        calling = credentials.get("function_calling_type")
        features = [
            name
            for name, enabled in (
                ("tool-call", calling == "function_call"),
                ("multi-tool-call", calling == "tool_call"),
                (
                    "stream-tool-call",
                    credentials.get("stream_function_calling", "supported")
                    == "supported",
                ),
                ("vision", credentials.get("vision_support") == "support"),
                ("video", credentials.get("video_support") == "support"),
            )
            if enabled
        ]
        rules = []
        for name, zh_label, default, low, high, en_help, zh_help in (
            (
                "temperature",
                "温度",
                0.7,
                0,
                2,
                "Higher values make sampling more random.",
                "增大该值会提高采样的随机性。",
            ),
            (
                "top_p",
                "Top P",
                1,
                0,
                1,
                "Sample from tokens up to this cumulative probability.",
                "从累积概率达到该阈值的候选词元中采样。",
            ),
            (
                "frequency_penalty",
                "频率惩罚",
                0,
                -2,
                2,
                "Penalize tokens according to how often they have appeared.",
                "根据词元已出现的次数施加惩罚。",
            ),
            (
                "presence_penalty",
                "存在惩罚",
                0,
                -2,
                2,
                "Penalize tokens that have already appeared.",
                "对已经出现过的词元施加惩罚。",
            ),
        ):
            rule = {
                "name": name,
                "label": {"en_US": name.replace("_", " ").title(), "zh_Hans": zh_label},
                "type": "float",
                "help": {"en_US": en_help, "zh_Hans": zh_help},
                "default": float(credentials.get(name, default)),
                "min": low,
                "max": high,
            }
            if name in {"temperature", "top_p"}:
                rule["precision"] = 2
            rules.append(rule)
        rules.append({
            "name": "max_tokens",
            "label": {"en_US": "Max Tokens", "zh_Hans": "最大标记"},
            "help": {
                "en_US": "Maximum number of tokens to generate.",
                "zh_Hans": "最多可生成的词元数。",
            },
            "type": "int",
            "default": 512,
            "min": 1,
            "max": int(credentials.get("max_tokens_to_sample", 4096)),
        })
        return ModelSchema.model_validate({
            "model": model,
            "model_type": "llm",
            "label": {"en_US": model},
            "fetch_from": "customizable-model",
            "features": features,
            "model_properties": {
                "mode": mode,
                "context_size": int(credentials.get("context_size", 4096)),
            },
            "parameter_rules": rules,
            "pricing": {
                "input": credentials.get("input_price", 0),
                "output": credentials.get("output_price", 0),
                "unit": credentials.get("unit", 0),
                "currency": credentials.get("currency", "USD"),
            },
        })

    async def _response_usage(
        self,
        model: str,
        credentials: dict,
        payload: dict,
        counts: dict,
        text: str | list[dict] | None,
        calls: list[dict],
    ) -> Usage:
        prompt, completion = await response_tokens(
            payload, counts, text, calls, credentials.get("function_calling_type")
        )
        return await self._calc_response_usage(model, credentials, prompt, completion)

    @property
    def _invoke_error_mapping(
        self,
    ) -> dict[type[InvokeError], tuple[type[Exception], ...]]:
        return _HTTP_ERRORS.copy()

    def _convert_prompt_message_to_dict(
        self, message: PromptMessage, credentials: dict | None = None
    ) -> dict:
        call_mode = (credentials or {}).get("function_calling_type", "no_call")
        content = message.content
        if isinstance(content, list):
            blocks = []
            for part in content:
                if isinstance(part, TextPromptMessageContent):
                    blocks.append({"type": "text", "text": part.data})
                elif isinstance(part, ImagePromptMessageContent):
                    blocks.append({
                        "type": "image_url",
                        "image_url": {"url": part.data, "detail": part.detail.value},
                    })
                elif isinstance(part, VideoPromptMessageContent):
                    blocks.append({
                        "type": "video_url",
                        "video_url": {"url": part.data},
                    })
                elif message.role != "user":
                    # A provider may encode its own audio or document fields.
                    blocks.append(part)
            content = blocks
        elif content is None and message.role == "user":
            content = []
        result: dict = {"role": message.role.value, "content": content}
        if isinstance(message, ToolPromptMessage):
            if call_mode == "tool_call":
                result["tool_call_id"] = message.tool_call_id
            elif call_mode == "function_call":
                result.update(role="function", name=message.tool_call_id)
            else:
                result = {}
        if message.name and result.get("role") != "tool":
            result["name"] = message.name
        if isinstance(message, AssistantMessage) and message.tool_calls:
            if call_mode == "function_call":
                result["function_call"] = message.tool_calls[0].function.model_dump(
                    mode="json"
                )
            elif call_mode == "tool_call":
                result["tool_calls"] = [
                    call.model_dump(mode="json") for call in message.tool_calls
                ]
        return result

    async def get_num_tokens(
        self,
        model: str,
        credentials: dict,
        prompt_messages: Sequence[dict | PromptMessage],
        tools: Sequence[dict | PromptMessageTool] | None = None,
    ) -> int:
        del model
        if credentials.get("mode") == "completion":
            payload = {
                "prompt": parse_prompt_message(prompt_messages[0]).get_text_content()
            }
        else:
            payload = {
                "messages": [
                    self._convert_prompt_message_to_dict(
                        parse_prompt_message(msg), credentials
                    )
                    for msg in prompt_messages
                ]
            }
        tool_specs = (
            [
                PromptMessageTool.model_validate(tool).model_dump(mode="json")
                for tool in tools
            ]
            if tools is not None
            else None
        )
        return await prompt_tokens(payload, tool_specs)

    async def validate_credentials(self, model: str, credentials: dict) -> None:
        stream = credentials.get("stream_mode_auth") == "use"
        params = {
            "max_tokens": credentials.get("validate_credentials_max_tokens")
            or (10 if stream else 5)
        }
        try:
            path, payload = _payload(
                model,
                credentials,
                {"messages": [{"role": "user", "content": "ping"}]}
                if credentials["mode"] == "chat"
                else {"prompt": "ping"},
                params,
                None,
                None,
                stream,
                "",
            )
            if not stream:
                del payload["stream"]
            async with _response(
                path, payload, credentials, CredentialsValidateFailedError
            ) as response:
                record = (
                    None
                    if stream
                    else _model_object(
                        await _text(response), CredentialsValidateFailedError
                    )
                )
        except (
            httpx2.HTTPError,
            httpx2.InvalidURL,
            OSError,
            LookupError,
            TypeError,
            ValueError,
        ):
            msg = "Could not validate model credentials"
            raise CredentialsValidateFailedError(msg) from None
        if record is not None:
            expected = (
                "chat.completion"
                if credentials["mode"] == "chat"
                else "text_completion"
            )
            returned = record.get("object", "")
            if not isinstance(returned, str) or returned not in {"", expected}:
                msg = f"Expected a {expected} credential response"
                raise CredentialsValidateFailedError(msg)

    def _invoke(
        self,
        model: str,
        credentials: dict,
        prompt_messages: list[PromptMessage],
        model_parameters: dict,
        tools: list[PromptMessageTool] | None = None,
        stop: list[str] | None = None,
        stream: bool = True,
        user: str | None = None,
    ) -> (
        AsyncGenerator[LLMResultChunk, None]
        | Awaitable[LLMResult | AsyncGenerator[LLMResultChunk, None]]
    ):
        if credentials["mode"] == "chat":
            prompt = {
                "messages": [
                    self._convert_prompt_message_to_dict(message, credentials)
                    for message in prompt_messages
                ]
            }
        elif prompt_messages and credentials["mode"] == "completion":
            first = prompt_messages[0]
            if isinstance(first.content, list):
                if any(
                    not isinstance(part, TextPromptMessageContent)
                    for part in first.content
                ):
                    msg = "Completion mode requires text input"
                    raise ValueError(msg)
                prompt = {"prompt": first.get_text_content()}
            else:
                prompt = {"prompt": first.content}
        else:
            msg = "Expected a chat or text completion request"
            raise ValueError(msg)
        path, payload = _payload(
            model,
            credentials,
            prompt,
            model_parameters,
            [tool.model_dump(mode="json") for tool in tools]
            if tools is not None
            else None,
            stop,
            stream,
            user or "",
        )
        if stream:
            return self._stream(path, model, credentials, payload)
        return self._result(path, model, credentials, payload)

    async def _result(
        self, path: str, model: str, credentials: dict, payload: dict
    ) -> LLMResult:
        call_mode = credentials.get("function_calling_type")
        async with _response(path, payload, credentials) as response:
            record = _model_object(await _text(response))
            if not record.get("choices") and (error := record.get("error")):
                raise InvokeError(str(error))
            choice = record["choices"][0]
            message = (
                choice.get("message", {})
                if credentials["mode"] == "chat"
                else {"content": choice["text"]}
            )
            calls = message.get("tool_calls") if call_mode == "tool_call" else []
            if call_mode == "function_call" and isinstance(
                function := message.get("function_call"), dict
            ):
                calls = [{"id": function.get("id"), "function": function}]
            completed = _complete_calls(calls or [])
            if not completed and (
                "content" not in message or (calls and not message["content"])
            ):
                msg = "Model response has neither content nor tool calls"
                raise InvokeError(msg)
            assistant = AssistantMessage.model_validate({
                "content": message.get("content") or "",
                "tool_calls": completed,
                "opaque_body": message.get("opaque_body"),
            })
            return LLMResult(
                model=record.get("model") or model,
                system_fingerprint=record.get("system_fingerprint"),
                message=assistant,
                usage=await self._response_usage(
                    model,
                    credentials,
                    payload,
                    record.get("usage") or {},
                    assistant.get_text_content(),
                    completed,
                ),
            )

    async def _stream(
        self,
        path: str,
        model: str,
        credentials: dict,
        payload: dict,
    ) -> AsyncGenerator[LLMResultChunk, None]:
        finished = False
        reason = None
        counts: dict = {}
        fingerprint = None
        calls: dict[int, dict] = {}
        slots: dict[str, int] = {}
        next_slot = 0
        mode = credentials.get("function_calling_type")
        output: list[str] = []
        chunk_index = 0
        thinking = False
        async with (
            _response(path, payload, credentials) as response,
            aclosing(
                _records(response, credentials.get("stream_mode_delimiter", "\n\n"))
            ) as records,
        ):
            sse = (
                response.headers.get("content-type", "").split(";")[0].strip().lower()
                == "text/event-stream"
            )
            async for record in records:
                try:
                    data = _event(record, sse=sse)
                except ValueError as exc:
                    msg = "Invalid JSON in the model response stream"
                    raise InvokeError(msg) from exc
                if data is None:
                    continue
                if data == "[DONE]":
                    finished = True
                    break
                if error := data.get("error"):
                    raise InvokeError(str(error))
                counts.update({
                    k: v for k, v in (data.get("usage") or {}).items() if v is not None
                })
                fingerprint = data.get("system_fingerprint") or fingerprint
                if not data.get("choices"):
                    continue
                chunk_index += 1
                choice = data["choices"][0]
                reason = choice.get("finish_reason") or reason
                delta = choice.get("delta") or {}
                pieces: list[dict] = (
                    (delta.get("tool_calls") or []) if mode == "tool_call" else []
                )
                if mode == "function_call" and delta.get("function_call"):
                    pieces = [{"index": 0, "function": delta["function_call"]}]
                for position, piece in enumerate(pieces):
                    if not isinstance(piece, dict):
                        continue
                    call_id = piece.get("id")
                    if call_id is not None and not isinstance(call_id, str):
                        continue
                    index = piece.get("index")
                    if index is None:
                        index = slots.get(call_id, position) if call_id else position
                        if (
                            call_id
                            and index in calls
                            and calls[index]["id"] not in {"", call_id}
                        ):
                            index = next_slot
                    next_slot = max(next_slot, index + 1)
                    call = calls.setdefault(index, {"id": ""})
                    if piece.get("type"):
                        call["type"] = piece["type"]
                    if call_id:
                        call["id"] = call_id
                        slots[call_id] = index
                    function = piece.get("function")
                    if not isinstance(function, dict):
                        continue
                    current = call.setdefault("function", {"name": "", "arguments": ""})
                    if function.get("name"):
                        current["name"] = function["name"]
                    if (part := function.get("arguments")) is not None:
                        if isinstance(part, str) and current["arguments"] is not None:
                            current["arguments"] += part
                        else:
                            current["arguments"] = None
                content = delta.get("content") or choice.get("text") or ""
                thought = delta.get("reasoning_content") or delta.get("reasoning")
                prefix = ""
                if thought:
                    prefix = ("" if thinking else "<think>\n") + thought
                    thinking = True
                if thinking and (content or pieces):
                    prefix += "\n</think>"
                    thinking = False
                content = prefix + content
                if content:
                    output.append(content)
                    yield LLMResultChunk(
                        model=model,
                        delta=Delta(
                            index=chunk_index,
                            message=AssistantMessage(content=content),
                        ),
                    )
                    chunk_index += 1
        if not (finished or reason):
            msg = "Stream ended before the model finished"
            raise InvokeError(msg)
        if thinking:
            output.append("\n</think>")
            yield LLMResultChunk(
                model=model,
                delta=Delta(
                    index=chunk_index, message=AssistantMessage(content=output[-1])
                ),
            )
            chunk_index += 1
        ordered = _complete_calls([calls[index] for index in sorted(calls)])
        if calls and not (ordered or output):
            msg = "Model response has neither content nor tool calls"
            raise ValueError(msg)
        yield LLMResultChunk(
            model=model,
            system_fingerprint=fingerprint,
            delta=Delta(
                index=chunk_index,
                message=AssistantMessage.model_validate({
                    "content": "",
                    "tool_calls": ordered,
                }),
                finish_reason=reason,
                usage=await self._response_usage(
                    model, credentials, payload, counts, "".join(output), ordered
                ),
            ),
        )


def _complete_calls(calls: list[dict]) -> list[dict]:
    seen = set()
    completed = []
    for call in calls:
        if not isinstance(call, dict) or call.get("type", "function") != "function":
            continue
        function = call.get("function")
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        arguments = function.get("arguments", "")
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(arguments, str)
        ):
            continue
        if arguments:
            try:
                json.loads(arguments)
            except (ValueError, RecursionError):
                continue
        call_id = call.get("id")
        if call_id is not None and not isinstance(call_id, str):
            continue
        call_id = call_id or uuid4().hex
        if call_id in seen:
            msg = f"Duplicate tool call ID: {call_id}"
            raise ValueError(msg)
        seen.add(call_id)
        completed.append({
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        })
    return completed
