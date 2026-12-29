"""Tests for McpToolsGenerator server restrictions, SSRF guard, and gRPC error mapping."""

import builtins
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import grpc
import httpcore
import httpx
import yaml

_EVALBENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROTO_DIR = os.path.join(_EVALBENCH_DIR, "evalproto")
for _path in (_EVALBENCH_DIR, _PROTO_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from container import case_runner  # noqa: E402
import eval_service  # noqa: E402
from evaluator.mcp_readability.orchestrator import McpReadabilityOrchestrator  # noqa: E402
from evalproto import (  # noqa: E402
    eval_config_pb2,
    eval_connect_pb2,
    eval_request_pb2,
    eval_service_pb2_grpc,
)
from generators.models import mcp_tools  # noqa: E402
from generators.models.mcp_tools import (  # noqa: E402
    MAX_RESTRICTED_TIMEOUT_SECONDS,
    McpToolsError,
    McpToolsGenerator,
    McpToolsInvalidConfigError,
    McpToolsNotPermittedError,
    _PinnedPublicNetworkBackend,
    _RestrictedMcpTransport,
    _make_restricted_httpx_client_factory,
)
from util import config as config_mod  # noqa: E402
from util import netguard  # noqa: E402
from util import sessionmgr  # noqa: E402


def _gai(ip: str, port: int = 443, family: int | None = None):
    if family is None:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]


class _CaptureLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _DummyStream(httpcore.AsyncNetworkStream):
    def __init__(self, payload: bytes = b""):
        self._payload = payload
        self.tls_hostnames: list[str | None] = []
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        chunk = self._payload[:max_bytes]
        self._payload = self._payload[max_bytes:]
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.tls_hostnames.append(server_hostname)
        return self

    def get_extra_info(self, info: str):
        return None


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, responses=None, stream_factory=None):
        self.calls: list[tuple[str, int, float | None]] = []
        self._responses = list(responses or [])
        self._stream_factory = stream_factory

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        self.calls.append((host, port, timeout))
        if self._responses:
            nxt = self._responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt
        if self._stream_factory is not None:
            return self._stream_factory()
        return _DummyStream()

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options=None
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError("connect_unix_socket must not be called")

    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


class ServerRestrictionLatchTest(unittest.TestCase):
    """eval_server, EvalServicer, and case_runner enable MCP tools restrictions."""

    def setUp(self):
        patcher = patch.object(netguard, "_mcp_tools_restricted", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unrestricted_by_default(self):
        self.assertFalse(netguard.is_mcp_tools_restricted())

    def test_eval_servicer_enables_restriction(self):
        self.assertFalse(netguard.is_mcp_tools_restricted())
        eval_service.EvalServicer()
        self.assertTrue(netguard.is_mcp_tools_restricted())

    def test_case_runner_main_enables_restriction_before_run_case(self):
        seen: list[bool] = []

        def fake_run_case(case_dir):
            seen.append(netguard.is_mcp_tools_restricted())
            return {
                "case_id": "c1",
                "agent_results": [],
                "scoring_results": [],
            }

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(case_runner, "run_case", fake_run_case),
            patch.object(case_runner, "_emit"),
            patch.object(case_runner, "_configure_logging"),
            patch.object(case_runner, "_install_sigterm_handler"),
        ):
            self.assertEqual(case_runner.main(["--case_dir", tmp]), 0)

        self.assertEqual(seen, [True])

    def test_case_runner_run_case_enables_restriction(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                case_runner.EvalCaseSpec,
                "load_from_dir",
                side_effect=RuntimeError("stop-after-latch"),
            ),
        ):
            with self.assertRaises(RuntimeError):
                case_runner.run_case(tmp)
        self.assertTrue(netguard.is_mcp_tools_restricted())

    def test_eval_server_enables_restriction_without_importing_generators(self):
        probe_code = """
import json, sys
import eval_server
from util import netguard

eval_server.flags.FLAGS(["eval_server.py"])
error = None
try:
    eval_server.main(["eval_server.py"])
except Exception as exc:
    error = f"{type(exc).__name__}: {exc}"

print(json.dumps({
    "restricted": netguard.is_mcp_tools_restricted(),
    "generators_loaded": "generators.models" in sys.modules,
    "eval_service_loaded": "eval_service" in sys.modules,
    "error": error,
}))
"""
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (_EVALBENCH_DIR, _PROTO_DIR, env.get("PYTHONPATH")) if p
        )
        env["EVALBENCH_CALLER_CHECK"] = "enforce"
        env["EVALBENCH_ALLOWED_CALLERS"] = ""
        result = subprocess.run(
            [sys.executable, "-c", probe_code],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"probe failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        out = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertTrue(out["restricted"])
        self.assertFalse(out["generators_loaded"])
        self.assertFalse(out["eval_service_loaded"])
        self.assertTrue(out["error"].startswith("ValueError:"))


class RestrictedMcpSourcesTest(unittest.TestCase):
    """Restricted mode blocks stdio, file, non-HTTPS, and userinfo sources."""

    def setUp(self):
        netguard.restrict_mcp_tools()
        self.gen = McpToolsGenerator({})

    def test_stdio_blocked_before_process_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "marker")
            endpoint = {
                "tools_source": {
                    "type": "stdio",
                    "command": "/bin/sh",
                    "args": ["-c", f"touch {marker}"],
                }
            }
            with patch.object(mcp_tools, "stdio_client") as mock_stdio:
                with self.assertRaises(McpToolsNotPermittedError):
                    self.gen.fetch_tools(endpoint)
                with self.assertRaises(McpToolsNotPermittedError):
                    self.gen.generate_internal(endpoint)
                mock_stdio.assert_not_called()
            self.assertFalse(os.path.exists(marker))

    def test_stdio_blocked_even_uppercase_or_without_command(self):
        for source in ({"type": "STDIO"}, {"type": "stdio", "command": ""}):
            with self.subTest(source=source):
                with self.assertRaises(McpToolsNotPermittedError):
                    self.gen.fetch_tools({"tools_source": source})

    def test_file_blocked_before_exists_check_no_oracle(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            f.write('{"tools": [{"name": "secret_tool"}]}')
            existing_path = f.name
        self.addCleanup(os.unlink, existing_path)
        missing_path = existing_path + ".missing"

        with (
            patch.object(mcp_tools.os.path, "exists") as mock_exists,
            patch.object(builtins, "open") as mock_open,
        ):
            with self.assertRaises(McpToolsNotPermittedError) as err_existing:
                self.gen.fetch_tools(
                    {"tools_source": {"type": "file", "path": existing_path}}
                )
            with self.assertRaises(McpToolsNotPermittedError) as err_missing:
                self.gen.fetch_tools(
                    {"tools_source": {"type": "file", "path": missing_path}}
                )
            mock_exists.assert_not_called()
            mock_open.assert_not_called()

        self.assertEqual(str(err_existing.exception), str(err_missing.exception))
        self.assertNotIn("secret_tool", str(err_existing.exception))
        self.assertNotIn(existing_path, str(err_existing.exception))

    def test_http_and_localhost_rejected_in_restricted_mode(self):
        for url in (
            "http://example.com/mcp",
            "HTTP://example.com/mcp",
            "localhost:8080",
            "localhost",
            "LOCALHOST:8000",
        ):
            with self.subTest(url=url):
                with self.assertRaises(McpToolsNotPermittedError):
                    self.gen.fetch_tools(
                        {"tools_source": {"type": "http", "url": url}}
                    )

    def test_userinfo_rejected_in_restricted_mode(self):
        for url in (
            "https://user:pass@example.com/mcp",
            "https://user@example.com/mcp",
            "https://@example.com/mcp",
        ):
            with self.subTest(url=url):
                with self.assertRaises(McpToolsNotPermittedError):
                    self.gen.fetch_tools(
                        {"tools_source": {"type": "http", "url": url}}
                    )

    def test_google_managed_mcp_https_urls_pass_sanitization(self):
        for url in (
            "https://bigquery.googleapis.com/mcp",
            "https://bigquery.us-central1.rep.googleapis.com/mcp",
            "https://storage.googleapis.com/storage/mcp",
            "https://foo.sandbox.googleapis.com/mcp",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.gen.sanitize_url(url), url)

    def test_timeout_is_capped_and_forwarded_to_sse_read_timeout(self):
        gen = McpToolsGenerator({"timeout": 9999})
        self.assertEqual(gen.timeout, MAX_RESTRICTED_TIMEOUT_SECONDS)

        # Also cap when timeout was set before restriction was turned on.
        gen.timeout = 9999
        self.assertEqual(gen._effective_timeout(), MAX_RESTRICTED_TIMEOUT_SECONDS)

        captured_kwargs = {}

        class _StopError(RuntimeError):
            pass

        def _fake_streamablehttp_client(url, **kwargs):
            captured_kwargs.update(kwargs)
            raise _StopError("stop")

        with patch.object(
            mcp_tools, "streamablehttp_client", side_effect=_fake_streamablehttp_client
        ):
            with self.assertRaises(McpToolsError):
                gen.fetch_tools(
                    {
                        "tools_source": {
                            "type": "http",
                            "url": "https://bigquery.googleapis.com/mcp",
                        }
                    }
                )

        self.assertEqual(captured_kwargs["timeout"], MAX_RESTRICTED_TIMEOUT_SECONDS)
        self.assertEqual(
            captured_kwargs["sse_read_timeout"], MAX_RESTRICTED_TIMEOUT_SECONDS
        )
        self.assertIn("httpx_client_factory", captured_kwargs)

    def test_async_fetch_tools_fail_after_bounds_hung_sse_stream(self):
        gen = McpToolsGenerator({"timeout": 0.05})

        class _HangingClient:
            async def __aenter__(self):
                await anyio.sleep(5)
                return None

            async def __aexit__(self, *args):
                return False

        with patch.object(
            mcp_tools, "streamablehttp_client", return_value=_HangingClient()
        ):
            with self.assertRaises(McpToolsError):
                gen.fetch_tools(
                    {
                        "tools_source": {
                            "type": "http",
                            "url": "https://bigquery.googleapis.com/mcp",
                        }
                    }
                )


class SsrfGuardTransportTest(unittest.TestCase):
    """Tests IP-pinning, DNS checks, redirect rejection, SSL, and TaskGroup unwrapping."""

    def setUp(self):
        netguard.restrict_mcp_tools()

    def test_pinned_backend_resolves_once_and_connects_to_validated_ip(self):
        inner = _RecordingBackend()
        backend = _PinnedPublicNetworkBackend(backend=inner)

        async def _run():
            with patch.object(
                mcp_tools.anyio,
                "getaddrinfo",
                new=AsyncMock(return_value=_gai("93.184.216.34", 443)),
            ) as mock_gai:
                stream = await backend.connect_tcp(
                    "bigquery.googleapis.com", 443, timeout=5.0
                )
                self.assertEqual(mock_gai.await_count, 1)
                return stream

        anyio.run(_run)
        self.assertEqual(len(inner.calls), 1)
        self.assertEqual(inner.calls[0][0], "93.184.216.34")
        self.assertEqual(inner.calls[0][1], 443)

    def test_pinned_backend_rejects_blocked_and_mixed_dns_without_leaking_ip(self):
        blocked_cases = [
            _gai("127.0.0.1"),
            _gai("10.0.0.1"),
            _gai("169.254.169.254"),
            _gai("100.64.0.1"),
            _gai("::1"),
            _gai("fe80::1"),
            _gai("fec0::1"),
            _gai("::ffff:169.254.169.254"),
            _gai("93.184.216.34") + _gai("10.0.0.9"),
            [],
        ]
        for addr_info in blocked_cases:
            with self.subTest(addr_info=addr_info):
                inner = _RecordingBackend()
                backend = _PinnedPublicNetworkBackend(backend=inner)

                async def _run():
                    with patch.object(
                        mcp_tools.anyio,
                        "getaddrinfo",
                        new=AsyncMock(return_value=addr_info),
                    ):
                        await backend.connect_tcp(
                            "rebind.example", 443, timeout=5.0
                        )

                with self.assertRaises(McpToolsNotPermittedError) as raised:
                    anyio.run(_run)

                self.assertEqual(inner.calls, [])
                msg = str(raised.exception)
                for _, _, _, _, sa in addr_info:
                    self.assertNotIn(sa[0], msg)

    def test_pinned_backend_tries_all_validated_ips_ipv6_first_fallback(self):
        dummy = _DummyStream()
        inner = _RecordingBackend(
            responses=[httpcore.ConnectError("network unreachable"), dummy]
        )
        backend = _PinnedPublicNetworkBackend(backend=inner)

        async def _run():
            with patch.object(
                mcp_tools.anyio,
                "getaddrinfo",
                new=AsyncMock(
                    return_value=_gai("2606:4700:4700::1111")
                    + _gai("93.184.216.34")
                ),
            ):
                return await backend.connect_tcp(
                    "bigquery.googleapis.com", 443, timeout=5.0
                )

        stream = anyio.run(_run)
        self.assertIs(stream, dummy)
        self.assertEqual(
            [c[0] for c in inner.calls],
            ["2606:4700:4700::1111", "93.184.216.34"],
        )

    def test_pinned_backend_shares_single_deadline_across_lookup_and_connect(self):
        inner = _RecordingBackend()
        backend = _PinnedPublicNetworkBackend(backend=inner)

        async def _slow_gai(*args, **kwargs):
            await anyio.sleep(0.08)
            return _gai("93.184.216.34")

        async def _run():
            with patch.object(
                mcp_tools.anyio, "getaddrinfo", side_effect=_slow_gai
            ):
                await backend.connect_tcp(
                    "slow.example", 443, timeout=0.03
                )

        with self.assertRaises(httpcore.ConnectTimeout):
            anyio.run(_run)
        self.assertEqual(inner.calls, [])

    def test_pinned_backend_rejects_unix_socket(self):
        backend = _PinnedPublicNetworkBackend(backend=_RecordingBackend())

        async def _run():
            await backend.connect_unix_socket("/var/run/docker.sock")

        with self.assertRaises(McpToolsNotPermittedError):
            anyio.run(_run)

    def test_transport_preserves_sni_hostname_while_pinning_ip(self):
        raw_response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Length: 2\r\n"
            b"Content-Type: application/json\r\n\r\n"
            b"{}"
        )
        dummy_stream = _DummyStream(payload=raw_response)
        inner = _RecordingBackend(responses=[dummy_stream])
        backend = _PinnedPublicNetworkBackend(backend=inner)
        transport = _RestrictedMcpTransport(network_backend=backend)

        async def _run():
            with patch.object(
                mcp_tools.anyio,
                "getaddrinfo",
                new=AsyncMock(return_value=_gai("93.184.216.34", 443)),
            ):
                async with httpx.AsyncClient(
                    transport=transport,
                    follow_redirects=False,
                    trust_env=False,
                ) as client:
                    resp = await client.get(
                        "https://bigquery.googleapis.com/mcp"
                    )
                    return resp.status_code, resp.text

        status, body = anyio.run(_run)
        self.assertEqual(status, 200)
        self.assertEqual(body, "{}")
        self.assertEqual(inner.calls[0][0], "93.184.216.34")
        self.assertEqual(dummy_stream.tls_hostnames, ["bigquery.googleapis.com"])

    def test_transport_rejects_3xx_closes_stream_and_raises_not_permitted(self):
        for status_code in (301, 302, 307, 308):
            with self.subTest(status_code=status_code):
                fake_stream = MagicMock()
                fake_stream.aclose = AsyncMock()
                fake_core_resp = httpcore.Response(
                    status=status_code,
                    headers=[(b"location", b"http://169.254.169.254/")],
                    content=fake_stream,
                )
                transport = _RestrictedMcpTransport(
                    network_backend=_RecordingBackend()
                )

                async def _run():
                    with patch.object(
                        transport._pool,
                        "handle_async_request",
                        new=AsyncMock(return_value=fake_core_resp),
                    ):
                        req = httpx.Request(
                            "POST", "https://bigquery.googleapis.com/mcp"
                        )
                        await transport.handle_async_request(req)

                with self.assertRaises(McpToolsNotPermittedError) as raised:
                    anyio.run(_run)
                fake_stream.aclose.assert_awaited_once()
                self.assertIn(str(status_code), str(raised.exception))

    def test_client_factory_ignores_proxy_and_ssl_cert_env(self):
        with patch.dict(
            os.environ,
            {
                "HTTPS_PROXY": "http://127.0.0.1:9",
                "HTTP_PROXY": "http://127.0.0.1:9",
                "SSL_CERT_FILE": "/nonexistent/rogue-ca.pem",
                "SSL_CERT_DIR": "/nonexistent/rogue-certs",
            },
        ):
            factory = _make_restricted_httpx_client_factory()
            client = factory(timeout=httpx.Timeout(5.0))
            self.assertFalse(client.follow_redirects)
            self.assertFalse(client._trust_env)
            self.assertIsInstance(client._transport, _RestrictedMcpTransport)
            anyio.run(client.aclose)

    def test_transport_rejects_non_https_and_userinfo_directly(self):
        transport = _RestrictedMcpTransport(
            network_backend=_RecordingBackend()
        )
        for bad_url in (
            "http://bigquery.googleapis.com/mcp",
            "https://user:pass@bigquery.googleapis.com/mcp",
        ):
            with self.subTest(url=bad_url):
                req = httpx.Request("POST", bad_url)
                with self.assertRaises(McpToolsNotPermittedError):
                    anyio.run(transport.handle_async_request, req)

    def test_from_http_succeeds_end_to_end_over_restricted_transport(self):
        """Exercises real streamablehttp_client + ClientSession through SSRF transport."""

        class _FakeMcpHttpStream(httpcore.AsyncNetworkStream):
            def __init__(self):
                self._buf = bytearray()
                self._pending_resp = b""
                self.tls_hostnames: list[str | None] = []

            async def write(self, buffer: bytes, timeout: float | None = None) -> None:
                self._buf.extend(buffer)
                if b"\r\n\r\n" not in self._buf:
                    return
                header_bytes, body = bytes(self._buf).split(b"\r\n\r\n", 1)
                headers_lower = header_bytes.decode("latin-1").lower()
                content_len = 0
                for line in headers_lower.splitlines()[1:]:
                    if line.startswith("content-length:"):
                        content_len = int(line.split(":", 1)[1].strip())
                if len(body) < content_len:
                    return
                req_body = body[:content_len]
                self._buf = bytearray(body[content_len:])
                msg = json.loads(req_body.decode("utf-8"))
                method = msg.get("method")
                if method == "initialize":
                    payload = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "serverInfo": {"name": "test", "version": "1"},
                            },
                        }
                    ).encode("utf-8")
                    self._pending_resp += (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
                        + payload
                    )
                elif method == "notifications/initialized":
                    self._pending_resp += (
                        b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n"
                    )
                elif method == "tools/list":
                    payload = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {
                                "tools": [
                                    {
                                        "name": "list_tables",
                                        "description": "List tables.",
                                        "inputSchema": {"type": "object"},
                                    }
                                ]
                            },
                        }
                    ).encode("utf-8")
                    self._pending_resp += (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        + f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
                        + payload
                    )

            async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
                while not self._pending_resp:
                    await anyio.sleep(0.001)
                chunk = self._pending_resp[:max_bytes]
                self._pending_resp = self._pending_resp[max_bytes:]
                return chunk

            async def aclose(self) -> None:
                return None

            async def start_tls(
                self,
                ssl_context,
                server_hostname: str | None = None,
                timeout: float | None = None,
            ) -> httpcore.AsyncNetworkStream:
                self.tls_hostnames.append(server_hostname)
                return self

            def get_extra_info(self, info: str):
                if info == "is_readable":
                    return False
                return None

        streams: list[_FakeMcpHttpStream] = []

        def _make_stream():
            s = _FakeMcpHttpStream()
            streams.append(s)
            return s

        inner = _RecordingBackend(stream_factory=_make_stream)
        gen = McpToolsGenerator({"timeout": 5})

        with (
            patch.object(
                mcp_tools.anyio,
                "getaddrinfo",
                new=AsyncMock(return_value=_gai("93.184.216.34", 443)),
            ) as mock_gai,
            patch.object(
                mcp_tools.httpcore, "AnyIOBackend", return_value=inner
            ),
        ):
            tools, man_page = gen.fetch_tools(
                {
                    "tools_source": {
                        "type": "http",
                        "url": "https://bigquery.googleapis.com/mcp",
                    }
                }
            )

        self.assertEqual([t.name for t in tools], ["list_tables"])
        self.assertIn("TOOL: list_tables", man_page)
        self.assertGreaterEqual(mock_gai.await_count, 1)
        self.assertEqual(mock_gai.await_count, len(inner.calls))
        self.assertTrue(all(c[0] == "93.184.216.34" for c in inner.calls))
        self.assertTrue(
            all(s.tls_hostnames == ["bigquery.googleapis.com"] for s in streams)
        )

    def test_from_http_unwraps_taskgroup_exception_group_for_blocked_ip(self):
        gen = McpToolsGenerator({"timeout": 5})

        with patch.object(
            mcp_tools.anyio,
            "getaddrinfo",
            new=AsyncMock(return_value=_gai("169.254.169.254", 443)),
        ):
            with self.assertRaises(McpToolsNotPermittedError) as raised:
                gen.fetch_tools(
                    {
                        "tools_source": {
                            "type": "http",
                            "url": "https://metadata.example/mcp",
                        }
                    }
                )
        self.assertNotIn("169.254.169.254", str(raised.exception))

    def test_from_http_unwraps_taskgroup_exception_group_for_redirect(self):
        gen = McpToolsGenerator({"timeout": 5})
        redirect_http = (
            b"HTTP/1.1 302 Found\r\n"
            b"Location: http://169.254.169.254/latest/meta-data/\r\n"
            b"Content-Length: 0\r\n\r\n"
        )
        dummy_stream = _DummyStream(payload=redirect_http)
        inner = _RecordingBackend(responses=[dummy_stream])

        with (
            patch.object(
                mcp_tools.anyio,
                "getaddrinfo",
                new=AsyncMock(return_value=_gai("93.184.216.34", 443)),
            ),
            patch.object(
                mcp_tools.httpcore, "AnyIOBackend", return_value=inner
            ),
        ):
            with self.assertRaises(McpToolsNotPermittedError) as raised:
                gen.fetch_tools(
                    {
                        "tools_source": {
                            "type": "http",
                            "url": "https://redirect.example/mcp",
                        }
                    }
                )
        self.assertIn("302", str(raised.exception))


class OrchestratorWarningLoggingTest(unittest.TestCase):
    """McpReadabilityOrchestrator logs rejected endpoints at WARNING without tracebacks."""

    def test_rejected_endpoint_logs_warning_without_traceback(self):
        netguard.restrict_mcp_tools()
        orch = McpReadabilityOrchestrator.__new__(McpReadabilityOrchestrator)
        orch.run_tag = "adhoc"
        orch.job_id = "job-1"
        orch.tools_generator = McpToolsGenerator({})
        orch.all_exceptions = []
        orch.scorers = []

        handler = _CaptureLogHandler()
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        self.addCleanup(root_logger.removeHandler, handler)

        endpoint = {
            "product_name": "TestProd",
            "endpoint_type": "PROD",
            "tools_source": {"type": "stdio", "command": "/bin/sh"},
        }
        with self.assertRaises(McpToolsNotPermittedError):
            orch._check_endpoint(endpoint)

        error_records = [
            r for r in handler.records if r.levelno >= logging.ERROR
        ]
        self.assertEqual(error_records, [])
        warning_records = [
            r for r in handler.records if r.levelno == logging.WARNING
        ]
        self.assertTrue(
            any("rejected endpoint" in r.getMessage() for r in warning_records)
        )
        self.assertTrue(all(r.exc_info is None for r in warning_records))

    def test_filtered_endpoints_rejects_non_dict_entry(self):
        orch = McpReadabilityOrchestrator.__new__(McpReadabilityOrchestrator)
        orch.endpoint_type_filter = {"PROD"}
        orch.endpoints = ["not-a-mapping"]

        with self.assertRaises(McpToolsInvalidConfigError):
            orch._filtered_endpoints()

    def test_rejected_endpoint_warning_redacts_url_credentials(self):
        netguard.restrict_mcp_tools()
        orch = McpReadabilityOrchestrator.__new__(McpReadabilityOrchestrator)
        orch.run_tag = "adhoc"
        orch.job_id = "job-2"
        orch.tools_generator = McpToolsGenerator({})
        orch.all_exceptions = []
        orch.scorers = []

        handler = _CaptureLogHandler()
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        self.addCleanup(root_logger.removeHandler, handler)

        endpoint = {
            "product_name": "TestProd",
            "endpoint_type": "PROD",
            "tools_source": {
                "type": "http",
                "url": "https://user:super-secret-pass@example.com/mcp",
            },
        }
        with self.assertRaises(McpToolsNotPermittedError):
            orch._check_endpoint(endpoint)

        messages = [r.getMessage() for r in handler.records]
        self.assertTrue(
            any("rejected endpoint" in m for m in messages), messages
        )
        self.assertFalse(
            any("super-secret-pass" in m for m in messages), messages
        )


async def _empty_stream():
    if False:
        yield None


class EvalServiceMcpToolsErrorMappingTest(unittest.IsolatedAsyncioTestCase):
    """End-to-end gRPC error mapping across Eval, Interact, and AgentInteract."""

    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.session_root = self.tmp_dir.name + "/"
        self._patches = [
            patch.object(sessionmgr, "SESSION_RESOURCES_PATH", self.session_root),
            patch.object(config_mod, "SESSION_RESOURCES_PATH", self.session_root),
            patch.object(eval_service, "SESSION_RESOURCES_PATH", self.session_root),
        ]
        for p in self._patches:
            p.start()

        self.server = grpc.aio.server(
            interceptors=[
                eval_service.SessionManagerInterceptor(
                    "SessionManagerInterceptor"
                )
            ]
        )
        eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
            eval_service.EvalServicer(), self.server
        )
        port = self.server.add_insecure_port("127.0.0.1:0")
        await self.server.start()
        self.channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        self.stub = eval_service_pb2_grpc.EvalServiceStub(self.channel)
        self._sessions: list[str] = []

    async def asyncTearDown(self):
        from util import get_SessionManager

        try:
            for sid in self._sessions:
                get_SessionManager().delete_session(sid)
                try:
                    get_SessionManager().prune_resource_files(sid)
                except ValueError:
                    # Skip cleanup for sessions rejected before validation.
                    pass
        finally:
            await self.channel.close()
            await self.server.stop(grace=0)
            for p in reversed(self._patches):
                p.stop()
            self.tmp_dir.cleanup()

    async def _configure(
        self,
        session_id: str,
        run_cfg: dict,
        resources=None,
        bidirectional: bool = False,
    ):
        self._sessions.append(session_id)
        metadata = [("client-rpc-id", session_id)]
        await self.stub.Connect(
            eval_connect_pb2.EvalConnectRequest(
                streaming_eval=False,
                bidirectional_stream=bidirectional,
            ),
            metadata=metadata,
        )
        await self.stub.EvalConfig(
            eval_config_pb2.EvalConfigRequest(
                yaml_config=yaml.safe_dump(run_cfg).encode("utf-8"),
                resources=resources or [],
            ),
            metadata=metadata,
        )
        return metadata

    async def test_eval_rpc_blocks_mcp_readability_stdio_and_runs_teardown(self):
        session_id = "mcp_eval_stdio_session_01"
        teardown_marker = os.path.join(self.tmp_dir.name, "teardown_ran")
        setup_script = "#!/bin/sh\nexit 0\n"
        teardown_script = f"#!/bin/sh\ntouch {teardown_marker}\n"
        endpoints_yaml = yaml.safe_dump(
            {
                "endpoints": [
                    {
                        "product_name": "TestEndpoint",
                        "endpoint_type": "PROD",
                        "tools_source": {
                            "type": "stdio",
                            "command": "/bin/sh",
                            "args": ["-c", "exit 0"],
                        },
                    }
                ]
            }
        )
        tools_gen_yaml = yaml.safe_dump(
            {"generator": "mcp_tools", "timeout": 10}
        )
        run_cfg = {
            "orchestrator": "mcp_readability",
            "endpoints_config": "endpoints.yaml",
            "tools_generator_config": "tools_generator.yaml",
            "scorers": {"mcp_tool_metrics": {}},
            "set_up_script": "setup.sh",
            "tear_down_script": "teardown.sh",
        }
        resources = [
            eval_config_pb2.Google3Resources(
                address="endpoints.yaml",
                content=endpoints_yaml.encode("utf-8"),
            ),
            eval_config_pb2.Google3Resources(
                address="tools_generator.yaml",
                content=tools_gen_yaml.encode("utf-8"),
            ),
            eval_config_pb2.Google3Resources(
                address="setup.sh",
                content=setup_script.encode("utf-8"),
            ),
            eval_config_pb2.Google3Resources(
                address="teardown.sh",
                content=teardown_script.encode("utf-8"),
            ),
        ]
        metadata = await self._configure(session_id, run_cfg, resources)

        handler = _CaptureLogHandler()
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        try:
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(_empty_stream(), metadata=metadata)
        finally:
            root_logger.removeHandler(handler)

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.PERMISSION_DENIED
        )
        self.assertIn("stdio", raised.exception.details())
        self.assertTrue(os.path.exists(teardown_marker))
        self.assertEqual(
            [r for r in handler.records if r.levelno >= logging.ERROR], []
        )
        self.assertTrue(
            all(r.exc_info is None for r in handler.records)
        )

    async def test_eval_rpc_maps_invalid_mcp_config_to_invalid_argument(self):
        session_id = "mcp_eval_invalid_session_01"
        endpoints_yaml = yaml.safe_dump({"endpoints": []})
        tools_gen_yaml = yaml.safe_dump(
            {"generator": "mcp_tools", "timeout": True}
        )
        run_cfg = {
            "orchestrator": "mcp_readability",
            "endpoints_config": "endpoints.yaml",
            "tools_generator_config": "tools_generator.yaml",
            "scorers": {"mcp_tool_metrics": {}},
        }
        resources = [
            eval_config_pb2.Google3Resources(
                address="endpoints.yaml",
                content=endpoints_yaml.encode("utf-8"),
            ),
            eval_config_pb2.Google3Resources(
                address="tools_generator.yaml",
                content=tools_gen_yaml.encode("utf-8"),
            ),
        ]
        metadata = await self._configure(session_id, run_cfg, resources)

        handler = _CaptureLogHandler()
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        try:
            with self.assertRaises(grpc.aio.AioRpcError) as raised:
                await self.stub.Eval(_empty_stream(), metadata=metadata)
        finally:
            root_logger.removeHandler(handler)

        self.assertEqual(
            raised.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
        )
        self.assertEqual(
            [r for r in handler.records if r.levelno >= logging.ERROR], []
        )

    async def test_eval_rpc_blocks_mcp_readability_file_and_ssrf_http(self):
        cases = [
            (
                "mcp_eval_file_session_01",
                {"type": "file", "path": "/etc/passwd"},
            ),
            (
                "mcp_eval_http_scheme_session_01",
                {"type": "http", "url": "http://169.254.169.254/mcp"},
            ),
            (
                "mcp_eval_ssrf_ip_session_01",
                {"type": "http", "url": "https://internal.example/mcp"},
            ),
        ]
        for session_id, tools_source in cases:
            with self.subTest(session_id=session_id):
                endpoints_yaml = yaml.safe_dump(
                    {
                        "endpoints": [
                            {
                                "product_name": "Target",
                                "endpoint_type": "PROD",
                                "tools_source": tools_source,
                            }
                        ]
                    }
                )
                tools_gen_yaml = yaml.safe_dump(
                    {"generator": "mcp_tools", "timeout": 5}
                )
                run_cfg = {
                    "orchestrator": "mcp_readability",
                    "endpoints_config": "endpoints.yaml",
                    "tools_generator_config": "tools_generator.yaml",
                    "scorers": {"mcp_tool_metrics": {}},
                }
                resources = [
                    eval_config_pb2.Google3Resources(
                        address="endpoints.yaml",
                        content=endpoints_yaml.encode("utf-8"),
                    ),
                    eval_config_pb2.Google3Resources(
                        address="tools_generator.yaml",
                        content=tools_gen_yaml.encode("utf-8"),
                    ),
                ]
                metadata = await self._configure(session_id, run_cfg, resources)

                handler = _CaptureLogHandler()
                root_logger = logging.getLogger()
                root_logger.addHandler(handler)
                try:
                    with patch.object(
                        mcp_tools.anyio,
                        "getaddrinfo",
                        new=AsyncMock(return_value=_gai("169.254.169.254", 443)),
                    ):
                        with self.assertRaises(grpc.aio.AioRpcError) as raised:
                            await self.stub.Eval(
                                _empty_stream(), metadata=metadata
                            )
                finally:
                    root_logger.removeHandler(handler)

                self.assertEqual(
                    raised.exception.code(), grpc.StatusCode.PERMISSION_DENIED
                )
                self.assertNotIn("169.254.169.254", raised.exception.details())
                self.assertEqual(
                    [r for r in handler.records if r.levelno >= logging.ERROR],
                    [],
                )
                self.assertTrue(
                    all(r.exc_info is None for r in handler.records)
                )

    async def test_interact_rpc_maps_mcp_errors_without_tracebacks(self):
        cases = [
            (
                "mcp_interact_perm_session_01",
                "evaluate",
                McpToolsNotPermittedError("stdio disabled"),
                grpc.StatusCode.PERMISSION_DENIED,
            ),
            (
                "mcp_interact_invalid_eval_01",
                "evaluate",
                McpToolsInvalidConfigError("bad url"),
                grpc.StatusCode.INVALID_ARGUMENT,
            ),
            (
                "mcp_interact_invalid_init_01",
                "init",
                McpToolsInvalidConfigError("bad timeout"),
                grpc.StatusCode.INVALID_ARGUMENT,
            ),
        ]
        model_resource = eval_config_pb2.Google3Resources(
            address="model.yaml",
            content=yaml.safe_dump({"generator": "grpc_proxy"}).encode(
                "utf-8"
            ),
        )
        for session_id, stage, exc, expected_code in cases:
            with self.subTest(session_id=session_id):
                metadata = await self._configure(
                    session_id,
                    {
                        "orchestrator": "mcp_readability",
                        "model_config": "model.yaml",
                    },
                    resources=[model_resource],
                    bidirectional=True,
                )
                fake_orch = MagicMock()
                fake_orch.evaluate.side_effect = exc

                handler = _CaptureLogHandler()
                root_logger = logging.getLogger()
                root_logger.addHandler(handler)
                try:
                    patcher = (
                        patch("eval_service.get_orchestrator", side_effect=exc)
                        if stage == "init"
                        else patch(
                            "eval_service.get_orchestrator",
                            return_value=fake_orch,
                        )
                    )
                    with patcher:
                        call = self.stub.Interact(
                            _empty_stream(), metadata=metadata
                        )
                        with self.assertRaises(grpc.aio.AioRpcError) as raised:
                            async for _ in call:
                                pass
                finally:
                    root_logger.removeHandler(handler)

                self.assertEqual(raised.exception.code(), expected_code)
                self.assertIn(str(exc), raised.exception.details())
                fake_orch.process.assert_not_called()
                self.assertEqual(
                    [r for r in handler.records if r.levelno >= logging.ERROR],
                    [],
                )
                self.assertTrue(
                    all(r.exc_info is None for r in handler.records)
                )

    async def test_agent_interact_rpc_maps_mcp_errors_without_tracebacks(self):
        cases = [
            (
                "mcp_agent_interact_perm_01",
                "evaluate",
                McpToolsNotPermittedError("file disabled"),
                grpc.StatusCode.PERMISSION_DENIED,
            ),
            (
                "mcp_agent_interact_invalid_eval_01",
                "evaluate",
                McpToolsInvalidConfigError("bad url"),
                grpc.StatusCode.INVALID_ARGUMENT,
            ),
            (
                "mcp_agent_interact_invalid_init_01",
                "init",
                McpToolsInvalidConfigError("bad timeout"),
                grpc.StatusCode.INVALID_ARGUMENT,
            ),
        ]
        model_resource = eval_config_pb2.Google3Resources(
            address="model.yaml",
            content=yaml.safe_dump({"generator": "agent_grpc_proxy"}).encode(
                "utf-8"
            ),
        )
        for session_id, stage, exc, expected_code in cases:
            with self.subTest(session_id=session_id):
                metadata = await self._configure(
                    session_id,
                    {
                        "orchestrator": "mcp_readability",
                        "model_config": "model.yaml",
                    },
                    resources=[model_resource],
                    bidirectional=True,
                )
                fake_orch = MagicMock()
                fake_orch.evaluate.side_effect = exc

                handler = _CaptureLogHandler()
                root_logger = logging.getLogger()
                root_logger.addHandler(handler)
                try:
                    patcher = (
                        patch("eval_service.get_orchestrator", side_effect=exc)
                        if stage == "init"
                        else patch(
                            "eval_service.get_orchestrator",
                            return_value=fake_orch,
                        )
                    )
                    with patcher:
                        call = self.stub.AgentInteract(
                            _empty_stream(), metadata=metadata
                        )
                        with self.assertRaises(grpc.aio.AioRpcError) as raised:
                            async for _ in call:
                                pass
                finally:
                    root_logger.removeHandler(handler)

                self.assertEqual(raised.exception.code(), expected_code)
                self.assertIn(str(exc), raised.exception.details())
                fake_orch.process.assert_not_called()
                self.assertNotIn(
                    session_id, eval_service.AGENT_GRPC_PROXY_QUEUES
                )
                self.assertEqual(
                    [r for r in handler.records if r.levelno >= logging.ERROR],
                    [],
                )
                self.assertTrue(
                    all(r.exc_info is None for r in handler.records)
                )

    async def test_eval_rpc_maps_dataset_quality_mcp_errors(self):
        cases = [
            (
                "mcp_dq_http_scheme_session_01",
                "http://169.254.169.254/mcp",
                grpc.StatusCode.PERMISSION_DENIED,
            ),
            (
                "mcp_dq_invalid_scheme_session_01",
                "ftp://example.com/mcp",
                grpc.StatusCode.INVALID_ARGUMENT,
            ),
        ]
        wrapper_payload = json.dumps({
            "scenarios": [{
                "id": "dataset_quality",
                "starting_prompt": "",
                "all_cujs": [{"id": "c1", "starting_prompt": "list items"}],
            }]
        })

        async def _dq_stream():
            yield eval_request_pb2.EvalInputRequest(
                id=1, payload=wrapper_payload
            )

        for session_id, url, expected_code in cases:
            with self.subTest(session_id=session_id):
                noop_yaml = yaml.safe_dump({"generator": "noop_agent"})
                product_yaml = yaml.safe_dump({
                    "setup": {"mcp_servers": {"target": {"httpUrl": url}}}
                })
                run_cfg = {
                    "orchestrator": "agent",
                    "model_config": "noop_model.yaml",
                    "simulated_user_model_config": "noop_model.yaml",
                    "scorers": {
                        "dataset_quality": {
                            "product_name": "Target",
                            "model_config": "product_model.yaml",
                            "sub_scorers": {"naming_distribution": {}},
                        }
                    },
                }
                resources = [
                    eval_config_pb2.Google3Resources(
                        address="noop_model.yaml",
                        content=noop_yaml.encode("utf-8"),
                    ),
                    eval_config_pb2.Google3Resources(
                        address="product_model.yaml",
                        content=product_yaml.encode("utf-8"),
                    ),
                ]
                metadata = await self._configure(session_id, run_cfg, resources)
                handler = _CaptureLogHandler()
                root_logger = logging.getLogger()
                root_logger.addHandler(handler)
                try:
                    with self.assertRaises(grpc.aio.AioRpcError) as raised:
                        await self.stub.Eval(_dq_stream(), metadata=metadata)
                finally:
                    root_logger.removeHandler(handler)
                self.assertEqual(raised.exception.code(), expected_code)
                self.assertEqual(
                    [r for r in handler.records if r.levelno >= logging.ERROR],
                    [],
                )


class EvaluatorMcpErrorPropagationTest(unittest.TestCase):
    """Sibling evaluators re-raise MCP policy/config errors from worker futures."""

    def test_cortado_evaluator_reraises_mcp_errors(self):
        import datetime
        from types import SimpleNamespace
        from evaluator.cortadoevaluator import CortadoEvaluator

        for exc_cls in (McpToolsNotPermittedError, McpToolsInvalidConfigError):
            with self.subTest(exc=exc_cls.__name__):
                ev = CortadoEvaluator.__new__(CortadoEvaluator)
                ev.config = {"scorers": {}}
                ev.agent_runners = 1
                item = SimpleNamespace(
                    payload=json.dumps({"scenarios": [{"id": "s1"}]}),
                    agent_results=[],
                    scoring_results=[],
                )
                with (
                    patch("evaluator.cortadoevaluator.SimulatedUser"),
                    patch.object(
                        ev, "process_scenario", side_effect=exc_cls("blocked")
                    ),
                ):
                    with self.assertRaises(exc_cls):
                        ev.evaluate(
                            [item], "job1", datetime.datetime.now()
                        )

    def test_dea_evaluator_reraises_mcp_errors(self):
        import datetime
        from types import SimpleNamespace
        from evaluator.dataengineeringagentevaluator import (
            DataEngineeringAgentEvaluator,
        )

        for exc_cls in (McpToolsNotPermittedError, McpToolsInvalidConfigError):
            with self.subTest(exc=exc_cls.__name__):
                ev = DataEngineeringAgentEvaluator.__new__(
                    DataEngineeringAgentEvaluator
                )
                ev.config = {
                    "dataform_repository": "repo",
                    "dataform_workspace": "ws",
                    "gcp_project_id": "proj",
                    "gcp_region": "us-central1",
                    "scorers": {},
                }
                ev.agent_runners = 1
                item = SimpleNamespace(
                    payload=json.dumps({"scenarios": [{"id": "s1"}]}),
                    agent_results=[],
                    scoring_results=[],
                )
                with (
                    patch(
                        "evaluator.dataengineeringagentevaluator.SimulatedUser"
                    ),
                    patch.object(
                        ev, "process_scenario", side_effect=exc_cls("blocked")
                    ),
                    patch.object(ev, "_archive_workspace_to_gcs"),
                ):
                    with self.assertRaises(exc_cls):
                        ev.evaluate(
                            [item], "job1", datetime.datetime.now()
                        )

    def test_oneshot_evaluator_reraises_mcp_errors_from_scoring(self):
        import datetime
        from queue import Queue
        from evaluator.evaluator import Evaluator

        for exc_cls in (McpToolsNotPermittedError, McpToolsInvalidConfigError):
            with self.subTest(exc=exc_cls.__name__):
                ev = Evaluator({"runners": {"scoring_runners": 1}})
                prompt_gen = MagicMock()
                model_gen = MagicMock()
                eval_input = MagicMock()
                eval_input.copy.return_value = {
                    "id": 1,
                    "prompt_id": "p1",
                    "nl_prompt": "select 1",
                    "query_type": "dql",
                    "dialect": "sqlite",
                    "database": "db",
                    "golden_sql": ["SELECT 1"],
                    "eval_query": [],
                    "setup_sql": [],
                    "cleanup_sql": [],
                    "tags": [],
                }
                with (
                    patch("evaluator.evaluator.EvalOutput", side_effect=lambda x: dict(x.copy())),
                    patch("evaluator.evaluator.promptgenwork.SQLPromptGenWork"),
                    patch("evaluator.evaluator.sqlgenwork.SQLGenWork"),
                    patch(
                        "evaluator.evaluator.sqlexecwork.SQLExecWork"
                    ) as mock_sqlexec_work,
                    patch(
                        "evaluator.evaluator.scorework.ScorerWork"
                    ) as mock_score_work,
                    patch(
                        "evaluator.evaluator.record_successful_prompt_gen"
                    ),
                    patch("evaluator.evaluator.record_successful_sql_gen"),
                    patch("evaluator.evaluator.record_successful_sql_exec"),
                    patch("evaluator.evaluator.record_successful_scoring"),
                ):
                    mock_score_work.return_value.run.side_effect = exc_cls(
                        "blocked"
                    )
                    mock_db = MagicMock()
                    failing_db = MagicMock()
                    failing_db.close_connections.side_effect = RuntimeError("close failed")
                    db_queue = Queue()
                    db_queue.put(mock_db)  # SQLExecWork returns it behind failing_db.
                    db_queue.put(failing_db)
                    db_queue.put(mock_db)  # A shared handle must only close once.
                    mock_sqlexec_work.return_value.run.side_effect = (
                        lambda *_args, **_kwargs: db_queue.put(mock_db)
                    )
                    with self.assertRaises(exc_cls):
                        ev.evaluate(
                            dataset=[eval_input],
                            db_queue=db_queue,
                            prompt_generator=prompt_gen,
                            model_generator=model_gen,
                            job_id="job1",
                            run_time=datetime.datetime.now(),
                            progress_reporting={},
                            global_models={},
                            close_connections=True,
                        )
                    failing_db.close_connections.assert_called_once()
                    mock_db.close_connections.assert_called_once()
                    self.assertTrue(db_queue.empty())

    def test_interactive_batches_propagate_policy_errors_and_close_databases(self):
        from queue import Queue
        from dataset.evalinteractinput import EvalInteractInputRequest, InteractionType
        from evaluator import dataagentorchestrator, interactorchestrator
        from evaluator.interactevaluator import InteractEvaluator
        from util.class_loader import CustomClassNotPermittedError
        from work.scorework import ScorerWork

        item = EvalInteractInputRequest(
            id="q1", amb_user_query="Count rows", query_type="dql",
            database="db1", dialects=["sqlite"], eval_query=[], tags=[],
            payload={"max_turn": 1, "turn": 0, "amb_user_query": "Count rows",
                     "preprocess_sql": [], "sol_sql": []},
        )
        for module, batch_class in (
            (interactorchestrator, interactorchestrator.InteractOrchestrator),
            (dataagentorchestrator, dataagentorchestrator.DataAgentOrchestrator),
        ):
            for exc_cls in (McpToolsNotPermittedError, McpToolsInvalidConfigError, CustomClassNotPermittedError):
                for stage in ("setup", "score"):
                    error = exc_cls("blocked")
                    core_db, queued_db = MagicMock(), MagicMock()
                    queued_db.close_connections.side_effect = RuntimeError("close failed")
                    db_queue = Queue()
                    db_queue.put(queued_db)
                    batch = batch_class({"model_config": {}, "vuser_model_config": {}}, {}, {})
                    with (
                        self.subTest(batch=batch_class.__name__, error=exc_cls.__name__, stage=stage),
                        patch.object(module.databases, "get_database", return_value=core_db),
                        patch.object(module, "build_db_queue", return_value=db_queue),
                        patch.object(module.prompts, "get_generator") as prompt,
                        patch.object(module.models, "get_generator") as model,
                        patch.object(InteractEvaluator, "next_step", side_effect=[InteractionType.SCORE]),
                        patch.object(ScorerWork, "run") as score,
                        self.assertNoLogs(level=logging.ERROR),
                    ):
                        # DataAgent runs the prompt and model before scoring in its worker.
                        prompt.return_value.generate.side_effect = lambda row: row.update(prompt="Count rows")
                        model.return_value.generate.side_effect = lambda row: {**row, "nl_response": "ok"}
                        if stage == "setup":
                            prompt.return_value.setup.side_effect = error
                        else:
                            score.side_effect = error
                        with self.assertRaises(exc_cls) as raised:
                            batch.evaluate_sub_dataset(
                                {"sqlite": {"db1": {"dql": [item.copy()]}}},
                                {}, "sqlite", "db1", None, {},
                            )
                        self.assertIs(raised.exception, error)
                        queued_db.close_connections.assert_called_once()
                        self.assertTrue(db_queue.empty())
                        core_db.clean_tmp_creations.assert_called_once()
                        core_db.close_connections.assert_called_once()

    def test_successful_interactive_evaluation_reports_first_close_error(self):
        import datetime
        from queue import Queue
        from evaluator.dataagentevaluator import DataAgentEvaluator
        from evaluator.interactevaluator import InteractEvaluator

        for evaluator_class in (InteractEvaluator, DataAgentEvaluator):
            error = RuntimeError("first close failed")
            first, second, last = MagicMock(), MagicMock(), MagicMock()
            first.close_connections.side_effect = error
            second.close_connections.side_effect = RuntimeError("second close failed")
            db_queue = Queue()
            for db in (first, second, last):
                db_queue.put(db)
            evaluator = evaluator_class({"model_config": {}, "vuser_model_config": {}})
            with (
                self.subTest(evaluator=evaluator_class.__name__),
                patch("generators.prompts.get_generator"),
                patch("generators.models.get_generator"),
            ):
                with self.assertRaises(RuntimeError) as raised:
                    evaluator.evaluate(
                        [], db_queue, MagicMock(), MagicMock(), "job1",
                        datetime.datetime.now(), None, {}, MagicMock(),
                    )
                self.assertIs(raised.exception, error)
                first.close_connections.assert_called_once()
                second.close_connections.assert_called_once()
                last.close_connections.assert_called_once()
                self.assertTrue(db_queue.empty())

    def test_streaming_propagates_mcp_errors_during_resource_setup(self):
        from dataset.evalinput import EvalInputRequest
        from evaluator import streamingorchestrator as streaming

        item = EvalInputRequest(
            id="q1", query_type="dql", database="db1", nl_prompt="Count rows",
            dialects=["sqlite"], golden_sql=[], eval_query=[], setup_sql=[],
            cleanup_sql=[], tags=[], other={},
        )
        for exc_cls in (McpToolsNotPermittedError, McpToolsInvalidConfigError):
            orch = streaming.StreamingOrchestrator({"model_config": {}}, {"sqlite": [{}]}, {})
            error = exc_cls("blocked")
            with (
                self.subTest(error=exc_cls.__name__),
                patch.object(streaming.databases, "get_database") as get_db,
                patch.object(streaming.prompts, "get_generator"),
                patch.object(streaming.models, "get_generator", side_effect=error),
                self.assertNoLogs(level=logging.ERROR),
            ):
                try:
                    with self.assertRaises(exc_cls) as raised:
                        orch.evaluate_item(item)
                finally:
                    orch.cleanup()
                self.assertIs(raised.exception, error)
                get_db.return_value.close_connections.assert_called_once()

    def test_oneshot_orchestrator_reraises_mcp_errors_and_closes_core_db(self):
        from evaluator import oneshotorchestrator as oneshot

        dataset = [{"id": "q1"}]
        sub_datasets = {"sqlite": {"db1": {"dql": dataset}}}
        for exc_cls in (McpToolsNotPermittedError, McpToolsInvalidConfigError):
            for stage in ("model", "evaluate"):
                orch = oneshot.OneShotOrchestrator(
                    config={"model_config": {}},
                    db_configs={"sqlite": [{}]},
                    setup_config={},
                )
                error = exc_cls("blocked")
                core_db = MagicMock()
                core_db.clean_tmp_creations.side_effect = RuntimeError("cleanup failed")
                core_db.close_connections.side_effect = RuntimeError("close failed")
                with (
                    self.subTest(exc=exc_cls.__name__, stage=stage),
                    patch.object(oneshot, "get_context"),
                    patch.object(oneshot, "breakdown_datasets", return_value=(sub_datasets, 1, 1)),
                    patch.object(oneshot.databases, "get_database", return_value=core_db),
                    patch.object(oneshot.prompts, "get_generator"),
                    patch.object(oneshot.models, "get_generator") as model,
                    patch.object(oneshot, "build_db_queue"),
                    patch.object(oneshot, "Evaluator", autospec=True) as evaluator,
                ):
                    if stage == "model":
                        model.side_effect = error
                    else:
                        evaluator.return_value.evaluate.side_effect = error
                    with self.assertRaises(exc_cls) as raised:
                        orch.evaluate(dataset)
                    self.assertIs(raised.exception, error)
                    core_db.clean_tmp_creations.assert_called_once()
                    core_db.close_connections.assert_called_once()


if __name__ == "__main__":
    unittest.main()
