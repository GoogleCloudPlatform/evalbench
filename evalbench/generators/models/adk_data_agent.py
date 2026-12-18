import time
"""Google ADK Data Agent generator with MCP toolset support for EvalBench.

This generator runs a concise-context Google ADK ``LlmAgent`` mounted with
Model Context Protocol (MCP) tools (for example, MCP Toolbox for Databases).

It supports two judging modes (``judge_mode``):
- ``"tool_result"`` (default): Judges the agent directly on the executed MCP
  tool call's returned rows (``generated_result``) compared against ``golden_sql``'s
  execution result (``golden_result``).
- ``"sql"``: Instructs the agent to output a ``generated_sql`` query after using
  MCP tools, which EvalBench then executes against the database.

It supports both ``DataAgentOrchestrator`` (multi-turn interactive loop) and
``OneShotOrchestrator`` (single-turn evaluation).

The agent model can be Gemini (default) or Claude on Vertex AI
(``model_provider: claude`` or any ``claude-*`` ``vertex_model``). For Claude,
``tool_search: bm25|regex`` enables Anthropic's server-side tool search so MCP
tool schemas are loaded on demand instead of being sent on every model call
(see ``adk_claude_llm.ClaudeVertexLlm``).
"""

import asyncio
from functools import cached_property
import json
import logging
import os
import re
import threading
from typing import Any, Optional
import uuid

from google import genai
from google.adk.agents import LlmAgent
from google.adk.models import Gemini
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.mcp_tool import (
    McpToolset,
    SseConnectionParams,
    StdioConnectionParams,
    StreamableHTTPConnectionParams,
)
from google.api_core.exceptions import ResourceExhausted
from google.genai import types
from google.genai.errors import ClientError
from mcp import StdioServerParameters

from .generator import QueryGenerator
from .adk_claude_llm import ClaudeVertexLlm, RawBlockCache, normalize_tool_search
from util.gcp import get_gcp_project, get_gcp_region
from util.rate_limit import ResourceExhaustedError
from util.sanitizer import sanitize_sql

logger = logging.getLogger(__name__)

DEFAULT_TOOL_RESULT_SYSTEM_INSTRUCTION = """You are a precise data agent connected to database tools via MCP.
Use the mounted MCP tools to answer the user's question:
- Call the tool or tools that answer the question, with argument values that match how the data is stored.
- If the question is ambiguous and clarification is allowed, ask a concise clarification question instead of guessing.
- Do not fabricate data; rely strictly on the executed MCP tool results."""

DEFAULT_SQL_SYSTEM_INSTRUCTION = """You are a precise data agent connected to database tools via MCP.
Use the mounted MCP tools to explore the database (for example, schemas or stored values) before writing SQL.
- If the question is ambiguous and clarification is allowed, ask a concise clarification question instead of guessing.
- Produce the final SQL query that answers the user's question.

Return your final response as a JSON block:
```json
{
  "generated_sql": "SELECT ...",
  "disambiguation_question": null,
  "nl_response": "Brief answer or explanation"
}
```"""

_DISAMBIGUATION_DISABLED_SUFFIX_TOOL = (
    "\nDo not ask a clarification question; use your best interpretation "
    "and execute the final data query tool call."
)

_DISAMBIGUATION_DISABLED_SUFFIX_SQL = (
    '\nDo not ask a clarification question; set "disambiguation_question" '
    'to null and provide the best "generated_sql" directly.'
)


class _ConfiguredGemini(Gemini):
    """ADK Gemini LLM wrapper configured with explicit Vertex AI or API key settings."""

    project_id: Optional[str] = None
    location: Optional[str] = None
    api_key: Optional[str] = None

    @cached_property
    def api_client(self) -> genai.Client:
        http_options = types.HttpOptions(
            headers=self._tracking_headers(),
            retry_options=self.retry_options,
            base_url=self.base_url,
        )
        if self.project_id and self.location:
            loc = "global" if str(self.model).startswith("gemini-3") else self.location
            return genai.Client(
                vertexai=True,
                project=self.project_id,
                location=loc,
                http_options=http_options,
            )
        if self.api_key:
            return genai.Client(
                api_key=self.api_key,
                http_options=http_options,
            )
        return genai.Client(http_options=http_options)


class ADKDataAgentGenerator(QueryGenerator):
    """Data Agent generator using Google ADK and MCP tools (e.g. MCP Toolbox)."""

    def __init__(self, querygenerator_config: dict[str, Any], db: Any = None):
        super().__init__(querygenerator_config)
        self.name = "adk_data_agent"
        self.config = dict(querygenerator_config or {})
        self.db = db

        self.project_id = get_gcp_project(self.config.get("gcp_project_id"))
        self.region = get_gcp_region(
            self.config.get("gcp_region") or self.config.get("location")
        )
        self.api_key = os.environ.get("GEMINI_API_KEY")
        self.model_provider = str(self.config.get("model_provider") or "").lower()

        self.vertex_model = (
            self.config.get("vertex_model")
            or self.config.get("model")
            or "gemini-2.5-flash"
        )
        # Claude on Vertex (``model_provider: claude`` or a ``claude-*`` model).
        self.claude_project_id = self.config.get("claude_project_id")
        self.claude_region = self.config.get("claude_region")
        self.tool_search = normalize_tool_search(self.config.get("tool_search"))
        self.max_output_tokens = int(self.config.get("max_output_tokens", 4096))
        self._claude_raw_block_cache = RawBlockCache()
        self._validate_model_credentials()
        self.judge_mode = str(
            self.config.get("judge_mode", "tool_result")
        ).lower()
        self.base_prompt = self.config.get("base_prompt") or ""
        self.custom_system_instruction = self.config.get("system_instruction")
        self.allow_disambiguation = self.config.get("allow_disambiguation")
        self.toolbox_bin = self.config.get("toolbox_bin") or "toolbox"
        self.default_timeout = float(self.config.get("timeout", 60.0))
        self.tool_filter = self._normalize_tool_filter(
            self.config.get("tool_filter")
        )
        self.mcp_server_configs = self._extract_mcp_server_configs(self.config)

        self._session_service = InMemorySessionService()
        self._lock = threading.Lock()

    def _validate_model_credentials(self) -> None:
        """Validates that the agent's model backend has credentials."""
        if self.is_claude:
            if not (self.claude_project_id or self.project_id):
                raise ValueError(
                    "Claude on Vertex requires claude_project_id or gcp_project_id."
                )
            return
        if self.tool_search:
            raise ValueError("tool_search is only supported for Claude models.")
        if not (self.project_id and self.region) and not self.api_key:
            raise ValueError(
                "Both gcp_project_id and gcp_region must be set in config "
                "when GEMINI_API_KEY is not available."
            )

    @property
    def is_claude(self) -> bool:
        if self.model_provider:
            return self.model_provider in ("claude", "anthropic", "claude_vertex")
        return str(self.vertex_model).lower().startswith("claude")

    @property
    def system_instruction(self) -> str:
        if self.custom_system_instruction:
            return str(self.custom_system_instruction)
        if self.judge_mode == "sql":
            return DEFAULT_SQL_SYSTEM_INSTRUCTION
        return DEFAULT_TOOL_RESULT_SYSTEM_INSTRUCTION

    def configure_from_run_config(
        self, run_config: Optional[dict[str, Any]], db: Any = None
    ) -> None:
        """Applies run_config-level overrides (MCP server, model, prompt options, DB)."""
        with self._lock:
            if db is not None:
                self.db = db
            if not run_config:
                return

            if "judge_mode" in run_config and run_config["judge_mode"]:
                self.judge_mode = str(run_config["judge_mode"]).lower()
            if "allow_disambiguation" in run_config:
                self.allow_disambiguation = run_config["allow_disambiguation"]
            if (
                "system_instruction" in run_config
                and run_config["system_instruction"]
            ):
                self.custom_system_instruction = str(
                    run_config["system_instruction"]
                )
            if "vertex_model" in run_config and run_config["vertex_model"]:
                self.vertex_model = str(run_config["vertex_model"])
            if "model_provider" in run_config and run_config["model_provider"]:
                self.model_provider = str(run_config["model_provider"]).lower()
            if "tool_search" in run_config:
                self.tool_search = normalize_tool_search(run_config["tool_search"])
            if "toolbox_bin" in run_config and run_config["toolbox_bin"]:
                self.toolbox_bin = str(run_config["toolbox_bin"])
            if "tool_filter" in run_config:
                self.tool_filter = self._normalize_tool_filter(
                    run_config.get("tool_filter")
                )

            run_mcp_configs = self._extract_mcp_server_configs(run_config)
            if run_mcp_configs:
                self.mcp_server_configs = run_mcp_configs

    @staticmethod
    def _normalize_tool_filter(tool_filter: Any) -> Optional[list[str]]:
        if not tool_filter:
            return None
        if isinstance(tool_filter, str):
            items = [s.strip() for s in tool_filter.split(",") if s.strip()]
            return items or None
        if isinstance(tool_filter, list):
            items = [str(s).strip() for s in tool_filter if str(s).strip()]
            return items or None
        return None

    def _extract_mcp_server_configs(
        self, cfg: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Normalizes MCP server configuration from model_config or run_config."""
        raw_servers: list[Any] = []
        if "mcp_servers" in cfg and cfg["mcp_servers"]:
            mcp_servers = cfg["mcp_servers"]
            if isinstance(mcp_servers, dict):
                for name, srv in mcp_servers.items():
                    if isinstance(srv, dict):
                        entry = dict(srv)
                        entry.setdefault("name", name)
                        raw_servers.append(entry)
                    else:
                        raw_servers.append(srv)
            elif isinstance(mcp_servers, list):
                raw_servers.extend(mcp_servers)
        elif "mcp_server" in cfg and cfg["mcp_server"]:
            raw_servers.append(cfg["mcp_server"])
        elif cfg.get("toolbox_config") or cfg.get("tools_file"):
            tools_path = cfg.get("toolbox_config") or cfg.get("tools_file")
            raw_servers.append(
                {
                    "type": "stdio",
                    "command": cfg.get("toolbox_bin") or self.toolbox_bin,
                    "args": ["--config", str(tools_path), "--stdio"],
                }
            )

        normalized: list[dict[str, Any]] = []
        for entry in raw_servers:
            if isinstance(entry, str):
                stripped = entry.strip()
                if stripped.endswith((".yaml", ".yml")):
                    spec_item: dict[str, Any] = {
                        "type": "stdio",
                        "command": cfg.get("toolbox_bin") or self.toolbox_bin,
                        "args": ["--config", stripped, "--stdio"],
                    }
                    normalized.append(spec_item)
                else:
                    normalized.append({"type": "http", "url": stripped})
            elif isinstance(entry, dict):
                spec = dict(entry)
                if spec.get("toolbox_config") or spec.get("tools_file"):
                    tools_path = spec.get("toolbox_config") or spec.get(
                        "tools_file"
                    )
                    spec.setdefault("type", "stdio")
                    spec.setdefault(
                        "command",
                        spec.get("toolbox_bin")
                        or cfg.get("toolbox_bin")
                        or self.toolbox_bin,
                    )
                    spec.setdefault(
                        "args", ["--config", str(tools_path), "--stdio"]
                    )
                normalized.append(spec)
        return normalized

    @staticmethod
    def sanitize_mcp_url(url: str) -> str:
        stripped = (url or "").strip()
        if not stripped.startswith(("http://", "https://")):
            if "localhost" in stripped or stripped.startswith("127.0.0.1"):
                stripped = f"http://{stripped}"
            else:
                stripped = f"https://{stripped}"
        rstripped = stripped.rstrip("/")
        if (
            "/mcp/" in rstripped
            or rstripped.endswith("/mcp")
            or rstripped.endswith("/sse")
        ):
            return rstripped
        return f"{rstripped}/mcp"

    def _build_mcp_toolsets(self) -> list[McpToolset]:
        """Instantiates ADK McpToolset objects for all configured MCP servers."""
        toolsets: list[McpToolset] = []
        for spec in self.mcp_server_configs:
            server_type = str(
                spec.get("type")
                or ("stdio" if spec.get("command") else "http")
            ).lower()
            timeout = float(spec.get("timeout", self.default_timeout))
            filter_list = (
                self._normalize_tool_filter(spec.get("tool_filter"))
                or self.tool_filter
            )

            if server_type == "stdio":
                command = spec.get("command")
                if not command:
                    raise ValueError(
                        "MCP server of type 'stdio' requires a 'command'."
                    )
                args = [str(a) for a in (spec.get("args") or [])]
                env = spec.get("env")
                merged_env = None
                if env is not None:
                    merged_env = dict(os.environ)
                    merged_env.update({str(k): str(v) for k, v in env.items()})
                cwd = spec.get("cwd")
                server_params = StdioServerParameters(
                    command=str(command),
                    args=args,
                    env=merged_env,
                    cwd=cwd,
                )
                conn_params = StdioConnectionParams(
                    server_params=server_params,
                    timeout=timeout,
                )
            elif server_type == "sse":
                raw_url = spec.get("url") or spec.get("httpUrl")
                if not raw_url:
                    raise ValueError(
                        "MCP server of type 'sse' requires a 'url'."
                    )
                conn_params = SseConnectionParams(
                    url=str(raw_url),
                    headers=spec.get("headers"),
                    timeout=timeout,
                )
            elif server_type in ("http", "streamable_http", "streamable-http"):
                raw_url = spec.get("url") or spec.get("httpUrl")
                if not raw_url:
                    raise ValueError(
                        "MCP server of type 'http' requires a 'url'."
                    )
                conn_params = StreamableHTTPConnectionParams(
                    url=self.sanitize_mcp_url(str(raw_url)),
                    headers=spec.get("headers"),
                    timeout=timeout,
                )
            else:
                raise ValueError(f"Unsupported MCP server type: {server_type}")

            toolsets.append(
                McpToolset(
                    connection_params=conn_params,
                    tool_filter=filter_list,
                    tool_name_prefix=spec.get("tool_name_prefix"),
                )
            )
        return toolsets

    def _build_instruction(self, allow_disambiguation: bool) -> str:
        instruction = self.system_instruction.strip()
        if not allow_disambiguation:
            if self.judge_mode == "sql":
                instruction += _DISAMBIGUATION_DISABLED_SUFFIX_SQL
            else:
                instruction += _DISAMBIGUATION_DISABLED_SUFFIX_TOOL
        if self.base_prompt:
            instruction += "\n" + self.base_prompt.strip()
        return instruction

    def _build_gemini_model(self) -> _ConfiguredGemini:
        return _ConfiguredGemini(
            model=self.vertex_model,
            project_id=self.project_id,
            location=self.region,
            api_key=self.api_key,
        )

    def _build_claude_model(self) -> ClaudeVertexLlm:
        return ClaudeVertexLlm(
            model=self.vertex_model,
            project_id=self.claude_project_id or self.project_id,
            region=self.claude_region or self.region or "global",
            max_tokens=self.max_output_tokens,
            tool_search=self.tool_search,
            raw_block_cache=self._claude_raw_block_cache,
        )

    def _build_model(self):
        """Builds the ADK LLM for the configured provider (Gemini or Claude on Vertex)."""
        if self.is_claude:
            return self._build_claude_model()
        return self._build_gemini_model()

    async def _run_agent_turn_async(
        self,
        user_prompt: str,
        session_id: str,
        instruction: str,
    ) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        """Runs one conversational turn through the ADK Runner and closes MCP toolsets."""
        toolsets = self._build_mcp_toolsets()
        model = self._build_model()
        agent = LlmAgent(
            name="adk_data_agent",
            model=model,
            instruction=instruction,
            tools=toolsets,
        )
        runner = Runner(
            app_name="evalbench_adk_data_agent",
            agent=agent,
            session_service=self._session_service,
            auto_create_session=True,
        )
        new_message = types.Content(
            role="user",
            parts=[types.Part.from_text(text=user_prompt)],
        )

        text_chunks: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        events_trace: list[dict[str, Any]] = []
        total_tokens = 0
        prompt_tokens = 0
        candidates_tokens = 0
        thoughts_tokens = 0
        tool_search_requests = 0
        cached_tokens = 0
        tool_duration_ms = 0.0
        pending_tool_start: Optional[float] = None
        turn_start = time.perf_counter()

        try:
            async for event in runner.run_async(
                user_id="evalbench_user",
                session_id=session_id,
                new_message=new_message,
            ):
                now = time.perf_counter()
                custom_md = getattr(event, "custom_metadata", None) or {}
                if isinstance(custom_md, dict):
                    tool_search_requests += int(
                        custom_md.get("claude_tool_search_requests", 0) or 0
                    )
                    cached_tokens += int(
                        custom_md.get("claude_cache_read_input_tokens", 0) or 0
                    )
                usage = getattr(event, "usage_metadata", None)
                if usage is not None:
                    p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
                    c_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
                    th_tok = int(getattr(usage, "thoughts_token_count", 0) or 0)
                    tot_tok = int(
                        getattr(usage, "total_token_count", 0)
                        or (p_tok + c_tok + th_tok)
                    )
                    prompt_tokens += p_tok
                    candidates_tokens += c_tok
                    thoughts_tokens += th_tok
                    total_tokens += tot_tok

                content = getattr(event, "content", None)
                parts = getattr(content, "parts", None) or []
                event_parts_trace: list[dict[str, Any]] = []
                saw_fc = False
                saw_fr = False
                for part in parts:
                    fc = getattr(part, "function_call", None)
                    fr = getattr(part, "function_response", None)
                    txt = getattr(part, "text", None)
                    if fc is not None:
                        saw_fc = True
                        fc_entry = {
                            "name": getattr(fc, "name", ""),
                            "args": dict(getattr(fc, "args", None) or {}),
                        }
                        tool_calls.append({"functionCall": fc_entry})
                        event_parts_trace.append({"functionCall": fc_entry})
                    elif fr is not None:
                        saw_fr = True
                        fr_entry = {
                            "name": getattr(fr, "name", ""),
                            "response": getattr(fr, "response", None),
                        }
                        tool_calls.append({"functionResponse": fr_entry})
                        event_parts_trace.append({"functionResponse": fr_entry})
                    elif txt:
                        text_chunks.append(txt)
                        event_parts_trace.append({"text": txt})
                if saw_fr and pending_tool_start is not None:
                    tool_duration_ms += (now - pending_tool_start) * 1000.0
                    pending_tool_start = None
                if saw_fc and pending_tool_start is None:
                    pending_tool_start = time.perf_counter()
                if event_parts_trace:
                    events_trace.append(
                        {"content": {"parts": event_parts_trace}}
                    )
        finally:
            for ts in toolsets:
                try:
                    await ts.close()
                except Exception as close_err:
                    logger.debug("Error closing McpToolset: %s", close_err)
            if hasattr(model, "aclose"):
                await model.aclose()

        turn_duration_ms = (time.perf_counter() - turn_start) * 1000.0
        model_latency_ms = max(0.0, turn_duration_ms - tool_duration_ms)
        fc_count = sum(1 for tc in tool_calls if "functionCall" in tc)
        turn_stats = {
            "tools": {
                "totalCalls": fc_count,
                "totalDurationMs": round(tool_duration_ms, 2),
                "toolSearchRequests": tool_search_requests,
            },
            "models": {
                self.vertex_model: {
                    "api": {
                        "totalLatencyMs": round(model_latency_ms, 2),
                    },
                    "tokens": {
                        "total": total_tokens,
                        "prompt": prompt_tokens,
                        "candidates": candidates_tokens,
                        "thoughts": thoughts_tokens,
                        "cached": cached_tokens,
                    },
                }
            },
            "endToEndLatencyMs": round(turn_duration_ms, 2),
        }
        events_trace.append({"stats": turn_stats})

        final_text = "\n".join(
            chunk.strip() for chunk in text_chunks if chunk.strip()
        ).strip()
        return final_text, tool_calls, events_trace

    @staticmethod
    def _parse_mcp_response_payload(
        resp_obj: Any,
    ) -> tuple[list[dict[str, Any]], Optional[str]]:
        """Parses an MCP functionResponse dict into (rows, error_msg)."""
        if not isinstance(resp_obj, dict):
            return [], None

        is_error = bool(resp_obj.get("isError", False))
        content_list = resp_obj.get("content")
        if not isinstance(content_list, list):
            # Direct dict response (e.g. unit test mocks)
            return [resp_obj], None

        rows: list[dict[str, Any]] = []
        texts: list[str] = []
        for item in content_list:
            if not isinstance(item, dict):
                continue
            txt = item.get("text")
            if txt is None:
                continue
            txt_str = str(txt).strip()
            texts.append(txt_str)
            try:
                parsed = json.loads(txt_str)
            except Exception:
                if not is_error:
                    rows.append({"value": txt_str})
                continue

            if isinstance(parsed, dict):
                rows.append(parsed)
            elif isinstance(parsed, list):
                for elem in parsed:
                    if isinstance(elem, dict):
                        rows.append(elem)
                    else:
                        rows.append({"value": elem})
            else:
                rows.append({"value": parsed})

        if is_error:
            err_msg = "\n".join(texts) if texts else "MCP tool returned isError=True"
            return [], err_msg
        return rows, None

    def _extract_tool_execution_outcome(
        self,
        final_text: str,
        tool_calls: list[dict[str, Any]],
        allow_disambiguation: bool,
    ) -> dict[str, Any]:
        """Extracts the executed result of the final MCP tool call."""
        outcomes: list[dict[str, Any]] = []
        calls_by_name: dict[str, Any] = {}
        for entry in tool_calls:
            if "functionCall" in entry:
                fc = entry["functionCall"]
                calls_by_name[fc.get("name", "")] = fc.get("args") or {}
            elif "functionResponse" in entry:
                fr = entry["functionResponse"]
                t_name = fr.get("name", "")
                rows, err_msg = self._parse_mcp_response_payload(fr.get("response"))
                outcomes.append(
                    {
                        "name": t_name,
                        "args": calls_by_name.get(t_name, {}),
                        "rows": rows,
                        "error": err_msg,
                    }
                )

        if not outcomes:
            if allow_disambiguation and final_text and "?" in final_text:
                return {
                    "generated_sql": None,
                    "generated_result": None,
                    "generated_error": None,
                    "disambiguation_question": final_text,
                    "nl_response": final_text,
                    "tool_result_precomputed": False,
                }
            return {
                "generated_sql": "[MCP Tool Calls] None",
                "generated_result": [],
                "generated_error": "Agent did not invoke any MCP tool.",
                "disambiguation_question": None,
                "nl_response": final_text,
                "tool_result_precomputed": True,
            }

        steps_str = []
        for idx, o in enumerate(outcomes, 1):
            call_str = f"{idx}. {o['name']}({json.dumps(o['args'], sort_keys=True)})"
            if o["error"]:
                call_str += f" -> ERROR: {o['error']}"
            steps_str.append(call_str)
        selected = outcomes[-1]
        return {
            "generated_sql": "[MCP Tool Calls] " + " | ".join(steps_str),
            "generated_result": selected["rows"],
            "generated_error": selected["error"],
            "disambiguation_question": None,
            "nl_response": final_text,
            "tool_result_precomputed": True,
        }

    @classmethod
    def _parse_agent_output(
        cls,
        final_text: str,
        tool_calls: list[dict[str, Any]],
        allow_disambiguation: bool,
    ) -> dict[str, Optional[str]]:
        """Extracts ``generated_sql``, ``disambiguation_question``, and ``nl_response`` (for judge_mode='sql')."""
        if not final_text:
            return {
                "generated_sql": None,
                "disambiguation_question": None,
                "nl_response": "",
            }

        json_candidates: list[str] = []
        for match in re.finditer(
            r"```(?:json)?\s*(\{.*?\})\s*```", final_text, re.DOTALL
        ):
            json_candidates.append(match.group(1).strip())
        stripped = final_text.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            json_candidates.append(stripped)

        for candidate in reversed(json_candidates):
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue

            raw_sql = (
                parsed.get("generated_sql")
                or parsed.get("sql")
                or parsed.get("generatedQuery")
            )
            generated_sql = (
                sanitize_sql(str(raw_sql)).strip() if raw_sql else None
            )
            if generated_sql == "":
                generated_sql = None

            disamb_q = (
                parsed.get("disambiguation_question")
                or parsed.get("disambiguationQuestion")
                or None
            )
            if not allow_disambiguation:
                disamb_q = None

            nl_resp = (
                parsed.get("nl_response")
                or parsed.get("explain")
                or (str(disamb_q) if disamb_q else final_text)
            )
            return {
                "generated_sql": generated_sql,
                "disambiguation_question": str(disamb_q) if disamb_q else None,
                "nl_response": str(nl_resp),
            }

        sql_match = re.search(
            r"```sql\s*(.*?)\s*```", final_text, re.DOTALL | re.IGNORECASE
        )
        if sql_match:
            cleaned = sanitize_sql(sql_match.group(1)).strip()
            return {
                "generated_sql": cleaned or None,
                "disambiguation_question": None,
                "nl_response": final_text,
            }

        looks_like_sql = bool(
            re.match(
                r"^\s*(SELECT|WITH|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP)\b",
                final_text,
                re.IGNORECASE,
            )
        )
        if allow_disambiguation and not looks_like_sql:
            if "?" in final_text:
                return {
                    "generated_sql": None,
                    "disambiguation_question": final_text,
                    "nl_response": final_text,
                }

        cleaned = sanitize_sql(final_text).strip()
        return {
            "generated_sql": cleaned or None,
            "disambiguation_question": None,
            "nl_response": final_text,
        }

    def _execute_turn(
        self,
        user_prompt: str,
        session_id: str,
        allow_disambiguation: bool,
        eval_result: Optional[dict[str, Any]] = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        instruction = self._build_instruction(allow_disambiguation)
        try:
            final_text, tool_calls, events_trace = asyncio.run(
                self._run_agent_turn_async(
                    user_prompt=user_prompt,
                    session_id=session_id,
                    instruction=instruction,
                )
            )
        except ResourceExhausted as e:
            raise ResourceExhaustedError(e) from e
        except ClientError as e:
            msg = str(e)
            if (
                getattr(e, "code", None) == 429
                or "429" in msg
                or "RESOURCE_EXHAUSTED" in msg
            ):
                raise ResourceExhaustedError(e) from e
            raise

        turn_stats = {}
        for ev in reversed(events_trace):
            if isinstance(ev, dict) and "stats" in ev:
                turn_stats = ev["stats"]
                break
        if not turn_stats:
            fc_count = sum(1 for tc in tool_calls if "functionCall" in tc)
            turn_stats = {
                "tools": {"totalCalls": fc_count, "totalDurationMs": 0.0},
                "models": {
                    self.vertex_model: {
                        "api": {"totalLatencyMs": 0.0},
                        "tokens": {"total": 0, "prompt": 0, "candidates": 0, "thoughts": 0},
                    }
                },
                "endToEndLatencyMs": 0.0,
            }

        if self.judge_mode == "tool_result":
            outcome = self._extract_tool_execution_outcome(
                final_text, tool_calls, allow_disambiguation
            )
        else:
            outcome = self._parse_agent_output(
                final_text, tool_calls, allow_disambiguation
            )
            outcome["tool_result_precomputed"] = False

        fc_list = [tc["functionCall"] for tc in tool_calls if "functionCall" in tc]
        outcome["turn_stats"] = turn_stats
        outcome["tool_call_count"] = turn_stats.get("tools", {}).get("totalCalls", len(fc_list))
        outcome["latency_ms"] = turn_stats.get("endToEndLatencyMs", 0.0)
        outcome["tool_latency_ms"] = turn_stats.get("tools", {}).get("totalDurationMs", 0.0)
        outcome["token_consumption"] = (
            turn_stats.get("models", {})
            .get(self.vertex_model, {})
            .get("tokens", {})
            .get("total", 0)
        )
        agent_turn_payload = json.dumps(
            {"stats": turn_stats, "tool_calls": fc_list}
        )
        outcome["eval_results"] = json.dumps(
            {"conversation_history": [{"user": user_prompt, "agent": agent_turn_payload}]}
        )
        return outcome, tool_calls, events_trace

    def generate_internal(self, prompt_or_eval_result: Any) -> Any:
        """Executes the ADK Data Agent for either DataAgentOrchestrator or OneShotOrchestrator."""
        if isinstance(prompt_or_eval_result, dict):
            eval_result = prompt_or_eval_result
            item = eval_result.get("payload")
            if not isinstance(item, dict):
                item = eval_result

            if "session_id" not in item or not item["session_id"]:
                item["session_id"] = f"session_{uuid.uuid4().hex}"
            session_id = str(item["session_id"])

            turn = int(item.get("turn", 1) or 1)
            max_turn = int(item.get("max_turn", 1) or 1)
            allow_disamb = (
                bool(self.allow_disambiguation)
                if self.allow_disambiguation is not None
                else (turn < max_turn)
            )
            if turn >= max_turn:
                allow_disamb = False

            user_prompt = (
                item.get("prompt")
                or eval_result.get("generated_prompt")
                or eval_result.get("nl_prompt")
                or item.get("amb_user_query")
                or item.get("query")
                or ""
            )

            outcome, tool_calls, events_trace = self._execute_turn(
                user_prompt=str(user_prompt),
                session_id=session_id,
                allow_disambiguation=allow_disamb,
                eval_result=eval_result,
            )

            eval_result["generated_sql"] = outcome.get("generated_sql")
            eval_result["disambiguation_question"] = outcome.get(
                "disambiguation_question"
            )
            eval_result["nl_response"] = outcome.get("nl_response") or ""
            eval_result["tool_calls"] = tool_calls
            eval_result["tool_call_count"] = outcome.get("tool_call_count", 0)
            eval_result["latency_ms"] = outcome.get("latency_ms", 0.0)
            eval_result["tool_latency_ms"] = outcome.get("tool_latency_ms", 0.0)
            eval_result["token_consumption"] = outcome.get("token_consumption", 0)
            eval_result["eval_results"] = outcome.get("eval_results")
            eval_result[f"agent_response_turn_{turn}"] = events_trace
            if outcome.get("tool_result_precomputed"):
                eval_result["tool_result_precomputed"] = True
                eval_result["generated_result"] = outcome.get(
                    "generated_result"
                )
                eval_result["generated_error"] = outcome.get("generated_error")
            return eval_result

        user_prompt = str(prompt_or_eval_result or "")
        session_id = f"oneshot_{uuid.uuid4().hex}"
        allow_disamb = (
            bool(self.allow_disambiguation)
            if self.allow_disambiguation is not None
            else False
        )
        outcome, tool_calls, events_trace = self._execute_turn(
            user_prompt=user_prompt,
            session_id=session_id,
            allow_disambiguation=allow_disamb,
            eval_result=None,
        )
        res = {
            "generated_sql": outcome.get("generated_sql") or "",
            "disambiguation_question": outcome.get("disambiguation_question"),
            "nl_response": outcome.get("nl_response") or "",
            "tool_calls": tool_calls,
            "tool_call_count": outcome.get("tool_call_count", 0),
            "latency_ms": outcome.get("latency_ms", 0.0),
            "tool_latency_ms": outcome.get("tool_latency_ms", 0.0),
            "token_consumption": outcome.get("token_consumption", 0),
            "eval_results": outcome.get("eval_results"),
            "agent_events": events_trace,
        }
        if outcome.get("tool_result_precomputed"):
            res["tool_result_precomputed"] = True
            res["generated_result"] = outcome.get("generated_result")
            res["generated_error"] = outcome.get("generated_error")
        return res
