import logging
from .alloydb_ai_nl import AlloyDBGenerator
from databases import DB
from generators.models.generator import QueryGenerator
from .gemini import GeminiGenerator
from .passthrough import NOOPGenerator
from .claude import ClaudeGenerator
from .querydata import QueryData
from .query_data_api import QueryDataAPIGenerator
from .gemini_cli import GeminiCliGenerator
from .claude_code import ClaudeCodeGenerator
from .codex_cli import CodexCliGenerator
from .gcp_data_engineering_agent import DataEngineeringAgentGenerator
from .agy_cli import AgyCliGenerator
from .mcp_tools import McpToolsGenerator
from .noop_agent import NoopAgentGenerator
from .agent_runtime import AgentRuntimeGenerator
from util.class_loader import load_custom_class
from util.config import load_yaml_config
from util.context import rpc_id_var

# Backward compatibility alias
_load_custom_class = load_custom_class


def _get_grpc_proxy(config):
    from .grpc_proxy import GrpcProxyModel
    # The session ID comes from the RPC context, not from the model config.
    return GrpcProxyModel(config, session_id=rpc_id_var.get(None))


def _get_agent_grpc_proxy(config):
    from .agent_grpc_proxy import AgentGrpcProxyGenerator
    # The session ID comes from the RPC context, not from the model config.
    return AgentGrpcProxyGenerator(config, session_id=rpc_id_var.get(None))


def get_generator(global_models, model_config_path: str, db: DB = None):
    """Initializes and returns a model generator instance.

    If 'generator_class' is specified in config, the custom class is
    dynamically loaded and instantiated with config. Custom generator
    classes do not need to inherit from QueryGenerator, but must implement
    the duck-typed interface expected by EvalBench (notably generate).
    """
    with global_models.get("lock"):
        global_model_configs = global_models.get("registered_models")
        if model_config_path in global_model_configs:
            return global_model_configs[model_config_path]

        config = load_yaml_config(model_config_path)
        # Create a new model_config
        generators = {
            "gcp_vertex_gemini": lambda: GeminiGenerator(config),
            "gcp_vertex_claude": lambda: ClaudeGenerator(config),
            "noop": lambda: NOOPGenerator(config),
            "alloydb_ai_nl": lambda: AlloyDBGenerator(db, config),
            "querydata": lambda: QueryData(config),
            "query_data_api": lambda: QueryDataAPIGenerator(config),
            "grpc_proxy": lambda: _get_grpc_proxy(config),
            "agent_grpc_proxy": lambda: _get_agent_grpc_proxy(config),
            "gemini_cli": lambda: GeminiCliGenerator(config),
            "claude_code": lambda: ClaudeCodeGenerator(config),
            "codex_cli": lambda: CodexCliGenerator(config),
            "data_engineering_agent": lambda: DataEngineeringAgentGenerator(config),
            "agy_cli": lambda: AgyCliGenerator(config),
            "mcp_tools": lambda: McpToolsGenerator(config),
            "noop_agent": lambda: NoopAgentGenerator(config),
            "agent_runtime": lambda: AgentRuntimeGenerator(config),
        }
        generator = config.get("generator")
        generator_class = config.get("generator_class")

        if generator_class:
            if generator and generator != "custom":
                logging.warning(
                    f"Using custom generator class '{generator_class}' "
                    f"(overriding generator '{generator}')."
                )
            model = _load_custom_class(generator_class)(config)
        elif generator == "custom":
            raise ValueError(
                "generator 'custom' specified, but 'generator_class' is missing from"
                " model config."
            )
        elif generator not in generators:
            raise ValueError(f"Unknown Generator {generator}")
        else:
            model = generators[generator]()

        global_model_configs[model_config_path] = model
    return model
