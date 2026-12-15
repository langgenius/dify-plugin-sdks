import json
from codecs import decode, getincrementaldecoder
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field
from http import HTTPStatus
from io import IncrementalNewlineDecoder, StringIO
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx2
from pydantic import JsonValue

from .code_block import completion_text
from .errors import (
    CredentialsValidateFailedError,
    InvokeAuthorizationError,
    InvokeBadRequestError,
    InvokeConnectionError,
    InvokeError,
    InvokeServerUnavailableError,
)
from .http import read_response, request_client, request_headers, response_charset
from .messages import (
    ImagePromptMessageContent,
    PromptMessage,
    TextPromptMessageContent,
    ToolPromptMessage,
    UserPromptMessage,
    VideoPromptMessageContent,
)
from .model import (
    AssistantMessage,
    Delta,
    LargeLanguageModel,
    LLMRequest,
    LLMResult,
    LLMResultChunk,
)
from .model_schema import ModelSchema, numeric_parameter
from .session import active_config
from .tool_calls import (
    CompletedToolCall,
    ToolCallBuffer,
    complete_tool_calls,
    declared_tool_names,
)
from .tool_schema import PromptMessageTool
from .usage import Usage, prompt_tokens, response_tokens, token_counts

_MAX_ERROR_BODY_BYTES = 64 * 1024
MODEL_RESPONSE_LIMIT = "Model response exceeds the configured byte limit"
_END_THOUGHT = "\n</think>"

_HTTP_ERRORS: dict[type[InvokeError], tuple[type[Exception], ...]] = {
    InvokeBadRequestError: (httpx2.InvalidURL, httpx2.HTTPStatusError),
    InvokeServerUnavailableError: (
        httpx2.NetworkError,
        httpx2.RemoteProtocolError,
        httpx2.ConnectTimeout,
    ),
    InvokeConnectionError: (httpx2.TimeoutException,),
}


class OpenAIHTTPMixin:
    @property
    def _invoke_error_mapping(
        self,
    ) -> dict[type[InvokeError], tuple[type[Exception], ...]]:
        return _HTTP_ERRORS.copy()


type _ProviderObject = dict[str, JsonValue]


def endpoint_url(path: str, credentials: dict[str, Any], *, default: str = "") -> str:
    base = credentials.get("endpoint_url")
    if base is None:
        base = default
    if not isinstance(base, str):
        msg = "endpoint_url must be a string"
        raise TypeError(msg)
    clean = path.lstrip("/")
    parts = urlsplit(base)
    return urlunsplit(
        parts._replace(
            path=f"{parts.path.rstrip('/')}/{clean}",
            query="" if clean == "rerank" else parts.query,
            fragment="",
        )
    )


def auth_headers(
    credentials: dict[str, Any],
    *,
    base: Mapping[str, str] | None = None,
    extra: Mapping[str, str] | None = None,
    include_extra_headers: bool = False,
) -> httpx2.Headers:
    api_key = credentials.get("api_key")
    if api_key is not None and not isinstance(api_key, str):
        msg = "api_key must be a string"
        raise TypeError(msg)
    groups: list[Mapping[str, object]] = []
    if base:
        groups.append(base)
    if include_extra_headers:
        extra_headers = credentials.get("extra_headers")
        if extra_headers is not None:
            if not isinstance(extra_headers, Mapping):
                msg = "extra_headers must be a mapping"
                raise TypeError(msg)
            groups.append(extra_headers)
    if api_key:
        groups.append({"Authorization": f"Bearer {api_key}"})
    if extra:
        groups.append(extra)
    return request_headers(*groups)


def _tool_spec(tool: Mapping[str, object] | PromptMessageTool) -> dict[str, Any]:
    return PromptMessageTool.model_validate(tool).model_dump(mode="json")


def _encode_tools(data: dict[str, Any], request: LLMRequest) -> None:
    mode = request.credentials.get("function_calling_type")
    tools, choice = request.tools, request.tool_choice
    if choice is not None:
        # Explicit selections from the daemon take priority over model defaults.
        data.pop("tool_choice", None)
        data.pop("function_call", None)
        if choice.mode == "none":
            # The model defaults may contain independent tool declarations.
            data.pop("tools", None)
            data.pop("functions", None)
    if not tools or mode not in {"tool_call", "function_call"}:
        if choice and choice.mode in {"required", "tool"}:
            msg = "A required tool choice needs an enabled tool"
            raise ValueError(msg)
        return
    if mode == "tool_call":
        data["tools"] = [
            {"type": "function", "function": _tool_spec(tool)} for tool in tools
        ]
        if choice is None:
            data.setdefault("tool_choice", "auto")
        elif choice.mode == "tool":
            data["tool_choice"] = {
                "type": "function",
                "function": {"name": choice.name},
            }
        else:
            data["tool_choice"] = choice.mode
        return

    data["functions"] = [_tool_spec(tool) for tool in tools]
    if choice is None:
        return
    if choice.mode == "required":
        if len(tools) > 1:
            msg = "Legacy function_call cannot require a choice among multiple tools"
            raise ValueError(msg)
        data["function_call"] = {"name": tools[0].name}
    elif choice.mode == "tool":
        data["function_call"] = {"name": choice.name}
    else:
        data["function_call"] = choice.mode


def _payload(request: LLMRequest, prompt: Mapping[str, object]) -> dict[str, Any]:
    data: dict[str, Any] = {
        **request.model_parameters,
        **prompt,
        "model": request.credentials.get("endpoint_model_name") or request.model,
        "stream": request.stream,
    }
    fmt = data.get("response_format")
    if fmt is None or (isinstance(fmt, str) and not fmt):
        data.pop("response_format", None)
    elif isinstance(fmt, str):
        response_format: dict[str, object] = {"type": fmt}
        data["response_format"] = response_format
        if fmt == "json_schema" and "json_schema" in data:
            schema = data.pop("json_schema")
            if isinstance(schema, str):
                # Preserve malformed input so the provider can explain its rejection.
                with suppress(json.JSONDecodeError, RecursionError):
                    schema = json.loads(schema)
            response_format["json_schema"] = schema
    _encode_tools(data, request)
    if request.stop:
        data["stop"] = request.stop
    if request.user_id:
        data["user"] = request.user_id
    return data


async def iter_body(response: httpx2.Response) -> AsyncGenerator[bytes, None]:
    remaining = active_config().MAX_MODEL_RESPONSE_BYTES
    async with aclosing(response.aiter_bytes()) as chunks:
        async for part in chunks:
            remaining -= len(part)
            if remaining < 0:
                raise ValueError(MODEL_RESPONSE_LIMIT)
            yield part


async def read_body_prefix(
    response: httpx2.Response, limit: int = _MAX_ERROR_BODY_BYTES
) -> bytes:
    body = bytearray()
    async with aclosing(response.aiter_bytes()) as chunks:
        async for part in chunks:
            body.extend(part[: limit - len(body)])
            if len(body) >= limit:
                break
    return bytes(body)


def _model_object(
    payload: str, error_type: type[Exception] = ValueError
) -> _ProviderObject:
    try:
        data = json.loads(payload)
    except RecursionError as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(data, dict):
        msg = "Expected a JSON object in the model response"
        raise error_type(msg)
    if error_type is CredentialsValidateFailedError and data.get("error") is not None:
        msg = "Provider returned an error in the model response"
        raise error_type(msg)
    return data


def _optional_text(data: _ProviderObject, key: str) -> str | None:
    value = data.get(key)
    if value is None or isinstance(value, str):
        return value
    msg = f"Invalid {key} in model response"
    raise InvokeError(msg)


def _primary_choice(choices: object) -> _ProviderObject | None:
    if not isinstance(choices, list):
        msg = "Invalid choices in model response"
        raise InvokeError(msg)
    for choice in choices:
        if not isinstance(choice, dict):
            msg = "Invalid choices in model response"
            raise InvokeError(msg)
        if "index" not in choice:
            continue
        index = choice["index"]
        if type(index) is not int or index < 0:
            msg = "Invalid choice index in model response"
            raise InvokeError(msg)
        if index == 0:
            return choice
    return choices[0] if choices and "index" not in choices[0] else None


def _has_function_call(fn_call: Mapping[str, object]) -> bool:
    call_id = fn_call.get("id")
    if call_id is not None and (not isinstance(call_id, str) or bool(call_id)):
        return True
    name = fn_call.get("name")
    if name is not None and (not isinstance(name, str) or bool(name.strip())):
        return True
    arguments = fn_call.get("arguments")
    return bool(arguments) if isinstance(arguments, str) else arguments is not None


def _finish_calls(
    source: object,
    call_mode: str | None,
    reason: str | None,
    *,
    has_content: bool,
    allow_empty: bool,
) -> list[CompletedToolCall]:
    default_id = "tool_call_id" if call_mode == "function_call" else None
    calls: list[CompletedToolCall] = []
    if reason != "length":
        if isinstance(source, ToolCallBuffer):
            calls = source.complete(default_id=default_id)
        elif isinstance(source, list):
            calls = complete_tool_calls(source, default_id=default_id)

    saw_calls = (
        source.saw_pieces
        if isinstance(source, ToolCallBuffer)
        else source is not None and source != []
    )
    if not (calls or has_content) and (saw_calls or not allow_empty):
        msg = "Model response has neither content nor tool calls"
        raise InvokeError(msg)
    return calls


def _output_calls(calls: list[CompletedToolCall]) -> list[CompletedToolCall]:
    # Keep synthetic IDs out of provider token estimates.
    return [
        call if "id" in call else {**call, "id": f"chatcmpl-tool-{uuid4().hex}"}
        for call in calls
    ]


def _raw_calls(source: Mapping[str, object], call_mode: object) -> object:
    if call_mode == "tool_call":
        return source.get("tool_calls")
    if (
        call_mode == "function_call"
        and (fn_call := source.get("function_call")) is not None
    ):
        if not isinstance(fn_call, dict):
            return fn_call
        if _has_function_call(fn_call):
            return [{"index": 0, "id": fn_call.get("id"), "function": fn_call}]
    return None


def _reasoning(message: Mapping[str, object]) -> str:
    thought = message.get("reasoning_content") or message.get("reasoning")
    return thought if isinstance(thought, str) else ""


def _with_reasoning(
    content: object, thought: str, *, thinking: bool = False, finish: bool = True
) -> tuple[object, bool]:
    prefix = ""
    if thought:
        prefix = ("" if thinking else "<think>\n") + thought
        thinking = True
    if thinking and (content or finish):
        prefix += _END_THOUGHT
        thinking = False
    if content is None:
        content = ""
    if prefix:
        if isinstance(content, list):
            content = [{"type": "text", "data": prefix}, *content]
        elif isinstance(content, str):
            content = prefix + content
    return content, thinking


def _provider_usage(raw: object) -> _ProviderObject:
    if not isinstance(raw, dict):
        return {}
    # Keep billing details and prevent invalid counts from replacing valid ones.
    counts = token_counts(raw)
    return {
        key: value
        for key, value in raw.items()
        if value is not None
        and (key in counts or key not in {"prompt_tokens", "completion_tokens"})
    }


@dataclass(slots=True)
class _Stream:
    model: str
    call_mode: str | None
    tool_calls: ToolCallBuffer
    usage: _ProviderObject = field(default_factory=dict)
    output: StringIO = field(default_factory=StringIO)
    fingerprint: str | None = None
    reason: str | None = None
    index: int = 0
    done: bool = False
    saw_choices: bool = False
    has_content: bool = False
    thinking: bool = False

    def _chunk(self, message: AssistantMessage) -> LLMResultChunk:
        self.has_content |= bool(message.content)
        self.output.write(message.get_text_content())
        chunk = LLMResultChunk(
            model=self.model, delta=Delta(index=self.index, message=message)
        )
        self.index += 1
        return chunk

    def feed(self, data: _ProviderObject | Literal["[DONE]"]) -> LLMResultChunk | None:
        if data == "[DONE]":
            self.done = True
            return None
        if error := data.get("error"):
            raise InvokeError(str(error))
        if (usage := data.get("usage")) is not None:
            self.usage.update(_provider_usage(usage))
        self.fingerprint = (
            _optional_text(data, "system_fingerprint") or self.fingerprint
        )
        choices = data.get("choices")
        if choices is None or choices == []:
            return None
        self.saw_choices = True
        if (choice := _primary_choice(choices)) is None:
            return None

        # The SDK counts both a selected choice and any emitted message.
        self.index += 1
        if self.reason != "length":
            self.reason = _optional_text(choice, "finish_reason") or self.reason
        raw_delta = choice.get("delta")
        if isinstance(raw_delta, dict):
            delta = raw_delta
            raw_content = delta.get("content")
        else:
            delta = {}
            raw_content = choice.get("text")
        accepted_calls = self.tool_calls.add(_raw_calls(delta, self.call_mode))
        content, self.thinking = _with_reasoning(
            raw_content if isinstance(raw_content, str | list) and raw_content else "",
            _reasoning(delta),
            thinking=self.thinking,
            finish=accepted_calls,
        )
        opaque_body = delta.get("opaque_body")
        if not content and opaque_body is None:
            return None
        return self._chunk(
            AssistantMessage.model_validate({
                "content": content,
                "opaque_body": opaque_body,
            })
        )

    def finish(self) -> tuple[LLMResultChunk | None, list[CompletedToolCall]]:
        if not (self.done or self.reason):
            msg = "Stream ended before the model finished"
            raise InvokeError(msg)
        if self.saw_choices and not self.index:
            msg = "Model stream contains no choice with index 0"
            raise InvokeError(msg)
        tail = (
            self._chunk(AssistantMessage(content=_END_THOUGHT))
            if self.thinking
            else None
        )
        calls = _finish_calls(
            self.tool_calls,
            self.call_mode,
            self.reason,
            has_content=self.has_content,
            allow_empty=True,
        )
        return tail, calls


def _text_encoding(response: httpx2.Response) -> str:
    return response_charset(response) or "utf-8"


async def _text(response: httpx2.Response) -> str:
    raw = await read_response(
        response, active_config().MAX_MODEL_RESPONSE_BYTES, MODEL_RESPONSE_LIMIT
    )
    return raw.decode(_text_encoding(response), errors="replace").removeprefix("\ufeff")


async def _records(
    response: httpx2.Response, delimiter: str
) -> AsyncGenerator[str, None]:
    delimiter = decode(delimiter, "unicode_escape")
    delimiter = delimiter.replace("\r\n", "\n").replace("\r", "\n")
    if not delimiter:
        msg = "Stream delimiter must not be empty"
        raise ValueError(msg)
    newline = IncrementalNewlineDecoder(
        getincrementaldecoder(_text_encoding(response))("replace"), translate=True
    )
    pending = StringIO()
    tail = ""
    keep = len(delimiter) - 1
    first = True
    async with aclosing(iter_body(response)) as body:
        async for part in body:
            text = newline.decode(part)
            if not text:
                continue
            if first:
                text = text.removeprefix("\ufeff")
                first = False
            text = tail + text
            start = 0
            while (end := text.find(delimiter, start)) >= 0:
                piece = text[start:end]
                if pending.tell():
                    pending.write(piece)
                    piece = pending.getvalue()
                    pending = StringIO()
                yield piece
                start = end + len(delimiter)
            # Only a partial delimiter can overlap the next chunk.
            split = max(start, len(text) - keep)
            pending.write(text[start:split])
            tail = text[split:]
    final = newline.decode(b"", final=True)
    pending.write(tail)
    pending.write(final.removeprefix("\ufeff") if first else final)
    for record in pending.getvalue().split(delimiter):
        if record:
            yield record


def _event(record: str, *, sse: bool) -> _ProviderObject | Literal["[DONE]"] | None:
    record = record.strip()
    if not record:
        return None
    if record.startswith(("{", "[")):
        return "[DONE]" if record == "[DONE]" else _model_object(record)

    data_lines = []
    with_continuation = []
    for line in record.split("\n"):
        field, sep, value = line.partition(":")
        if sep and field == "data":
            value = value.removeprefix(" ")
            data_lines.append(value)
            with_continuation.append(value)
        elif sep and field in {"", "id", "event", "retry"}:
            sse = True
        elif data_lines:
            with_continuation.append(line)
    if not data_lines and not sse:
        msg = "Invalid JSON in the model stream"
        raise ValueError(msg)
    payload = "\n".join(data_lines).strip()
    if payload == "[DONE]":
        return "[DONE]"
    if not payload:
        # A formatted object can also start on the line after a bare data prefix.
        payload = "\n".join(with_continuation).strip()
        return _model_object(payload) if payload.startswith("{") else None
    try:
        return _model_object(payload)
    except json.JSONDecodeError:
        if data_lines == with_continuation:
            raise
        # Some endpoints prefix only the first line of a formatted JSON object.
        return _model_object("\n".join(with_continuation))


async def _events(
    response: httpx2.Response, credentials: dict[str, Any], *, validating: bool = False
) -> AsyncGenerator[_ProviderObject | Literal["[DONE]"], None]:
    delimiter = credentials.get("stream_mode_delimiter") or "\n\n"
    media_type = response.headers.get("content-type", "").partition(";")[0]
    sse = media_type.strip().lower() == "text/event-stream"
    async with aclosing(_records(response, delimiter)) as records:
        async for record in records:
            try:
                data = _event(record, sse=sse)
            except ValueError as exc:
                if validating:
                    raise
                msg = "Invalid JSON in the model response stream"
                raise InvokeError(msg) from exc
            if data is not None:
                yield data
                if data == "[DONE]":
                    return


async def _validate_response(
    response: httpx2.Response, credentials: dict[str, Any], *, stream: bool
) -> None:
    if not stream:
        record = _model_object(await _text(response), CredentialsValidateFailedError)
        expected = (
            "chat.completion"
            if credentials.get("mode") == "chat"
            else "text_completion"
        )
        returned = record.get("object", "")
        if not isinstance(returned, str) or returned not in {"", expected}:
            msg = f"Expected a {expected} credential response"
            raise CredentialsValidateFailedError(msg)
        return
    async with aclosing(_events(response, credentials, validating=True)) as events:
        async for data in events:
            if data != "[DONE]" and data.get("error") is not None:
                msg = "Provider returned an error in the model response"
                raise CredentialsValidateFailedError(msg)


@asynccontextmanager
async def _response(
    path: str,
    payload: dict[str, Any],
    credentials: dict[str, Any],
    error_type: type[Exception] = InvokeError,
) -> AsyncGenerator[httpx2.Response, None]:
    url = endpoint_url(path, credentials)
    try:
        headers = auth_headers(
            credentials,
            base={"Accept-Charset": "utf-8"},
            include_extra_headers=True,
        )
    except (TypeError, ValueError) as exc:
        if error_type is CredentialsValidateFailedError:
            raise
        raise InvokeAuthorizationError from exc
    read_timeout = (
        300
        if error_type is CredentialsValidateFailedError
        else active_config().MAX_REQUEST_TIMEOUT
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
                raw = await read_body_prefix(response)
                body = raw.decode(
                    _text_encoding(response), errors="replace"
                ).removeprefix("\ufeff")
                msg = f"API request failed with status code {status}: {body}"
                raise InvokeError(msg)
            msg = f"Model endpoint returned HTTP {status}"
            raise error_type(msg)
        yield response


class OpenAICompatibleLLM(OpenAIHTTPMixin, LargeLanguageModel):
    """An async provider for the chat/completions and completions endpoints."""

    async def get_customizable_model_schema(
        self, model: str, credentials: dict[str, Any]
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
        rules = [
            numeric_parameter(
                "temperature",
                "Higher values make sampling more random.",
                "增大该值会提高采样的随机性。",
                default=float(credentials.get("temperature", 0.7)),
                max=2,
                precision=2,
            ),
            numeric_parameter(
                "top_p",
                "Sample from tokens up to this cumulative probability.",
                "从累积概率达到该阈值的候选词元中采样。",
                default=float(credentials.get("top_p", 1)),
                precision=2,
            ),
            numeric_parameter(
                "frequency_penalty",
                "Penalize tokens according to how often they have appeared.",
                "根据词元已出现的次数施加惩罚。",
                default=float(credentials.get("frequency_penalty", 0)),
                min=-2,
                max=2,
            ),
            numeric_parameter(
                "presence_penalty",
                "Penalize tokens that have already appeared.",
                "对已经出现过的词元施加惩罚。",
                default=float(credentials.get("presence_penalty", 0)),
                min=-2,
                max=2,
            ),
            numeric_parameter(
                "max_tokens",
                "Maximum number of tokens to generate.",
                "最多可生成的词元数。",
                default=512,
                max=int(credentials.get("max_tokens_to_sample", 4096)),
            ),
        ]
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
        credentials: dict[str, Any],
        payload: dict[str, Any],
        usage: _ProviderObject,
        text: str,
        calls: list[CompletedToolCall],
    ) -> Usage:
        prompt, completion = await response_tokens(
            payload,
            token_counts(usage),
            text,
            calls,
            credentials.get("function_calling_type"),
        )
        return await self._calc_response_usage(model, credentials, prompt, completion)

    def _convert_prompt_message_to_dict(
        self, message: PromptMessage, credentials: dict[str, Any] | None = None
    ) -> dict[str, Any]:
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
                    blocks.append(part.model_dump(mode="json"))
            content = blocks
        elif content is None and message.role == "user":
            content = []
        result: dict[str, Any] = {"role": message.role.value, "content": content}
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
        credentials: dict[str, Any],
        prompt_messages: Sequence[Mapping[str, object] | PromptMessage],
        tools: Sequence[Mapping[str, object] | PromptMessageTool] | None = None,
    ) -> int:
        request = self._prepared_request(
            purpose="count",
            model=model,
            credentials=credentials,
            model_parameters={},
            prompt_messages=prompt_messages,
            tools=tools,
        )
        messages = request.prompt_messages
        if request.credentials.get("mode") == "completion":
            payload = {"prompt": messages[0].get_text_content() if messages else ""}
        else:
            payload = {
                "messages": [
                    self._convert_prompt_message_to_dict(message, request.credentials)
                    for message in messages
                ]
            }
        return await prompt_tokens(
            payload, [_tool_spec(tool) for tool in request.tools or ()]
        )

    def _encode_ping(self, ping: LLMRequest) -> tuple[str, dict[str, Any]]:
        if ping.credentials.get("stream_mode_auth") == "use":
            ping.stream = True
        ping.model_parameters.setdefault(
            "max_tokens",
            ping.credentials.get("validate_credentials_max_tokens")
            or (10 if ping.stream else 5),
        )
        path, payload = self._encode_request(ping)
        if not ping.stream:
            del payload["stream"]
        return path, payload

    async def validate_credentials(
        self, model: str, credentials: dict[str, Any]
    ) -> None:
        try:
            ping = self._prepared_request(
                purpose="validate",
                model=model,
                credentials=credentials,
                prompt_messages=[UserPromptMessage(content="ping")],
                model_parameters={},
                stream=False,
            )
            path, payload = self._encode_ping(ping)
            async with _response(
                path, payload, ping.credentials, CredentialsValidateFailedError
            ) as response:
                await _validate_response(response, ping.credentials, stream=ping.stream)
        except (
            AttributeError,
            httpx2.HTTPError,
            httpx2.InvalidURL,
            OSError,
            LookupError,
            TypeError,
            ValueError,
        ):
            msg = "Could not validate model credentials"
            raise CredentialsValidateFailedError(msg) from None

    def _encode_request(self, request: LLMRequest) -> tuple[str, dict[str, Any]]:
        credentials = request.credentials
        mode = credentials.get("mode")
        if mode == "chat":
            path = "chat/completions"
            prompt = {
                "messages": [
                    encoded
                    for message in request.prompt_messages
                    if (
                        encoded := self._convert_prompt_message_to_dict(
                            message, credentials
                        )
                    ).get("role")
                ]
            }
        elif mode == "completion" and request.prompt_messages:
            path = "completions"
            prompt = {"prompt": completion_text(request.prompt_messages[0])}
        else:
            msg = "Expected a chat or text completion request"
            raise ValueError(msg)
        return path, _payload(request, prompt)

    async def _invoke(
        self, request: LLMRequest
    ) -> LLMResult | AsyncGenerator[LLMResultChunk, None]:
        path, payload = self._encode_request(request)
        if request.stream:
            return self._stream(path, request, payload)
        return await self._result(path, request, payload)

    async def _result(
        self, path: str, request: LLMRequest, payload: dict[str, Any]
    ) -> LLMResult:
        credentials = request.credentials
        async with _response(path, payload, credentials) as response:
            record = _model_object(await _text(response))
        choices = record.get("choices")
        if not choices and (error := record.get("error")):
            raise InvokeError(str(error))
        if (choice := _primary_choice(choices)) is None:
            msg = "Model response contains invalid choices"
            raise InvokeError(msg)
        raw_message = (
            choice.get("message")
            if credentials.get("mode") == "chat"
            else {"content": choice["text"]}
        )
        message = raw_message if isinstance(raw_message, dict) else {}
        content, _ = _with_reasoning(message.get("content"), _reasoning(message))
        call_mode = credentials.get("function_calling_type")
        calls = _finish_calls(
            _raw_calls(message, call_mode),
            call_mode,
            _optional_text(choice, "finish_reason"),
            has_content=bool(content),
            allow_empty="content" in message or message.get("opaque_body") is not None,
        )
        assistant = AssistantMessage.model_validate({
            "content": content,
            "tool_calls": _output_calls(calls),
            "opaque_body": message.get("opaque_body"),
        })
        return LLMResult(
            model=_optional_text(record, "model") or request.model,
            system_fingerprint=_optional_text(record, "system_fingerprint"),
            message=assistant,
            usage=await self._response_usage(
                request.model,
                credentials,
                payload,
                _provider_usage(record.get("usage")),
                assistant.get_text_content(),
                calls,
            ),
        )

    async def _stream(
        self, path: str, request: LLMRequest, payload: dict[str, Any]
    ) -> AsyncGenerator[LLMResultChunk, None]:
        credentials = request.credentials
        state = _Stream(
            model=request.model,
            call_mode=credentials.get("function_calling_type"),
            tool_calls=ToolCallBuffer(declared_tool_names(payload)),
        )
        async with (
            _response(path, payload, credentials) as response,
            aclosing(_events(response, credentials)) as events,
        ):
            async for data in events:
                if (chunk := state.feed(data)) is not None:
                    yield chunk
        tail, calls = state.finish()
        if tail is not None:
            yield tail
        yield LLMResultChunk(
            model=request.model,
            system_fingerprint=state.fingerprint,
            delta=Delta(
                index=state.index,
                message=AssistantMessage.model_validate({
                    "content": "",
                    "tool_calls": _output_calls(calls),
                }),
                finish_reason=state.reason,
                usage=await self._response_usage(
                    request.model,
                    credentials,
                    payload,
                    state.usage,
                    state.output.getvalue(),
                    calls,
                ),
            ),
        )
