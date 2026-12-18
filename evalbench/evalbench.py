"""EvalBench is a framework to measure the quality of a generative AI (GenAI) workflow."""

from collections.abc import Sequence
import logging
import multiprocessing
import os
import sys
from absl import app
from absl import flags
from container.config import (
    containerization_requested,
    is_containerization_allowed,
)
from dataset.dataset import flatten_dataset, load_dataset_from_json, load_json
from evaluator import get_orchestrator
from reporting import get_reporters
import reporting.analyzer as analyzer
import reporting.report as report
import reporting.runstats as runstats
from util.config import (
    config_to_df,
    load_yaml_config,
    with_agent_version,
    with_containerization_override,
)
from util.config import get_script_timeout, set_session_configs
from util.flags import EXPERIMENT_CONFIG
from util.scriptrunner import run_script
from util.service import load_session_configs
import yaml

try:
    import google.colab  # type: ignore

    _IN_COLAB = True
except ImportError:
    _IN_COLAB = False

logging.getLogger().setLevel(logging.INFO)


_SCENARIOS = flags.DEFINE_list(
    "scenarios",
    [],
    "List of scenario IDs to run. Defaults to empty (runs all scenarios).",
)
_SCENARIO_PATTERN = flags.DEFINE_string(
    "scenario_pattern",
    None,
    "Glob pattern of scenario IDs to run. Defaults to None (runs all scenarios).",
)
_SUITE_CONFIG = flags.DEFINE_string(
    "suite_config",
    None,
    "Path to a suite configuration file to run multiple experiments.",
)
flags.declare_key_flag('experiment_config')


def _build_reporters(reporting_config, job_id, run_time) -> tuple[list, list[str]]:
    """Constructs each configured reporter with per-reporter error isolation.

    A failed reporter constructor (e.g. invalid BigQuery config or missing GCP
    project) does not prevent sibling reporters like CSV or GCS from being
    created and flushed.
    """
    reporters = []
    failed: list[str] = []
    if reporting_config is None:
        return reporters, failed
    if not isinstance(reporting_config, dict):
        logging.error(
            "Invalid 'reporting' config: expected a mapping, got %s",
            type(reporting_config).__name__,
        )
        return reporters, ["reporting"]
    for key, cfg in reporting_config.items():
        try:
            reporters.extend(get_reporters({key: cfg}, job_id, run_time))
        except Exception:
            logging.exception("Reporter '%s' failed to initialize.", key)
            failed.append(str(key))
    return reporters, failed


def _store_reports(
    reporters, config_df, results_df, scores_df, summary_scores_df,
    run_stats_df=None,
) -> list[str]:
    """Writes the reports with each reporter.

    A failed reporter does not stop the others, so a BigQuery error still
    leaves the CSV output on disk.

    Returns:
      The class names of the reporters that failed.
    """
    failed = []
    for reporter in reporters:
        name = type(reporter).__name__
        try:
            reporter.store(config_df, report.STORETYPE.CONFIGS)
            reporter.store(results_df, report.STORETYPE.EVALS)
            reporter.store(scores_df, report.STORETYPE.SCORES)
            reporter.store(summary_scores_df, report.STORETYPE.SUMMARY)
            if run_stats_df is not None:
                reporter.store_run_stats(run_stats_df)
            reporter.print_dashboard_links()
        except Exception:
            logging.exception(f"{name} failed to store the reports.")
            failed.append(name)
    return failed


def eval(experiment_config: str):
    config = None
    session_dir = None
    # No limit, unless the run config sets `script_timeout`.
    script_timeout = None
    try:
        logging.info("EvalBench v1.0.0")
        logging.getLogger("google_genai.models").setLevel(logging.WARNING)
        logging.getLogger("httpx").setLevel(logging.WARNING)
        os.environ["GRPC_VERBOSITY"] = "NONE"
        session: dict = {}

        parsed_config = load_yaml_config(experiment_config)

        # Helper logic to generate clean display path
        display_config = experiment_config
        g3_idx = display_config.find("google3/")
        if g3_idx != -1:
            display_config = display_config[g3_idx:]

        if parsed_config == "":
            logging.error(f"No Eval Config Found for '{display_config}'.")
            return

        # 1. Merge Environment Variables (overrides YAML)
        env_scenarios = os.environ.get("EVAL_SCENARIOS")
        if env_scenarios:
            parsed_config["scenarios"] = [s.strip() for s in env_scenarios.split(",") if s.strip()]

        env_pattern = os.environ.get("EVAL_SCENARIO_PATTERN")
        if env_pattern:
            parsed_config["scenario_pattern"] = env_pattern

        # 2. Merge CLI Flags (overrides Environment Variables and YAML)
        if flags.FLAGS.is_parsed():
            if _SCENARIOS.value:
                parsed_config["scenarios"] = _SCENARIOS.value
            if _SCENARIO_PATTERN.value:
                parsed_config["scenario_pattern"] = _SCENARIO_PATTERN.value

        set_session_configs(session, parsed_config)
        # Load the configs
        config, db_configs, model_config, setup_config = load_session_configs(session)
        logging.info("Loaded Configurations in %s", experiment_config)

        # Load the dataset
        dataset = load_dataset_from_json(session["dataset_config"], config)
        # Load the evaluator
        evaluator = get_orchestrator(
            config, db_configs, setup_config, report_progress=True
        )
        if containerization_requested(config):
            is_containerization_allowed()

        # Validate script_timeout before assigning session_dir so an invalid
        # value fails before finally can run tear_down_script.
        script_timeout = get_script_timeout(config)

        # Resolve session directory for local standalone logs
        reporting_config = config.get("reporting") or {}
        csv_config = reporting_config.get("csv") or {}
        base_output_dir = csv_config.get("output_directory", "results")
        session_dir = os.path.abspath(os.path.join(base_output_dir, evaluator.job_id))

        set_up_script = config.get("set_up_script")
        if set_up_script:
            if os.path.exists(set_up_script):
                logging.info("Executing set_up_script '%s'", set_up_script)
                run_script(
                    set_up_script,
                    session_dir,
                    "setup",
                    env_updates=config.get("env"),
                    timeout_seconds=script_timeout,
                )
            else:
                logging.error(
                    "Cannot run set_up_script, file not found at '%s'", set_up_script
                )

        # Run evaluations
        evaluator.evaluate(flatten_dataset(dataset))
        job_id, run_time, results_tf, scores_tf, multi_trial_scores_tf = (
            evaluator.process()
        )

        # Create Dataframes for reporting
        if results_tf is not None and scores_tf is not None:
            reporters, failed_init_reporters = _build_reporters(
                parsed_config.get("reporting"), job_id, run_time
            )
            config_df = config_to_df(
                job_id,
                run_time,
                with_containerization_override(config, evaluator),
                with_agent_version(model_config, evaluator),
                db_configs,
            )
            results = load_json(results_tf)
            results_df = report.get_dataframe(results)
            report.quick_summary(results_df)
            scores = load_json(scores_tf)
            if multi_trial_scores_tf:
                multi_trial_scores = load_json(multi_trial_scores_tf)
                if multi_trial_scores:
                    scores.extend(multi_trial_scores)

            num_prompts = len(flatten_dataset(dataset))
            num_trials = config.get("num_trials", 1)
            scores_df, summary_scores_df = analyzer.analyze_result(
                scores, config, num_prompts=num_prompts, num_trials=num_trials
            )
            run_stats_df = runstats.compute_run_stats(
                scores_df, config, job_id, run_time,
                getattr(evaluator, "expected_trials", None))
            if run_stats_df is not None:
                summary_scores_df = runstats.add_suite_stats(
                    summary_scores_df, scores_df, run_stats_df, config)
            summary_scores_df["job_id"] = job_id
            summary_scores_df["run_time"] = run_time
        else:
            logging.warning(
                f"There were no matching evals in run for config '{display_config}'. Returning empty set."
            )
            reporters = []
            failed_init_reporters = []
            config_df = None
            results_df = None
            scores_df = None
            summary_scores_df = None
            run_stats_df = None

        # Store the reports in specified outputs
        failed_reporters = failed_init_reporters + _store_reports(
            reporters, config_df, results_df, scores_df, summary_scores_df,
            run_stats_df)

        print(f"Finished Job ID {job_id}")

        if failed_reporters:
            logging.error(
                f"Evaluation for config '{display_config}' finished, but "
                f"these reporters failed: {', '.join(failed_reporters)}"
            )
            return False

        # An agent job can stop before all trials ran. The results of the
        # finished trials are stored, and the job still counts as failed.
        incomplete_reason = getattr(evaluator, "incomplete_reason", None)
        if incomplete_reason:
            logging.error(
                f"Evaluation for config '{display_config}' stored its "
                f"results, but it is incomplete. {incomplete_reason}"
            )
            return False
        return True
    except Exception as e:
        display_config = experiment_config
        g3_idx = display_config.find("google3/")
        if g3_idx != -1:
            display_config = display_config[g3_idx:]
        logging.exception(f"Evaluation failed for config '{display_config}': {e}")
        return False
    finally:
        if config and session_dir:
            tear_down_script = config.get("tear_down_script")
            if tear_down_script:
                if os.path.exists(tear_down_script):
                    logging.info("Executing tear_down_script '%s'", tear_down_script)
                    run_script(
                        tear_down_script, session_dir, "teardown",
                        timeout_seconds=script_timeout)
                else:
                    logging.error(
                        "Cannot run tear_down_script, file not found at '%s'",
                        tear_down_script,
                    )


def run_suite(suite_config_path: str) -> bool:
    with open(suite_config_path, "r") as f:
        suite_conf = yaml.safe_load(f)

    runs = suite_conf.get("runs", [])
    if not runs:
        logging.error("No runs defined in suite config.")
        return False

    logging.info(f"Starting EvalBench Suite: {suite_conf.get('name', 'Unnamed Suite')}")
    logging.info(f"Total runs scheduled: {len(runs)}")

    results = []
    for i, run in enumerate(runs):
        run_name = run.get("name", f"Run {i + 1}")
        config_path = run.get("config_path")

        if not config_path:
            logging.error(f"Run '{run_name}' is missing 'config_path'. Skipping.")
            results.append((run_name, False))
            continue

        logging.info(
            f"\n{'=' * 50}\nExecuting Suite Run {i + 1}/{len(runs)}:"
            f" {run_name}\nConfig: {config_path}\n{'=' * 50}"
        )

        success = eval(config_path)
        results.append((run_name, success))

    logging.info(f"\n{'=' * 50}\nSuite Execution Summary:\n{'=' * 50}")
    all_passed = True
    for name, success in results:
        status = "SUCCESS" if success else "FAILED"
        logging.info(f"  - {name}: {status}")
        if not success:
            all_passed = False

    if not all_passed:
        logging.error("Some runs in the suite failed.")
    return all_passed


def main(argv: Sequence[str]):
    if _SUITE_CONFIG.value:
        success = run_suite(_SUITE_CONFIG.value)
    else:
        success = eval(experiment_config=EXPERIMENT_CONFIG.value)

    exit_code = 0 if success else 1
    if _IN_COLAB:
        return sys.exit(exit_code)
    return os._exit(exit_code)


def run():
    """Starting function for the uvx package entrypoint."""
    # Fix absl help output when run via uvx/launcher
    if '__main__' in sys.modules:
        main_module = sys.modules['__main__']
        if main_module.__doc__ and 'exec' in main_module.__doc__:
            main_module.__doc__ = sys.modules[__name__].__doc__
            # Clean up sys.argv[0] to hide the full temporary path
            sys.argv[0] = os.path.basename(sys.argv[0])
            # Register key flags for __main__ and sys.argv[0] so they show up in launcher's short help
            flags.FLAGS.register_key_flag_for_module('__main__', flags.FLAGS['experiment_config'])
            flags.FLAGS.register_key_flag_for_module('__main__', flags.FLAGS['suite_config'])
            flags.FLAGS.register_key_flag_for_module(sys.argv[0], flags.FLAGS['experiment_config'])
            flags.FLAGS.register_key_flag_for_module(sys.argv[0], flags.FLAGS['suite_config'])
    app.run(main)


if __name__ == "__main__":
    # Required for PyInstaller multiprocessing support
    multiprocessing.freeze_support()
    app.run(main)
