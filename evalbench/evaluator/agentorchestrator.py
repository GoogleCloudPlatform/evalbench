from evaluator.orchestrator import Orchestrator
import uuid
import datetime
import logging
import tempfile
import json
from container.config import (
    containerization_requested,
    load_containerization_config,
)
from dataset.evalgeminicliinput import EvalGeminiCliRequest
from evaluator.agentevaluator import AgentEvaluator
from reporting.runstats import check_pass_thresholds


class AgentOrchestrator(Orchestrator):
    # A failed reset stops the job, even if every completed trial passed.
    fails_rpc_when_incomplete = True

    def __init__(
        self,
        config,
        db_configs,
        setup_config,
        report_progress=False,
    ):
        self.config = config
        # An invalid pass_threshold must stop the job before the trials run.
        check_pass_thresholds(config.get("scorers"))
        self.db_configs = db_configs
        self.setup_config = setup_config
        self.job_id = f"{uuid.uuid4()}"
        self.run_time = datetime.datetime.now()
        self.total_eval_outputs = []
        self.total_scoring_results = []
        self.reporting_total_evals_done = 0
        self.report_progress = report_progress
        # Reporting writes this to configs.csv.
        self.agent_version = None
        # True when the server kill switch forced a containerized run config
        # to execute in-process, so reporting reflects the effective mode.
        self.containerization_disabled_by_env = False
        # Set if the job is incomplete: it stopped before all trials ran, or
        # a containerized case produced no result. The results that exist
        # are still reported.
        self.incomplete_reason = None
        # The number of trials that each scenario id must run in. The run
        # stats use it to find the trials that did not run.
        self.expected_trials = {}

    def evaluate(self, dataset: list[EvalGeminiCliRequest]):
        evaluator = self._get_evaluator()
        eval_outputs, scoring_results = evaluator.evaluate(
            dataset, self.job_id, self.run_time
        )
        # Read after evaluate: the containerized evaluator only learns the
        # version from what its case containers report.
        self.agent_version = evaluator.agent_version
        self.incomplete_reason = evaluator.incomplete_reason
        self.expected_trials.update(evaluator.expected_trials)
        self.total_eval_outputs.extend(eval_outputs)
        self.total_scoring_results.extend(scoring_results)

    def _get_evaluator(self):
        """Picks the in-process or the containerized evaluator.

        With `containerization.enabled: true` every scenario runs in its own
        container on a dedicated worker pool instead of as a subprocess inside
        this pod. Both evaluators return the same
        `(eval_outputs, scoring_results)` pair, so nothing downstream changes.
        """
        requested = containerization_requested(self.config)
        containerization = load_containerization_config(self.config)
        self.containerization_disabled_by_env = (
            requested and not containerization.enabled
        )
        if not containerization.enabled:
            logging.info("Starting agent CLI evaluation")
            return AgentEvaluator(self.config)

        # Imported here so a run that does not containerize never needs the
        # Kubernetes client installed.
        from evaluator.containeragentevaluator import ContainerAgentEvaluator

        logging.info(
            "Starting containerized agent CLI evaluation (one container per "
            "eval case, worker pools: %s)", containerization.pool_names)
        return ContainerAgentEvaluator(self.config, containerization)

    def process(self):
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
            json.dump(
                self.total_eval_outputs, f, sort_keys=True, indent=4, default=str
            )
            results_tf = f.name
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
            json.dump(
                self.total_scoring_results, f, sort_keys=True, indent=4, default=str
            )
            scores_tf = f.name
        return (
            self.job_id,
            self.run_time,
            results_tf,
            scores_tf,
            None,
        )
