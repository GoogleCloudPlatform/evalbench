# NL2SQL Model Configuration

This YAML configuration file defines the parameters for the generation model used in the NL2SQL project. **This configuration is completely configurable to whatever the generator needs.** Depending on the generator you choose, additional keys may be required. For example, the keys in the *GCP Specific Configuration* section are required only when using generators such as `gcp_vertex_claude` or `gcp_vertex_gemini`.

> *NOTE:* There can only be one generator (LLM connection) instance per model_config file. In other words, if you have an LLM Rater and a SQL Generator that are both using the same model_config, the quota will at max be the `execs_per_minute` provided in the YAML config for this file. If you want to have separate generators and separate quotas for different modules, but for the same exact model_config, you must duplicate the file so it has a different path (path is used as key).

## General Generator Configuration

These settings are passed to all generators, regardless of the specific engine used.

| **Key**            | **Required** | **Default Value** | **Description**                                                                                                                                                                    |
| ------------------ | ------------ | ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `generator`        | Yes          | N/A               | Specifies the generation engine. This configuration is completely customizable based on the generator's needs.                                                                                                                                                                             |
| `base_prompt`      | Optional     | `""`              | An optional starting prompt or seed text for the model. An empty string indicates no additional prompt is provided by default.                                                                                                                                                                           |
| `max_tokens`       | Optional     | N/A               | Specifies the maximum number of tokens the model can generate in a single output.                                                                                                                                                                            |
| `execs_per_minute` | Optional     | `60`              | Sets the maximum number of executions allowed per minute. If not provided, it defaults to `60`. This helps throttle the rate of query generation.                                                                                                                                                                        |
| `max_attempts`     | Optional     | `3`               | Specifies the maximum number of attempts for query generation in case of failures. Defaults to `3` if not provided.                                                                                                                                                                          |

## GCP Specific Configuration

These settings are **required only** for generators that utilize Google Cloud Vertex AI, such as `gcp_vertex_claude` and `gcp_vertex_gemini`. They are not needed for other generators.

| **Key**           | **Required**                           | **Default Value**              | **Description**                                                                                                                                                                           |
| ----------------- | ------------------------------------------ | ------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `vertex_model`    | Required for `gcp_vertex_claude`, `gcp_vertex_gemini`   | ''  | The identifier for the specific model deployed on Vertex AI, including version or timestamp details.                                                                                                                                                                                  |
| `gcp_project_id`  | **Required*** for `gcp_vertex_claude`, `gcp_vertex_gemini`   | ''                             | The Google Cloud Project ID that hosts your Vertex AI resources.                                                                                                                                                                                |
| `gcp_region`      | **Required*** for `gcp_vertex_claude`, `gcp_vertex_gemini`   | ''                             | The Google Cloud region where the Vertex AI service is deployed.                                                                                                                                                                                 |

> Required*, you can globally set your GCP project_id and gcp_region using the environment variables `EVAL_GCP_PROJECT_ID` and `EVAL_GCP_PROJECT_REGION`. 

## Agent Runtime (Gemini Enterprise Agent Platform) Configuration

These settings are **required only** for the `agent_runtime` generator, which connects to a live deployed Agent Runtime (Gemini Enterprise Agent Platform) instance.

| **Key**           | **Required** | **Default Value** | **Description**                                                                                                                                                                    |
| ----------------- | ------------ | ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `resource_name`   | Yes          | N/A               | The fully-qualified resource ID of the deployed Agent Engine resource, e.g. `projects/<GCP_PROJECT>/locations/<REGION>/reasoningEngines/<RESOURCE_ID>`.                            |
| `gcp_project_id`  | Optional     | `""`              | The Google Cloud Project ID that hosts your Vertex AI resources. Can also be set via `EVAL_GCP_PROJECT_ID` environment variable.                                                   |
| `gcp_region`      | Optional     | `""`              | The Google Cloud region where the Vertex AI service is deployed. Can also be set via `EVAL_GCP_PROJECT_REGION` environment variable.                                               |

## Important Notes

- **Customization:** This configuration is fully customizable to the needs of the selected generator. You can add or remove keys as necessary.
- **Generator Specifics:** When using generators like `gcp_vertex_claude` or `gcp_vertex_gemini`, ensure that the GCP specific settings are provided. For other generators, these keys may be omitted.
- **Prompt Customization:** Use `base_prompt` to provide initial context or instructions to the model if needed; otherwise, it can remain empty.
- **Token Limits:** Adjust `max_tokens` based on the complexity and expected length of responses. A higher token limit allows for more detailed output but may also increase computational costs.
- **Rate Limiting & Retries:** The `execs_per_minute` and `max_attempts` keys help control the query generation process, ensuring that you can stay below project quota limits.
- **Custom generator class:** `generator_class` names a Python class (`module:ClassName`) that EvalBench loads in place of a built-in generator.
  - On the eval server and in a case container, the config comes from a client. There, EvalBench loads a custom class only from the modules in `EVALBENCH_CUSTOM_CLASS_MODULES` (comma-separated). A module in the list also permits its submodules. The default is empty, so these processes load no custom class.
  - A containerized run (`containerization: true`) does not accept `generator_class` for the agent model config.


## Example Configurations

Below are examples of the YAML configuration files:

### Gemini Model Example
```yaml
# General Generator Configuration
generator: gcp_vertex_gemini
base_prompt: ""
max_tokens: 1024
execs_per_minute: 60
max_attempts: 3

# GCP Specific Configuration (Required for gcp_vertex_claude and gcp_vertex_gemini)
gcp_project_id: my_cool_gcp_project
gcp_region: us-east5
vertex_model: gemini-2.0-pro-exp-02-05
```

### Agent Runtime Example
```yaml
# General Generator Configuration
generator: agent_runtime
execs_per_minute: 10
max_attempts: 3

# Agent Runtime Configuration (Required for agent_runtime)
resource_name: "projects/my-gcp-project/locations/us-central1/reasoningEngines/1234567890"
gcp_project_id: "my-gcp-project"
gcp_region: "us-central1"
```
