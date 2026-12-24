import concurrent.futures
import contextvars
import datetime
import json
import logging
import tempfile
import threading
import uuid
from multiprocessing import Manager

import databases
import generators.models as models
from generators.models.mcp_tools import (
    McpToolsInvalidConfigError,
    McpToolsNotPermittedError,
)
import generators.prompts as prompts
from dataset.evalinteractinput import EvalInteractInputRequest, breakdown_datasets
from evaluator.db_manager import build_db_queue, managed_core_db
from evaluator.interactevaluator import InteractEvaluator
from evaluator.progress_reporter import (
    cleanup_progress_reporting,
    record_successful_setup,
    setup_progress_reporting,
    skip_database,
    skip_dialect,
)
from evaluator.orchestrator import Orchestrator
from util.class_loader import CustomClassNotPermittedError
from util.safepath import (
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
    SessionPathConfinementError,
)
from util.secretauth import SecretNotPermittedError


class InteractOrchestrator(Orchestrator):
    def __init__(
        self,
        config,
        db_configs,
        setup_config,
        report_progress=False,
    ):
        self.config = config
        self.db_configs = db_configs
        self.setup_config = setup_config
        self.job_id = f"{uuid.uuid4()}"
        self.run_time = datetime.datetime.now()
        self.total_eval_outputs = []
        self.total_scoring_results = []
        self.reporting_total_evals_done = 0
        self.report_progress = False  # TODO: report_progress

        runner_config = self.config.get("runners", {})
        self.eval_runners = runner_config.get("eval_runners", 4)
        self.sqlexec_runners = runner_config.get("sqlexec_runners", 10)

    def evaluate(self, dataset: list[EvalInteractInputRequest]):
        """This wrapper breaks down evaluations by category of evaluations. (dql, dml, ddl).
        This allows the module to prepare the correct database connections as DDL queries
        require setting up and tearing down the databsae and DML queries require prevention
        of unintended consequences. Additionally, DQLs are run under a read-only user.
        """
        progress_reporting_thread = None
        progress_reporting_finished = None
        progress_reporting = None
        tmp_buffer = None
        colab_progress_report = None

        with Manager() as manager:
            sub_datasets, total_dataset_len, total_db_len = breakdown_datasets(
                dataset)
            logging.info(
                f"sub_datasets: {len(sub_datasets)}, Total dataset length: {total_dataset_len}, total db length: {total_db_len}. Starting evaluation..."
            )

            try:
                if self.report_progress:
                    (
                        progress_reporting_thread,
                        progress_reporting,
                        progress_reporting_finished,
                        tmp_buffer,
                        colab_progress_report,
                    ) = setup_progress_reporting(
                        manager, total_dataset_len, total_db_len
                    )

                global_models = {"registered_models": {},
                                 "lock": threading.Lock()}

                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=self.eval_runners
                ) as executor:
                    futures = []
                    for dialect in sub_datasets:
                        db_configs = self.db_configs.get(dialect)
                        if not db_configs:
                            logging.info(
                                f"Skipping queries for {dialect} as no applicable db_config"
                                + " was found."
                            )
                            skip_dialect(
                                sub_datasets[dialect], progress_reporting)
                            continue
                        for db_config in db_configs:
                            for database in sub_datasets[dialect]:
                                future = executor.submit(
                                    contextvars.copy_context().run,
                                    self.evaluate_sub_dataset,
                                    sub_datasets,
                                    db_config,
                                    dialect,
                                    database,
                                    progress_reporting,
                                    global_models,
                                )
                                futures.append(future)
                    for future in concurrent.futures.as_completed(futures):
                        eval_outputs, scoring_results = future.result()
                        self.total_eval_outputs.extend(eval_outputs)
                        self.total_scoring_results.extend(scoring_results)

                if self.report_progress:
                    cleanup_progress_reporting(
                        progress_reporting, tmp_buffer, colab_progress_report
                    )
                    if progress_reporting_finished:
                        progress_reporting_finished.set()
                    if progress_reporting_thread:
                        progress_reporting_thread.join()
            except Exception as e:
                if progress_reporting:
                    cleanup_progress_reporting(
                        progress_reporting, tmp_buffer, colab_progress_report
                    )
                raise e

    def evaluate_sub_dataset(
        self,
        sub_datasets,
        db_config,
        dialect,
        database,
        progress_reporting,
        global_models,
    ):
        total_eval_outputs = []
        total_scoring_results = []

        try:
            # Setup the core connection just once (for all query types in database)
            core_db = databases.get_database(db_config, database)
        except (CustomClassNotPermittedError, SecretNotPermittedError):
            raise
        except Exception as e:
            skip_database(sub_datasets[dialect]
                          [database], progress_reporting, None)
            logging.error(
                f"Could not connect to database {database} on {dialect}; due to {e}"
            )
            return [], []

        with managed_core_db(core_db):
            prompt_generator = prompts.get_generator(core_db, self.config)
            model_generator = models.get_generator(
                global_models, self.config["model_config"], core_db
            )

            for query_type in ["dql", "dml", "ddl"]:
                if query_type not in sub_datasets[dialect][database]:
                    continue
                sub_dataset = sub_datasets[dialect][database][query_type]
                sub_dataset_len = len(sub_dataset)
                db_queue = None
                try:
                    logging.info(
                        f"Setting up {query_type} queries for {database}...")
                    db_queue = build_db_queue(
                        core_db,
                        database,
                        db_config,
                        self.setup_config,
                        query_type,
                        min(self.sqlexec_runners, sub_dataset_len),
                    )
                    record_successful_setup(progress_reporting)
                except (
                    CustomClassNotPermittedError,
                    SecretNotPermittedError,
                    SessionPathConfinementError,
                    ConfinedFileTooLargeError,
                    SessionConfinementContextError,
                ):
                    raise
                except Exception as e:
                    logging.error(
                        f"Skipping {query_type} queries as DB {database} "
                        + f"(dataset: {self.get_display_dataset_config()}) "
                        + f"could not be setup properly in {dialect} due to {e}."
                    )
                    skip_database(
                        sub_datasets[dialect][database],
                        progress_reporting,
                        query_type,
                    )
                    continue
                evaluator = InteractEvaluator(self.config)
                try:
                    eval_outputs, scoring_results = evaluator.evaluate(
                        sub_dataset,
                        db_queue,
                        prompt_generator,
                        model_generator,
                        self.job_id,
                        self.run_time,
                        progress_reporting,
                        global_models,
                        core_db,
                    )
                    total_eval_outputs.extend(eval_outputs)
                    total_scoring_results.extend(scoring_results)
                    break
                except (
                    McpToolsNotPermittedError,
                    McpToolsInvalidConfigError,
                    SecretNotPermittedError,
                ):
                    raise
                except Exception as e:
                    logging.error(
                        f"Failed to evaluate {sub_dataset_len} {query_type} queries "
                        + f"on DB {database} on {dialect}. Due to {e}"
                    )
                break

        return total_eval_outputs, total_scoring_results

    def process(self):
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".json") as f:
            json.dump(self.total_eval_outputs, f,
                      sort_keys=True, indent=4, default=str)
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
