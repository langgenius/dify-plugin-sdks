"""Credentials validation must not echo raw upstream data back to the user.

The endpoint URL of an OpenAI-compatible provider is user supplied, so the
validation request can be pointed at arbitrary services. Error messages must
therefore never contain raw response bodies or transport-level exception
text (which may embed a non-HTTP service banner).
"""

from __future__ import annotations

import socket
from collections.abc import Callable, Generator
from typing import TYPE_CHECKING

import gevent
import pytest
import requests

from dify_plugin.errors.model import CredentialsValidateFailedError, InvokeError
from dify_plugin.interfaces.model.openai_compatible.common import (
    describe_request_exception,
)
from dify_plugin.interfaces.model.openai_compatible.llm import (
    OAICompatLargeLanguageModel,
)
from dify_plugin.interfaces.model.openai_compatible.rerank import (
    OAICompatRerankModel,
)
from dify_plugin.interfaces.model.openai_compatible.speech2text import (
    OAICompatSpeech2TextModel,
)
from dify_plugin.interfaces.model.openai_compatible.text_embedding import (
    OAICompatEmbeddingModel,
)
from dify_plugin.interfaces.model.openai_compatible.tts import (
    OAICompatText2SpeechModel,
)
from tests.http_server import Response

if TYPE_CHECKING:
    from tests.http_server import HTTPServerFactory

BANNER = b"SSH-2.0-OpenSSH_10.6p2 Debian-1\r\n"
LEAK_MARKER = "internal-admin-panel-leak-marker"


def _validate_llm(endpoint_url: str) -> None:
    OAICompatLargeLanguageModel([]).validate_credentials(
        "model", {"mode": "chat", "endpoint_url": endpoint_url}
    )


def _validate_embedding(endpoint_url: str) -> None:
    OAICompatEmbeddingModel([]).validate_credentials(
        "model", {"endpoint_url": endpoint_url}
    )


def _validate_rerank(endpoint_url: str) -> None:
    OAICompatRerankModel([]).validate_credentials(
        "model", {"endpoint_url": endpoint_url}
    )


def _validate_tts(endpoint_url: str) -> None:
    OAICompatText2SpeechModel([]).validate_credentials(
        "model", {"endpoint_url": endpoint_url}
    )


def _validate_speech2text(endpoint_url: str) -> None:
    OAICompatSpeech2TextModel([]).validate_credentials(
        "model", {"endpoint_url": endpoint_url}
    )


VALIDATORS: dict[str, Callable[[str], None]] = {
    "llm": _validate_llm,
    "text_embedding": _validate_embedding,
    "rerank": _validate_rerank,
    "tts": _validate_tts,
    "speech2text": _validate_speech2text,
}


@pytest.fixture
def banner_server() -> Generator[str]:
    """A non-HTTP TCP service that sends a banner and closes the socket."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.sendall(BANNER)

    worker = gevent.spawn(serve)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        listener.close()
        worker.kill()


def _validation_error(validate: Callable[[str], None], url: str) -> str:
    with pytest.raises(CredentialsValidateFailedError) as caught:
        validate(url)
    return str(caught.value)


@pytest.mark.parametrize("validate", VALIDATORS.values(), ids=VALIDATORS.keys())
def test_non_http_service_banner_is_not_echoed(
    banner_server: str, validate: Callable[[str], None]
) -> None:
    message = _validation_error(validate, banner_server)

    assert "OpenSSH" not in message
    assert "SSH-2.0" not in message
    assert "BadStatusLine" not in message
    assert "could not connect to the endpoint" in message


@pytest.mark.parametrize("validate", VALIDATORS.values(), ids=VALIDATORS.keys())
def test_non_json_error_body_is_not_echoed(
    http_server: HTTPServerFactory, validate: Callable[[str], None]
) -> None:
    body = f"<html><title>Admin</title><p>{LEAK_MARKER}</p></html>".encode()
    server = http_server([Response(status=403, body=body)])

    message = _validation_error(validate, server.url)

    assert LEAK_MARKER not in message
    assert "<html>" not in message
    assert "403" in message


@pytest.mark.parametrize("validate", VALIDATORS.values(), ids=VALIDATORS.keys())
def test_provider_json_error_message_is_kept(
    http_server: HTTPServerFactory, validate: Callable[[str], None]
) -> None:
    body = b'{"error":{"message":"Incorrect API key provided","type":"auth"}}'
    server = http_server([Response(status=401, body=body)])

    message = _validation_error(validate, server.url)

    assert "401" in message
    assert "Incorrect API key provided" in message


@pytest.mark.parametrize("validate", VALIDATORS.values(), ids=VALIDATORS.keys())
def test_proxy_denial_is_reported_without_the_proxy_page(
    http_server: HTTPServerFactory, validate: Callable[[str], None]
) -> None:
    server = http_server([
        Response(
            status=403,
            headers={"X-Squid-Error": "ERR_ACCESS_DENIED 0"},
            body=f"<html>squid error page {LEAK_MARKER}</html>".encode(),
        )
    ])

    message = _validation_error(validate, server.url)

    assert "denied by the outbound proxy" in message
    assert LEAK_MARKER not in message


@pytest.mark.parametrize(
    "body",
    [
        f"plain text {LEAK_MARKER}".encode(),
        f'{{"object":"{LEAK_MARKER}"}}'.encode(),
        f'["{LEAK_MARKER}"]'.encode(),
    ],
    ids=["not-json", "wrong-object", "not-an-object"],
)
def test_llm_unexpected_success_body_is_not_echoed(
    http_server: HTTPServerFactory, body: bytes
) -> None:
    server = http_server([Response(body=body)])

    message = _validation_error(_validate_llm, server.url)

    assert LEAK_MARKER not in message


def test_long_provider_error_message_is_truncated(
    http_server: HTTPServerFactory,
) -> None:
    long_message = "x" * 1000
    body = f'{{"error":"{long_message}"}}'.encode()
    server = http_server([Response(status=400, body=body)])

    message = _validation_error(_validate_llm, server.url)

    assert long_message not in message
    assert "x" * 200 + "..." in message


def test_tts_invoke_does_not_echo_non_json_error_body(
    http_server: HTTPServerFactory,
) -> None:
    server = http_server([Response(status=500, body=LEAK_MARKER.encode())])

    with pytest.raises(InvokeError) as caught:
        list(
            OAICompatText2SpeechModel([]).invoke(
                "model", "tenant", {"endpoint_url": server.url}, "Hello", "alloy"
            )
        )

    assert LEAK_MARKER not in str(caught.value)
    assert "500" in str(caught.value)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (requests.exceptions.ProxyError(LEAK_MARKER), "outbound proxy"),
        (requests.exceptions.SSLError(LEAK_MARKER), "TLS handshake"),
        (requests.exceptions.ConnectTimeout(LEAK_MARKER), "connecting to the endpoint"),
        (requests.exceptions.ReadTimeout(LEAK_MARKER), "waiting for the endpoint"),
        (requests.exceptions.MissingSchema(LEAK_MARKER), "URL is invalid"),
        (requests.exceptions.InvalidURL(LEAK_MARKER), "URL is invalid"),
        (requests.exceptions.TooManyRedirects(LEAK_MARKER), "redirected too many"),
        (requests.exceptions.ConnectionError(LEAK_MARKER), "could not connect"),
        (requests.exceptions.ChunkedEncodingError(LEAK_MARKER), "malformed response"),
        (
            requests.exceptions.JSONDecodeError(LEAK_MARKER, LEAK_MARKER, 0),
            "valid JSON response",
        ),
    ],
)
def test_request_exceptions_map_to_fixed_descriptions(
    exc: BaseException, expected: str
) -> None:
    description = describe_request_exception(exc)

    assert expected in description
    assert LEAK_MARKER not in description


def test_sdk_raised_errors_keep_their_message() -> None:
    assert describe_request_exception(ValueError("mode is required")) == (
        "mode is required"
    )
