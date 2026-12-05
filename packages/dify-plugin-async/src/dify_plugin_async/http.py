import base64
import netrc
import os
import ssl
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from string import ascii_letters, digits
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import certifi
import httpx2

from .workers import run_blocking

_TOKEN = frozenset(ascii_letters + digits + "!#$%&'*+-.^_`|~")


def request_headers(*groups: dict) -> httpx2.Headers:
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


def _tls_context(*, requests_defaults: bool) -> ssl.SSLContext:
    if requests_defaults:
        bundle = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE")
        if bundle and Path(bundle).is_dir():
            return ssl.create_default_context(capath=bundle)
    else:
        bundle = os.getenv("SSL_CERT_FILE")
        if not bundle and (directory := os.getenv("SSL_CERT_DIR")):
            return ssl.create_default_context(capath=directory)
    return ssl.create_default_context(cafile=bundle or certifi.where())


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
            # HTTPX2 carries extensions to the next request. Requests also drops
            # Content-Type when a redirect discards a POST body.
            if request.method == "POST" and response.status_code in {301, 302, 303}:
                request.extensions["dify_bodyless_redirect"] = True
            host, port = _authority(response.headers["Location"])
            if host:
                request.extensions["dify_target_port"] = port
        return response

    async def aclose(self) -> None:
        await self._cleanup.aclose()


@asynccontextmanager
async def request_client(
    *, requests_defaults: bool = True, target_url: str = ""
) -> AsyncGenerator[httpx2.AsyncClient, None]:
    """Select trust and authentication for the original caller of this HTTP path."""
    context = await run_blocking(
        lambda: _tls_context(requests_defaults=requests_defaults)
    )
    credentials = await run_blocking(_netrc) if requests_defaults else None

    # HTTPX2 awaits the hook for each redirect as well as the initial request.
    async def authenticate(request: httpx2.Request) -> None:  # ruff: ignore[unused-async]
        entry = credentials.authenticators(request.url.host) if credentials else None
        if entry and any(entry):
            login, account, password = entry
            pair = f"{login or account or ''}:{password or ''}"
            token = base64.b64encode(pair.encode("latin-1"))
            request.headers["Authorization"] = "Basic " + token.decode("ascii")

    async with httpx2.AsyncClient(
        verify=context,
        trust_env=not requests_defaults,
        transport=_RequestsTransport(context, target_url)
        if requests_defaults
        else None,
        follow_redirects=requests_defaults,
        max_redirects=30,
        event_hooks={"request": [authenticate]},
    ) as client:
        yield client
