"""Claude-on-Vertex model for Google ADK with Anthropic tool search support.

ADK ships ``google.adk.models.anthropic_llm.Claude``, but for EvalBench data
agents it has three gaps this module closes:

1. **Explicit Vertex project / region.** ADK's ``Claude`` only reads
   ``GOOGLE_CLOUD_PROJECT`` / ``GOOGLE_CLOUD_LOCATION`` from the process env,
   which would leak into every other GCP client in the run. ``ClaudeVertexLlm``
   takes ``project_id`` / ``region`` explicitly.
2. **Tool search.** With many MCP tools (e.g. 95 templated SQL tools), sending
   every tool schema on every model call dominates token cost. When
   ``tool_search`` is ``"bm25"`` or ``"regex"``, MCP tools are sent with
   ``defer_loading: true`` and Anthropic's server-side tool search tool is
   added, so Claude only expands the few tools it actually needs.
3. **Server-side blocks across steps.** Tool search returns ``server_tool_use``
   / ``tool_search_tool_result`` blocks that must be replayed verbatim in the
   next request so the discovered tools stay loaded. ADK's content model has no
   place for them, so the raw assistant content is cached by ``tool_use`` id and
   substituted back when ADK replays the history.

Token accounting reports the full processed prompt (``input_tokens`` +
``cache_read_input_tokens`` + ``cache_creation_input_tokens``) as
``prompt_token_count`` so totals are comparable with Gemini runs, and exposes
tool-search request counts via ``LlmResponse.custom_metadata``.
"""

from __future__ import annotations

from functools import cached_property
import logging
import threading
from typing import Any, AsyncGenerator, Optional

from anthropic import AsyncAnthropicVertex
from anthropic import types as anthropic_types
from google.adk.models.anthropic_llm import (
    AnthropicLlm,
    function_declaration_to_tool_param,
    part_to_message_block,
    to_claude_role,
)
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

logger = logging.getLogger(__name__)

TOOL_SEARCH_TOOLS = {
    "bm25": {"type": "tool_search_tool_bm25_20251119", "name": "tool_search_tool_bm25"},
    "regex": {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"},
}
_SERVER_BLOCK_TYPES = ("server_tool_use", "tool_search_tool_result")


def normalize_tool_search(value: Any) -> Optional[str]:
    """Maps config values to ``"bm25"`` / ``"regex"`` / ``None`` (off)."""
    if value is None or value is False:
        return None
    if value is True:
        return "bm25"
    v = str(value).strip().lower()
    if v in ("", "off", "false", "none", "no", "0"):
        return None
    if v in ("on", "true", "yes", "1", "bm25", "auto"):
        return "bm25"
    if v == "regex":
        return "regex"
    raise ValueError(f"Unsupported tool_search value: {value!r} (use bm25, regex or off)")


class RawBlockCache:
    """Thread-safe map from ``tool_use`` id to the raw assistant content blocks.

    Shared across agent turns of a generator so multi-turn (disambiguation)
    sessions can still replay earlier tool-search blocks.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_tool_use_id: dict[str, list[dict[str, Any]]] = {}

    def put(self, tool_use_ids: list[str], blocks: list[dict[str, Any]]) -> None:
        with self._lock:
            for tid in tool_use_ids:
                self._by_tool_use_id[tid] = blocks

    def get(self, tool_use_id: str) -> Optional[list[dict[str, Any]]]:
        with self._lock:
            return self._by_tool_use_id.get(tool_use_id)


class ClaudeVertexLlm(AnthropicLlm):
    """ADK LLM for Claude on Vertex AI with optional Anthropic tool search."""

    model: str = "claude-opus-4-6"
    max_tokens: int = 4096
    project_id: str = ""
    region: str = "global"
    tool_search: Optional[str] = None
    raw_block_cache: Any = None

    @classmethod
    def supported_models(cls) -> list[str]:
        return [r"claude-.*"]

    @cached_property
    def _anthropic_client(self) -> AsyncAnthropicVertex:
        if not self.project_id:
            raise ValueError("ClaudeVertexLlm requires a Vertex project_id.")
        return AsyncAnthropicVertex(project_id=self.project_id, region=self.region)

    def _cache(self) -> RawBlockCache:
        if self.raw_block_cache is None:
            self.raw_block_cache = RawBlockCache()
        return self.raw_block_cache

    async def aclose(self) -> None:
        """Closes the async HTTP client inside the event loop that created it.

        EvalBench runs each agent turn in its own ``asyncio.run`` loop; leaving
        the client open lets httpx try to close it after the loop is gone.
        """
        client = self.__dict__.pop("_anthropic_client", None)
        if client is not None:
            try:
                await client.close()
            except Exception as e:  # pragma: no cover - best effort cleanup
                logger.debug("Error closing Anthropic client: %s", e)

    def build_tools(self, llm_request: LlmRequest) -> list[dict[str, Any]]:
        """Converts ADK function declarations to Anthropic tools (+ tool search)."""
        decls = []
        if llm_request.config and llm_request.config.tools:
            for tool in llm_request.config.tools:
                decls.extend(getattr(tool, "function_declarations", None) or [])
        tools: list[dict[str, Any]] = []
        for decl in decls:
            param = dict(function_declaration_to_tool_param(decl))
            if self.tool_search:
                param["defer_loading"] = True
            tools.append(param)
        if self.tool_search and tools:
            tools.insert(0, dict(TOOL_SEARCH_TOOLS[self.tool_search]))
        return tools

    def build_messages(self, llm_request: LlmRequest) -> list[dict[str, Any]]:
        """Converts ADK history to Anthropic messages, replaying cached raw blocks."""
        messages: list[dict[str, Any]] = []
        cache = self._cache()
        for content in llm_request.contents or []:
            role = to_claude_role(content.role)
            parts = content.parts or []
            if role == "assistant":
                raw = None
                for part in parts:
                    fc = getattr(part, "function_call", None)
                    if fc is not None and fc.id:
                        raw = cache.get(fc.id)
                        if raw:
                            break
                if raw:
                    messages.append({"role": "assistant", "content": raw})
                    continue
            blocks = []
            for part in parts:
                if part.thought:
                    continue
                if part.function_response is not None:
                    block = dict(part_to_message_block(part))
                    resp = part.function_response.response or {}
                    if isinstance(resp, dict) and resp.get("isError"):
                        block["is_error"] = True
                    blocks.append(block)
                    continue
                if part.text or part.function_call is not None:
                    blocks.append(dict(part_to_message_block(part)))
            if not blocks:
                continue
            # Anthropic requires alternating roles; merge consecutive same-role turns.
            if messages and messages[-1]["role"] == role and isinstance(messages[-1]["content"], list):
                messages[-1]["content"].extend(blocks)
            else:
                messages.append({"role": role, "content": blocks})
        return messages

    def to_llm_response(self, message: anthropic_types.Message) -> LlmResponse:
        parts: list[types.Part] = []
        tool_use_ids: list[str] = []
        tool_search_requests = 0
        for block in message.content:
            btype = getattr(block, "type", None)
            if btype == "text":
                if block.text:
                    parts.append(types.Part.from_text(text=block.text))
            elif btype == "tool_use":
                part = types.Part.from_function_call(name=block.name, args=dict(block.input or {}))
                part.function_call.id = block.id
                parts.append(part)
                tool_use_ids.append(block.id)
            elif btype == "server_tool_use":
                tool_search_requests += 1
            # tool_search_tool_result / thinking blocks are kept only in the raw cache.

        has_server_blocks = any(getattr(b, "type", None) in _SERVER_BLOCK_TYPES for b in message.content)
        if tool_use_ids and has_server_blocks:
            raw = [b.model_dump(mode="json", exclude_none=True) for b in message.content]
            self._cache().put(tool_use_ids, raw)

        usage = message.usage
        cache_read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        cache_creation = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        prompt = int(usage.input_tokens or 0) + cache_read + cache_creation
        output = int(usage.output_tokens or 0)
        return LlmResponse(
            content=types.Content(role="model", parts=parts),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=prompt,
                candidates_token_count=output,
                cached_content_token_count=cache_read,
                total_token_count=prompt + output,
            ),
            custom_metadata={
                "claude_tool_search_requests": tool_search_requests,
                "claude_input_tokens": int(usage.input_tokens or 0),
                "claude_cache_read_input_tokens": cache_read,
                "claude_cache_creation_input_tokens": cache_creation,
                "claude_stop_reason": message.stop_reason,
            },
        )

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream  # Non-streaming only: server-side blocks need the full message.
        tools = self.build_tools(llm_request)
        kwargs: dict[str, Any] = dict(
            model=llm_request.model or self.model,
            messages=self.build_messages(llm_request),
            max_tokens=self.max_tokens,
        )
        system = llm_request.config.system_instruction if llm_request.config else None
        if system:
            kwargs["system"] = system if isinstance(system, str) else str(system)
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = {"type": "auto"}
        message = await self._anthropic_client.messages.create(**kwargs)
        yield self.to_llm_response(message)
