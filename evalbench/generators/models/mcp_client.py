"""Client for MCP ``tools/list`` over Streamable HTTP or stdio.

Transport plus the auth translation for the ``mcp_servers`` config schema
(``authProviderType``/``headers``). Callers own the config that produced the
URL or command.
"""

from collections.abc import Mapping
import functools
import re
from typing import Any
import urllib.parse

import anyio

from mcp import types as mcp_types
from mcp import StdioServerParameters
from mcp.client.session import ClientSession
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client

from util.config import redact_secrets
from util.netguard import is_mcp_tools_restricted

from .mcp_tools import (
    McpToolsError,
    McpToolsInvalidConfigError,
    McpToolsNotPermittedError,
    _make_restricted_httpx_client_factory,
    _unwrap_mcp_tools_error,
    _validate_timeout,
)


def _format_error(e: BaseException) -> str:
    """Unpack ExceptionGroup/TaskGroup leaf errors for error messages."""
    if hasattr(e, "exceptions") and getattr(e, "exceptions"):
        return f"{e} ({', '.join(map(_format_error, e.exceptions))})"
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


_OAUTH_SCOPE_PATTERN = re.compile(r"^[A-Za-z0-9_.:/-]+$")


def validate_oauth_scopes(scopes: list[str]) -> list[str]:
    """Validates that all OAuth scope strings contain only safe characters.

    Raises:
        ValueError: If any scope contains characters outside [A-Za-z0-9_.:/-].
    """
    for s in scopes:
        if not _OAUTH_SCOPE_PATTERN.fullmatch(s):
            raise ValueError(f"Invalid or unsafe OAuth scope: {s!r}")
    return scopes


def extract_mcp_oauth_scopes(server_config: dict) -> list[str]:
    """Extracts and validates OAuth scopes from an MCP server config.

    Accepts the canonical Gemini CLI schema:
      oauth:
        scopes:
          - https://www.googleapis.com/auth/...

    Raises:
        ValueError: If any scope contains characters outside [A-Za-z0-9_.:/-].
    """
    oauth = server_config.get("oauth")
    if not isinstance(oauth, dict):
        return []
    scopes = oauth.get("scopes")
    if not isinstance(scopes, list):
        return []
    clean_scopes = [str(s).strip() for s in scopes if str(s).strip()]
    return validate_oauth_scopes(clean_scopes)


# The only URLs that can receive a Google access token: https, and a host
# below googleapis.com. The pattern matches the full URL, so the host cannot
# hide behind userinfo ("https://googleapis.com@evil.example/") or behind a
# backslash, which some URL parsers read as a path separator.
_GOOGLE_CREDENTIALS_URL_RE = re.compile(
    r"https://(?:[a-z0-9-]+\.)+googleapis\.com(?::[0-9]{1,5})?"
    r"(?:[/?#][!-\[\]-~]*)?",
    re.IGNORECASE | re.ASCII,
)


_FORBIDDEN_RESTRICTED_HEADERS = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "te",
    "upgrade",
    "proxy-connection",
    "proxy-authorization",
})


_URL_QUERY_OR_FRAGMENT_RE = re.compile(r"(://[^\s?#'\"]*)[?#][^\s'\"]*")


def _redact_error_text(text: str) -> str:
    """Strips URL query strings/fragments and redacts secrets in error text."""
    text = _URL_QUERY_OR_FRAGMENT_RE.sub(r"\1", text)
    return redact_secrets(text)


def _safe_url_for_error(url: Any) -> str:
    """Strips query/fragment and redacts credentials for safe error logging."""
    if not isinstance(url, str):
        return _redact_error_text(repr(url))
    try:
        parts = urllib.parse.urlsplit(url)
        stripped = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, "", "")
        )
    except ValueError:
        stripped = url.split("?", 1)[0].split("#", 1)[0]
    return redact_secrets(stripped)


def _validate_headers(raw_headers: Any) -> dict[str, str]:
    """Validates caller-supplied HTTP headers before auth or transport use."""
    if raw_headers is None:
        return {}
    if not isinstance(raw_headers, Mapping):
        raise McpToolsInvalidConfigError(
            "MCP server 'headers' must be a mapping of string names to "
            "string values"
        )
    restricted = is_mcp_tools_restricted()
    validated: dict[str, str] = {}
    for key, value in raw_headers.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(
            value, str
        ):
            raise McpToolsInvalidConfigError(
                "MCP server 'headers' entries must have non-empty string "
                "names and string values"
            )
        if any(ch in key or ch in value for ch in ("\r", "\n", "\x00")):
            raise McpToolsInvalidConfigError(
                "MCP server 'headers' must not contain CR, LF, or NUL "
                "characters"
            )
        lower_key = key.strip().lower()
        if restricted and lower_key in _FORBIDDEN_RESTRICTED_HEADERS:
            raise McpToolsNotPermittedError(
                f"Header '{key.strip()}' is not permitted for MCP tool "
                "sources on eval_server"
            )
        validated[key] = value
    return validated


def validate_google_credentials_url(url) -> str:
    """Checks that a Google access token can go to an MCP server URL.

    ``authProviderType: google_credentials`` sends a live token for the local
    Google account to the server. A URL outside Google APIs would give that
    token to a third party.

    Raises:
        ValueError: If the URL is not https on a host below googleapis.com.
    """
    if not isinstance(url, str) or not _GOOGLE_CREDENTIALS_URL_RE.fullmatch(url):
        safe_url = _safe_url_for_error(url)
        raise ValueError(
            f"MCP server URL {safe_url!r} cannot use google_credentials auth. "
            "The URL must be https on a host below googleapis.com."
        )
    return url


def validate_google_credentials_mcp_config(
    server_config: dict,
    url_keys: tuple[str, ...] = ("httpUrl", "url"),
) -> None:
    """Validates URL fields when an MCP config uses google_credentials auth.

    Checks every non-None URL key in ``url_keys`` so that no alias can send a
    Google access token to a host outside ``googleapis.com``. Raises
    ``ValueError`` if any URL is invalid, or if a non-stdio config omits all
    URL keys.
    """
    if server_config.get("authProviderType") != "google_credentials":
        return
    urls = [
        server_config[key] for key in url_keys
        if server_config.get(key) is not None
    ]
    if not urls:
        if "command" in server_config:
            return
        validate_google_credentials_url(None)
    for url in urls:
        validate_google_credentials_url(url)


def auth_headers(server_config: dict) -> dict | None:
    """Build request headers for an MCP server (configured headers + auth).

    ``authProviderType: google_credentials`` mints a bearer token from ADC for
    the server's OAuth scopes. The token goes only to a Google API URL (see
    ``validate_google_credentials_url``). Returns ``None`` when the server
    needs no headers.
    """
    headers = _validate_headers(server_config.get("headers"))
    if server_config.get("authProviderType") == "google_credentials":
        import google.auth
        import google.auth.transport.requests

        try:
            scopes = extract_mcp_oauth_scopes(server_config)
        except ValueError as e:
            raise McpToolsInvalidConfigError(redact_secrets(str(e))) from e
        if not scopes:
            raise McpToolsInvalidConfigError(
                "google_credentials auth requires oauth.scopes on the MCP "
                "server config; none provided"
            )
        # A caller can read either key, so both must be safe.
        urls = [
            server_config[key] for key in ("httpUrl", "url")
            if server_config.get(key)
        ]
        if not urls:
            raise McpToolsInvalidConfigError(
                "google_credentials auth requires httpUrl or url on the MCP "
                "server config; none provided"
            )
        for url in urls:
            _validate_http_url(url)
        try:
            for url in urls:
                validate_google_credentials_url(url)
        except ValueError as e:
            raise McpToolsInvalidConfigError(redact_secrets(str(e))) from e
        try:
            creds, _ = google.auth.default(scopes=scopes)
            creds.refresh(google.auth.transport.requests.Request())
        except Exception as e:
            raise McpToolsError(
                "Failed to acquire GCP Application Default Credentials. "
                "Run `gcloud auth application-default login`."
            ) from e
        headers = {
            k: v for k, v in headers.items() if k.strip().lower() != "authorization"
        }
        headers["Authorization"] = f"Bearer {creds.token}"
    return headers or None


_SCHEME_WITH_SLASHES_RE = re.compile(
    r"^([A-Za-z][A-Za-z0-9+.-]*)://(.*)$", re.ASCII
)


def _validate_http_url(raw_url: Any) -> str:
    """Validates an explicit HTTP(S) MCP URL without altering its path."""
    if not isinstance(raw_url, str):
        raise McpToolsInvalidConfigError(
            f"MCP server URL must be a string, got {type(raw_url).__name__}"
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url):
        raise McpToolsInvalidConfigError(
            "MCP server URL must not contain control characters"
        )
    stripped_url = raw_url.strip(" ")
    if not stripped_url:
        raise McpToolsInvalidConfigError("MCP server URL must not be empty")
    if any(ch.isspace() for ch in stripped_url) or "\\" in stripped_url:
        raise McpToolsInvalidConfigError(
            "MCP server URL contains invalid whitespace or backslash characters"
        )

    scheme_match = _SCHEME_WITH_SLASHES_RE.match(stripped_url)
    if not scheme_match:
        raise McpToolsInvalidConfigError(
            "MCP server URL must include an http:// or https:// scheme"
        )
    scheme = scheme_match.group(1).lower()
    if scheme not in ("http", "https"):
        raise McpToolsInvalidConfigError(
            f"Unsupported MCP server URL scheme '{scheme}'"
        )
    normalized = f"{scheme}://{scheme_match.group(2)}"

    try:
        parsed = urllib.parse.urlsplit(normalized)
    except ValueError as exc:
        raise McpToolsInvalidConfigError(
            "MCP server URL is not a valid URL"
        ) from exc

    if not parsed.hostname:
        raise McpToolsInvalidConfigError(
            "MCP server URL must include a hostname"
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise McpToolsInvalidConfigError(
            "MCP server URL has an invalid port"
        ) from exc
    if port is not None and not (1 <= port <= 65535):
        raise McpToolsInvalidConfigError(
            "MCP server URL port must be between 1 and 65535"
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

    return normalized


def fetch_tools_http(
    raw_url: str, headers: dict | None = None, timeout: float = 30
) -> list[mcp_types.Tool]:
    """``tools/list`` over Streamable HTTP."""
    effective_timeout = _validate_timeout(timeout)
    url = _validate_http_url(raw_url)
    validated_headers = _validate_headers(headers) or None
    policy_errors: list[McpToolsNotPermittedError] = []
    try:
        return anyio.run(
            functools.partial(
                _async_fetch_http,
                url,
                validated_headers,
                effective_timeout,
                policy_errors,
            )
        )
    except McpToolsError:
        raise
    except BaseException as e:
        mcp_err = _unwrap_mcp_tools_error(e)
        if mcp_err is e:
            raise
        if mcp_err is not None:
            raise mcp_err from None
        if policy_errors:
            raise policy_errors[0] from None
        if isinstance(e, Exception):
            err = _format_error(e)
            safe_url = _safe_url_for_error(url)
            raise McpToolsError(
                _redact_error_text(
                    f"Failed to fetch tools from {safe_url}: {err}"
                )
            ) from e
        raise


def fetch_tools_stdio(
    command: str, args: list | None = None, env: dict | None = None,
    cwd: str | None = None,
) -> list[mcp_types.Tool]:
    """``tools/list`` from a locally launched MCP server over stdio."""
    if is_mcp_tools_restricted():
        raise McpToolsNotPermittedError(
            "MCP stdio tool sources are disabled on eval_server"
        )
    if not isinstance(command, str) or not command:
        raise McpToolsInvalidConfigError(
            "MCP stdio tool source requires a non-empty string 'command'"
        )
    server_params = StdioServerParameters(
        command=command, args=list(args or []), env=env, cwd=cwd
    )
    try:
        return anyio.run(
            functools.partial(_async_fetch_stdio, server_params)
        )
    except McpToolsError:
        raise
    except BaseException as e:
        mcp_err = _unwrap_mcp_tools_error(e)
        if mcp_err is e:
            raise
        if mcp_err is not None:
            raise mcp_err from None
        if isinstance(e, Exception):
            err = _format_error(e)
            raise McpToolsError(
                f"Failed to fetch tools from stdio server '{command}': {err}"
            ) from e
        raise


async def _async_fetch_http(
    url: str,
    headers: dict | None,
    timeout: float,
    policy_errors: list[McpToolsNotPermittedError] | None = None,
) -> list[mcp_types.Tool]:
    client_kwargs: dict[str, Any] = {
        "headers": headers,
        "timeout": timeout,
        "sse_read_timeout": timeout,
    }
    if is_mcp_tools_restricted():
        client_kwargs["httpx_client_factory"] = (
            _make_restricted_httpx_client_factory(policy_errors)
        )
    with anyio.fail_after(timeout):
        async with streamablehttp_client(url, **client_kwargs) as streams:
            reader, writer, _ = streams
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools_response = await session.list_tools()
    return list(tools_response.tools)


async def _async_fetch_stdio(
    server_params: StdioServerParameters,
) -> list[mcp_types.Tool]:
    async with stdio_client(server_params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            tools_response = await session.list_tools()
    return list(tools_response.tools)
