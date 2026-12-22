import collections
import datetime
import json
import os
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import pytest
import yaml

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Repo root (two levels up from evalbench/evalbench/test/) so dataset paths
# resolve regardless of the pytest working directory.
_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)


def _ds(rel):
    return os.path.join(_REPO_ROOT, rel)


from evaluator.mcp_readability import exceptions as exc_mod
from evaluator.mcp_readability.orchestrator import (
    ALLOWED_ENDPOINT_TYPES,
    BASE_COLUMNS,
    DEFAULT_RUN_TAG,
    MAX_ERROR_TEXT_CHARS,
    RUN_TAGS,
    McpReadabilityOrchestrator,
    _error_text,
    _run_tag,
    _validate_endpoint_type,
)
from mcp import types as mcp_types
from generators.models.mcp_tools import (
    McpToolsError,
    McpToolsGenerator,
    McpToolsInvalidConfigError,
    McpToolsNotPermittedError,
)
from generators.models.mcp_tool_formatter import format_tools_to_man_page
from scorers.mcp_readability.fingerprint import judge_fingerprint, sha256_text
from scorers.mcp_readability.scoring import EndpointContext, ScoreContribution
from scorers.mcp_readability.style_readability import McpStyleReadabilityScorer
from scorers.mcp_readability.tool_metrics import McpToolMetricsScorer


# --------------------------------------------------------------------------
# endpoint_type validation (fail-fast, no enum)
# --------------------------------------------------------------------------
def test_endpoint_type_validation():
    # Case-insensitive, returns the canonical upper-case name.
    assert _validate_endpoint_type("PROD") == "PROD"
    assert _validate_endpoint_type("dev") == "DEV"
    assert _validate_endpoint_type(" AutoPush ") == "AUTOPUSH"
    assert set(ALLOWED_ENDPOINT_TYPES) == {"PROD", "AUTOPUSH", "STAGING", "DEV"}
    # Unknown / missing values fail fast.
    with pytest.raises(ValueError):
        _validate_endpoint_type("bogus")
    with pytest.raises(ValueError):
        _validate_endpoint_type(None)


# --------------------------------------------------------------------------
# run tag (daily vs ad-hoc, declared by the pipeline's run config)
# --------------------------------------------------------------------------
def test_run_tag_defaults_to_adhoc():
    """A run config that declares nothing is a run nobody scheduled."""
    assert set(RUN_TAGS) == {"daily", "adhoc"}
    assert DEFAULT_RUN_TAG == "adhoc"
    assert _run_tag({}) == "adhoc"
    assert _run_tag({"run_tag": None}) == "adhoc"
    assert _run_tag({"run_tag": "   "}) == "adhoc"


def test_run_tag_is_normalized():
    assert _run_tag({"run_tag": "daily"}) == "daily"
    assert _run_tag({"run_tag": " DAILY "}) == "daily"
    assert _run_tag({"run_tag": "adhoc"}) == "adhoc"


def test_run_tag_unknown_value_raises():
    """Fail fast: a typo'd tag would silently produce unfilterable rows."""
    with pytest.raises(ValueError):
        _run_tag({"run_tag": "nightly"})


# --------------------------------------------------------------------------
# Exceptions matching (by product_name / endpoint_type)
# --------------------------------------------------------------------------
def test_exceptions_matching():
    all_exc = [
        {"product_name": "Cloud SQL", "rule_id": "R1", "reason": "x"},
        {"endpoint_type": "AUTOPUSH", "rule_id": "R2", "reason": "y"},
        {"rule_id": "R3", "reason": "global"},  # match-all
        {"reason": "no rule id, ignored"},
    ]
    ep = {"product_name": "Cloud SQL", "endpoint_type": "PROD"}
    matched = {e["rule_id"] for e in exc_mod.applicable_exceptions(ep, all_exc)}
    assert matched == {"R1", "R3"}

    ep2 = {"product_name": "Other", "endpoint_type": "AUTOPUSH"}
    matched2 = {e["rule_id"] for e in exc_mod.applicable_exceptions(ep2, all_exc)}
    assert matched2 == {"R2", "R3"}


# --------------------------------------------------------------------------
# Deterministic metrics scorer
# --------------------------------------------------------------------------
def test_metrics_scorer():
    scorer = McpToolMetricsScorer()
    tools = [
        mcp_types.Tool(name="a", description="d", inputSchema={"type": "object"}),
        mcp_types.Tool(name="b", description="d", inputSchema={"type": "object"}),
    ]
    m = scorer.score(tools, token_budget=0)
    assert m["total_tools"] == 2
    assert m["estimated_tokens"] > 0
    assert m["token_budget_used_percent"] is None  # no positive budget
    m2 = scorer.score(tools, token_budget=1000)
    assert m2["token_budget_used_percent"] is not None


def test_metrics_scorer_run_pass_and_fail():
    """run(context) contributes metric columns; pass iff within token budget."""
    tools = [
        mcp_types.Tool(name="a", description="d", inputSchema={"type": "object"}),
        mcp_types.Tool(name="b", description="d", inputSchema={"type": "object"}),
    ]
    ctx = EndpointContext(
        product_name="p", endpoint={}, tools=tools, man_page="", exceptions=[]
    )
    within = McpToolMetricsScorer({"token_budget": 100000}).run(ctx)
    assert within.row_fields["mcp_readability_total_tools"] == 2
    assert within.score == 100  # comfortably within budget

    over = McpToolMetricsScorer({"token_budget": 1}).run(ctx)
    assert over.score == 0  # exceeds a 1-token budget

    # No budget configured -> nothing to exceed -> pass.
    assert McpToolMetricsScorer({}).run(ctx).score == 100

    # An endpoint may override the configured budget.
    ctx_override = EndpointContext(
        product_name="p", endpoint={"token_budget": 1}, tools=tools,
        man_page="", exceptions=[],
    )
    assert McpToolMetricsScorer({"token_budget": 100000}).run(ctx_override).score == 0


# --------------------------------------------------------------------------
# URL sanitization
# --------------------------------------------------------------------------
def test_sanitize_url():
    s = McpToolsGenerator.sanitize_url
    assert s("example.com") == "https://example.com/mcp"
    assert s("https://x.com/mcp") == "https://x.com/mcp"
    assert s("https://x.com/mcp/") == "https://x.com/mcp"
    assert s("localhost:8000") == "http://localhost:8000/mcp"
    assert s("https://x.com") == "https://x.com/mcp"


# --------------------------------------------------------------------------
# Formatter (man-page markup -> string)
# --------------------------------------------------------------------------
def test_formatter_renders_enum_default():
    tool = mcp_types.Tool(
        name="t",
        description="d",
        inputSchema={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["a", "b"],
                    "default": "a",
                    "description": "the mode",
                }
            },
            "required": ["mode"],
        },
    )
    man_page = format_tools_to_man_page([tool])
    assert isinstance(man_page, str)
    assert "TOOL: t" in man_page
    assert "enum:" in man_page and '"a"' in man_page
    assert "default:" in man_page


# --------------------------------------------------------------------------
# Generator (file source)
# --------------------------------------------------------------------------
def test_generator_file_source():
    gen = McpToolsGenerator({})
    endpoint = {
        "tools_source": {
            "type": "file",
            "path": _ds("datasets/mcp_readability/sample_tools.json"),
        }
    }
    tools, man_page = gen.fetch_tools(endpoint)
    assert isinstance(man_page, str)
    assert all(isinstance(t, mcp_types.Tool) for t in tools)
    assert {t.name for t in tools} == {"list_datasets", "get_job_state"}
    assert "TOOL: list_datasets" in man_page


def test_generator_missing_file_raises():
    gen = McpToolsGenerator({})
    with pytest.raises(McpToolsError):
        gen.fetch_tools({"tools_source": {"type": "file", "path": "nope.json"}})


# --------------------------------------------------------------------------
# Scorer parsing / html / run (no live LLM call)
# --------------------------------------------------------------------------
def test_scorer_parse_and_html():
    raw = """```json
    {"readability_score": 75, "findings_by_tool": [
       {"tool": "t", "findings": [
         {"severity": "P0", "rule_id": "P0-X", "title": "Bad name", "message": "m", "suggestion": "s"},
         {"severity": "P2", "rule_id": "P2-Y", "message": "m", "suggestion": "s"}
       ]}
     ], "waived": [{"rule_id": "use-enums", "reason": "legacy", "would_have_violated": true}],
     "summary": "ok"}
    ```"""
    # Build a scorer without invoking the LLM constructor path.
    scorer = McpStyleReadabilityScorer.__new__(McpStyleReadabilityScorer)
    fb = scorer._parse(raw)
    assert fb["p0_issues"] == 1
    assert fb["p2_issues"] == 1
    assert fb["readability_score"] == 75
    # The judge's grouping flows through the parser unchanged.
    assert fb["findings_by_tool"][0]["tool"] == "t"
    assert fb["findings_by_tool"][0]["findings"][0]["title"] == "Bad name"

    html = McpStyleReadabilityScorer.to_html(fb, product_name="Cloud SQL")
    # Human-readable report: product heading + summary, no numeric score.
    assert "MCP Tool Readability Review — Cloud SQL" in html
    assert "readability score" not in html.lower()
    # Findings are grouped per tool, tallied by severity, and carry their
    # title/rule with a severity badge.
    assert "<h4>t — 1 P0, 1 P2</h4>" in html
    assert "P0-X" in html and "Bad name" in html
    # Allowed exceptions section surfaces the waiver, reason, and flag note.
    assert "Allowed exceptions (waived) — 1" in html
    assert "use-enums" in html and "legacy" in html
    assert "would have been flagged: yes" in html


def test_scorer_counts_are_authoritative_from_findings():
    """Counts come from the findings, never from model-reported integers."""
    raw = json.dumps(
        {
            "readability_score": 90,
            # No P0 findings, but the model wrongly claims 3.
            "p0_issues": 3,
            "findings_by_tool": [
                {
                    "tool": "t",
                    "findings": [
                        {"severity": "P1", "rule_id": "P1-A",
                         "message": "m", "suggestion": "s"},
                    ],
                }
            ],
            "summary": "ok",
        }
    )
    scorer = McpStyleReadabilityScorer.__new__(McpStyleReadabilityScorer)
    fb = scorer._parse(raw)
    assert fb["p0_issues"] == 0  # derived from findings, not the bogus 3
    assert fb["p1_issues"] == 1

    # No findings means zero, whatever the model reports.
    raw2 = json.dumps(
        {"readability_score": 50, "p0_issues": 2, "findings_by_tool": []}
    )
    fb2 = scorer._parse(raw2)
    assert fb2["p0_issues"] == 0


def test_scorer_single_pass():
    """evaluate() runs a single review pass and returns normalized feedback."""

    class _OneLLM:
        def __init__(self):
            self.calls = 0

        def generate(self, prompt):
            self.calls += 1
            return json.dumps({"readability_score": 90, "findings": [], "summary": "ok"})

    scorer = McpStyleReadabilityScorer.__new__(McpStyleReadabilityScorer)
    scorer.model = _OneLLM()
    fb = scorer.evaluate(tools_markup="x", style_guide="g", product_name="p")
    assert scorer.model.calls == 1
    assert fb["readability_score"] == 90


def test_readability_scorer_run():
    """run(context) contributes P0/P1/P2 + score columns; pass iff no P0."""
    scorer = McpStyleReadabilityScorer.__new__(McpStyleReadabilityScorer)
    scorer.name = "mcp_style_readability"
    scorer.style_guide = "guide"
    scorer.style_guide_sha = sha256_text("guide")
    scorer.judge_model = "fake-model"
    scorer.model = _FakeLLM()  # one P1 finding, no P0
    ctx = EndpointContext(
        product_name="p", endpoint={}, tools=[], man_page="mp", exceptions=[]
    )
    contrib = scorer.run(ctx)
    assert contrib.row_fields["mcp_readability_p1_issues"] == 1
    assert contrib.row_fields["mcp_readability_score"] == 80
    assert contrib.score == 100  # no P0 -> pass


def test_readability_scorer_requires_style_guide():
    """The judge owns its config: model_config and style_guide are required."""
    with pytest.raises(ValueError):
        McpStyleReadabilityScorer({"model_config": "x"}, _global_models())
    with pytest.raises(ValueError):
        McpStyleReadabilityScorer({"style_guide": "y"}, _global_models())


# --------------------------------------------------------------------------
# End-to-end orchestrator with stubbed LLM
# --------------------------------------------------------------------------
class _FakeLLM:
    def generate(self, prompt):
        return json.dumps(
            {
                "readability_score": 80,
                "findings_by_tool": [
                    {
                        "tool": "list_datasets",
                        "findings": [
                            {"severity": "P1", "rule_id": "P1-A",
                             "message": "m", "suggestion": "s"},
                        ],
                    }
                ],
                "waived": [{"rule_id": "use-enums", "reason": "r"}],
                "summary": "fine",
            }
        )


def _global_models():
    import threading

    return {"lock": threading.Lock(), "registered_models": {}}


def _write_endpoints(path, product_name, source):
    import yaml

    with open(path, "w") as f:
        yaml.safe_dump(
            {
                "endpoints": [
                    {
                        "product_name": product_name,
                        "endpoint_type": "PROD",
                        "tools_source": source,
                    }
                ]
            },
            f,
        )


def _base_config(ep_path, output_dir, token_budget=25000):
    return {
        "orchestrator": "mcp_readability",
        "endpoints_config": ep_path,
        "exceptions_config": _ds("datasets/mcp_readability/exceptions.yaml"),
        "tools_generator_config": _ds(
            "datasets/mcp_readability/tools_generator.yaml"
        ),
        "endpoint_types": [],
        "scorers": {
            "mcp_tool_metrics": {"token_budget": token_budget},
            "mcp_style_readability": {
                "model_config": "unused",
                "style_guide": _ds("datasets/mcp_readability/style_guide.md"),
            },
        },
        "runners": {"endpoint_runners": 2},
        "reporting": {"csv": {"output_directory": output_dir}},
    }


def test_orchestrator_end_to_end():
    with patch(
        "scorers.mcp_readability.style_readability.get_generator", return_value=_FakeLLM()
    ):
        from evaluator import get_orchestrator

        # Use the offline file source so the test stays deterministic and
        # independent of the production endpoint list.
        with tempfile.TemporaryDirectory() as d:
            ep_path = os.path.join(d, "endpoints.yaml")
            _write_endpoints(
                ep_path,
                "Sample",
                {
                    "type": "file",
                    "path": _ds("datasets/mcp_readability/sample_tools.json"),
                },
            )
            orch = get_orchestrator(_base_config(ep_path, d), [], {})
            orch.evaluate([])
            # process() returns the standard tuple: full readability rows in
            # results_tf and one score row per (endpoint, scorer) in scores_tf.
            job_id, _, results_tf, scores_tf, multi_tf = orch.process()
            assert multi_tf is None
            with open(results_tf) as f:
                rows = json.load(f)
            # Row schema is base identity columns + every scorer's columns.
            assert set(rows[0].keys()) == set(orch.columns)
            row = rows[0]
            assert row["mcp_readability_endpoint_type"] == "PROD"
            assert int(row["mcp_readability_total_tools"]) == 2
            assert int(row["mcp_readability_p1_issues"]) == 1
            # The numeric score stays on its own metric column (row-type
            # discriminator)...
            assert int(row["mcp_readability_score"]) == 80
            # ...but neither feedback column reports it.
            feedback_html = row["mcp_readability_llm_feedback_html"]
            assert "readability score" not in feedback_html.lower()
            assert "Allowed exceptions (waived)" in feedback_html
            assert "use-enums" in feedback_html  # waiver surfaced from _FakeLLM
            feedback_json = json.loads(row["mcp_readability_llm_feedback_json"])
            assert "readability_score" not in feedback_json
            assert feedback_json["waived"][0]["rule_id"] == "use-enums"
            assert row["job_id"] == job_id
            # This config declares no run_tag, so the row says ad-hoc rather
            # than leaving the reader to infer it from a blank.
            assert row["mcp_readability_run_tag"] == "adhoc"
            # Written on every row, not only once something reads them: the
            # per-tool map covers exactly the tools the judge was shown.
            fingerprints = json.loads(
                row["mcp_readability_tool_fingerprints_json"]
            )
            assert set(fingerprints) == {"list_datasets", "get_job_state"}
            # Ordering column: UTC and offset-aware, unlike the naive
            # check_timestamp beside it.
            stamp = datetime.datetime.fromisoformat(
                row["mcp_readability_check_timestamp_utc"]
            )
            assert stamp.tzinfo is not None
            # The judge's inputs, recorded so a later run can tell a changed
            # style guide from a changed tool.
            components = json.loads(
                row["mcp_readability_judge_components_json"]
            )
            assert components["style_guide_sha"] == (
                row["mcp_readability_style_guide_sha"]
            )
            assert components["prompt_version"] == (
                row["mcp_readability_prompt_version"]
            )
            assert judge_fingerprint(components)[0] == (
                row["mcp_readability_judge_fingerprint"]
            )

            # scores_tf: one row per (endpoint, scorer).
            with open(scores_tf) as f:
                scores = json.load(f)
            assert len(scores) == 2 * len(rows)
            by_comp = {s["comparator"]: s for s in scores}
            assert set(by_comp) == {"mcp_tool_metrics", "mcp_style_readability"}
            # readability: no P0 -> pass; metrics: within budget -> pass.
            assert by_comp["mcp_style_readability"]["score"] == 100
            assert by_comp["mcp_tool_metrics"]["score"] == 100
            assert (
                by_comp["mcp_style_readability"]["id"]
                == row["mcp_readability_product_name"]
            )
            assert by_comp["mcp_style_readability"]["comparison_error"] is None


def test_orchestrator_fetch_error_aborts_run():
    """A run whose only endpoint fails to fetch raises the fetch error.

    No endpoint could be checked, so there is nothing to store: the error
    surfaces to the caller (and the run log) instead of being recorded on score
    rows, as it is when other endpoints of the run succeed.
    """
    with patch(
        "scorers.mcp_readability.style_readability.get_generator", return_value=_FakeLLM()
    ):
        from evaluator import get_orchestrator

        with tempfile.TemporaryDirectory() as d:
            ep_path = os.path.join(d, "endpoints.yaml")
            _write_endpoints(
                ep_path,
                "Bad",
                {"type": "file", "path": os.path.join(d, "missing.json")},
            )
            orch = get_orchestrator(_base_config(ep_path, d), [], {})
            with pytest.raises(McpToolsError):
                orch.evaluate([])


def test_unknown_scorer_raises():
    """An unregistered scorer name in the run config fails fast at construction."""
    from evaluator import get_orchestrator

    with tempfile.TemporaryDirectory() as d:
        ep_path = os.path.join(d, "endpoints.yaml")
        _write_endpoints(
            ep_path,
            "Sample",
            {"type": "file", "path": _ds("datasets/mcp_readability/sample_tools.json")},
        )
        config = _base_config(ep_path, d)
        config["scorers"] = {"bogus_scorer": {}}
        with pytest.raises(ValueError):
            get_orchestrator(config, [], {})


def test_missing_scorers_block_raises():
    from evaluator import get_orchestrator

    with tempfile.TemporaryDirectory() as d:
        ep_path = os.path.join(d, "endpoints.yaml")
        _write_endpoints(
            ep_path,
            "Sample",
            {"type": "file", "path": _ds("datasets/mcp_readability/sample_tools.json")},
        )
        config = _base_config(ep_path, d)
        del config["scorers"]
        with pytest.raises(ValueError):
            get_orchestrator(config, [], {})


def test_endpoint_type_filter():
    """endpoint_types filter matches case-insensitively; unknowns fail fast."""
    orch = McpReadabilityOrchestrator.__new__(McpReadabilityOrchestrator)
    # Built the way __init__ builds it: validated canonical upper-case names.
    orch.endpoint_type_filter = {_validate_endpoint_type("prod")}
    orch.endpoints = [
        {"product_name": "A", "endpoint_type": "PROD"},
        {"product_name": "B", "endpoint_type": "DEV"},
    ]
    kept = orch._filtered_endpoints()
    assert [e["product_name"] for e in kept] == ["A"]


def test_daily_run_tag_reaches_the_row():
    """A run the pipeline declares as daily is marked on every row it writes."""
    with patch(
        "scorers.mcp_readability.style_readability.get_generator", return_value=_FakeLLM()
    ):
        from evaluator import get_orchestrator

        with tempfile.TemporaryDirectory() as d:
            ep_path = os.path.join(d, "endpoints.yaml")
            _write_endpoints(
                ep_path,
                "Sample",
                {
                    "type": "file",
                    "path": _ds("datasets/mcp_readability/sample_tools.json"),
                },
            )
            config = _base_config(ep_path, d)
            # What the scheduled pipeline's copy of the run config declares.
            config["run_tag"] = "daily"
            orch = get_orchestrator(config, [], {})
            orch.evaluate([])
            _, _, results_tf, _, _ = orch.process()
            with open(results_tf) as f:
                rows = json.load(f)
            assert rows
            assert all(
                r["mcp_readability_run_tag"] == "daily" for r in rows
            )


# --------------------------------------------------------------------------
# Integration with the shared evalbench.py report path (no changes needed there)
# --------------------------------------------------------------------------
def test_datasetless_config_loads_empty_dataset():
    """A run config with no dataset_config loads an empty dataset (no KeyError).

    This is what lets evalbench.py's unchanged
    `load_dataset_from_json(session["dataset_config"], config)` work for the
    datasetless mcp_readability orchestrator.
    """
    from util.config import set_session_configs
    from dataset.dataset import load_dataset_from_json, flatten_dataset

    session = {}
    set_session_configs(session, {"orchestrator": "mcp_readability"})
    assert session["dataset_config"] is None
    dataset = load_dataset_from_json(session["dataset_config"], {})
    assert flatten_dataset(dataset) == []


def test_scores_flow_through_shared_analyzer():
    """The emitted score rows are consumable by the shared analyzer as-is.

    Proves evalbench.py's standard branch (`analyzer.analyze_result`) produces a
    correct per-scorer pass rate from mcp_readability's scores_tf without any
    mcp-specific handling. Each scorer key under `scorers:` aggregates its own
    `comparator` rows.
    """
    import reporting.analyzer as analyzer

    def _score(id_, comparator, score):
        return {
            "id": id_,
            "comparator": comparator,
            "score": score,
            "comparison_logs": "",
            "comparison_error": None,
        }

    # Endpoint A: readability pass (no P0), within budget.
    # Endpoint B: readability fail (P0), within budget.
    scores = [
        _score("A", "mcp_style_readability", 100),
        _score("A", "mcp_tool_metrics", 100),
        _score("B", "mcp_style_readability", 0),
        _score("B", "mcp_tool_metrics", 100),
    ]
    config = {"scorers": {"mcp_style_readability": None, "mcp_tool_metrics": None}}

    _, summary_df = analyzer.analyze_result(
        scores, config, num_prompts=0, num_trials=1
    )
    readability = summary_df[
        summary_df["metric_name"] == "mcp_style_readability"
    ].iloc[0]
    assert int(readability["correct_results_count"]) == 1  # only A is P0-clean
    assert int(readability["total_results_count"]) == 2

    metrics = summary_df[summary_df["metric_name"] == "mcp_tool_metrics"].iloc[0]
    assert int(metrics["correct_results_count"]) == 2  # both within budget
    assert int(metrics["total_results_count"]) == 2


# --------------------------------------------------------------------------
# Per-endpoint failures: the endpoints that could be checked are stored, the
# failed ones are recorded on the score rows, and the run counts as failed
# --------------------------------------------------------------------------
class _FakeTools:
    """A tools generator that fails, or waits on other products, for a test."""

    def __init__(self, errors=None, wait_for=None):
        self.errors = errors or {}
        self._wait_for = wait_for or {}
        self._done = collections.defaultdict(threading.Event)
        self.fetched = []

    def fetch_tools(self, endpoint):
        product = endpoint.get("product_name")
        self.fetched.append(product)
        for dep in self._wait_for.get(product, ()):
            assert self._done[dep].wait(timeout=5)
        try:
            if product in self.errors:
                raise self.errors[product]
            return [], "man page"
        finally:
            self._done[product].set()


class _FakeScorer:
    """A scorer that fails, or gives a score, for the products a test names."""

    def __init__(self, name, errors=None, scores=None):
        self.name = name
        self.errors = errors or {}
        self.scores = scores or {}
        self.ran = []

    def run(self, context):
        self.ran.append(context.product_name)
        if context.product_name in self.errors:
            raise self.errors[context.product_name]
        return ScoreContribution(
            row_fields={f"{self.name}_column": "value"},
            score=self.scores.get(context.product_name, 100),
            logs="scored",
        )


def _endpoint(product_name, endpoint_type="PROD", url=None):
    return {
        "product_name": product_name,
        "endpoint_type": endpoint_type,
        "tools_source": {
            "type": "http",
            "url": url or f"https://{product_name.lower()}.example.com/mcp",
        },
    }


def _orchestrator_with_fakes(
    endpoints, tools=None, scorers=None, workers=2, endpoint_types=None
):
    """The real orchestrator, with a fake tools generator and fake scorers."""
    from evaluator import get_orchestrator

    with tempfile.TemporaryDirectory() as d:
        ep_path = os.path.join(d, "endpoints.yaml")
        with open(ep_path, "w") as f:
            yaml.safe_dump({"endpoints": endpoints}, f)
        config = _base_config(ep_path, d)
        # A scorer that needs no model. The fakes below replace it.
        config["scorers"] = {"mcp_tool_metrics": {}}
        config["endpoint_types"] = endpoint_types or []
        config["runners"] = {"endpoint_runners": workers}
        orch = get_orchestrator(config, [], {})
    orch.tools_generator = tools or _FakeTools()
    orch.scorers = scorers or [
        _FakeScorer("mcp_tool_metrics"),
        _FakeScorer("mcp_style_readability"),
    ]
    return orch


def _stored(orch):
    """The result rows and the score rows that process() hands to reporting."""
    _, _, results_tf, scores_tf, _ = orch.process()
    stored = []
    for path in (results_tf, scores_tf):
        with open(path) as f:
            stored.append(json.load(f))
        os.unlink(path)
    return stored


def _products(rows):
    return [row["mcp_readability_product_name"] for row in rows]


def _score_facts(scores, id_):
    return [
        (s["comparator"], s["score"], s["comparison_error"])
        for s in scores
        if s["id"] == id_
    ]


def test_endpoint_that_fails_to_fetch_is_recorded_and_the_others_are_stored():
    tools = _FakeTools(errors={"Bad": McpToolsError("HTTP 503 from endpoint")})
    orch = _orchestrator_with_fakes(
        [_endpoint("Good"), _endpoint("Bad")], tools=tools
    )

    orch.evaluate([])  # Does not raise.

    rows, scores = _stored(orch)
    assert _products(rows) == ["Good"]
    assert len(scores) == 4
    assert _score_facts(scores, "Good") == [
        ("mcp_tool_metrics", 100, None),
        ("mcp_style_readability", 100, None),
    ]
    # One error row per configured scorer, though no scorer ran.
    assert _score_facts(scores, "Bad") == [
        ("mcp_tool_metrics", 0, "McpToolsError: HTTP 503 from endpoint"),
        ("mcp_style_readability", 0, "McpToolsError: HTTP 503 from endpoint"),
    ]
    assert [scorer.ran for scorer in orch.scorers] == [["Good"], ["Good"]]
    # An error row has the columns of a success row, and no others.
    success_columns = {
        frozenset(s) for s in scores if s["comparison_error"] is None
    }
    error_columns = {
        frozenset(s) for s in scores if s["comparison_error"] is not None
    }
    assert error_columns == success_columns
    assert len(success_columns) == 1
    assert orch.incomplete_reason == (
        "1 of 2 endpoint(s) failed and have no result row (McpToolsError: 1). "
        "First: Bad: McpToolsError: HTTP 503 from endpoint"
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        _endpoint("Named"),
        _endpoint("", url="https://unnamed.example.com/mcp"),
        {
            "endpoint_type": "PROD",
            "tools_source": {"type": "file", "path": "/tools/unnamed.json"},
        },
    ],
    ids=["product name", "url", "file path"],
)
def test_error_score_rows_have_the_id_of_the_endpoint_when_it_succeeds(endpoint):
    succeeding = _orchestrator_with_fakes([_endpoint("Other"), endpoint])
    succeeding.evaluate([])
    failing = _orchestrator_with_fakes(
        [_endpoint("Other"), endpoint],
        tools=_FakeTools(
            errors={endpoint.get("product_name"): RuntimeError("down")}
        ),
    )
    failing.evaluate([])

    success_ids = {s["id"] for s in succeeding.score_rows} - {"Other"}
    error_ids = {s["id"] for s in failing.score_rows if s["comparison_error"]}
    assert len(success_ids) == 1
    assert error_ids == success_ids


def test_orchestrator_partial_run_with_a_missing_tools_file():
    """The real scorers and tools generator, with one source that is not there."""
    with patch(
        "scorers.mcp_readability.style_readability.get_generator", return_value=_FakeLLM()
    ):
        from evaluator import get_orchestrator

        with tempfile.TemporaryDirectory() as d:
            ep_path = os.path.join(d, "endpoints.yaml")
            sources = {
                "Sample": _ds("datasets/mcp_readability/sample_tools.json"),
                "Bad": os.path.join(d, "missing.json"),
            }
            with open(ep_path, "w") as f:
                yaml.safe_dump(
                    {
                        "endpoints": [
                            {
                                "product_name": name,
                                "endpoint_type": "PROD",
                                "tools_source": {"type": "file", "path": path},
                            }
                            for name, path in sources.items()
                        ]
                    },
                    f,
                )
            orch = get_orchestrator(_base_config(ep_path, d), [], {})
            orch.evaluate([])
            rows, scores = _stored(orch)

    # The stored row is the row of a run where every endpoint succeeds.
    assert _products(rows) == ["Sample"]
    assert set(rows[0].keys()) == set(orch.columns)
    assert _score_facts(scores, "Sample") == [
        ("mcp_tool_metrics", 100, None),
        ("mcp_style_readability", 100, None),
    ]
    error = f"McpToolsError: Tools file not found: {sources['Bad']}"
    assert _score_facts(scores, "Bad") == [
        ("mcp_tool_metrics", 0, error),
        ("mcp_style_readability", 0, error),
    ]
    assert "1 of 2 endpoint(s) failed" in orch.incomplete_reason


def test_endpoint_whose_later_scorer_fails_has_no_result_row_and_only_error_rows():
    metrics = _FakeScorer("mcp_tool_metrics")
    readability = _FakeScorer(
        "mcp_style_readability",
        errors={"Bad": RuntimeError("the judge returned no JSON")},
    )
    orch = _orchestrator_with_fakes(
        [_endpoint("Bad"), _endpoint("Good")], scorers=[metrics, readability]
    )

    orch.evaluate([])

    rows, scores = _stored(orch)
    # The first scorer gave "Bad" a score before the second one failed.
    assert sorted(metrics.ran) == ["Bad", "Good"]
    assert _products(rows) == ["Good"]
    assert _score_facts(scores, "Bad") == [
        ("mcp_tool_metrics", 0, "RuntimeError: the judge returned no JSON"),
        ("mcp_style_readability", 0, "RuntimeError: the judge returned no JSON"),
    ]
    assert _score_facts(scores, "Good") == [
        ("mcp_tool_metrics", 100, None),
        ("mcp_style_readability", 100, None),
    ]
    assert "First: Bad: RuntimeError" in orch.incomplete_reason


@pytest.mark.parametrize("workers", [1, 4])
@pytest.mark.parametrize(
    "names", [["A", "B", "C"], ["C", "B", "A"], ["B", "C", "A"]]
)
def test_run_where_every_endpoint_fails_raises_the_same_error_each_time(
    workers, names
):
    errors = {
        "A": ValueError("a is down"),
        "B": McpToolsError("b is down"),
        "C": RuntimeError("c is down"),
    }
    # "A" is the first endpoint in report order; with multiple workers, force
    # it to fail last so completion order differs from report order.
    wait_for = {"A": ["B", "C"]} if workers > 1 else None
    tools = _FakeTools(errors=errors, wait_for=wait_for)
    orch = _orchestrator_with_fakes(
        [_endpoint(name) for name in names], tools=tools, workers=workers
    )

    with pytest.raises(Exception) as raised:
        orch.evaluate([])

    assert raised.value is errors["A"]
    assert sorted(tools.fetched) == ["A", "B", "C"]
    assert orch.incomplete_reason is None
    assert _stored(orch) == [[], []]


@pytest.mark.parametrize(
    "entry, error",
    [
        ("not-a-mapping", McpToolsInvalidConfigError),
        ({"product_name": "X", "endpoint_type": "bogus"}, ValueError),
        ({"product_name": "X"}, ValueError),
    ],
    ids=["not a mapping", "unknown endpoint_type", "no endpoint_type"],
)
@pytest.mark.parametrize(
    "endpoint_types", [[], ["PROD"]], ids=["no filter", "filter"]
)
def test_malformed_entry_aborts_the_run_before_any_endpoint_is_fetched(
    entry, error, endpoint_types
):
    tools = _FakeTools()
    # One worker, and the malformed entry is last: the valid endpoints would
    # be fetched first if an entry were validated when its turn comes.
    orch = _orchestrator_with_fakes(
        [_endpoint("A"), _endpoint("B"), entry],
        tools=tools,
        workers=1,
        endpoint_types=endpoint_types,
    )

    with pytest.raises(error) as raised:
        orch.evaluate([])

    assert type(raised.value) is error
    assert tools.fetched == []
    assert [scorer.ran for scorer in orch.scorers] == [[], []]
    assert orch.incomplete_reason is None
    assert _stored(orch) == [[], []]


@pytest.mark.parametrize(
    "rejection",
    [
        McpToolsNotPermittedError("stdio tool sources are not permitted"),
        McpToolsInvalidConfigError("tools_source.type is required"),
    ],
    ids=["not permitted", "invalid config"],
)
@pytest.mark.parametrize("workers", [1, 4])
def test_endpoint_that_the_tools_generator_rejects_aborts_the_run(
    rejection, workers
):
    """A rejection comes from the run config, so it is not recorded per endpoint.

    The Eval RPC maps these two errors to PERMISSION_DENIED and to
    INVALID_ARGUMENT, also when other endpoints of the run succeed or fail.
    """
    tools = _FakeTools(
        errors={"Rejected": rejection, "Down": McpToolsError("HTTP 503")}
    )
    orch = _orchestrator_with_fakes(
        [_endpoint("Down"), _endpoint("Good"), _endpoint("Rejected")],
        tools=tools,
        workers=workers,
    )

    with pytest.raises(type(rejection)) as raised:
        orch.evaluate([])

    assert raised.value is rejection
    assert orch.incomplete_reason is None
    assert _stored(orch) == [[], []]


# A URL with a password and with an API key in its query string.
_PASSWORD = "s3cr3tPW"
_API_KEY = "t0kenVAL"
_SECRET_URL = (
    f"https://user:{_PASSWORD}@host.example.com/mcp?key={_API_KEY}&alt=sse"
)


def test_error_text_is_redacted_and_capped():
    error = McpToolsError(f"GET {_SECRET_URL} failed: " + "x" * 2000)

    text = _error_text(error)

    assert text.startswith(
        "McpToolsError: GET https://user:[REDACTED]@host.example.com/mcp?"
        "[REDACTED] failed: xxx"
    )
    assert _PASSWORD not in text
    assert _API_KEY not in text
    assert len(text) == MAX_ERROR_TEXT_CHARS


def test_error_text_redacts_pathless_url_query_containing_at_sign():
    url = f"https://host.example.com:8443?email=a@b.com&key={_API_KEY}"
    text = _error_text(McpToolsError(f"GET {url} failed"))

    assert _API_KEY not in text
    assert "a@b.com" not in text
    assert text == (
        "McpToolsError: GET https://host.example.com:8443?[REDACTED] failed"
    )


def test_error_text_keeps_no_part_of_a_secret_that_the_cap_cuts():
    """The URL is moved across the cap, one character at a time."""
    first = MAX_ERROR_TEXT_CHARS - len(_SECRET_URL) - 40
    for padding in range(first, MAX_ERROR_TEXT_CHARS + 5):
        error = McpToolsError("x" * padding + " " + _SECRET_URL + " failed")

        text = _error_text(error)

        assert len(text) <= MAX_ERROR_TEXT_CHARS, padding
        assert _PASSWORD[:4] not in text, padding
        assert _API_KEY[:4] not in text, padding


def test_error_text_of_a_long_error_without_a_url_takes_linear_time():
    """A long run of word characters, such as a base64 blob in an error.

    A redaction pattern that starts with the URL scheme takes quadratic time
    on it: about 15 seconds for this error, instead of milliseconds.
    """
    error = McpToolsError("A" * 100_000)

    start = time.monotonic()
    text = _error_text(error)

    assert time.monotonic() - start < 5
    assert len(text) == MAX_ERROR_TEXT_CHARS


def test_stored_error_and_incomplete_reason_have_no_secret_of_a_url():
    tools = _FakeTools(
        errors={"": McpToolsError(f"GET {_SECRET_URL} returned 503")}
    )
    orch = _orchestrator_with_fakes(
        [_endpoint("Good"), _endpoint("", url=_SECRET_URL)], tools=tools
    )

    orch.evaluate([])

    _, scores = _stored(orch)
    errors = [s["comparison_error"] for s in scores if s["comparison_error"]]
    assert len(errors) == 2
    serialized_scores = json.dumps(scores)
    for text in [serialized_scores, orch.incomplete_reason]:
        assert _PASSWORD not in text
        assert _API_KEY not in text
    # The endpoint has no product name: the reason names it by its source.
    assert orch.incomplete_reason == (
        "1 of 2 endpoint(s) failed and have no result row (McpToolsError: 1). "
        "First: https://user:[REDACTED]@host.example.com/mcp?[REDACTED]: "
        "McpToolsError: GET https://user:[REDACTED]@host.example.com/mcp?"
        "[REDACTED] returned 503"
    )


def test_incomplete_reason_redacts_password_and_query_of_schemeless_url():
    """An endpoints config may give a URL without a scheme."""
    tools = _FakeTools(errors={"": McpToolsError("HTTP 503 from endpoint")})
    orch = _orchestrator_with_fakes(
        [
            _endpoint("Good"),
            _endpoint(
                "",
                url=f"user:{_PASSWORD}@host.example.com/mcp?key={_API_KEY}&alt=sse",
            ),
        ],
        tools=tools,
    )

    orch.evaluate([])

    _, scores = _stored(orch)
    assert _PASSWORD not in json.dumps(scores)
    assert _API_KEY not in json.dumps(scores)
    assert orch.incomplete_reason == (
        "1 of 2 endpoint(s) failed and have no result row (McpToolsError: 1). "
        "First: user:[REDACTED]@host.example.com/mcp?[REDACTED]: "
        "McpToolsError: HTTP 503 from endpoint"
    )


def test_incomplete_reason_has_the_first_non_empty_line_of_the_error_only():
    error = McpToolsError("\nHTTP 503 from endpoint\n<html>Service Unavailable")
    orch = _orchestrator_with_fakes(
        [_endpoint("Good"), _endpoint("Bad")],
        tools=_FakeTools(errors={"Bad": error}),
    )

    orch.evaluate([])

    assert orch.incomplete_reason == (
        "1 of 2 endpoint(s) failed and have no result row (McpToolsError: 1). "
        "First: Bad: McpToolsError: HTTP 503 from endpoint"
    )
    # The score rows keep every line.
    _, scores = _stored(orch)
    assert _score_facts(scores, "Bad")[0][2] == (
        "McpToolsError: \nHTTP 503 from endpoint\n<html>Service Unavailable"
    )


def test_incomplete_reason_stays_short_when_many_endpoints_fail():
    names = [f"Product {i:02d} " + "n" * 300 for i in range(40)]
    message = "first line " + "e" * 1000 + "\nsecond line"
    tools = _FakeTools(errors={name: McpToolsError(message) for name in names})
    orch = _orchestrator_with_fakes(
        [_endpoint("Good")]
        + [
            _endpoint(name, url=f"https://p{i}.example.com/mcp")
            for i, name in enumerate(names)
        ],
        tools=tools,
        workers=8,
    )

    orch.evaluate([])

    reason = orch.incomplete_reason
    assert reason.startswith(
        "40 of 41 endpoint(s) failed and have no result row "
        "(McpToolsError: 40). First: Product 00 nnn"
    )
    assert "second line" not in reason
    assert len(reason) < 600


def test_failed_endpoints_count_in_each_scorer_total_and_not_as_passes():
    """The score rows of a partial run, through the shared analyzer."""
    import reporting.analyzer as analyzer

    metrics = _FakeScorer("mcp_tool_metrics")
    # "B" is checked and does not pass. "C" and "D" cannot be fetched.
    readability = _FakeScorer("mcp_style_readability", scores={"B": 0})
    tools = _FakeTools(
        errors={"C": McpToolsError("down"), "D": McpToolsError("down")}
    )
    orch = _orchestrator_with_fakes(
        [_endpoint(name) for name in "ABCD"],
        tools=tools,
        scorers=[metrics, readability],
    )
    orch.evaluate([])
    _, scores = _stored(orch)
    config = {
        "orchestrator": "mcp_readability",
        "scorers": {"mcp_style_readability": None, "mcp_tool_metrics": None},
    }

    _, summary_df = analyzer.analyze_result(
        scores, config, num_prompts=0, num_trials=1
    )

    counts = {
        row["metric_name"]: (
            int(row["correct_results_count"]),
            int(row["total_results_count"]),
        )
        for _, row in summary_df.iterrows()
    }
    assert counts["mcp_style_readability"] == (1, 4)
    assert counts["mcp_tool_metrics"] == (2, 4)


def test_incomplete_reason_is_set_by_a_partial_run_only():
    tools = _FakeTools()
    orch = _orchestrator_with_fakes(
        [_endpoint("A"), _endpoint("B")], tools=tools
    )
    assert orch.incomplete_reason is None  # A new orchestrator.

    orch.evaluate([])
    assert orch.incomplete_reason is None  # Every endpoint succeeded.

    tools.errors = {"B": McpToolsError("down")}
    orch.evaluate([])
    assert orch.incomplete_reason.startswith("1 of 2 endpoint(s) failed")

    # The next run of the same orchestrator keeps nothing of the partial one.
    tools.errors = {}
    orch.evaluate([])
    assert orch.incomplete_reason is None
    rows, scores = _stored(orch)
    assert _products(rows) == ["A", "B"]
    assert [s["comparison_error"] for s in scores] == [None] * 4


def test_run_that_fails_after_a_partial_run_keeps_nothing_of_it():
    tools = _FakeTools(errors={"B": McpToolsError("b is down")})
    orch = _orchestrator_with_fakes(
        [_endpoint("A"), _endpoint("B")], tools=tools
    )
    orch.evaluate([])
    assert orch.rows and orch.score_rows and orch.incomplete_reason

    tools.errors["A"] = McpToolsError("a is down")
    with pytest.raises(McpToolsError):
        orch.evaluate([])

    assert orch.incomplete_reason is None
    assert _stored(orch) == [[], []]


def test_run_whose_filter_keeps_no_endpoint_is_not_incomplete():
    tools = _FakeTools()
    orch = _orchestrator_with_fakes(
        [_endpoint("A")], tools=tools, endpoint_types=["DEV"]
    )

    orch.evaluate([])

    assert tools.fetched == []
    assert orch.incomplete_reason is None
    assert _stored(orch) == [[], []]


def test_output_order_does_not_depend_on_which_endpoint_finishes_first():
    names = ["A", "B", "C", "D", "E"]
    errors = {"B": McpToolsError("b is down"), "D": RuntimeError("d is down")}
    outputs = []
    for workers, order, wait_for in [
        (1, names, None),
        (5, names, {"A": ["B", "C"], "B": ["C"]}),
        (5, names[::-1], {"E": ["D", "C"], "D": ["C"]}),
        (2, ["C", "E", "A", "D", "B"], {"A": ["B"]}),
    ]:
        orch = _orchestrator_with_fakes(
            [_endpoint(name) for name in order],
            tools=_FakeTools(errors=errors, wait_for=wait_for),
            workers=workers,
        )
        orch.evaluate([])
        rows, scores = _stored(orch)
        outputs.append(
            (
                _products(rows),
                [(s["id"], s["comparator"]) for s in scores],
                orch.incomplete_reason,
            )
        )

    products, score_keys, reason = outputs[0]
    assert products == ["A", "C", "E"]
    # Success rows and error rows are in one order: endpoint, then scorer.
    assert score_keys == [
        (name, scorer)
        for name in names
        for scorer in ("mcp_tool_metrics", "mcp_style_readability")
    ]
    assert reason == (
        "2 of 5 endpoint(s) failed and have no result row "
        "(McpToolsError: 1, RuntimeError: 1). "
        "First: B: McpToolsError: b is down"
    )
    assert outputs[1:] == [outputs[0]] * 3


def test_only_mcp_readability_asks_the_eval_rpc_to_fail_an_incomplete_run():
    """The flag is read from the real classes, by the name the Eval RPC uses.

    eval_service_incomplete_test.py covers what the RPC does with it.
    """
    from evaluator.orchestrator import Orchestrator

    assert McpReadabilityOrchestrator.fails_rpc_when_incomplete is True
    assert Orchestrator.fails_rpc_when_incomplete is False
    assert Orchestrator.incomplete_reason is None
    orch = _orchestrator_with_fakes([_endpoint("A")])
    assert orch.fails_rpc_when_incomplete is True
