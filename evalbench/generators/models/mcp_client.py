"""Client for MCP ``tools/list`` over Streamable HTTP or stdio.

Transport plus the auth translation for the ``mcp_servers`` config schema
(``authProviderType``/``headers``). Callers own the config that produced the
URL or command.
"""

import functools
import re

import anyio

from mcp import types as mcp_types
from mcp import StdioServerParameters
from mcp.client.session import ClientSession
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client


class McpToolsError(Exception):
    """Raised when a tools spec cannot be fetched or parsed."""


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


def validate_google_credentials_url(url) -> str:
    """Checks that a Google access token can go to an MCP server URL.

    ``authProviderType: google_credentials`` sends a live token for the local
    Google account to the server. A URL outside Google APIs would give that
    token to a third party.

    Raises:
        ValueError: If the URL is not https on a host below googleapis.com.
    """
    if not isinstance(url, str) or not _GOOGLE_CREDENTIALS_URL_RE.fullmatch(url):
        raise ValueError(
            f"MCP server URL {url!r} cannot use google_credentials auth. "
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
    headers = dict(server_config.get("headers") or {})
    if server_config.get("authProviderType") == "google_credentials":
        import google.auth
        import google.auth.transport.requests

        scopes = extract_mcp_oauth_scopes(server_config)
        if not scopes:
            raise McpToolsError(
                "google_credentials auth requires oauth.scopes on the MCP "
                "server config; none provided"
            )
        # A caller can read either key, so both must be safe.
        urls = [
            server_config[key] for key in ("httpUrl", "url")
            if server_config.get(key)
        ]
        if not urls:
            raise McpToolsError(
                "google_credentials auth requires httpUrl or url on the MCP "
                "server config; none provided"
            )
        try:
            for url in urls:
                validate_google_credentials_url(url)
        except ValueError as e:
            raise McpToolsError(str(e)) from e
        try:
            creds, _ = google.auth.default(scopes=scopes)
            creds.refresh(google.auth.transport.requests.Request())
        except Exception as e:
            raise McpToolsError(
                "Failed to acquire GCP Application Default Credentials. "
                "Run `gcloud auth application-default login`."
            ) from e
        headers["Authorization"] = f"Bearer {creds.token}"
    return headers or None


def fetch_tools_http(
    raw_url: str, headers: dict | None = None, timeout: int = 30
) -> list[mcp_types.Tool]:
    """``tools/list`` over Streamable HTTP."""
    url = (raw_url or "").strip()
    try:
        return anyio.run(
            functools.partial(_async_fetch_http, url, headers, timeout)
        )
    except McpToolsError:
        raise
    except Exception as e:
        err = _format_error(e)
        raise McpToolsError(
            f"Failed to fetch tools from {url}: {err}"
        ) from e


def fetch_tools_stdio(
    command: str, args: list | None = None, env: dict | None = None,
    cwd: str | None = None,
) -> list[mcp_types.Tool]:
    """``tools/list`` from a locally launched MCP server over stdio."""
    server_params = StdioServerParameters(
        command=command, args=list(args or []), env=env, cwd=cwd
    )
    try:
        return anyio.run(
            functools.partial(_async_fetch_stdio, server_params)
        )
    except McpToolsError:
        raise
    except Exception as e:
        err = _format_error(e)
        raise McpToolsError(
            f"Failed to fetch tools from stdio server '{command}': {err}"
        ) from e


async def _async_fetch_http(
    url: str, headers: dict | None, timeout: int
) -> list[mcp_types.Tool]:
    async with streamablehttp_client(
        url, headers=headers, timeout=timeout
    ) as streams:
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
