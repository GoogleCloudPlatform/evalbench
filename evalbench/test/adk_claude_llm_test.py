"""Unit tests for Claude-on-Vertex support in the ADK data agent generator."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from anthropic import types as anthropic_types
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from generators.models.adk_claude_llm import (
    ClaudeVertexLlm,
    RawBlockCache,
    normalize_tool_search,
)
from generators.models.adk_data_agent import ADKDataAgentGenerator


def _decl(name, desc="d"):
  return types.FunctionDeclaration(
      name=name,
      description=desc,
      parameters_json_schema={
          "type": "object",
          "properties": {"q": {"type": "string"}},
          "required": ["q"],
      },
  )


def _request(contents, decls=()):
  return LlmRequest(
      model="claude-opus-4-6",
      contents=contents,
      config=types.GenerateContentConfig(
          system_instruction="sys",
          tools=[types.Tool(function_declarations=list(decls))] if decls else None,
      ),
  )


def _message(content, input_tokens=100, output_tokens=10, cache_read=0):
  return anthropic_types.Message.model_validate({
      "id": "msg_1",
      "type": "message",
      "role": "assistant",
      "model": "claude-opus-4-6",
      "content": content,
      "stop_reason": "tool_use",
      "usage": {
          "input_tokens": input_tokens,
          "output_tokens": output_tokens,
          "cache_read_input_tokens": cache_read,
          "cache_creation_input_tokens": 0,
      },
  })


_SEARCH_BLOCKS = [
    {"type": "text", "text": "Searching."},
    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "tool_search_tool_bm25",
     "input": {"query": "accounts district"}},
    {"type": "tool_search_tool_result", "tool_use_id": "srvtoolu_1",
     "content": {"type": "tool_search_tool_search_result",
                 "tool_references": [{"type": "tool_reference",
                                      "tool_name": "count_accounts_in_district"}]}},
    {"type": "tool_use", "id": "toolu_1", "name": "count_accounts_in_district",
     "input": {"district_name": "Pisek"}},
]


class NormalizeToolSearchTest(unittest.TestCase):

  def test_values(self):
    for v in (None, False, "off", "false", ""):
      self.assertIsNone(normalize_tool_search(v))
    for v in (True, "on", "bm25", "auto", "BM25"):
      self.assertEqual(normalize_tool_search(v), "bm25")
    self.assertEqual(normalize_tool_search("regex"), "regex")
    with self.assertRaises(ValueError):
      normalize_tool_search("semantic")


class ClaudeVertexLlmTest(unittest.TestCase):

  def test_build_tools_defers_all_tools_and_adds_search_tool(self):
    llm = ClaudeVertexLlm(project_id="p", tool_search="regex")
    tools = llm.build_tools(_request([], [_decl("count_accounts"), _decl("link_region")]))
    self.assertEqual(tools[0], {"type": "tool_search_tool_regex_20251119",
                                "name": "tool_search_tool_regex"})
    by_name = {t["name"]: t for t in tools[1:]}
    self.assertTrue(by_name["count_accounts"]["defer_loading"])
    self.assertTrue(by_name["link_region"]["defer_loading"])

  def test_build_tools_without_tool_search_sends_plain_tools(self):
    llm = ClaudeVertexLlm(project_id="p")
    tools = llm.build_tools(_request([], [_decl("a"), _decl("b")]))
    self.assertEqual([t["name"] for t in tools], ["a", "b"])
    self.assertTrue(all("defer_loading" not in t for t in tools))

  def test_response_maps_tool_use_counts_searches_and_caches_raw_blocks(self):
    cache = RawBlockCache()
    llm = ClaudeVertexLlm(project_id="p", tool_search="bm25", raw_block_cache=cache)
    resp = llm.to_llm_response(_message(_SEARCH_BLOCKS, input_tokens=500,
                                        output_tokens=40, cache_read=200))
    fcs = [p.function_call for p in resp.content.parts if p.function_call]
    self.assertEqual(len(fcs), 1)
    self.assertEqual(fcs[0].id, "toolu_1")
    self.assertEqual(fcs[0].args, {"district_name": "Pisek"})
    self.assertEqual(resp.custom_metadata["claude_tool_search_requests"], 1)
    # prompt = input + cache_read (+ cache_creation)
    self.assertEqual(resp.usage_metadata.prompt_token_count, 700)
    self.assertEqual(resp.usage_metadata.total_token_count, 740)
    cached = cache.get("toolu_1")
    self.assertEqual([b["type"] for b in cached],
                     ["text", "server_tool_use", "tool_search_tool_result", "tool_use"])

  def test_build_messages_replays_raw_blocks_and_marks_tool_errors(self):
    cache = RawBlockCache()
    llm = ClaudeVertexLlm(project_id="p", tool_search="bm25", raw_block_cache=cache)
    llm.to_llm_response(_message(_SEARCH_BLOCKS))
    fc_part = types.Part.from_function_call(name="count_accounts_in_district",
                                            args={"district_name": "Pisek"})
    fc_part.function_call.id = "toolu_1"
    fr_part = types.Part.from_function_response(
        name="count_accounts_in_district",
        response={"content": [{"type": "text", "text": "boom"}], "isError": True})
    fr_part.function_response.id = "toolu_1"
    msgs = llm.build_messages(_request([
        types.Content(role="user", parts=[types.Part.from_text(text="q")]),
        types.Content(role="model", parts=[fc_part]),
        types.Content(role="user", parts=[fr_part]),
    ]))
    self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
    self.assertEqual(msgs[1]["content"][1]["type"], "server_tool_use")
    tool_result = msgs[2]["content"][0]
    self.assertEqual(tool_result["type"], "tool_result")
    self.assertEqual(tool_result["tool_use_id"], "toolu_1")
    self.assertTrue(tool_result["is_error"])
    self.assertEqual(tool_result["content"], "boom")

  def test_generate_content_sends_tools_system_and_explicit_vertex_client(self):
    llm = ClaudeVertexLlm(project_id="claude-project", region="global",
                          tool_search="bm25", max_tokens=1234)
    fake_client = MagicMock()
    fake_client.messages.create = AsyncMock(return_value=_message(
        [{"type": "text", "text": "done"}]))
    llm.__dict__["_anthropic_client"] = fake_client

    async def run():
      return [r async for r in llm.generate_content_async(
          _request([types.Content(role="user", parts=[types.Part.from_text(text="q")])],
                   [_decl("t1")]))]

    out = asyncio.run(run())
    self.assertEqual(out[0].content.parts[0].text, "done")
    kwargs = fake_client.messages.create.call_args.kwargs
    self.assertEqual(kwargs["system"], "sys")
    self.assertEqual(kwargs["max_tokens"], 1234)
    self.assertEqual(kwargs["tools"][0]["name"], "tool_search_tool_bm25")
    self.assertTrue(kwargs["tools"][1]["defer_loading"])

    with patch("generators.models.adk_claude_llm.AsyncAnthropicVertex") as vtx:
      fresh = ClaudeVertexLlm(project_id="claude-project", region="us-east5")
      _ = fresh._anthropic_client
      vtx.assert_called_once_with(project_id="claude-project", region="us-east5")


class ADKDataAgentClaudeWiringTest(unittest.TestCase):

  def _cfg(self, **kw):
    cfg = {"generator": "adk_data_agent", "vertex_model": "claude-opus-4-6",
           "gcp_project_id": "claude-project", "gcp_region": "global",
           "toolbox_config": "/tmp/tools.yaml"}
    cfg.update(kw)
    return cfg

  def test_claude_model_selected_by_name_with_tool_search(self):
    gen = ADKDataAgentGenerator(self._cfg(tool_search="bm25",
                                          max_output_tokens=2048))
    self.assertTrue(gen.is_claude)
    model = gen._build_model()
    self.assertIsInstance(model, ClaudeVertexLlm)
    self.assertEqual(model.project_id, "claude-project")
    self.assertEqual(model.region, "global")
    self.assertEqual(model.tool_search, "bm25")
    self.assertEqual(model.max_tokens, 2048)
    # Raw-block cache is shared across turns of the same generator.
    self.assertIs(model.raw_block_cache, gen._build_model().raw_block_cache)

  def test_claude_project_override_and_provider_flag(self):
    gen = ADKDataAgentGenerator(self._cfg(
        vertex_model="my-claude-alias", model_provider="claude",
        claude_project_id="claude-project", claude_region="us-east5",
        gcp_project_id="gemini-project"))
    model = gen._build_model()
    self.assertEqual((model.project_id, model.region), ("claude-project", "us-east5"))

  def test_tool_search_rejected_for_gemini(self):
    with self.assertRaises(ValueError):
      ADKDataAgentGenerator(self._cfg(vertex_model="gemini-3.5-flash", tool_search="bm25"))

  def test_run_config_overrides_tool_search(self):
    gen = ADKDataAgentGenerator(self._cfg())
    self.assertIsNone(gen.tool_search)
    gen.configure_from_run_config({"tool_search": "regex"})
    self.assertEqual(gen._build_model().tool_search, "regex")

  def test_turn_stats_include_tool_search_requests(self):
    gen = ADKDataAgentGenerator(self._cfg(tool_search="bm25"))

    class _Ev:
      def __init__(self, parts, usage=None, md=None):
        self.content = types.Content(role="model", parts=parts)
        self.usage_metadata = usage
        self.custom_metadata = md

    fc = types.Part.from_function_call(name="count_accounts_in_district",
                                       args={"district_name": "Pisek"})
    fr = types.Part.from_function_response(
        name="count_accounts_in_district",
        response={"content": [{"type": "text", "text": '[{"count": 46}]'}], "isError": False})
    events = [
        _Ev([fc], types.GenerateContentResponseUsageMetadata(
            prompt_token_count=700, candidates_token_count=40, total_token_count=740),
            {"claude_tool_search_requests": 2, "claude_cache_read_input_tokens": 200}),
        _Ev([fr]),
        _Ev([types.Part.from_text(text="46")], types.GenerateContentResponseUsageMetadata(
            prompt_token_count=800, candidates_token_count=5, total_token_count=805),
            {"claude_tool_search_requests": 0}),
    ]

    class _FakeRunner:
      def __init__(self, **_):
        pass

      async def run_async(self, **_):
        for e in events:
          yield e

    with patch("generators.models.adk_data_agent.Runner", _FakeRunner), \
         patch.object(gen, "_build_mcp_toolsets", return_value=[]):
      res = gen.generate_internal({"nl_prompt": "How many accounts in Pisek?",
                                   "payload": {"prompt": "How many accounts in Pisek?"}})

    stats = json.loads(json.loads(res["eval_results"])["conversation_history"][0]["agent"])["stats"]
    self.assertEqual(stats["tools"]["totalCalls"], 1)
    self.assertEqual(stats["tools"]["toolSearchRequests"], 2)
    self.assertEqual(stats["models"]["claude-opus-4-6"]["tokens"]["total"], 1545)
    self.assertEqual(stats["models"]["claude-opus-4-6"]["tokens"]["cached"], 200)
    self.assertEqual(res["token_consumption"], 1545)
    self.assertEqual(res["generated_result"], [{"count": 46}])


if __name__ == "__main__":
  unittest.main()
