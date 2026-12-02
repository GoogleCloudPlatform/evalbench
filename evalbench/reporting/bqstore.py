from google.cloud import bigquery
from google.api_core.exceptions import TooManyRequests, ServiceUnavailable
import logging
import re
import pandas as pd
from reporting.report import Reporter, STORETYPE
from reporting.runstats import _SUITE_COLUMNS
from util.gcp import get_gcp_project
import urllib.parse
import time

try:
    import google.colab  # type: ignore
    from IPython.display import display, HTML  # type: ignore

    _IN_COLAB = True
except ImportError:
    _IN_COLAB = False

_DEFAULT_CHUNK_SIZE = 500

_REPORT_QUERY = """
WITH all_runs_with_set_tag AS (
    SELECT
        job_id,
        database,
        REPLACE(REPLACE(REPLACE(dialects, '[', ''),']',''),'\\\'','') AS dialect,
        id,
        nl_prompt,
        trim(generated_sql) AS generated_sql,
        golden_sql AS golden_sqls,
        eval_query AS eval_sqls,
        CASE
            WHEN generated_error IS NOT NULL THEN generated_error
            ELSE generated_result
        END AS generated_result,
        CASE
            WHEN golden_error IS NOT NULL THEN golden_error
            ELSE golden_result
        END AS golden_result,
        eval_results AS generated_eval_result,
        golden_eval_results AS golden_eval_result,
        DATE(run_time) AS date_of_eval
    FROM __DATASET__.results
    WHERE job_id = @eval_id
)
SELECT
    *,
    comparator = @correctness_scorer AS is_correctness_score,
    '__PROJECT_ID__' AS project_id
FROM all_runs_with_set_tag AS eval
LEFT JOIN (
    SELECT
        id,
        job_id,
        score,
        COALESCE(dialects[SAFE_OFFSET(0)],'') AS dialect,
        database,
        comparator,
        IFNULL(comparison_logs, '') AS comparison_logs
    FROM __DATASET__.scores
) AS scores USING (job_id, id, dialect, database)
ORDER BY date_of_eval DESC;
"""


def _column_name(name) -> str:
    """Returns `name` as a column name that BigQuery accepts.

    A column name has only letters, digits, and underscores, and it does not
    start with a digit.
    """
    name = re.sub(r"[^A-Za-z0-9_]", "_", str(name))
    return f"_{name}" if name[:1].isdigit() else name


def _split_dataframe(df, chunk_size):
    """Splits a pandas DataFrame into chunks of a specified size.

    Args:
      df: The DataFrame to split.
      chunk_size: The desired size of each chunk.

    Yields:
      A generator that yields each chunk of the DataFrame.
    """
    num_chunks = len(df) // chunk_size + (len(df) % chunk_size > 0)
    for i in range(num_chunks):
        start = i * chunk_size
        # Py/Pandas slicing handles not going out of bound
        end = (i + 1) * chunk_size
        yield df[start:end]


class BigQueryReporter(Reporter):
    def __init__(self, reporting_config, job_id, run_time):
        super().__init__(reporting_config, job_id, run_time)
        reporting_config = reporting_config or {}
        self.project_id = get_gcp_project(
            reporting_config.get("gcp_project_id"))
        self.location = reporting_config.get("dataset_location") or "US"
        self.client = bigquery.Client(project=self.project_id)
        self.dataset_id = reporting_config.get("dataset_id") or "evalbench"
        self.dataset_path = "{}.{}".format(self.project_id, self.dataset_id)
        self.configs_table = "{}.configs".format(self.dataset_path)
        self.results_table = "{}.results".format(self.dataset_path)
        self.scores_table = "{}.scores".format(self.dataset_path)
        self.summary_table = "{}.summary".format(self.dataset_path)
        self.run_stats_table = "{}.run_stats".format(self.dataset_path)

        # Make chunk size configurable, defaulting to 500
        self.chunk_size = int(reporting_config.get(
            "chunk_size") or _DEFAULT_CHUNK_SIZE)

    def store(self, results, type: STORETYPE):
        if type == STORETYPE.CONFIGS:
            table = self.configs_table
        elif type == STORETYPE.EVALS:
            table = self.results_table
        elif type == STORETYPE.SCORES:
            table = self.scores_table
        elif type == STORETYPE.SUMMARY:
            table = self.summary_table
        self._load(results, table, label=str(type), store_type=type)

    def store_run_stats(self, run_stats):
        # The stats have one column for each metric of the job. A metric
        # name is not always a valid BigQuery column name.
        columns = [_column_name(name) for name in run_stats.columns]
        self._load(
            run_stats.set_axis(columns, axis=1), self.run_stats_table,
            label="run stats")

    def _load(self, results, table, label: str, store_type=None):
        """Appends the rows of `results` to `table`.

        `label` names the rows in the log. `store_type` is the STORETYPE of
        the rows, if they have one.
        """
        if results is None or results.empty:
            logging.info(f"No results to store for {label}")
            return

        dataset = bigquery.Dataset(self.dataset_path)
        dataset.location = self.location
        dataset = self.client.create_dataset(
            dataset, exists_ok=True, timeout=30)
        logging.info(
            "Created dataset {}.{} for {}".format(
                self.client.project, dataset.dataset_id, label
            )
        )
        job_config = bigquery.LoadJobConfig()
        job_config.autodetect = True
        job_config.allow_quoted_newlines = True
        job_config.schema_update_options = [
            bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION,
            bigquery.SchemaUpdateOption.ALLOW_FIELD_RELAXATION,
        ]

        # Chunk this to avoid BQ OOM
        job_config.write_disposition = (
            bigquery.job.WriteDisposition.WRITE_APPEND  # type: ignore
        )
        for chunk in _split_dataframe(results, self.chunk_size):
            # Workaround for pyarrow truncation error when inserting floats
            # into INT64 columns. This happens if BQ autodetected a column as
            # INT64 in a previous run. Casting to string avoids the client-side
            # pyarrow crash and lets BQ handle the conversion.
            if store_type in [STORETYPE.SUMMARY, STORETYPE.SCORES]:
                chunk = chunk.copy()
                # 1. Identify columns that BQ might have already locked
                # as INT64 common ones are 'metric_score', etc.
                int_cols = [
                    "metric_score", "totalLatencyMs",
                    "total_results_count", "correct_results_count"
                ]
                for col in int_cols:
                    if col in chunk.columns:
                        # Round and cast to Int64 (nullable integer type)
                        chunk[col] = pd.to_numeric(
                            chunk[col], errors="coerce"
                        ).round().astype("Int64")

                # 2. For any remaining float columns that aren't in our
                # "must-be-int" list, we cast to string to avoid pyarrow's
                # strict truncation check if BQ thinks it's an int.
                # The suite stats of a multi-trial run stay floats, so a
                # query can aggregate them. They are new columns, so BQ has
                # no INT64 type for them from a previous run.
                float_cols = chunk.select_dtypes(
                    include=["float64", "float32"]
                ).columns
                for col in float_cols:
                    if col not in int_cols and col not in _SUITE_COLUMNS:
                        # Convert to string and strip .0 if effectively int
                        chunk[col] = (
                            chunk[col]
                            .astype(str)
                            .str.replace(r"\.0$", "", regex=True)
                            .replace("nan", None)
                        )

            # Retry loop for BQ load job to handle transient rate limits
            max_retries = 5
            initial_delay = 2
            backoff_factor = 2

            for attempt in range(max_retries):
                try:
                    job = self.client.load_table_from_dataframe(
                        chunk, table, job_config=job_config
                    )
                    job.result()  # Wait for the job to complete.
                    break  # Success, exit retry loop
                except (TooManyRequests, ServiceUnavailable) as e:
                    if attempt == max_retries - 1:
                        logging.error(
                            f"BQ write failed after {max_retries} attempts: {e}")
                        raise
                    delay = initial_delay * (backoff_factor ** attempt)
                    logging.warning(
                        f"BQ write failed with transient error: {e}. "
                        f"Retrying in {delay}s... (Attempt {attempt + 1}/{max_retries})"
                    )
                    time.sleep(delay)

    def print_dashboard_links(self):
        report_date = self.run_time.strftime("%Y-%m-%d")
        report_name = f"{report_date} Evalbench Report (eval_id={self.job_id})"
        report_params = "{" + f'"eval_results.eval_id": "{self.job_id}"' + "}"
        report_query = _REPORT_QUERY.replace(
            "__PROJECT_ID__", self.project_id
        ).replace("__DATASET__", self.dataset_id)
        report_link = (
            "https://lookerstudio.google.com/reporting/create?"
            + "c.reportId=e7d7fc00-4268-45d6-b17b-160ca271a4d0"
            + "&ds.eval_results.connector=bigQuery"
            + "&ds.eval_results.type=CUSTOM_QUERY"
            + "&ds.eval_results.projectId="
            + urllib.parse.quote(self.project_id)
            + "&ds.eval_results.sql="
            + urllib.parse.quote(report_query)
            + "&ds.eval_results.billingProjectId="
            + urllib.parse.quote(self.project_id)
            + f"&r.reportName={urllib.parse.quote(report_name)}"
            + f"&params={urllib.parse.quote(report_params)}"
        )
        if _IN_COLAB:
            html_link = (
                "The evaluation report is now available on this "
                f"<a href=\"{report_link}\">Dashboard!</a>"
            )
            display(HTML(html_link))  # type: ignore
        else:
            print(
                "Results available at:\n"
                f"\033[1;34m{report_link}\033[0m\n---\n"
            )
