"""Unit tests for ADKDataAgentGenerator (adk_data_agent)."""

import datetime
from decimal import Decimal
from queue import Queue
import threading
import unittest
from unittest.mock import MagicMock, patch

import generators.models as models
from generators.models.adk_data_agent import (
    ADKDataAgentGenerator,
    SseConnectionParams,
    StdioConnectionParams,
    StreamableHTTPConnectionParams,
)
from work.sqlexecwork import SQLExecWork


class _FakePart:
    def __init__(self, text=None, function_call=None, function_response=None):
        self.text = text
        self.function_call = function_call
        self.function_response = function_response


class _FakeFunctionCall:
    def __init__(self, name, args):
        self.name = name
        self.args = args


class _FakeFunctionResponse:
    def __init__(self, name, response):
        self.name = name
        self.response = response


class _FakeContent:
    def __init__(self, parts):
        self.parts = parts


class _FakeEvent:
    def __init__(self, parts):
        self.content = _FakeContent(parts)


class ADKDataAgentGeneratorTest(unittest.TestCase):

    def _base_config(self, **overrides):
        cfg = {
            "generator": "adk_data_agent",
            "gcp_project_id": "test-project",
            "gcp_region": "us-central1",
            "vertex_model": "gemini-2.5-flash",
        }
        cfg.update(overrides)
        return cfg

    @patch("generators.models.load_yaml_config")
    def test_get_generator_registers_adk_data_agent(self, mock_load_yaml):
        mock_load_yaml.return_value = self._base_config()
        global_models = {"registered_models": {}, "lock": threading.Lock()}
        db = MagicMock()
        gen = models.get_generator(global_models, "fake_adk_config.yaml", db)
        self.assertIsInstance(gen, ADKDataAgentGenerator)
        self.assertEqual(gen.name, "adk_data_agent")
        self.assertEqual(gen.judge_mode, "tool_result")
        self.assertIs(gen.db, db)

    def test_configure_from_run_config_stdio_shorthand_and_tool_filter(self):
        gen = ADKDataAgentGenerator(self._base_config())
        self.assertEqual(gen.mcp_server_configs, [])

        gen.configure_from_run_config(
            {
                "toolbox_bin": "/opt/toolbox",
                "mcp_server": "/etc/toolbox/tools.yaml",
                "tool_filter": ["resolve_district", "get_loans_by_district"],
            }
        )
        self.assertEqual(
            gen.tool_filter, ["resolve_district", "get_loans_by_district"]
        )
        self.assertEqual(len(gen.mcp_server_configs), 1)
        spec = gen.mcp_server_configs[0]
        self.assertEqual(spec["type"], "stdio")
        self.assertEqual(spec["command"], "/opt/toolbox")
        self.assertEqual(
            spec["args"], ["--config", "/etc/toolbox/tools.yaml", "--stdio"]
        )

        toolsets = gen._build_mcp_toolsets()
        self.assertEqual(len(toolsets), 1)
        self.assertIsInstance(
            toolsets[0]._connection_params, StdioConnectionParams
        )
        self.assertEqual(
            toolsets[0].tool_filter,
            ["resolve_district", "get_loans_by_district"],
        )

    def test_build_mcp_toolsets_http_and_sse(self):
        gen = ADKDataAgentGenerator(
            self._base_config(
                mcp_servers=[
                    {"type": "http", "url": "127.0.0.1:5000"},
                    {"type": "sse", "url": "http://127.0.0.1:5000/sse"},
                ]
            )
        )
        toolsets = gen._build_mcp_toolsets()
        self.assertEqual(len(toolsets), 2)
        self.assertIsInstance(
            toolsets[0]._connection_params, StreamableHTTPConnectionParams
        )
        self.assertEqual(
            toolsets[0]._connection_params.url, "http://127.0.0.1:5000/mcp"
        )
        self.assertIsInstance(
            toolsets[1]._connection_params, SseConnectionParams
        )
        self.assertEqual(
            toolsets[1]._connection_params.url, "http://127.0.0.1:5000/sse"
        )

    @patch("generators.models.adk_data_agent.Runner")
    @patch("generators.models.adk_data_agent.LlmAgent")
    def test_tool_result_judging_and_sqlexecwork_alignment(
        self, mock_llm_agent_cls, mock_runner_cls
    ):
        gen = ADKDataAgentGenerator(
            self._base_config(
                judge_mode="tool_result",
                mcp_server={
                    "type": "stdio",
                    "command": "toolbox",
                    "args": ["--config", "tools.yaml", "--stdio"],
                },
            )
        )

        mock_toolset = MagicMock()
        async def _noop_close():
            return None
        mock_toolset.close.side_effect = _noop_close

        # Two tool calls: a lookup, then the data query whose result is judged.
        events = [
            _FakeEvent(
                [
                    _FakePart(
                        function_call=_FakeFunctionCall(
                            "get_district_id", {"district_name": "Kladno"}
                        )
                    )
                ]
            ),
            _FakeEvent(
                [
                    _FakePart(
                        function_response=_FakeFunctionResponse(
                            "get_district_id",
                            {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": '{"district_id":5}',
                                    }
                                ],
                                "isError": False,
                            },
                        )
                    )
                ]
            ),
            _FakeEvent(
                [
                    _FakePart(
                        function_call=_FakeFunctionCall(
                            "list_accounts_by_district",
                            {"district_id": 5, "frequency": "POPLATEK MESICNE"},
                        )
                    )
                ]
            ),
            _FakeEvent(
                [
                    _FakePart(
                        function_response=_FakeFunctionResponse(
                            "list_accounts_by_district",
                            {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": '{"account_id":101,"district_id":5,"opened_date":"1997-12-29T00:00:00Z","avg_payment":123.45}',
                                    },
                                ],
                                "isError": False,
                            },
                        )
                    )
                ]
            ),
            _FakeEvent([_FakePart(text="Found 1 account in Kladno.")]),
        ]

        async def _fake_run_async(**kwargs):
            for ev in events:
                yield ev

        mock_runner = MagicMock()
        mock_runner.run_async.side_effect = _fake_run_async
        mock_runner_cls.return_value = mock_runner

        with patch.object(gen, "_build_mcp_toolsets", return_value=[mock_toolset]):
            oneshot_out = gen.generate(
                "List recent accounts in Kladno with monthly issuance"
            )
            self.assertTrue(oneshot_out["tool_result_precomputed"])
            self.assertIsNone(oneshot_out["generated_error"])
            self.assertEqual(len(oneshot_out["generated_result"]), 1)
            self.assertEqual(
                oneshot_out["generated_result"][0]["account_id"], 101
            )
            self.assertTrue(
                oneshot_out["generated_sql"].startswith(
                    "[MCP Tool Calls] 1. get_district_id("
                )
            )
            self.assertIn("2. list_accounts_by_district(", oneshot_out["generated_sql"])

            # Verify SQLExecWork uses precomputed tool result and aligns date/Decimal types against golden_result
            mock_db = MagicMock()
            mock_db.execute.return_value = (
                [
                    {
                        "account_id": 101,
                        "district_id": 5,
                        "opened_date": datetime.date(1997, 12, 29),
                        "avg_payment": Decimal("123.45"),
                    }
                ],
                None,
                None,
            )
            db_queue = Queue()
            eval_item = {
                "query_type": "dql",
                "eval_query": [],
                "golden_sql": ["SELECT ..."],
                "sql_generator_error": None,
            }
            eval_item.update(oneshot_out)
            work = SQLExecWork(
                mock_db, {"prompt_generator": "NOOPGenerator"}, eval_item, db_queue
            )
            final_eval = work.run()
            self.assertEqual(
                final_eval["generated_result"], final_eval["golden_result"]
            )



    @patch("scorers.llmrater.get_generator")
    def test_llmrater_on_mcp_tool_trajectory_without_golden_sql(
        self, mock_get_generator
    ):
        from scorers.llmrater import LLMRater

        mock_judge = MagicMock()
        mock_judge.generate.side_effect = [
            "FINAL ANSWER: INCORRECT_INFORMATION",
            "Reasoning: Passed wrong district_id.\nTags & Explanations:\n[ValueLinkingError]: Agent guessed district_id=1 instead of Kladno (5).",
        ]
        mock_get_generator.return_value = mock_judge

        rater = LLMRater({"model_config": "fake_judge"}, global_models={})
        score, log = rater.compare(
            nl_prompt="List recent accounts in Kladno with monthly statement issuance.",
            golden_query="",
            query_type="dql",
            golden_execution_result=[{"account_id": 101, "district_id": 5}],
            golden_eval_result="",
            golden_error="",
            generated_query='[MCP Tool Calls] 1. list_accounts_by_district({"district_id": 1, "frequency": "POPLATEK MESICNE"})',
            generated_execution_result=[{"account_id": 999, "district_id": 1}],
            generated_eval_result="",
            generated_error="",
        )
        self.assertEqual(score, 0)
        self.assertIn("[ValueLinkingError]", log)
        self.assertEqual(mock_judge.generate.call_count, 2)

    @patch("scorers.llmrater.get_generator")
    def test_llmrater_on_mcp_tool_trajectory_with_golden_sql_and_empty_results(
        self, mock_get_generator
    ):
        from scorers.llmrater import LLMRater

        mock_judge = MagicMock()
        mock_judge.generate.side_effect = [
            "FINAL ANSWER: NOT_EQUIVALENT",
            "Reasoning: Passed unlinked frequency.\nTags & Explanations:\n[ValueLinkingError]: Passed 'monthly' instead of 'POPLATEK MESICNE'.",
        ]
        mock_get_generator.return_value = mock_judge

        rater = LLMRater({"model_config": "fake_judge"}, global_models={})
        score, log = rater.compare(
            nl_prompt="List recent accounts in Beroun with monthly statement issuance.",
            golden_query="SELECT * FROM public.account WHERE district_id = 7 AND frequency = 'POPLATEK MESICNE';",
            query_type="dql",
            golden_execution_result=[],
            golden_eval_result="",
            golden_error="",
            generated_query='[MCP Tool Calls] 1. list_accounts_by_district_plain({"district_id": 7, "frequency": "monthly"})',
            generated_execution_result=[],
            generated_eval_result="",
            generated_error="",
        )
        self.assertEqual(score, 0)
        self.assertIn("[ValueLinkingError]", log)
        first_prompt = mock_judge.generate.call_args_list[0][0][0]
        self.assertIn("Agent MCP Tool Call Trajectory (No SQL Generated):", first_prompt)
        second_prompt = mock_judge.generate.call_args_list[1][0][0]
        self.assertIn("**Golden SQL (Ground Truth):** SELECT * FROM public.account", second_prompt)


if __name__ == "__main__":
    unittest.main()
