"""Unit tests for mcp_client auth, scope extraction, and SSRF restrictions."""

import socket
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import httpcore

from generators.models import mcp_client, mcp_tools
from generators.models.agent_cli import AgentCliGenerator
from generators.models.mcp_client import (
    McpToolsError,
    auth_headers,
    extract_mcp_oauth_scopes,
    fetch_tools_http,
    fetch_tools_stdio,
    validate_google_credentials_url,
    validate_oauth_scopes,
)
from generators.models.mcp_tools import (
    MAX_RESTRICTED_TIMEOUT_SECONDS,
    McpToolsInvalidConfigError,
    McpToolsNotPermittedError,
)
from util import netguard


class ExtractMcpOauthScopesTest(unittest.TestCase):

    def test_canonical_schema(self):
        config = {
            "oauth": {
                "scopes": [
                    "https://www.googleapis.com/auth/cloud-platform",
                    "https://www.googleapis.com/auth/dfareporting",
                ]
            }
        }
        self.assertEqual(
            extract_mcp_oauth_scopes(config),
            [
                "https://www.googleapis.com/auth/cloud-platform",
                "https://www.googleapis.com/auth/dfareporting",
            ],
        )

    def test_strips_whitespace_and_drops_empty(self):
        config = {
            "oauth": {
                "scopes": [
                    "  https://www.googleapis.com/auth/cloud-platform  ",
                    "",
                    "   ",
                    "https://www.googleapis.com/auth/dfareporting",
                ]
            }
        }
        self.assertEqual(
            extract_mcp_oauth_scopes(config),
            [
                "https://www.googleapis.com/auth/cloud-platform",
                "https://www.googleapis.com/auth/dfareporting",
            ],
        )

    def test_missing_or_none_oauth(self):
        self.assertEqual(extract_mcp_oauth_scopes({}), [])
        self.assertEqual(extract_mcp_oauth_scopes({"oauth": None}), [])

    def test_non_dict_oauth_does_not_raise(self):
        self.assertEqual(
            extract_mcp_oauth_scopes({"oauth": ["https://www.googleapis.com/auth/cloud-platform"]}),
            [],
        )
        self.assertEqual(
            extract_mcp_oauth_scopes({"oauth": "https://www.googleapis.com/auth/cloud-platform"}),
            [],
        )
        self.assertEqual(extract_mcp_oauth_scopes({"oauth": 123}), [])

    def test_missing_or_non_list_scopes_does_not_raise(self):
        self.assertEqual(extract_mcp_oauth_scopes({"oauth": {}}), [])
        self.assertEqual(extract_mcp_oauth_scopes({"oauth": {"scopes": None}}), [])
        self.assertEqual(
            extract_mcp_oauth_scopes({"oauth": {"scopes": "https://www.googleapis.com/auth/cloud-platform"}}),
            [],
        )

    def test_top_level_scopes_ignored(self):
        self.assertEqual(
            extract_mcp_oauth_scopes({"scopes": ["https://www.googleapis.com/auth/cloud-platform"]}),
            [],
        )

    def test_invalid_scope_in_config_raises_value_error(self):
        config = {
            "oauth": {
                "scopes": ['https://example.com"; rm -rf /; "']
            }
        }
        with self.assertRaises(ValueError) as ctx:
            extract_mcp_oauth_scopes(config)
        self.assertIn("Invalid or unsafe OAuth scope", str(ctx.exception))


class ValidateOauthScopesTest(unittest.TestCase):

    def test_valid_scopes(self):
        valid = [
            "https://www.googleapis.com/auth/cloud-platform",
            "https://www.googleapis.com/auth/dfareporting",
            "openid",
            "email",
            "profile",
        ]
        self.assertEqual(validate_oauth_scopes(valid), valid)

    def test_empty_scopes(self):
        self.assertEqual(validate_oauth_scopes([]), [])

    def test_unsafe_scopes_raise_value_error(self):
        unsafe_scopes = [
            'https://example.com"; rm -rf /; "',
            '$(whoami)',
            '`id`',
            'scope with spaces',
            'scope;echo bad',
            'scope\nnewline',
        ]
        for unsafe in unsafe_scopes:
            with self.subTest(unsafe=unsafe):
                with self.assertRaises(ValueError) as ctx:
                    validate_oauth_scopes([unsafe])
                self.assertIn("Invalid or unsafe OAuth scope", str(ctx.exception))


class AuthHeadersTest(unittest.TestCase):

    def test_no_auth_provider_returns_none_if_no_headers(self):
        self.assertIsNone(auth_headers({}))

    def test_no_auth_provider_preserves_static_headers(self):
        self.assertEqual(
            auth_headers({"headers": {"X-Custom": "val"}}),
            {"X-Custom": "val"},
        )

    def test_google_credentials_missing_scopes_raises_mcp_tools_error(self):
        with self.assertRaises(McpToolsError) as ctx:
            auth_headers({"authProviderType": "google_credentials"})
        self.assertIn("requires oauth.scopes", str(ctx.exception))

    def test_google_credentials_non_dict_oauth_raises_mcp_tools_error(self):
        with self.assertRaises(McpToolsError) as ctx:
            auth_headers({
                "authProviderType": "google_credentials",
                "oauth": ["https://www.googleapis.com/auth/cloud-platform"],
            })
        self.assertIn("requires oauth.scopes", str(ctx.exception))

    @patch("google.auth.default", side_effect=Exception("network error"))
    def test_google_credentials_adc_failure_raises_mcp_tools_error(self, mock_default):
        with self.assertRaises(McpToolsError) as ctx:
            auth_headers({
                "httpUrl": "https://sqladmin.googleapis.com/mcp",
                "authProviderType": "google_credentials",
                "oauth": {"scopes": ["https://www.googleapis.com/auth/cloud-platform"]},
            })
        self.assertIn("Failed to acquire GCP Application Default Credentials", str(ctx.exception))

    @patch("google.auth.default")
    @patch("google.auth.transport.requests.Request")
    def test_google_credentials_fetches_token(self, mock_request, mock_default):
        mock_creds = MagicMock()
        mock_creds.token = "token123"
        mock_default.return_value = (mock_creds, "project1")

        headers = auth_headers({
            "httpUrl": "https://sqladmin.googleapis.com/mcp",
            "authProviderType": "google_credentials",
            "headers": {"X-Goog-User-Project": "project1"},
            "oauth": {
                "scopes": ["https://www.googleapis.com/auth/cloud-platform"]
            },
        })
        mock_default.assert_called_once_with(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        self.assertEqual(headers["Authorization"], "Bearer token123")
        self.assertEqual(headers["X-Goog-User-Project"], "project1")

    @patch("google.auth.default")
    def test_google_credentials_other_host_gets_no_token(self, mock_default):
        with self.assertRaises(McpToolsError) as ctx:
            auth_headers({
                "httpUrl": "https://mcp.example.com/mcp",
                "authProviderType": "google_credentials",
                "oauth": {"scopes": ["https://www.googleapis.com/auth/cloud-platform"]},
            })
        self.assertIn("cannot use google_credentials auth", str(ctx.exception))
        mock_default.assert_not_called()

    @patch("google.auth.default")
    def test_google_credentials_checks_both_url_keys(self, mock_default):
        with self.assertRaises(McpToolsError):
            auth_headers({
                "httpUrl": "https://sqladmin.googleapis.com/mcp",
                "url": "https://mcp.example.com/mcp",
                "authProviderType": "google_credentials",
                "oauth": {"scopes": ["https://www.googleapis.com/auth/cloud-platform"]},
            })
        mock_default.assert_not_called()

    @patch("google.auth.default")
    def test_google_credentials_without_url_gets_no_token(self, mock_default):
        with self.assertRaises(McpToolsError) as ctx:
            auth_headers({
                "authProviderType": "google_credentials",
                "oauth": {"scopes": ["https://www.googleapis.com/auth/cloud-platform"]},
            })
        self.assertIn("requires httpUrl or url", str(ctx.exception))
        mock_default.assert_not_called()


class ValidateGoogleCredentialsUrlTest(unittest.TestCase):

    def test_google_api_urls_pass(self):
        for url in [
            "https://sqladmin.googleapis.com/mcp",
            "https://bigtableadmin.googleapis.com",
            "https://test-dfareporting.sandbox.googleapis.com/mcp",
            "https://SQLADMIN.googleapis.com:443/mcp?alt=sse#top",
        ]:
            with self.subTest(url=url):
                self.assertEqual(validate_google_credentials_url(url), url)

    def test_other_urls_raise_value_error(self):
        for url in [
            "http://sqladmin.googleapis.com/mcp",
            "https://mcp.example.com/mcp",
            "https://googleapis.com/mcp",
            "https://evilgoogleapis.com/mcp",
            "https://sqladmin.googleapis.com.example.com/mcp",
            "https://sqladmin.googleapis.com@example.com/mcp",
            "https://example.com\\@sqladmin.googleapis.com/mcp",
            "https://example.com/?next=https://sqladmin.googleapis.com/mcp",
            "https://example.com#.googleapis.com",
            "https://sqladmin.googleapis.com:99999999/mcp",
            " https://sqladmin.googleapis.com/mcp",
            "https://sqladmin.googleapis.com/mcp\n",
            "https://sqladmin.googleapis.com/a b",
            "",
            None,
            ["https://sqladmin.googleapis.com/mcp"],
        ]:
            with self.subTest(url=url):
                with self.assertRaises(ValueError) as ctx:
                    validate_google_credentials_url(url)
                self.assertIn("cannot use google_credentials auth", str(ctx.exception))


class _RedirectDummyStream(httpcore.AsyncNetworkStream):
    def __init__(self, payload: bytes):
        self._payload = payload

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        chunk = self._payload[:max_bytes]
        self._payload = self._payload[max_bytes:]
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def start_tls(
        self, ssl_context, server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return self

    def get_extra_info(self, info: str):
        return None


class _SingleStreamBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, stream: httpcore.AsyncNetworkStream):
        self._stream = stream

    async def connect_tcp(
        self, host: str, port: int, timeout: float | None = None,
        local_address: str | None = None, socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        return self._stream

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options=None
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError("connect_unix_socket must not be called")

    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


class FetchToolsServerRestrictionsTest(unittest.TestCase):
    """Tests SSRF guard, URL/timeout validation, and stdio blocking in mcp_client."""

    def setUp(self):
        patcher = patch.object(netguard, "_mcp_tools_restricted", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_mcp_tools_error_is_unified_with_mcp_tools(self):
        self.assertIs(McpToolsError, mcp_tools.McpToolsError)
        self.assertTrue(issubclass(McpToolsNotPermittedError, McpToolsError))
        self.assertTrue(issubclass(McpToolsInvalidConfigError, McpToolsError))

    def test_invalid_urls_and_timeouts_raise_invalid_config(self):
        for bad_url in (
            "",
            "   ",
            None,
            123,
            "example.com/mcp",
            "file:///etc/passwd",
            "ftp://example.com/mcp",
            "https:///mcp",
            "https://example.com:0/mcp",
            "https://example.com:99999/mcp",
            "https://example.com/mcp\r\nX-Injected: 1",
            "https://example.com /mcp",
            "https://example.com\\@internal/mcp",
        ):
            with self.subTest(url=bad_url):
                with self.assertRaises(McpToolsInvalidConfigError):
                    fetch_tools_http(bad_url)

        for bad_timeout in (True, False, None, "30", 0, -5, float("nan"), float("inf")):
            with self.subTest(timeout=bad_timeout):
                with self.assertRaises(McpToolsInvalidConfigError):
                    fetch_tools_http("https://example.com/mcp", timeout=bad_timeout)

    def test_restricted_http_rejects_non_https_and_userinfo(self):
        netguard.restrict_mcp_tools()
        for url in (
            "http://169.254.169.254/latest/meta-data/",
            "HTTP://example.com/mcp",
            "http://localhost:8080/mcp",
            "https://user:secret@example.com/mcp",
            "https://@example.com/mcp",
        ):
            with self.subTest(url=url):
                with self.assertRaises(McpToolsNotPermittedError):
                    fetch_tools_http(url)

    def test_restricted_http_preserves_path_caps_timeout_and_passes_factory(self):
        netguard.restrict_mcp_tools()
        captured = {}

        def _fake_streamable(url, **kwargs):
            captured["url"] = url
            captured["kwargs"] = kwargs
            raise RuntimeError("stop")

        with patch.object(
            mcp_client, "streamablehttp_client", side_effect=_fake_streamable
        ):
            with self.assertRaises(McpToolsError):
                fetch_tools_http(
                    "https://example.googleapis.com/custom/path",
                    headers={"X-Test": "1"},
                    timeout=999,
                )

        self.assertEqual(
            captured["url"], "https://example.googleapis.com/custom/path"
        )
        self.assertEqual(captured["kwargs"]["headers"], {"X-Test": "1"})
        self.assertEqual(
            captured["kwargs"]["timeout"], MAX_RESTRICTED_TIMEOUT_SECONDS
        )
        self.assertEqual(
            captured["kwargs"]["sse_read_timeout"],
            MAX_RESTRICTED_TIMEOUT_SECONDS,
        )
        self.assertIn("httpx_client_factory", captured["kwargs"])

    def test_restricted_http_blocks_private_ip_and_unwraps_taskgroup(self):
        netguard.restrict_mcp_tools()
        addr_info = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))
        ]
        with patch.object(
            mcp_tools.anyio,
            "getaddrinfo",
            new=AsyncMock(return_value=addr_info),
        ):
            with self.assertRaises(McpToolsNotPermittedError) as raised:
                fetch_tools_http("https://metadata.example/mcp", timeout=5)
        self.assertNotIn("169.254.169.254", str(raised.exception))

    def test_restricted_http_blocks_redirect_and_unwraps_taskgroup(self):
        netguard.restrict_mcp_tools()
        addr_info = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ]
        redirect_resp = (
            b"HTTP/1.1 302 Found\r\n"
            b"Location: http://169.254.169.254/latest/meta-data/\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        backend = _SingleStreamBackend(_RedirectDummyStream(redirect_resp))
        with (
            patch.object(
                mcp_tools.anyio,
                "getaddrinfo",
                new=AsyncMock(return_value=addr_info),
            ),
            patch.object(
                mcp_tools.httpcore, "AnyIOBackend", return_value=backend
            ),
        ):
            with self.assertRaises(McpToolsNotPermittedError) as raised:
                fetch_tools_http("https://redirect.example/mcp", timeout=5)
        self.assertIn("302", str(raised.exception))

    def test_http_fail_after_bounds_hung_sse_stream(self):
        class _HangingClient:
            async def __aenter__(self):
                await anyio.sleep(5)
                return (MagicMock(), MagicMock(), None)

            async def __aexit__(self, *args):
                return False

        start = time.monotonic()
        with patch.object(
            mcp_client, "streamablehttp_client", return_value=_HangingClient()
        ):
            with self.assertRaises(McpToolsError) as raised:
                fetch_tools_http("https://example.com/mcp", timeout=0.05)
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertIn("TimeoutError", str(raised.exception))

    def test_unrestricted_http_error_redacts_url_credentials(self):
        with patch.object(
            mcp_client,
            "streamablehttp_client",
            side_effect=RuntimeError(
                "boom for https://user:inner-secret@example.com/mcp"
            ),
        ):
            with self.assertRaises(McpToolsError) as raised:
                fetch_tools_http("https://user:top-secret@example.com/mcp")
        self.assertNotIn("top-secret", str(raised.exception))
        self.assertNotIn("inner-secret", str(raised.exception))

    def test_restricted_stdio_blocked_before_process_launch(self):
        netguard.restrict_mcp_tools()
        with patch.object(mcp_client, "stdio_client") as mock_stdio:
            with self.assertRaises(McpToolsNotPermittedError):
                fetch_tools_stdio("/bin/sh", args=["-c", "exit 0"])
            mock_stdio.assert_not_called()

    def test_unrestricted_stdio_rejects_empty_or_non_string_command(self):
        for bad_cmd in ("", None, 123):
            with self.subTest(command=bad_cmd):
                with self.assertRaises(McpToolsInvalidConfigError):
                    fetch_tools_stdio(bad_cmd)

    def test_agent_cli_clamps_timeout_once_only_on_server(self):
        servers = {"example": {"httpUrl": "https://example.com/tools"}}
        with patch.object(
            mcp_client, "streamablehttp_client", side_effect=RuntimeError("stop")
        ) as stream:
            with self.assertRaises(McpToolsError):
                AgentCliGenerator.fetch_mcp_tools(servers, timeout=90)
            self.assertEqual(stream.call_args.kwargs["timeout"], 90)

            netguard.restrict_mcp_tools()
            with self.assertLogs(level="WARNING") as logs:
                with self.assertRaises(McpToolsError):
                    AgentCliGenerator.fetch_mcp_tools(servers, timeout=90)
            self.assertEqual(
                stream.call_args.kwargs["timeout"], MAX_RESTRICTED_TIMEOUT_SECONDS
            )
            self.assertEqual(len(logs.records), 1)
            self.assertIn("Clamping mcp_tools timeout", logs.output[0])

    def test_agent_cli_reuses_timeout_across_servers(self):
        servers = {
            "first": {"httpUrl": "https://example.com/first"},
            "second": {"url": "https://example.com/second"},
        }
        with patch.object(mcp_client, "fetch_tools_http", return_value=[]) as fetch:
            AgentCliGenerator.fetch_mcp_tools(servers, timeout=90)
            self.assertEqual([c.args[2] for c in fetch.call_args_list], [90, 90])

            fetch.reset_mock()
            netguard.restrict_mcp_tools()
            with self.assertLogs(level="WARNING") as logs:
                AgentCliGenerator.fetch_mcp_tools(servers, timeout=90)
            self.assertEqual(
                [c.args[2] for c in fetch.call_args_list],
                [MAX_RESTRICTED_TIMEOUT_SECONDS] * 2,
            )
            self.assertEqual(len(logs.records), 1)
            self.assertIn("Clamping mcp_tools timeout", logs.output[0])

    def test_agent_cli_skips_timeout_validation_without_urls(self):
        with patch.object(mcp_client, "fetch_tools_http") as fetch:
            with self.assertLogs(level="WARNING"):
                tools = AgentCliGenerator.fetch_mcp_tools({"local": {}}, timeout=0)
            self.assertEqual(tools, [])
            fetch.assert_not_called()

    def test_agent_cli_fetch_mcp_tools_propagates_not_permitted(self):
        netguard.restrict_mcp_tools()
        with self.assertRaises(McpToolsNotPermittedError):
            AgentCliGenerator.fetch_mcp_tools(
                {"internal": {"httpUrl": "http://169.254.169.254/mcp"}}
            )

    @patch("google.auth.default")
    def test_google_credentials_restricted_disallowed_urls_raise_not_permitted(
        self, mock_default
    ):
        netguard.restrict_mcp_tools()
        configs = [
            {
                "httpUrl": "http://sqladmin.googleapis.com/mcp",
                "authProviderType": "google_credentials",
                "oauth": {
                    "scopes": [
                        "https://www.googleapis.com/auth/cloud-platform"
                    ]
                },
            },
            {
                "httpUrl": "https://user:top-secret@sqladmin.googleapis.com/mcp",
                "authProviderType": "google_credentials",
                "oauth": {
                    "scopes": [
                        "https://www.googleapis.com/auth/cloud-platform"
                    ]
                },
            },
            {
                "httpUrl": "https://sqladmin.googleapis.com/mcp",
                "url": "http://sqladmin.googleapis.com/mcp",
                "authProviderType": "google_credentials",
                "oauth": {
                    "scopes": [
                        "https://www.googleapis.com/auth/cloud-platform"
                    ]
                },
            },
        ]
        for cfg in configs:
            with self.subTest(cfg=cfg):
                with self.assertRaises(McpToolsNotPermittedError) as raised:
                    AgentCliGenerator.fetch_mcp_tools({"target": cfg})
                self.assertNotIn("top-secret", str(raised.exception))
        mock_default.assert_not_called()

    @patch("google.auth.default")
    def test_google_credentials_invalid_timeout_and_scopes_fail_before_adc(
        self, mock_default
    ):
        netguard.restrict_mcp_tools()
        valid_cfg = {
            "httpUrl": "https://sqladmin.googleapis.com/mcp",
            "authProviderType": "google_credentials",
            "oauth": {
                "scopes": ["https://www.googleapis.com/auth/cloud-platform"]
            },
        }
        with self.assertRaises(McpToolsInvalidConfigError):
            AgentCliGenerator.fetch_mcp_tools(
                {"target": valid_cfg}, timeout=-1
            )

        bad_scope_cfg = {
            "httpUrl": "https://sqladmin.googleapis.com/mcp",
            "authProviderType": "google_credentials",
            "oauth": {"scopes": ["scope;echo bad"]},
        }
        with self.assertRaises(McpToolsInvalidConfigError):
            AgentCliGenerator.fetch_mcp_tools({"target": bad_scope_cfg})

        bad_secondary_cfg = {
            "httpUrl": "https://sqladmin.googleapis.com/mcp",
            "url": "https://mcp.example.com/mcp",
            "authProviderType": "google_credentials",
            "oauth": {
                "scopes": ["https://www.googleapis.com/auth/cloud-platform"]
            },
        }
        with self.assertRaises(McpToolsInvalidConfigError):
            AgentCliGenerator.fetch_mcp_tools({"target": bad_secondary_cfg})

        mock_default.assert_not_called()

    @patch("google.auth.default")
    def test_google_credentials_unrestricted_userinfo_error_redacts_password(
        self, mock_default
    ):
        with self.assertRaises(McpToolsInvalidConfigError) as raised:
            auth_headers({
                "httpUrl": "https://user:top-secret@sqladmin.googleapis.com/mcp",
                "authProviderType": "google_credentials",
                "oauth": {
                    "scopes": [
                        "https://www.googleapis.com/auth/cloud-platform"
                    ]
                },
            })
        self.assertNotIn("top-secret", str(raised.exception))
        mock_default.assert_not_called()

    @patch("google.auth.default")
    def test_auth_headers_validates_headers_before_adc_and_strips_auth(
        self, mock_default
    ):
        base_cfg = {
            "httpUrl": "https://sqladmin.googleapis.com/mcp",
            "authProviderType": "google_credentials",
            "oauth": {
                "scopes": ["https://www.googleapis.com/auth/cloud-platform"]
            },
        }
        for bad_headers in (
            ["X-Test: 1"],
            "X-Test: 1",
            {123: "val"},
            {"": "val"},
            {"X-Test": 123},
            {"X-Test": "ok\r\nInjected: yes"},
            {"X-Bad\nName": "val"},
            {"X-Null": "a\x00b"},
        ):
            with self.subTest(headers=bad_headers):
                with self.assertRaises(McpToolsInvalidConfigError):
                    auth_headers({**base_cfg, "headers": bad_headers})
        mock_default.assert_not_called()

        creds = MagicMock()
        creds.token = "minted-token"
        mock_default.return_value = (creds, "proj")
        hdrs = auth_headers({
            **base_cfg,
            "headers": {"authorization": "Bearer stale", "X-Custom": "1"},
        })
        self.assertEqual(
            hdrs,
            {"X-Custom": "1", "Authorization": "Bearer minted-token"},
        )

    @patch("google.auth.default")
    def test_restricted_mode_rejects_override_headers(self, mock_default):
        netguard.restrict_mcp_tools()
        forbidden = (
            "Host",
            "content-length",
            "Transfer-Encoding",
            "connection",
            "TE",
            "Upgrade",
            "Proxy-Connection",
            "proxy-authorization",
        )
        for name in forbidden:
            with self.subTest(header=name):
                with self.assertRaises(McpToolsNotPermittedError):
                    auth_headers({
                        "httpUrl": "https://sqladmin.googleapis.com/mcp",
                        "authProviderType": "google_credentials",
                        "oauth": {
                            "scopes": [
                                "https://www.googleapis.com/auth/cloud-platform"
                            ]
                        },
                        "headers": {name: "override"},
                    })
                with self.assertRaises(McpToolsNotPermittedError):
                    fetch_tools_http(
                        "https://example.com/mcp", headers={name: "override"}
                    )
        mock_default.assert_not_called()

    def test_error_messages_strip_query_strings(self):
        with self.assertRaises(ValueError) as val_err:
            validate_google_credentials_url(
                "https://evil.example.com/mcp?api_key=super-secret-qs#frag-val"
            )
        self.assertNotIn("super-secret-qs", str(val_err.exception))
        self.assertNotIn("frag-val", str(val_err.exception))

        with self.assertRaises(ValueError) as non_str_err:
            validate_google_credentials_url(
                ["https://user:pw@evil.example.com/mcp?api_key=list-qs#list-frag"]
            )
        self.assertNotIn("pw", str(non_str_err.exception))
        self.assertNotIn("list-qs", str(non_str_err.exception))
        self.assertNotIn("list-frag", str(non_str_err.exception))

        with patch.object(
            mcp_client,
            "streamablehttp_client",
            side_effect=RuntimeError(
                "Client error '401 Unauthorized' for url "
                "'https://example.com/mcp?token=inner-query-val#inner-frag'"
            ),
        ):
            with self.assertRaises(McpToolsError) as http_err:
                fetch_tools_http(
                    "https://example.com/mcp?token=secret-query-val#outer-frag"
                )
        msg = str(http_err.exception)
        self.assertNotIn("secret-query-val", msg)
        self.assertNotIn("outer-frag", msg)
        self.assertNotIn("inner-query-val", msg)
        self.assertNotIn("inner-frag", msg)
        self.assertIn("401 Unauthorized", msg)
        self.assertIn("https://example.com/mcp", msg)

    def test_unrestricted_happy_path_http_localhost_and_stdio(self):
        tool = MagicMock()
        tool.name = "ping"
        list_resp = MagicMock(tools=[tool])

        session = AsyncMock()
        session.initialize = AsyncMock()
        session.list_tools = AsyncMock(return_value=list_resp)
        session_cm = MagicMock()
        session_cm.__aenter__ = AsyncMock(return_value=session)
        session_cm.__aexit__ = AsyncMock(return_value=False)

        http_cm = MagicMock()
        http_cm.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock(), None))
        http_cm.__aexit__ = AsyncMock(return_value=False)

        stdio_cm = MagicMock()
        stdio_cm.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
        stdio_cm.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(
                mcp_client, "streamablehttp_client", return_value=http_cm
            ) as mock_http,
            patch.object(
                mcp_client, "stdio_client", return_value=stdio_cm
            ) as mock_stdio,
            patch.object(mcp_client, "ClientSession", return_value=session_cm),
        ):
            http_tools = fetch_tools_http("http://localhost:8080/mcp")
            stdio_tools = fetch_tools_stdio("echo", args=["ok"])

        self.assertEqual(http_tools, [tool])
        self.assertEqual(stdio_tools, [tool])
        mock_http.assert_called_once()
        mock_stdio.assert_called_once()


if __name__ == "__main__":
    unittest.main()
