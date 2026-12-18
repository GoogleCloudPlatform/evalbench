"""Generator that fetches an MCP endpoint's tools and renders man-page markup.

This plays the EvalBench *generator* role for the MCP readability check: instead
of asking a model to produce an artifact, it fetches the tool listing from the
"system under test" (an MCP endpoint) and renders the man-page markup that the
readability *scorer* then evaluates against the style guide.

The source is pluggable per endpoint via ``tools_source.type``. The type names
the *transport*, not the protocol -- ``http`` and ``stdio`` both speak MCP:
  - ``http``: live MCP ``tools/list`` over Streamable HTTP using the official
    ``mcp`` Python SDK. The fetch URL is ``tools_source.url``. No authentication
    is configured -- the public endpoints are reached unauthenticated; auth can
    be added back later if a future endpoint requires it.
  - ``stdio``: launch a local MCP server via a command and speak MCP over its
    stdio pipes (official ``mcp`` SDK). The process is started before fetching,
    ``tools/list`` is called, then it is shut down. For local / command-launched
    servers such as MCP Toolbox. Disabled in restricted server mode.
  - ``file``: read a local spec in the raw ``tools/list`` format
    (``{"tools": [...]}``); dependency-free, for offline / deterministic runs.
    Disabled in restricted server mode.
"""

from collections.abc import Iterable
import contextlib
import functools
import ipaddress
import json
import logging
import math
import os
import re
import socket
import time
from typing import Any
import urllib.parse

import anyio
import httpcore
import httpx

from mcp import StdioServerParameters
from mcp import types as mcp_types
from mcp.client.session import ClientSession
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from util.netguard import is_blocked_ip, is_mcp_tools_restricted

from .generator import QueryGenerator
from .mcp_tool_formatter import format_tools_to_man_page

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_RESTRICTED_TIMEOUT_SECONDS = 60.0

_SCHEME_WITH_SLASHES_RE = re.compile(
    r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$", re.ASCII
)
_HOST_PORT_RE = re.compile(
    r"^(?:\[[^\]]+\]|[^:@/?#\\]+)(?::[0-9]+)?$", re.ASCII
)

_HTTPCORE_EXC_MAP: dict[type[Exception], type[httpx.HTTPError]] = {
    httpcore.TimeoutException: httpx.TimeoutException,
    httpcore.ConnectTimeout: httpx.ConnectTimeout,
    httpcore.ReadTimeout: httpx.ReadTimeout,
    httpcore.WriteTimeout: httpx.WriteTimeout,
    httpcore.PoolTimeout: httpx.PoolTimeout,
    httpcore.NetworkError: httpx.NetworkError,
    httpcore.ConnectError: httpx.ConnectError,
    httpcore.ReadError: httpx.ReadError,
    httpcore.WriteError: httpx.WriteError,
    httpcore.ProxyError: httpx.ProxyError,
    httpcore.UnsupportedProtocol: httpx.UnsupportedProtocol,
    httpcore.ProtocolError: httpx.ProtocolError,
    httpcore.LocalProtocolError: httpx.LocalProtocolError,
    httpcore.RemoteProtocolError: httpx.RemoteProtocolError,
}


class McpToolsError(Exception):
    """Raised when a tools spec cannot be fetched or parsed."""


class McpToolsNotPermittedError(McpToolsError):
    """Raised when a restricted process blocks an MCP tools source or request."""


class McpToolsInvalidConfigError(McpToolsError):
    """Raised when an MCP tools generator or source configuration is invalid."""


def _validate_timeout(raw_timeout: Any, *, cap_if_restricted: bool = True) -> float:
    """Validates a positive finite numeric timeout and caps it when restricted."""
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise McpToolsInvalidConfigError(
            "mcp_tools timeout must be a positive finite number, "
            f"got {type(raw_timeout).__name__}"
        )
    timeout = float(raw_timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise McpToolsInvalidConfigError(
            "mcp_tools timeout must be a finite number greater than 0"
        )
    if cap_if_restricted and is_mcp_tools_restricted():
        if timeout > MAX_RESTRICTED_TIMEOUT_SECONDS:
            logging.warning(
                "Clamping mcp_tools timeout %gs to server limit %gs.",
                timeout,
                MAX_RESTRICTED_TIMEOUT_SECONDS,
            )
            return MAX_RESTRICTED_TIMEOUT_SECONDS
    return timeout


def _iter_leaf_exceptions(exc: BaseException):
    """Yields leaf exceptions from a possibly nested BaseExceptionGroup."""
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            yield from _iter_leaf_exceptions(sub)
    else:
        yield exc


def _unwrap_mcp_tools_error(exc: BaseException) -> McpToolsError | None:
    """Returns the highest-priority McpToolsError inside exc, if any."""
    found_invalid: McpToolsInvalidConfigError | None = None
    found_generic: McpToolsError | None = None
    for leaf in _iter_leaf_exceptions(exc):
        if isinstance(leaf, McpToolsNotPermittedError):
            return leaf
        if isinstance(leaf, McpToolsInvalidConfigError) and found_invalid is None:
            found_invalid = leaf
        elif isinstance(leaf, McpToolsError) and found_generic is None:
            found_generic = leaf
    return found_invalid or found_generic


@contextlib.contextmanager
def _map_httpcore_exceptions():
    """Maps httpcore exceptions to httpx equivalents, preserving policy errors."""
    try:
        yield
    except Exception as exc:
        mapped_exc = None
        for from_exc, to_exc in _HTTPCORE_EXC_MAP.items():
            if not isinstance(exc, from_exc):
                continue
            if mapped_exc is None or issubclass(to_exc, mapped_exc):
                mapped_exc = to_exc
        if mapped_exc is None:
            raise
        raise mapped_exc(str(exc)) from exc


class _AsyncCoreResponseStream(httpx.AsyncByteStream):
    """Adapts an httpcore async response stream to httpx.AsyncByteStream."""

    def __init__(self, httpcore_stream) -> None:
        self._httpcore_stream = httpcore_stream

    async def __aiter__(self):
        with _map_httpcore_exceptions():
            async for part in self._httpcore_stream:
                yield part

    async def aclose(self) -> None:
        if hasattr(self._httpcore_stream, "aclose"):
            with _map_httpcore_exceptions():
                await self._httpcore_stream.aclose()


class _PinnedPublicNetworkBackend(httpcore.AsyncNetworkBackend):
    """Resolves DNS once, rejects blocked IPs, and pins TCP to a checked IP."""

    def __init__(
        self, backend: httpcore.AsyncNetworkBackend | None = None
    ) -> None:
        self._backend = backend or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        # Fast-fail literal blocked IP addresses without a DNS round-trip.
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if is_blocked_ip(host):
                raise McpToolsNotPermittedError(
                    "Connection to target host is not permitted "
                    "(blocked IP address)"
                )

        deadline = None if timeout is None else time.monotonic() + timeout

        def _remaining_timeout() -> float | None:
            if deadline is None:
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise httpcore.ConnectTimeout(
                    f"Timed out connecting to host '{host}'"
                )
            return remaining

        try:
            with anyio.fail_after(_remaining_timeout()):
                addr_info = await anyio.getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                )
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(
                f"Timed out resolving host '{host}'"
            ) from exc
        except (OSError, UnicodeError) as exc:
            raise httpcore.ConnectError(
                f"Failed to resolve host '{host}'"
            ) from exc

        if not addr_info:
            raise McpToolsNotPermittedError(
                f"Connection to host '{host}' is not permitted "
                "(DNS returned no addresses)"
            )

        # Reject if ANY resolved address is blocked (fail closed on mixed DNS),
        # and deduplicate validated targets while preserving DNS order.
        validated_targets: list[tuple[str, int]] = []
        seen: set[tuple[str, int]] = set()
        for _family, _socktype, _proto, _canonname, sockaddr in addr_info:
            ip_str = sockaddr[0]
            if is_blocked_ip(ip_str):
                raise McpToolsNotPermittedError(
                    f"Connection to host '{host}' is not permitted "
                    "(blocked IP address)"
                )
            target_port = sockaddr[1] if len(sockaddr) > 1 else port
            key = (ip_str, target_port)
            if key not in seen:
                seen.add(key)
                validated_targets.append(key)

        # Try every validated IP under the shared deadline so IPv6-first DNS
        # does not break IPv4-only pods.
        last_exc: Exception | None = None
        for ip_str, target_port in validated_targets:
            remaining = _remaining_timeout()
            try:
                return await self._backend.connect_tcp(
                    host=ip_str,
                    port=target_port,
                    timeout=remaining,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
                if deadline is not None and time.monotonic() >= deadline:
                    raise httpcore.ConnectTimeout(
                        f"Timed out connecting to host '{host}'"
                    ) from exc
                continue

        if isinstance(last_exc, httpcore.ConnectTimeout):
            raise httpcore.ConnectTimeout(
                f"Timed out connecting to host '{host}'"
            ) from last_exc
        raise httpcore.ConnectError(
            f"Failed to connect to host '{host}'"
        ) from last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise McpToolsNotPermittedError(
            "Unix domain sockets are not permitted for MCP tool sources "
            "on eval_server"
        )

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class _RestrictedMcpTransport(httpx.AsyncBaseTransport):
    """Async httpx transport enforcing HTTPS, IP-pinned SSRF checks, and no redirects."""

    def __init__(
        self,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
        policy_errors: list[McpToolsNotPermittedError] | None = None,
    ) -> None:
        # Use httpx.create_ssl_context(trust_env=False) instead of
        # httpcore.default_ssl_context(), which honors SSL_CERT_FILE/SSL_CERT_DIR.
        ssl_context = httpx.create_ssl_context(verify=True, trust_env=False)
        self._policy_errors = policy_errors
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            retries=0,
            network_backend=network_backend or _PinnedPublicNetworkBackend(),
        )

    async def __aenter__(self) -> "_RestrictedMcpTransport":
        await self._pool.__aenter__()
        return self

    async def __aexit__(self, exc_type=None, exc_value=None, traceback=None) -> None:
        with _map_httpcore_exceptions():
            await self._pool.__aexit__(exc_type, exc_value, traceback)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            if request.url.scheme.lower() != "https":
                raise McpToolsNotPermittedError(
                    "Only https:// URLs are permitted for MCP tool sources "
                    "on eval_server"
                )
            if not request.url.host:
                raise McpToolsNotPermittedError(
                    "MCP tool source URL must include a hostname"
                )
            if (
                request.url.username
                or request.url.password
                or b"@" in request.url.raw_host
            ):
                raise McpToolsNotPermittedError(
                    "URLs with userinfo are not permitted for MCP tool sources "
                    "on eval_server"
                )

            req = httpcore.Request(
                method=request.method,
                url=httpcore.URL(
                    scheme=request.url.raw_scheme,
                    host=request.url.raw_host,
                    port=request.url.port,
                    target=request.url.raw_path,
                ),
                headers=request.headers.raw,
                content=request.stream,
                extensions=request.extensions,
            )
            with _map_httpcore_exceptions():
                resp = await self._pool.handle_async_request(req)

            if 300 <= resp.status < 400:
                if hasattr(resp.stream, "aclose"):
                    try:
                        await resp.stream.aclose()
                    except Exception:
                        pass
                raise McpToolsNotPermittedError(
                    f"HTTP redirects (status {resp.status}) are not permitted "
                    "for MCP tool sources on eval_server"
                )
        except McpToolsNotPermittedError as exc:
            if self._policy_errors is not None:
                self._policy_errors.append(exc)
            raise

        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=_AsyncCoreResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        with _map_httpcore_exceptions():
            await self._pool.aclose()


def _make_restricted_httpx_client_factory(
    policy_errors: list[McpToolsNotPermittedError] | None = None,
):
    """Returns an httpx_client_factory with SSRF pinning, no redirects, and trust_env=False."""

    def _factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "follow_redirects": False,
            "trust_env": False,
            "transport": _RestrictedMcpTransport(policy_errors=policy_errors),
        }
        if timeout is not None:
            kwargs["timeout"] = timeout
        if headers is not None:
            kwargs["headers"] = headers
        if auth is not None:
            kwargs["auth"] = auth
        return httpx.AsyncClient(**kwargs)

    return _factory


def _restricted_httpx_client_factory(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
) -> httpx.AsyncClient:
    """Creates an httpx.AsyncClient with SSRF pinning, no redirects, and trust_env=False."""
    return _make_restricted_httpx_client_factory()(
        headers=headers, timeout=timeout, auth=auth
    )


class McpToolsGenerator(QueryGenerator):
    """Fetches an MCP endpoint's tools and renders them as man-page markup."""

    def __init__(self, querygenerator_config):
        if querygenerator_config is None:
            cfg = {}
        elif isinstance(querygenerator_config, dict):
            cfg = querygenerator_config
        else:
            raise McpToolsInvalidConfigError(
                "tools_generator_config must be a mapping, "
                f"got {type(querygenerator_config).__name__}"
            )
        super().__init__(cfg)
        self.name = "mcp_tools"
        raw_timeout = (
            cfg["timeout"] if "timeout" in cfg else DEFAULT_TIMEOUT_SECONDS
        )
        self.timeout = _validate_timeout(raw_timeout)

    def _effective_timeout(self) -> float:
        """Re-validates and caps self.timeout according to the active mode."""
        return _validate_timeout(self.timeout)

    # The abstract base requires generate_internal; the orchestrator calls
    # fetch_tools directly, but we keep this so the class is a valid generator.
    def generate_internal(self, prompt):
        if isinstance(prompt, dict):
            _, man_page = self.fetch_tools(prompt)
            return man_page
        return ""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def fetch_tools(self, endpoint: dict) -> tuple[list[mcp_types.Tool], str]:
        """Fetch tools for ``endpoint`` and render man-page markup.

        Returns ``(tools, man_page)`` where ``tools`` is a list of
        ``mcp.types.Tool`` (used by the metrics scorer) and ``man_page`` is the
        rendered markup string (fed to the readability scorer).
        """
        source = self._resolve_source(endpoint)
        raw_type = source.get("type")
        if raw_type is None:
            source_type = "http"
        elif not isinstance(raw_type, str):
            raise McpToolsInvalidConfigError(
                "tools_source.type must be a string, "
                f"got {type(raw_type).__name__}"
            )
        else:
            source_type = raw_type.strip().lower() or "http"

        if source_type == "file":
            tools = self._from_file(source)
        elif source_type == "http":
            tools = self._from_http(source)
        elif source_type == "stdio":
            tools = self._from_stdio(source)
        else:
            raise McpToolsInvalidConfigError(
                f"Unknown tools_source.type '{source_type}'"
            )

        return tools, format_tools_to_man_page(tools)

    # ------------------------------------------------------------------
    # Source resolution
    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_source(endpoint: dict) -> dict:
        """The endpoint's ``tools_source`` (or ``{}`` to default to ``http``)."""
        if not isinstance(endpoint, dict):
            raise McpToolsInvalidConfigError(
                "endpoint must be a mapping, "
                f"got {type(endpoint).__name__}"
            )
        raw_source = endpoint.get("tools_source")
        if raw_source is None:
            return {}
        if not isinstance(raw_source, dict):
            raise McpToolsInvalidConfigError(
                "tools_source must be a mapping, "
                f"got {type(raw_source).__name__}"
            )
        return dict(raw_source)

    @staticmethod
    def sanitize_url(url: str) -> str:
        """Validate, normalize scheme, and ensure the URL path ends with ``/mcp``.

        ``/mcp`` is the conventional path where the MCP protocol is exposed.
        """
        if not isinstance(url, str):
            raise McpToolsInvalidConfigError(
                "tools_source.url must be a string, "
                f"got {type(url).__name__}"
            )
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
            raise McpToolsInvalidConfigError(
                "tools_source.url must not contain control characters"
            )
        stripped_url = url.strip(" ")
        if not stripped_url:
            raise McpToolsInvalidConfigError(
                "tools_source.url must not be empty"
            )
        if any(ch.isspace() for ch in stripped_url) or "\\" in stripped_url:
            raise McpToolsInvalidConfigError(
                "tools_source.url contains invalid whitespace or backslash characters"
            )

        scheme_match = _SCHEME_WITH_SLASHES_RE.match(stripped_url)
        if scheme_match:
            scheme = scheme_match.group(1).lower()
            if scheme not in ("http", "https"):
                raise McpToolsInvalidConfigError(
                    f"Unsupported URL scheme '{scheme}'"
                )
            url_with_scheme = f"{scheme}://{scheme_match.group(2)}"
        else:
            if stripped_url.startswith("//"):
                raise McpToolsInvalidConfigError(
                    "tools_source.url must include a scheme or hostname"
                )
            authority = re.split(r"[/?#]", stripped_url, maxsplit=1)[0]
            if ":" in authority and not _HOST_PORT_RE.fullmatch(authority):
                raise McpToolsInvalidConfigError(
                    "tools_source.url has an unsupported scheme or invalid host"
                )
            try:
                probe = urllib.parse.urlsplit(f"https://{stripped_url}")
            except ValueError as exc:
                raise McpToolsInvalidConfigError(
                    "tools_source.url is not a valid URL"
                ) from exc
            if not probe.hostname:
                raise McpToolsInvalidConfigError(
                    "tools_source.url must include a hostname"
                )
            if probe.hostname.lower() == "localhost":
                url_with_scheme = f"http://{stripped_url}"
            else:
                url_with_scheme = f"https://{stripped_url}"

        try:
            parsed = urllib.parse.urlsplit(url_with_scheme)
        except ValueError as exc:
            raise McpToolsInvalidConfigError(
                "tools_source.url is not a valid URL"
            ) from exc

        if not parsed.hostname:
            raise McpToolsInvalidConfigError(
                "tools_source.url must include a hostname"
            )
        try:
            port = parsed.port
        except ValueError as exc:
            raise McpToolsInvalidConfigError(
                "tools_source.url has an invalid port"
            ) from exc
        if port is not None and not (1 <= port <= 65535):
            raise McpToolsInvalidConfigError(
                "tools_source.url port must be between 1 and 65535"
            )

        if is_mcp_tools_restricted():
            if parsed.scheme != "https":
                raise McpToolsNotPermittedError(
                    "Only https:// URLs are permitted for MCP tool sources "
                    "on eval_server"
                )
            if (
                parsed.username is not None
                or parsed.password is not None
                or "@" in parsed.netloc
            ):
                raise McpToolsNotPermittedError(
                    "URLs with userinfo are not permitted for MCP tool "
                    "sources on eval_server"
                )

        path = parsed.path.rstrip("/")
        if not path.endswith("/mcp"):
            path = f"{path}/mcp"
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)
        )

    # ------------------------------------------------------------------
    # http source (official SDK over Streamable HTTP, no auth)
    # ------------------------------------------------------------------
    def _from_http(self, source: dict) -> list[mcp_types.Tool]:
        effective_timeout = self._effective_timeout()
        raw_url = source.get("url")
        if raw_url is None or raw_url == "":
            raise McpToolsInvalidConfigError(
                "tools_source.type 'http' requires a 'url'"
            )
        url = self.sanitize_url(raw_url)
        policy_errors: list[McpToolsNotPermittedError] = []
        try:
            return anyio.run(
                functools.partial(
                    self._async_fetch_tools,
                    url,
                    effective_timeout,
                    policy_errors,
                )
            )
        except BaseException as e:
            mcp_err = _unwrap_mcp_tools_error(e)
            if mcp_err is e:
                raise
            if mcp_err is not None:
                raise mcp_err from None
            if policy_errors:
                raise policy_errors[0] from None
            if isinstance(e, Exception):
                raise McpToolsError(
                    f"Failed to fetch tools from {url}: {e}"
                ) from e
            raise

    async def _async_fetch_tools(
        self,
        url: str,
        timeout: float | None = None,
        policy_errors: list[McpToolsNotPermittedError] | None = None,
    ) -> list[mcp_types.Tool]:
        """Connect to the MCP server over Streamable HTTP and list its tools."""
        effective_timeout = (
            self._effective_timeout() if timeout is None else timeout
        )
        client_kwargs: dict[str, Any] = {
            "timeout": effective_timeout,
            "sse_read_timeout": effective_timeout,
        }
        if is_mcp_tools_restricted():
            client_kwargs["httpx_client_factory"] = (
                _make_restricted_httpx_client_factory(policy_errors)
            )
        with anyio.fail_after(effective_timeout):
            async with streamablehttp_client(url, **client_kwargs) as streams:
                reader, writer, _ = streams
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools_response = await session.list_tools()
        return list(tools_response.tools)

    # ------------------------------------------------------------------
    # stdio source (official SDK over a launched local process)
    # ------------------------------------------------------------------
    def _from_stdio(self, source: dict) -> list[mcp_types.Tool]:
        if is_mcp_tools_restricted():
            raise McpToolsNotPermittedError(
                "tools_source.type 'stdio' is disabled on eval_server"
            )
        command = source.get("command")
        if not command:
            raise McpToolsInvalidConfigError(
                "tools_source.type 'stdio' requires a 'command'"
            )
        if not isinstance(command, str):
            raise McpToolsInvalidConfigError(
                "tools_source.command must be a string, "
                f"got {type(command).__name__}"
            )
        args = list(source.get("args") or [])
        # Merge the current environment with any per-source overrides so the
        # launched server inherits PATH etc. but can be given extra config.
        env = source.get("env")
        if env is not None:
            merged_env = dict(os.environ)
            merged_env.update({str(k): str(v) for k, v in env.items()})
            env = merged_env
        cwd = source.get("cwd")
        server_params = StdioServerParameters(
            command=command, args=args, env=env, cwd=cwd
        )
        try:
            return anyio.run(
                functools.partial(self._async_fetch_tools_stdio, server_params)
            )
        except BaseException as e:
            mcp_err = _unwrap_mcp_tools_error(e)
            if mcp_err is e:
                raise
            if mcp_err is not None:
                raise mcp_err from None
            if isinstance(e, Exception):
                raise McpToolsError(
                    f"Failed to fetch tools from stdio server '{command}': {e}"
                ) from e
            raise

    async def _async_fetch_tools_stdio(
        self, server_params: StdioServerParameters
    ) -> list[mcp_types.Tool]:
        """Launch the local MCP server and list its tools over stdio."""
        async with stdio_client(server_params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools_response = await session.list_tools()
        return list(tools_response.tools)

    # ------------------------------------------------------------------
    # file source
    # ------------------------------------------------------------------
    def _from_file(self, source: dict) -> list[mcp_types.Tool]:
        # Check restriction before touching the filesystem to avoid a
        # file-existence oracle.
        if is_mcp_tools_restricted():
            raise McpToolsNotPermittedError(
                "tools_source.type 'file' is disabled on eval_server"
            )
        path = source.get("path")
        if not path:
            raise McpToolsInvalidConfigError(
                "tools_source.type 'file' requires a 'path'"
            )
        if not isinstance(path, str):
            raise McpToolsInvalidConfigError(
                "tools_source.path must be a string, "
                f"got {type(path).__name__}"
            )
        if not os.path.exists(path):
            raise McpToolsError(f"Tools file not found: {path}")
        try:
            with open(path, "r") as f:
                parsed = json.loads(f.read())  # raw tools/list JSON dump
        except Exception as e:
            raise McpToolsError(f"Could not parse tools file {path}: {e}") from e
        if not parsed:
            raise McpToolsError(f"Empty or unreadable tools file: {path}")
        return self._to_tools(parsed)

    @staticmethod
    def _to_tools(raw) -> list[mcp_types.Tool]:
        """Build ``mcp.types.Tool`` objects from a raw ``tools/list`` spec.

        The spec must match the raw ``tools/list`` output: an object with a
        top-level ``tools`` array, each entry a tool with ``name``,
        ``description``, and ``inputSchema`` (JSON Schema).
        """
        if not isinstance(raw, dict) or not isinstance(raw.get("tools"), list):
            raise McpToolsError(
                "tools file must be the raw tools/list output: a JSON object "
                "with a top-level 'tools' array"
            )
        tools = raw["tools"]
        if not tools:
            raise McpToolsError("tools/list spec contains no tools")

        built: list[mcp_types.Tool] = []
        for t in tools:
            if not isinstance(t, dict):
                raise McpToolsError(
                    "Invalid tool entry: expected a JSON object"
                )
            schema = t.get("inputSchema") or {}
            if not isinstance(schema, dict):
                schema = {}
            try:
                built.append(
                    mcp_types.Tool(
                        name=t.get("name", ""),
                        description=t.get("description") or "",
                        inputSchema=schema,
                    )
                )
            except Exception as e:
                raise McpToolsError(f"Invalid tool entry: {e}") from e
        return built
