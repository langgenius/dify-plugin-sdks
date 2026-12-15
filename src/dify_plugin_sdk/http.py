import base64
import codecs
import netrc
import os
import ssl
from collections.abc import AsyncGenerator, AsyncIterable, Callable, Mapping
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from io import BytesIO
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from string import ascii_letters, digits
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import certifi
import httpx2

from .workers import checkpoint, run_blocking

_TOKEN = frozenset(ascii_letters + digits + "!#$%&'*+-.^_`|~")


async def read_limited(chunks: AsyncIterable[bytes], limit: int, message: str) -> bytes:
    if limit < 0:
        raise ValueError(message)
    with BytesIO() as body:
        async for chunk in chunks:
            if body.tell() + len(chunk) > limit:
                raise ValueError(message)
            body.write(chunk)
            del chunk
        return body.getvalue()


async def read_response(response: httpx2.Response, limit: int, message: str) -> bytes:
    async with aclosing(response.aiter_bytes()) as chunks:
        return await read_limited(chunks, limit, message)


def request_headers(*groups: Mapping[str, object]) -> httpx2.Headers:
    fields: dict[bytes, bytes] = {}
    for values in groups:
        for name, value in values.items():
            if not isinstance(name, str) or not name or not _TOKEN.issuperset(name):
                msg = "Invalid HTTP header name"
                raise ValueError(msg)
            if not isinstance(value, str):
                msg = "HTTP header value must be text"
                raise TypeError(msg)
            normalized = value.rstrip(" \t")
            if normalized.startswith((" ", "\t")) or any(
                char != "\t" and (char < " " or char == "\x7f" or char > "\xff")
                for char in normalized
            ):
                msg = "Invalid HTTP header value"
                raise ValueError(msg)
            fields[name.lower().encode("ascii")] = normalized.encode("latin-1")
    return httpx2.Headers(fields)


def response_charset(
    response: httpx2.Response, *, requests_defaults: bool = False
) -> str | None:
    with suppress(LookupError, TypeError, ValueError):
        encoding = response.charset_encoding if requests_defaults else response.encoding
        if encoding is None:
            content_type = response.headers.get("content-type", "")
            media_type = content_type.partition(";")[0].lower()
            if media_type.startswith("text/"):
                return "iso-8859-1"
            return "utf-8" if "application/json" in media_type else None
        name = codecs.lookup(encoding).name
        # These Python text transforms can silently rewrite JSON or discard input.
        if name in {"punycode", "unicode-escape", "raw-unicode-escape"}:
            return None
        b"\xff".decode(name, errors="replace")
        codecs.getincrementaldecoder(name)("replace").decode(b"\xff", final=True)
        return name
    return None


def decode_requests_content(response: httpx2.Response, raw: bytes) -> str | bytes:
    """Apply the charset defaults of the SDK's Requests-based endpoints."""
    if encoding := response_charset(response, requests_defaults=True):
        with suppress(LookupError, UnicodeError):
            return raw.decode(encoding, errors="replace")
    # json.loads recognizes UTF-8/16/32 in an unlabelled JSON document.
    return raw


_default_tls: list[tuple[str, ssl.SSLContext] | None] = [None]


def _default_tls_context(cafile: str) -> ssl.SSLContext:
    cached = _default_tls[0]
    if cached is not None and cached[0] == cafile:
        return cached[1]
    context = ssl.create_default_context(cafile=cafile)
    _default_tls[0] = (cafile, context)
    return context


def _cached_default_tls() -> ssl.SSLContext | None:
    if os.getenv("SSL_CERT_FILE") or os.getenv("SSL_CERT_DIR"):
        return None
    cached = _default_tls[0]
    if cached is not None and cached[0] == certifi.where():
        return cached[1]
    return None


def _tls_context(*, requests_defaults: bool) -> ssl.SSLContext:
    if requests_defaults:
        bundle = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE")
        if bundle and Path(bundle).is_dir():
            return ssl.create_default_context(capath=bundle)
    else:
        bundle = os.getenv("SSL_CERT_FILE")
        if not bundle and (directory := os.getenv("SSL_CERT_DIR")):
            return ssl.create_default_context(capath=directory)
    if bundle:
        return ssl.create_default_context(cafile=bundle)
    return _default_tls_context(certifi.where())


def _netrc() -> netrc.netrc | None:
    explicit = os.getenv("NETRC")
    paths = (explicit,) if explicit is not None else ("~/.netrc", "~/_netrc")
    try:
        for path in paths:
            candidate = Path(path).expanduser()
            if candidate.is_file():
                return netrc.netrc(str(candidate))
    except (OSError, RuntimeError, netrc.NetrcParseError):
        return None
    return None


def _client_config(
    *, requests_defaults: bool
) -> tuple[ssl.SSLContext, netrc.netrc | None]:
    return (
        _tls_context(requests_defaults=requests_defaults),
        _netrc() if requests_defaults else None,
    )


def _authority(url: str) -> tuple[str | None, int | None]:
    with suppress(ValueError):
        parsed = urlsplit(url)
        return parsed.hostname, parsed.port
    return None, None  # The HTTP client reports invalid URLs.


class _RequestsTransport(httpx2.AsyncBaseTransport):
    def __init__(self, context: ssl.SSLContext, initial_url: str) -> None:
        self._context = context
        self._env = getproxies()
        self._initial_port = _authority(initial_url)[1]
        # Requests falls back to uppercase when lowercase no_proxy is empty.
        no_proxy = (
            os.getenv("no_proxy") or os.getenv("NO_PROXY") or self._env.get("no", "")
        )
        rules = no_proxy.replace(" ", "").split(",")
        self._bypass_all = "*" in rules
        self._host_rules = tuple("." + item.lstrip(".") for item in rules if item)
        self._networks: list[IPv4Network] = []
        for entry in rules:
            with suppress(ValueError):
                network = IPv4Network(entry, strict=False)
                if network.prefixlen:
                    self._networks.append(network)
        self._pools: dict[str | None, httpx2.AsyncHTTPTransport] = {}
        self._cleanup = AsyncExitStack()

    def _proxy(self, request: httpx2.Request) -> str | None:
        address = self._env.get(request.url.scheme) or self._env.get("all")
        if not address or not self._host_rules:
            return address
        if self._bypass_all:
            return None
        host = request.url.raw_host.decode("ascii")
        if proxy_bypass(host):
            return None
        try:
            ip = IPv4Address(host)
        except ValueError:
            # Requests distinguishes explicitly written default ports in NO_PROXY.
            port = request.url.port or request.extensions.get(
                "dify_target_port", self._initial_port
            )
            if f".{host}".endswith(self._host_rules) or (
                port and f".{host}:{port}".endswith(self._host_rules)
            ):
                return None
        else:
            if any(ip in network for network in self._networks):
                return None
        return address

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.extensions.pop("dify_bodyless_redirect", False):
            request.headers.pop("Content-Type", None)
        address = self._proxy(request)
        if address not in self._pools:
            proxy = None
            if address:
                url = httpx2.URL(address if "://" in address else "http://" + address)
                proxy = httpx2.Proxy(
                    url, ssl_context=self._context if url.scheme == "https" else None
                )
            pool = httpx2.AsyncHTTPTransport(verify=self._context, proxy=proxy)
            self._pools[address] = pool
            self._cleanup.push_async_callback(pool.aclose)
        response = await self._pools[address].handle_async_request(request)
        if response.has_redirect_location:
            # HTTPX2 buffers every redirect body in history before following it.
            await response.aclose()
            # HTTPX2 carries extensions to the next request. Requests also drops
            # Content-Type when a redirect discards a POST body.
            if request.method == "POST" and response.status_code in {301, 302, 303}:
                request.extensions["dify_bodyless_redirect"] = True
            host, port = _authority(response.headers["Location"])
            if host:
                request.extensions["dify_target_port"] = port
            redirect = httpx2.Response(
                response.status_code, extensions=response.extensions
            )
            redirect.headers = response.headers
            return redirect
        return response

    async def aclose(self) -> None:
        await self._cleanup.aclose()


@asynccontextmanager
async def request_client(
    *, requests_defaults: bool = True, target_url: str = ""
) -> AsyncGenerator[httpx2.AsyncClient, None]:
    """Select trust and authentication for the original caller of this HTTP path."""
    if not requests_defaults and (cached := _cached_default_tls()) is not None:
        await checkpoint()
        context, credentials = cached, None
    else:
        context, credentials = await run_blocking(
            lambda: _client_config(requests_defaults=requests_defaults)
        )

    hooks: Mapping[str, list[Callable[..., Any]]] | None = None
    if credentials is not None:
        # HTTPX2 awaits the hook for each redirect as well as the initial request.
        async def authenticate(request: httpx2.Request) -> None:  # ruff: ignore[unused-async]
            entry = credentials.authenticators(request.url.host)
            if entry and any(entry):
                login, account, password = entry
                pair = f"{login or account or ''}:{password or ''}"
                token = base64.b64encode(pair.encode("latin-1"))
                request.headers["Authorization"] = "Basic " + token.decode("ascii")

        hooks = {"request": [authenticate]}

    async with httpx2.AsyncClient(
        verify=context,
        trust_env=not requests_defaults,
        transport=_RequestsTransport(context, target_url)
        if requests_defaults
        else None,
        follow_redirects=requests_defaults,
        max_redirects=30,
        event_hooks=hooks,
    ) as client:
        yield client
