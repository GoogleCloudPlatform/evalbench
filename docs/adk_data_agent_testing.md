# ADK Data Agent (MCP tools) Evaluation Guide

This guide covers the `adk_data_agent` generator, which evaluates a **tool-calling data agent**: a Google ADK `LlmAgent` that answers NL2SQL-style questions by calling MCP tools (for example [MCP Toolbox for Databases](https://github.com/googleapis/genai-toolbox)) instead of writing SQL in one shot.

Point it at a Toolbox `tools.yaml` (or any MCP server) and an NL2SQL dataset, and EvalBench runs the agent on every question and scores the results with the same scorers and reports as any other NL2SQL run. The agent model can be Gemini, or Claude on Vertex AI with or without Anthropic tool search.

---

## Table of Contents

- [How it works](#how-it-works)
- [Prerequisites](#prerequisites)
- [Quick start](#quick-start)
- [Configuration reference](#configuration-reference)
  - [Model settings](#model-settings)
  - [MCP servers](#mcp-servers)
  - [Agent behavior](#agent-behavior)
- [Customizing the agent prompt](#customizing-the-agent-prompt)
- [Judge modes](#judge-modes)
- [What gets recorded](#what-gets-recorded)
- [Using Claude and tool search](#using-claude-and-tool-search)
- [Troubleshooting](#troubleshooting)

---

## How it works

```
Run config -> OneShotOrchestrator -> ADKDataAgentGenerator -> ADK LlmAgent -> MCP server(s)
                                              |                                (e.g. toolbox --stdio)
                                              v
                                 SQLExecWork (golden SQL) -> scorers (llmrater, ...)
```

For each eval item:

1. The generator starts an ADK agent whose tools come from the configured MCP server(s), and sends it the item's `nl_prompt`.
2. The agent calls tools until it has an answer. Every tool call, its arguments, its result or error, and token usage are captured.
3. In the default `judge_mode: tool_result`, the **result of the last tool call** is used as the generated result. EvalBench still runs the golden SQL against the database, and the scorers compare the two. JSON values from the tool (numbers, dates) are converted to the database driver's types before comparison.
4. The tool trajectory is stored in `generated_sql` as `[MCP Tool Calls] 1. tool_a({...}) | 2. tool_b({...})`. `llmrater` recognizes this prefix and uses tool-aware prompts for equivalence checks and error categorization.

The generator works with the default `oneshot` orchestrator and with `orchestrator: dataagent` (multi-turn, with a virtual user for clarification questions when `vuser_model_config` is set).

---

## Prerequisites

1. EvalBench installed (see the [main README](/README.md)), and GCP credentials:
   ```bash
   gcloud auth application-default login
   ```
2. An MCP server for the agent to use. For MCP Toolbox, a `toolbox` binary and a `tools.yaml` pointing at the same database as your dataset.
3. A model the agent can call:
   - **Gemini**: a Vertex AI project and region, or `GEMINI_API_KEY` in the environment.
   - **Claude**: a Vertex AI project with Claude enabled.
4. A dataset in `evalbench-standard-format` with golden SQL, and a [database config](/docs/configs/db-config.md) for that database.

---

## Quick start

Create a run config (paths are relative to the directory you run from):

```yaml
# run_adk_toolbox.yaml
dataset_config: datasets/my_dataset/evalset.json
database_configs:
  - datasets/my_dataset/db_configs/postgres.yaml
dialects: [postgres]
query_types: [dql]
dataset_format: evalbench-standard-format
prompt_generator: NOOPGenerator

model_config:
  generator: adk_data_agent
  vertex_model: gemini-2.5-flash
  gcp_project_id: my-project
  gcp_region: us-central1
  execs_per_minute: 60

# MCP Toolbox over stdio.
mcp_server:
  type: stdio
  command: /path/to/toolbox
  args: ["--config", "/path/to/tools.yaml", "--stdio"]

num_trials: 1
runners:
  eval_runners: 4
  sqlexec_runners: 10

scorers:
  agent_steps: null
  token_consumption: null
  end_to_end_latency: null
  tool_call_latency: null
  llmrater:
    model_config:
      generator: gcp_vertex_gemini
      vertex_model: gemini-2.5-flash
      gcp_project_id: my-project
      gcp_region: us-central1

reporting:
  csv:
    output_directory: results
```

Run it:

```bash
export EVAL_CONFIG=run_adk_toolbox.yaml
./evalbench/run.sh
```

`model_config` can be inline (as above) or a path to a model config YAML.

---

## Configuration reference

Settings can go in `model_config`. MCP server and agent behavior settings can also go at the top level of the run config, where they override `model_config`. This makes it easy to keep one model config and vary the tools per run.

### Model settings

| Key | Default | Description |
|---|---|---|
| `generator` | | Must be `adk_data_agent`. |
| `vertex_model` (or `model`) | `gemini-2.5-flash` | Agent model. A `claude-*` name selects Claude on Vertex AI. |
| `model_provider` | inferred | Set to `claude` to force Claude regardless of the model name. |
| `gcp_project_id`, `gcp_region` | env | Vertex AI project and region for Gemini. Not needed if `GEMINI_API_KEY` is set. `gemini-3*` models always use the `global` location. |
| `claude_project_id`, `claude_region` | `gcp_*` | Vertex AI project and region for Claude. They fall back to `gcp_project_id` / `gcp_region`, and the region finally to `global`. |
| `tool_search` | off | Anthropic tool search for Claude: `bm25`, `regex`, or off. Setting it for a Gemini model is an error. |
| `max_output_tokens` | `4096` | Max output tokens per Claude call. |
| `execs_per_minute` | | Standard EvalBench rate limit for the generator. |

### MCP servers

Configure one server with `mcp_server` or several with `mcp_servers` (a list, or a map of name to server).

| Form | Example |
|---|---|
| stdio | `{type: stdio, command: /path/to/toolbox, args: ["--config", "tools.yaml", "--stdio"]}` |
| HTTP | `{type: http, url: "http://127.0.0.1:5000/mcp", headers: {...}}` (streamable HTTP) |
| SSE | `{type: sse, url: "http://127.0.0.1:5000/sse"}` |
| Toolbox shorthand | `toolbox_config: tools.yaml` (plus optional `toolbox_bin`), which starts `toolbox --config tools.yaml --stdio` |
| String | A `.yaml` path is treated as a Toolbox config over stdio; anything else as an HTTP URL. |

| Key | Description |
|---|---|
| `tool_filter` | Allowlist of tool names (list or comma-separated string), applied to all servers or per server. |
| `tool_name_prefix` | Per server: prefix added to that server's tool names. |
| `env`, `cwd` | Per stdio server: extra environment variables and working directory. |
| `timeout` | Per server: MCP connection timeout in seconds (defaults to the top-level `timeout`). |
| `toolbox_bin` | Toolbox binary used by the shorthand forms. Defaults to `toolbox` on `PATH`. |

### Agent behavior

| Key | Default | Description |
|---|---|---|
| `judge_mode` | `tool_result` | `tool_result` or `sql`. See [Judge modes](#judge-modes). |
| `system_instruction` | built-in | Replaces the default system instruction. See [Customizing the agent prompt](#customizing-the-agent-prompt). |
| `base_prompt` | | Text added after the system instruction. `model_config` only. |
| `allow_disambiguation` | | Let the agent ask a clarification question instead of answering. Only useful with `orchestrator: dataagent` and a virtual user. |
| `timeout` | `60` | Default MCP connection timeout in seconds for all servers. |

---

## Customizing the agent prompt

The agent's system instruction is the prompt it starts every conversation with. The question itself comes from each dataset item's `nl_prompt` and is sent as the user message.

The instruction is assembled in this order:

1. `system_instruction` if set, otherwise the built-in instruction for the current `judge_mode`.
2. A "do not ask a clarification question" line, when `allow_disambiguation` is off.
3. `base_prompt`, if set.

Use `base_prompt` to add context (units, business rules, tool preferences) while keeping the built-in instruction, and `system_instruction` to replace it entirely:

```yaml
model_config:
  generator: adk_data_agent
  vertex_model: gemini-2.5-flash
  gcp_project_id: my-project
  gcp_region: us-central1
  system_instruction: |
    You are a data analyst for the superhero database.
    Answer only by calling the provided tools. Prefer one tool call when possible.
  base_prompt: |
    Heights are in cm and weights in kg.
```

Notes:

- `system_instruction` can also be set at the top level of the run config, where it overrides `model_config`. `base_prompt` is only read from `model_config`.
- In `judge_mode: sql`, a custom `system_instruction` must still tell the agent to end with the JSON block (`generated_sql`, `disambiguation_question`, `nl_response`); otherwise no SQL can be extracted. To keep the built-in JSON instructions, use `base_prompt` instead.

---

## Judge modes

**`tool_result` (default).** The agent answers by calling tools. The result of the last tool call is compared with the golden SQL result. The final natural-language text is kept in `nl_response` but isn't graded. Because only the last call is graded, an agent that finds the right answer and then keeps exploring is scored on its last call.

**`sql`.** The agent is asked to end with a JSON object containing `generated_sql` (or a `disambiguation_question`). EvalBench executes that SQL and scores it like any NL2SQL generator. Use this for agents that write SQL themselves, for example with an `execute_sql` tool.

---

## What gets recorded

Per eval item, in addition to the standard NL2SQL fields:

| Field | Content |
|---|---|
| `generated_sql` | The tool trajectory (`[MCP Tool Calls] ...`), with each call's arguments and any error. |
| `generated_result` | Rows from the last tool call. |
| `generated_error` | Tool error, if the last tool call failed. |
| `nl_response` | The agent's final text. |
| `tool_call_count`, `token_consumption` | Feed the `agent_steps` and `token_consumption` scorers. |
| `eval_results.conversation_history` | Per-turn agent stats, including tool search requests for Claude. |

---

## Using Claude and tool search

```yaml
model_config:
  generator: adk_data_agent
  vertex_model: claude-opus-4-6
  claude_project_id: my-claude-project
  claude_region: global
  tool_search: bm25            # bm25 | regex | off
  max_output_tokens: 4096
```

With `tool_search` on, every MCP tool is sent with `defer_loading` and Claude searches for the tools it needs, so tool schemas aren't resent on every call. This mainly helps with large tool catalogs; with a few dozen tools, each search is an extra round trip and can cost more than it saves. Tool searches are recorded but not counted as tool calls.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Both gcp_project_id and gcp_region must be set` | Set both for Gemini on Vertex AI, or export `GEMINI_API_KEY`. |
| `Claude on Vertex requires claude_project_id or gcp_project_id` | Set one of them for Claude models. |
| `tool_search is only supported for Claude models` | Remove `tool_search` or switch to a Claude model. |
| Agent sees no tools | Check the `toolbox` path and `tools.yaml`, and that `tool_filter` matches real tool names. Run the stdio command by hand to see Toolbox errors. |
| Correct numbers scored as wrong | Check the tool's column names match the golden SQL's; values are type-aligned per column name. |
