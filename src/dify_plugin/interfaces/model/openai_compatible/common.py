import json
from urllib.parse import urljoin

import requests
from pydantic import ValidationError

from dify_plugin.errors.model import (
    InvokeAuthorizationError,
    InvokeBadRequestError,
    InvokeConnectionError,
    InvokeError,
    InvokeRateLimitError,
    InvokeServerUnavailableError,
)

# Upper bound for provider error messages surfaced to Dify users.
_MAX_UPSTREAM_ERROR_MESSAGE_LENGTH = 200

# Fixed, user-facing descriptions for failed outbound requests, checked in
# order. Subclasses must precede their bases: ProxyError, SSLError and
# ConnectTimeout subclass ConnectionError, ConnectTimeout also subclasses
# Timeout, and requests' JSONDecodeError subclasses RequestException.
_REQUEST_EXCEPTION_DESCRIPTIONS: tuple[
    tuple[tuple[type[BaseException], ...], str], ...
] = (
    (
        (requests.exceptions.ProxyError,),
        "the outbound proxy refused or failed to forward the request",
    ),
    ((requests.exceptions.SSLError,), "the TLS handshake with the endpoint failed"),
    (
        (requests.exceptions.ConnectTimeout,),
        "timed out while connecting to the endpoint",
    ),
    (
        (requests.exceptions.Timeout,),
        "timed out while waiting for the endpoint to respond",
    ),
    (
        (
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidSchema,
            requests.exceptions.InvalidURL,
            requests.exceptions.URLRequired,
        ),
        "the endpoint URL is invalid",
    ),
    (
        (requests.exceptions.TooManyRedirects,),
        "the endpoint redirected too many times",
    ),
    (
        (requests.exceptions.ConnectionError,),
        "could not connect to the endpoint, or the connection was closed unexpectedly",
    ),
    (
        (json.JSONDecodeError, requests.exceptions.JSONDecodeError),
        "the endpoint did not return a valid JSON response",
    ),
    (
        (requests.exceptions.RequestException,),
        "the request to the endpoint failed or returned a malformed response",
    ),
    ((ValidationError,), "the endpoint returned an unexpected response"),
)


def _extract_upstream_error_message(response: requests.Response) -> str | None:
    """Return the provider error message from a structured error response.

    Only the error message fields used by OpenAI-compatible servers are read:
    ``{"error": {"message": ...}}``, ``{"error": "..."}`` and
    ``{"detail": "..."}``. Anything else, including plain-text or HTML
    bodies, is dropped so that responses from arbitrary services behind a
    user-supplied endpoint URL are never echoed back to the user.

    Returns:
        The normalized, truncated provider message, or ``None``.
    """
    try:
        body = response.json()
    except (ValueError, RuntimeError):
        return None
    if not isinstance(body, dict):
        return None

    error = body.get("error")
    candidate = error.get("message") if isinstance(error, dict) else error
    if candidate is None:
        candidate = body.get("detail")
    if not isinstance(candidate, str):
        return None

    message = " ".join(candidate.split())
    if len(message) > _MAX_UPSTREAM_ERROR_MESSAGE_LENGTH:
        message = f"{message[:_MAX_UPSTREAM_ERROR_MESSAGE_LENGTH]}..."
    return message or None


def describe_upstream_http_error(response: requests.Response) -> str:
    """Describe a non-success HTTP response without echoing its raw body."""
    if response.headers.get("X-Squid-Error", "").startswith("ERR_ACCESS_DENIED"):
        return (
            "the request to the endpoint was denied by the outbound proxy; "
            "ask your administrator to allow this endpoint"
        )

    description = f"the endpoint returned HTTP status {response.status_code}"
    if message := _extract_upstream_error_message(response):
        description = f"{description}: {message}"
    return description


def describe_request_exception(exc: BaseException) -> str:
    """Describe a failed outbound request without leaking transport details.

    Exception messages raised by ``requests``/``urllib3`` can include raw
    bytes received from the remote peer (for example the banner of a
    non-HTTP service in ``BadStatusLine``), so they are mapped to fixed
    descriptions instead of being forwarded. Other exceptions are raised by
    the SDK itself and keep their message.

    Returns:
        A description that is safe to show to the user.
    """
    for exception_types, description in _REQUEST_EXCEPTION_DESCRIPTIONS:
        if isinstance(exc, exception_types):
            return description
    return str(exc)


def credentials_validation_error_message(exc: BaseException) -> str:
    """Build the user-facing message for a failed credentials validation."""
    return f"Credentials validation failed: {describe_request_exception(exc)}"


class _CommonOaiApiCompat:
    def _join_endpoint_url(self, endpoint_url: str, path: str) -> str:
        return urljoin(f"{endpoint_url.rstrip('/')}/", path)

    @property
    def _invoke_error_mapping(self) -> dict[type[InvokeError], list[type[Exception]]]:
        """
        Map model invoke error to unified error
        The key is the error type thrown to the caller
        The value is the error type thrown by the model,
        which needs to be converted into a unified error type for the caller.

        :return: Invoke error mapping
        """
        return {
            InvokeAuthorizationError: [
                requests.exceptions.InvalidHeader,  # Missing or Invalid API Key
            ],
            InvokeBadRequestError: [
                requests.exceptions.HTTPError,  # Invalid Endpoint URL or model name
                # Misconfigured request or other API error
                requests.exceptions.InvalidURL,
            ],
            InvokeRateLimitError: [
                # Too many requests sent in a short period of time
                requests.exceptions.RetryError,
            ],
            InvokeServerUnavailableError: [
                requests.exceptions.ConnectionError,  # Engine Overloaded
                requests.exceptions.HTTPError,  # Server Error
            ],
            InvokeConnectionError: [
                requests.exceptions.ConnectTimeout,  # Timeout
                requests.exceptions.ReadTimeout,  # Timeout
            ],
        }
