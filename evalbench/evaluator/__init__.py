from container.config import containerization_requested
from evaluator.orchestrator import Orchestrator
from evaluator.oneshotorchestrator import OneShotOrchestrator
from evaluator.cortadoorchestrator import CortadoOrchestrator
from evaluator.interactorchestrator import InteractOrchestrator
from evaluator.dataagentorchestrator import DataAgentOrchestrator
from evaluator.agentorchestrator import AgentOrchestrator
from evaluator.streamingorchestrator import StreamingOrchestrator
from evaluator.dataengineeringagentorchestrator import (
    DataEngineeringAgentOrchestrator,
)
from evaluator.mcp_readability import McpReadabilityOrchestrator
import logging


def get_orchestrator(config, db_configs, setup_config, report_progress=False):
    orchestrator_type = config.get("orchestrator", "oneshot")
    if (
        containerization_requested(config)
        and orchestrator_type not in ("geminicli", "agent")
    ):
        raise ValueError(
            f"containerization.enabled is only supported for 'agent' and "
            f"'geminicli' orchestrators, got {orchestrator_type!r}. "
            f"Set `containerization.enabled: false` to run in-process."
        )
    if orchestrator_type == "oneshot":
        return OneShotOrchestrator(config, db_configs, setup_config, report_progress)
    elif orchestrator_type == "interact":
        return InteractOrchestrator(config, db_configs, setup_config, report_progress)
    elif orchestrator_type == "dataagent":
        return DataAgentOrchestrator(config, db_configs, setup_config, report_progress)
    elif orchestrator_type in ("geminicli", "agent"):
        return AgentOrchestrator(config, db_configs, setup_config, report_progress)
    elif orchestrator_type == "cortado":
        return CortadoOrchestrator(config, db_configs, setup_config, report_progress)
    elif orchestrator_type == "dea":
        return DataEngineeringAgentOrchestrator(
            config, db_configs, setup_config, report_progress
        )
    elif orchestrator_type == "mcp_readability":
        return McpReadabilityOrchestrator(
            config, db_configs, setup_config, report_progress
        )
    else:
        return Orchestrator(config, db_configs, setup_config, report_progress)


def get_streaming_orchestrator(config, db_configs, setup_config, report_progress=False):
    if containerization_requested(config):
        raise ValueError(
            "containerization.enabled is not supported for streaming "
            "evaluations. Set `containerization.enabled: false` to run "
            "in-process."
        )
    return StreamingOrchestrator(config, db_configs, setup_config, report_progress)
