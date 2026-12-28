# Run Configuration

This YAML configuration file specifies an evaluation run on EvalBench. It outlines all the necessary components for running experiments—from specifying the dataset and database connection details to defining prompt generation, setup/teardown processes, scoring strategies, and reporting mechanisms. Below is a detailed breakdown of each section in the configuration file.

The sections below are written around NL2SQL runs, which is the default. Agentic runs use the same file with a scenario-based dataset and an agent orchestrator — see [agentic evaluations](/docs/agentic-evals.md) and the [agentic dataset format](/docs/configs/agentic-dataset-config.md).

## 1. Dataset / Evaluation Items

This section defines the primary resources used during evaluation, including the dataset containing prompts and golden SQL queries, the database configuration, and the SQL dialect used.

| **Key**           | **Required** | **Description**                                                                                                                                       |
| ----------------- | ------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `dataset_config`  | Yes          | Path to the JSON file that contains the list of prompts, golden SQL queries, and evaluation attributes for the run. Please see [dataset-config documentation](/docs/configs/dataset-config.md) for more info, or the [agentic dataset format](/docs/configs/agentic-dataset-config.md) for scenario-based agent runs.                                      |
| `database_configs` | Yes          | A list of paths to the YAML files that provide the database connection details. Please see [db-config documentation](/docs/configs/db-config.md) for more info. You can include multiple database_configs (i.e. one for sqlite, one for mysql) to run evals in parallel.                                                                                                                                                     |
| `dialects`         | Optional          | Specifies the SQL dialects (e.g., `mysql`, `postgres`, `sqlite`). This filters the dataset to the provided list. If not provided, all dialects found in the dataset_config json file will be used. Please see [db-config documentation](/docs/configs/db-config.md) for the list of currently supported dialects and please feel free to contribute additional dialects. |
| `databases`         | Optional          | Specifies the databases (e.g., `db_blog`, `california_schools`, etc.). This filters the dataset to the provided list of databases and ignores all other evals. If not provided, all databases found in the dataset_config json file will be tried. |
| `query_types`         | Optional          | Specifies the query_types (`dql`, `dml`, `dd`). This filters the dataset to the list of evals that are of the query_types provided. If not provided, all eval types (dql, dml and ddl) found in the dataset_config json file will be tried. |
| `dataset_format`      | Conditional (if needed) | Defines the dataset format, with `evalbench-standard-format` as the default. For BIRD datasets, it must be set to `bird-standard-format`. For scenario-based agent runs use `agent-format` (orchestrator `agent`) or `gemini-cli-format` (orchestrator `geminicli`); other supported values are `bird-interact-format`, `cortado-format`, and `dea-format`.|
| `num_trials`      | Optional     | Number of trials to run for each prompt (NL2SQL) or scenario (agent runs). Defaults to 1. See the [`num_trials` examples](#num_trials-examples). |
| `scenarios`      | Optional     | A list of specific scenario IDs to run (applies to scenario-based agentic datasets like `gemini-cli-format`, and to `evalbench-standard-format` matched against item `id`). Defaults to empty (runs all scenarios). |
| `scenario_pattern` | Optional     | A glob pattern of scenario IDs to run (applies to scenario-based agentic datasets, and to `evalbench-standard-format` matched against item `id`). Defaults to None (runs all scenarios). |
| `eval_case_timeout` | Optional     | Maximum execution duration allowed per individual scenario (e.g. `'300s'`, `'5m'`, `'1h30m'`). Applicable to scenario-based agent evaluations. |

### `num_trials` examples

**NL2SQL run.** Each `dql` prompt runs 2 times. Prompts of other query types run once. See [datasets/bat/example_run_config.yaml](/datasets/bat/example_run_config.yaml).

```yaml
dataset_config: datasets/bat/prompts.json
num_trials: 2
```

**Agent run.** The full suite runs 2 times in one job, one trial after another. The value must be an integer of 1 or more.

```yaml
dataset_config: datasets/claude-code-tools/claude-code.evalset.json
dataset_format: agent-format
orchestrator: agent
num_trials: 2
```

A scenario can set its own `num_trials` in the evalset to run in fewer trials. It cannot run in more trials than the run config allows. In this example, the scenario creates a Cloud SQL instance, so it runs only in the first trial. The other fields of the scenario are left out.

```json
{
  "id": "create-instance",
  "starting_prompt": "Create a Cloud SQL instance.",
  "num_trials": 1
}
```

With `num_trials: 2` in the run config, this scenario and a scenario `list-instances` give these result rows. The `id` column is named `eval_id` in `evals.csv`.

| `id` | `prompt_id` | `trial_index` |
| ---- | ----------- | ------------- |
| `list-instances_trial_0` | `list-instances` | 0 |
| `list-instances_trial_1` | `list-instances` | 1 |
| `create-instance_trial_0` | `create-instance` | 0 |

With `num_trials: 1`, the `id` is unchanged and the rows have no `prompt_id` or `trial_index`.

EvalBench does not reset cloud resources between trials. Set `num_trials: 1` on each scenario that creates or changes a cloud resource.

With `num_trials` above 1, an agent run also stores the pass rate and flakiness of each scenario. The `csv` reporter writes them to `run_stats.csv`, and the `bigquery` reporter writes them to the `run_stats` table. See [Stats across trials](/docs/agentic-evals.md#stats-across-trials). To select a value, see [How to select `num_trials`](/docs/agentic-evals.md#how-to-select-num_trials).

---

## 2. Prompt and Generation Modules

This section sets up the configurations for the model and prompt generator used to produce SQL queries from natural language.

| **Key**            | **Required** | **Description**                                                                                                                                                           |
| ------------------ | ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `model_config`     | Yes          | Path to the YAML configuration file for the model that will be used for SQL generation. Please see [model-config documentation](/docs/configs/model-config.md) for additional information on model_config configurations.                                                                                   |
| `prompt_generator` | Yes          | Identifier for the prompt generator module (e.g., `'SQLGenBasePromptGenerator'`), which is responsible for generating the necessary prompts for SQL generation. Please see and edit [generators](/evalbench/generators/prompts/__init__.py) for additional prompts.          |

## 3. Setup / Teardown Configuration (Optional for DDL Testing)

This is an optional bit helpful for automating the database setup and teardown process for evaluation. It is however required for running evaluations with DDLs. The `setup_directory` provides the path to the SQL setup/teardown files that will allow setting up a database before each evaluation run to ensure consistent data and schemas on every run for proper A/B testing. While these are only required for running evals that include DDL, they are highly recommended for any eval instance.
<br>

| **Key**           | **Required** | **Description**                                                                                                                                                                                                                                                                                                                                                                                                       |
| ----------------- | ------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `setup_directory` | No*         | See description and requirements below. |

> *Note: This configuration is required when performing DDL evaluations but can be ommited for DQL and DML evaluations if the database is already setup.

### Requirements
The setup directory should include a subdirectory matching the specified database (e.g. `db_blog`) and each DB should have subdirectories for each dialect (e.g. `mysql`) it supports.
These directories must include the following 3 files:
 - `pre_setup.sql`: Prepares the environment (e.g., disabling checks).
 - `setup.sql`: Performs the actual setup operations.
 - `post_setup.sql`: Re-enables any checks or constraints.

The folder structured is described in detail below.

Additionally, you may optionally include a `data` subdirectory for setting up the database content from CSV files. The `data` subdirectory must include .csv files which are named after the tables in the schema for data insertion. This allows creating and maintaining one csv file that inserts and fills up databases across dialects rather than specifying insertions in setup.sql.

Here's an example of the directory structure:
```
setup_directory/
├── db_blog/
│   ├── mysql/
│   │   ├── pre_setup.sql
│   │   ├── setup.sql
│   │   ├── post_setup.sql
│   ├── postgres/
│   │   ├── pre_setup.sql
│   │   ├── setup.sql
│   │   ├── post_setup.sql
│   ├── data/
│   │   ├── table_one_data.csv
│   │   ├── table_two_data.csv
│   │   ├── table_three_data.csv
```

### Setup and teardown scripts

`set_up_script` and `tear_down_script` run a bash script before and after the evaluation, for example to create and delete cloud resources. They do not depend on `setup_directory`.

| **Key** | **Required** | **Description** |
| ------- | ------------ | --------------- |
| `set_up_script` | Optional | Path to a bash script that runs before the evaluation. |
| `tear_down_script` | Optional | Path to a bash script that runs after the evaluation. |
| `script_timeout` | Optional | Time limit for each script (e.g. `'300s'`, `'30m'`). At the limit, EvalBench stops the script and its child processes (on Windows, only the script). Defaults to no limit for a local run. In gRPC service mode, `EVALBENCH_SCRIPT_TIMEOUT_SECONDS` (default `1800`, i.e. `30m`) sets both the default and the maximum cap. |

EvalBench runs each script as `bash <script> <directory>`. It writes the script output to `setup_execution.log` or `teardown_execution.log` in that directory. The directory and the result of a failure depend on the mode:

| | **Local run** | **gRPC service mode** |
| --- | --- | --- |
| Directory | `<output_directory>/<job_id>` of the `csv` reporter (default `results/<job_id>`) | `/tmp_sessions/<session_id>` |
| `set_up_script` exits with a non-zero code or reaches `script_timeout` | EvalBench logs the error and runs the evaluation. | The run fails with `FAILED_PRECONDITION`. The evaluation and `tear_down_script` do not run. |
| `tear_down_script` runs | After the evaluation, also if the evaluation fails. | After evaluation and reporting finish, before the incomplete-result check. If setup succeeds, the server also attempts teardown on errors, cancellation, or an RPC deadline. |

In both modes:
 - If a script file does not exist, EvalBench logs an error and continues.
 - The exit code of `tear_down_script` does not change the result of the run.

If the caller cancels `Eval` or its deadline expires, the server signals case cancellation. It waits for submitted work before teardown. If cleanup takes more than 5 seconds, it continues in the background with the session locked. The 8-hour active-session limit still applies. Server termination can interrupt cleanup.

In gRPC service mode, the scripts do not run with the `grpc_proxy` and `agent_grpc_proxy` generators.

## 4. Scorer Related Configurations

The `scorers` section defines which scoring strategies run against each evaluation. The YAML key selects the scorer and the value is that scorer's configuration; scorers needing no options take `null` or `{}`. Scorers are additive — each one reports as its own row in CSV and BigQuery output.

```yaml
scorers:
  exact_match: null
  regexp_matcher:
    regexp_string_list: ["^SELECT"]
  llmrater:
    model_config: datasets/model_configs/gemini_4_neon_model.yaml
```

**See the [scorer reference](/docs/scorers.md) for the full catalog and every configuration option.** The scorers most relevant to NL2SQL runs are:

| **Scorer Key** | **Description** |
| :--- | :--- |
| `exact_match` | Whether the generated query's execution result exactly matches the golden result. |
| `recall_match` | Precision and recall between generated and expected results, ignoring `None` and duplicates. |
| `set_match` | Execution accuracy as defined by the BIRD methodology. |
| `executable_sql` | Whether the generated query executes without error at all. |
| `returned_sql` | Whether the output contains actual SQL rather than only comments. |
| `regexp_matcher` | Whether the generated query matches supplied regex patterns. |
| `llmrater` | LLM comparison of golden and generated execution results. Requires `model_config`. |
| `python_scorer` | Delegates to an external Python script — [custom scorers](/docs/scorers.md#custom-scorers). |

Multi-trial consistency scorers (`exact_match_consistency`, `llm_consistency`) require `num_trials` greater than 1 — see [multi-trial consistency scorers](/docs/scorers.md#multi-trial-consistency-scorers). For agent runs, see [agentic scorers](/docs/scorers.md#agentic-scorers).

## 5. Reporting Configurations

The `reporting` section specifies how and where the evaluation results will be reported, supporting both local CSV output and Google BigQuery integration.

| **Key**    | **Required** | **Description**                                                                                                                                                  |
| ---------- | ------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `truncate_execution_outputs`| Optional (defaults to 250 rows)          | This allows overriding the truncation of outputs in reporting (CSVs, BQ) to the number of rows specified. This affects the following reporting fields: `generated_result`, `golden_result`, `golden_eval_results` `eval_results`. This prevents logging incredibly large results with potentially thousands or millions of rows. *NOTE: This does not affect any logic other than reporting.* |
| `csv`      | Optional     | Configuration for CSV reporting. <br>**Subkey:** `output_directory` specifies the directory where CSV results will be saved (e.g., `'results'`).          |
| `bigquery` | Optional     | Configuration for reporting to Google BigQuery via streaming inserts (`tabledata.insertAll`). <br>**Subkeys:** `gcp_project_id` specifies the Google Cloud Project ID for BigQuery integration (e.g., `my_cool_gcp_project`). `dataset_id` overrides the BigQuery dataset (`<project>.<dataset_id>`), defaulting to `evalbench`. `dataset_location` sets the dataset region, defaulting to `US`. `chunk_size` sets the maximum rows per streaming batch, defaulting to `500`. |

---
> bigquery project_id: You can globally set your GCP project_id using the environment variables `EVAL_GCP_PROJECT_ID` or identify it separately.

> `ignore_reporting_errors` (top-level run config key, optional, defaults to `false`): By default, `EvalService` (`Eval`, `Interact`, and `AgentInteract`) isolates reporter and per-table write failures so healthy tables and reporters still flush, then fails the RPC if any reporter errored. Set `ignore_reporting_errors: true` to opt into best-effort `OK` responses containing `summary["reporting_errors"]` (for `Eval`, also requires `summary_in_response: true`).

> **Secret redaction:** EvalBench redacts results before `bigquery`, `csv`, or delegated remote reporters write them. It replaces detected private keys with `[REDACTED_PRIVATE_KEY]` and common OAuth, bearer, or provider tokens with `[REDACTED_TOKEN]`.
> It recognizes plain, escaped, and truncated PEM blocks, JSON `private_key` values, ASN.1 and OpenSSH prefixes, and base64 or hex-encoded key headers.
> Redaction preserves public certificates, JSON validity, and NDJSON record boundaries in `conversation_history` and `stdout`. When EvalBench rewrites JSON, it uses compact formatting and can round high-precision decimals.
>
> `gcs_artifacts` uploads raw workspace files without redaction.

### BigQuery streaming notes

- **Tables and quota:** `bigquery` appends rows to `configs`, `results`, `scores`, `summary`, and (for multi-trial agent runs) `run_stats` using streaming inserts (`tabledata.insertAll`) rather than batch load jobs, avoiding BigQuery's 1,500 load-jobs-per-table daily limit. Note that streaming inserts are billed per GB ingested and require `bigquery.tables.updateData` (plus `bigquery.datasets.create`, `bigquery.tables.create`, and `bigquery.tables.update` when auto-creating or evolving tables).
- **Schema evolution and retries:** Missing tables are created automatically and new top-level columns are appended via `update_table`. Transient transport errors retry with a 30 s per-request timeout and 120 s deadline (excluding `SSLError`), and post-DDL streaming cache lag (`404 NotFound` or verified `no such field`) retries up to 120 s using stable per-row `insertId` values for best-effort deduplication. Missing fields absent from the server schema (such as unknown nested `RECORD` subfields) fail immediately.
- **Batch limits:** EvalBench limits each batch to `chunk_size` rows and 8 MiB of serialized data, below BigQuery's 10 MB `insertAll` limit.
- **Oversized rows:** If a row exceeds 8 MiB after redaction, EvalBench shortens the largest non-repeated `STRING` values first. For a single JSON value, it tries compact JSON before truncation. If the value still exceeds the available space, EvalBench stores a preview as a JSON string, even for objects and arrays. For multiple NDJSON records, truncation can cut a record. EvalBench marks truncated text with `... [truncated for BigQuery streaming size limit]` and logs a warning.
- **Skipped rows:** EvalBench does not shorten native `JSON`, `RECORD`, or `REPEATED` fields. If a row still exceeds 8 MiB, `store()` writes the other valid rows and raises `RuntimeError` with the skipped rows.
- **Numeric columns in `summary` and `scores`:** To match historical schemas, `metric_score`, `totalLatencyMs`, `total_results_count`, and `correct_results_count` round fractional floats to `INTEGER`; multi-trial suite stats (`pass_rate`, `interval_low`, `interval_high`, `flakiness`, `confidence`, `flaky_scenarios`, `trial_min`, `trial_median`, `trial_max`) stay numeric; other non-repeated float columns are inferred as `STRING`. The `score` column of a new `scores` table is always `STRING`, even if the first run has only whole scores. Exact whole floats (from nullable pandas integer columns widened to `float64`) convert losslessly to `INTEGER`; fractional floats in other `INTEGER` columns are not rounded.

## 6. Containerized Execution (Optional)

For batch `agent` or `geminicli` runs, set `containerization: true` (or `containerization: {enabled: true}`). Each scenario or trial runs in a separate Kubernetes Job on GKE. The default is `false`.

Choose a run config for your generator: [Antigravity CLI](/datasets/agy-cli-tools/example_run_containerized_config.yaml), [Claude Code](/datasets/claude-code-tools/example_run_containerized_config.yaml), [Codex CLI](/datasets/codex-cli-tools/example_run_containerized_config.yaml), or [Gemini CLI](/datasets/gemini-cli-tools/example_run_containerized_config.yaml).

In a remote run config, you can only enable or disable `containerization`. You can also set `eval_case_timeout` at the top level. The eval server controls worker pools, concurrency, resources, Job timeouts, image, namespace, and service account. See [containerized eval cases](/docs/containerized_evals.md) for cluster setup and limits.

## Example Configuration Snippet

Below is an example snippet of how this configuration file might appear:

```yaml
############################################################
### Dataset / Eval Items
############################################################
dataset_config: datasets/bat/prompts.json
database_config: datasets/bat/db_configs/mysql.yaml
dialect: mysql

############################################################
### Prompt and Generation Modules
############################################################
model_config: datasets/model_configs/gemini_4_neon_model.yaml
prompt_generator: 'SQLGenBasePromptGenerator'

############################################################
### Optional - Setup / Teardown related configs (Required for testing DDL)
############################################################
setup_directory: datasets/bat/setup

############################################################
### Scorer Related Configs
############################################################
scorers:
  exact_match: null
  returned_sql: null
  regexp_matcher: null
  llmrater:
    model_config: datasets/model_configs/gemini_4_neon_model.yaml
  recall_match: null
  set_match: null

############################################################
### Reporting Related Configs
############################################################
reporting:
  truncate_execution_outputs: 250
  csv:
    output_directory: 'results'
  bigquery:
    gcp_project_id: my_cool_gcp_project
    dataset_id: evalbench # Optional, defaults to 'evalbench'
```
