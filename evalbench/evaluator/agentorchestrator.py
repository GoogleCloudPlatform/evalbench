from evaluator.orchestrator import Orchestrator
import uuid
import datetime
import logging
import tempfile
import json
from dataset.evalgeminicliinput import EvalGeminiCliRequest
from evaluator.agentevaluator import AgentEvaluator
from reporting.runstats import check_pass_thresholds


class AgentOrchestrator(Orchestrator):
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
        # Set if the job stops before all trials ran. The results of the
        # finished trials are still reported.
        self.incomplete_reason = None
        # The number of trials that each scenario id must run in. The run
        # stats use it to find the trials that did not run.
        self.expected_trials = {}

    def evaluate(self, dataset: list[EvalGeminiCliRequest]):
        logging.info("Starting agent CLI evaluation")
        evaluator = AgentEvaluator(self.config)
        self.agent_version = evaluator.agent_version
        eval_outputs, scoring_results = evaluator.evaluate(
            dataset, self.job_id, self.run_time
        )
        self.incomplete_reason = evaluator.incomplete_reason
        self.expected_trials.update(evaluator.expected_trials)
        self.total_eval_outputs.extend(eval_outputs)
        self.total_scoring_results.extend(scoring_results)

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
