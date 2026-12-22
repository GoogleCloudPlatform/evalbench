"""Process datasets."""

from typing import Any, Optional
import json
import logging
import fnmatch
from collections.abc import Sequence
from dataset.evalinput import EvalInputRequest
from dataset.evalinteractinput import EvalInteractInputRequest
from dataset.evalgeminicliinput import EvalGeminiCliRequest
from dataset.cortadoinput import EvalCortadoRequest
from dataset.dataengineeringagentinput import EvalDeaRequest
from itertools import chain
import os
import re
import stat

from util.safepath import (
    SessionPathConfinementError,
    read_confined_text,
    safe_session_path,
)

# Matches _MAX_GRPC_RECEIVE_MESSAGE_BYTES in eval_server.py (32 MiB).
MAX_DATASET_FILE_BYTES = 32 * 1024 * 1024

_RECOGNIZED_DATASET_FORMATS = frozenset({
    "evalbench-standard-format",
    "bird-standard-format",
    "bird-interact-format",
    "cortado-format",
    "dea-format",
    "gemini-cli-format",
    "agent-format",
    "dataset-quality-format",
})


_ENV_PLACEHOLDER_RE = re.compile(r"\$\{([^}]+)\}")

# A dataset from a client can read only the variables in this setting.
SERVER_ENV_VARS_SETTING = "EVALBENCH_DATASET_ENV_VARS"
_DEFAULT_SERVER_ENV_VARS = (
    "EVAL_GCP_PROJECT_ID,EVAL_GCP_PROJECT_REGION,GOOGLE_CLOUD_PROJECT"
)


def server_env_names() -> set[str]:
    """Returns the variables that a dataset from a client can read.

    On the eval server the dataset comes from the client, and ListEvalInputs
    sends the expanded dataset to the client. Thus the server expands only
    the variables in EVALBENCH_DATASET_ENV_VARS (comma-separated).
    """
    names = os.environ.get(SERVER_ENV_VARS_SETTING, _DEFAULT_SERVER_ENV_VARS)
    return {name.strip() for name in names.split(",") if name.strip()}


def _expand_env_placeholders(
    text: str, source_path: str, allowed_env_names: Optional[set[str]] = None
) -> str:
    """Substitutes ``${VAR}`` placeholders in a raw dataset from the
    environment, so values like a GCP project are supplied at runtime instead
    of hard-coded. Fails fast on any unresolved placeholder rather than
    passing a literal ``${VAR}`` to the agent.

    If ``allowed_env_names`` is not None, only these variables are expanded,
    and the form without braces (``$VAR``) is not expanded. The eval server
    uses this for a dataset from a client.
    """
    if allowed_env_names is None:
        expanded = os.path.expandvars(text)
    else:
        def replace(match: re.Match) -> str:
            name = match.group(1)
            if name in allowed_env_names and name in os.environ:
                return os.environ[name]
            return match.group(0)

        expanded = _ENV_PLACEHOLDER_RE.sub(replace, text)
    unresolved = sorted(
        {m.group(1) for m in _ENV_PLACEHOLDER_RE.finditer(expanded)}
    )
    if unresolved:
        if allowed_env_names is None:
            hint = (
                "Export the corresponding environment variable(s) "
                f"before running (e.g. `export {unresolved[0]}=...`)."
            )
        else:
            hint = (
                "On the eval server, a dataset can read only these "
                f"variables: {sorted(allowed_env_names)}. "
                f"The {SERVER_ENV_VARS_SETTING} "
                "variable of the server sets this list."
            )
        raise ValueError(
            f"Unresolved ${{...}} placeholder(s) in dataset {source_path}: "
            f"{unresolved}. {hint}"
        )
    return expanded


def _read_dataset_text(
    path: object,
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
) -> str:
    """Reads dataset file text, confining reads to `session_dir` when set."""
    if session_dir is not None:
        limit = MAX_DATASET_FILE_BYTES if max_bytes is None else max_bytes
        return read_confined_text(session_dir, path, max_bytes=limit)
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(
            f"Dataset path must be a path string, got {type(path).__name__}"
        )
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _safe_dataset_dir(session_dir: str, dataset_dir: object) -> str:
    """Validates `dataset_dir` stays strictly inside `session_dir`."""
    resolved = safe_session_path(
        session_dir, dataset_dir, allow_directory=True
    )
    try:
        st = os.lstat(resolved)
    except FileNotFoundError:
        return resolved
    except OSError as e:
        raise SessionPathConfinementError(
            f"dataset_directory failed confinement check: {dataset_dir!r}"
        ) from e
    if not stat.S_ISDIR(st.st_mode):
        raise SessionPathConfinementError(
            f"dataset_directory must be a directory: {dataset_dir!r}"
        )
    return resolved


def _validate_selected_database(selected_database: object) -> str:
    """Validates `selected_database` is a single safe path component."""
    if (
        not isinstance(selected_database, str)
        or not selected_database
        or selected_database in (".", "..")
        or "\x00" in selected_database
        or "/" in selected_database
        or "\\" in selected_database
        or (os.sep and os.sep in selected_database)
        or (os.altsep and os.altsep in selected_database)
    ):
        raise ValueError(f"Invalid selected_database: {selected_database!r}")
    return selected_database


def load_schema(
    dataset_dir: str,
    selected_database: str,
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
):
    schema = ""
    if session_dir is not None:
        selected_database = _validate_selected_database(selected_database)
        resolved_dir = _safe_dataset_dir(session_dir, dataset_dir)
        schema_path = os.path.join(
            resolved_dir,
            selected_database,
            f"{selected_database}_schema.txt",
        )
        try:
            return _read_dataset_text(
                schema_path, session_dir=session_dir, max_bytes=max_bytes
            )
        except FileNotFoundError:
            return ""
    schema_path = f"{dataset_dir}/{selected_database}/{selected_database}_schema.txt"
    if os.path.exists(schema_path):
        with open(schema_path, "r", encoding="utf-8") as f:
            schema = f.read()
    return schema


def load_knowledge(
    dataset_dir: str,
    selected_database: str,
    knowledge_ambiguity: list = [],
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
):
    exclude_ids = []
    external_kg_list = []
    for knowledge_amb_i in knowledge_ambiguity:
        exclude_ids.append(knowledge_amb_i["deleted_knowledge"])

    if session_dir is not None:
        selected_database = _validate_selected_database(selected_database)
        resolved_dir = _safe_dataset_dir(session_dir, dataset_dir)
        external_kg_path = os.path.join(
            resolved_dir,
            selected_database,
            f"{selected_database}_kb.jsonl",
        )
        try:
            content = _read_dataset_text(
                external_kg_path, session_dir=session_dir, max_bytes=max_bytes
            )
        except FileNotFoundError:
            content = ""
        for line in content.splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            if obj.get("id") not in exclude_ids:
                external_kg_list.append(json.dumps(obj))
    else:
        external_kg_path = f"{dataset_dir}/{selected_database}/{selected_database}_kb.jsonl"
        if os.path.exists(external_kg_path):
            with open(external_kg_path, "r", encoding="utf-8") as f:
                for line in f:
                    if not line.strip():
                        continue
                    obj = json.loads(line)
                    if obj.get("id") not in exclude_ids:
                        external_kg_list.append(json.dumps(obj))

    external_kg = "\n".join(external_kg_list)
    return external_kg


def load_bird_interact_dataset(
    json_file_path,
    config,
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
):
    input_items: dict[str, list[EvalInteractInputRequest]] = {
        "dql": [],
        "dml": [],
        "ddl": [],
    }
    dataset_dir = config.get("dataset_directory")
    if session_dir is not None:
        dataset_dir = _safe_dataset_dir(session_dir, dataset_dir)
    elif not dataset_dir:
        raise ValueError("bird-interact-format requires 'dataset_directory'")
    max_turn = config.get("max_turn", 6)
    num_evals_to_run = config.get("num_evals_to_run", 0)

    content = _read_dataset_text(
        json_file_path, session_dir=session_dir, max_bytes=max_bytes
    )
    for line in content.splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        category = item["category"]
        if category == "Query":
            item["query_type"] = "dql"
        elif category == "Management":
            item["query_type"] = "ddl"
        else:
            logging.error("Unknown category: %s", category)

        selected_database = item.get("selected_database")
        item["turn"] = 0
        item["schema"] = load_schema(
            dataset_dir,
            selected_database,
            session_dir=session_dir,
            max_bytes=max_bytes,
        )
        item["knowledge"] = load_knowledge(
            dataset_dir,
            selected_database,
            item["knowledge_ambiguity"],
            session_dir=session_dir,
            max_bytes=max_bytes,
        )
        min_turn = len(item["user_query_ambiguity"]["critical_ambiguity"]) + len(
            item["knowledge_ambiguity"]
        )
        item["min_turn"] = min_turn
        item["max_turn"] = max_turn

        eval_input = EvalInteractInputRequest(
            id=item["instance_id"],
            amb_user_query=item["amb_user_query"],
            query_type=item["query_type"],
            eval_query="",
            database=item["selected_database"],
            dialects=["postgres"],
            tags=item["difficulty_tier"],
            payload=item,
        )
        input_items[eval_input.query_type].append(eval_input)
        if (
            num_evals_to_run > 0
            and len(input_items[eval_input.query_type]) == num_evals_to_run
        ):
            break

    return input_items


def load_dea_json(
    json_file_path,
    config,
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
):
    all_items: dict[str, list[EvalDeaRequest]] = {
        "dea-format": [],
    }
    content = _read_dataset_text(
        json_file_path, session_dir=session_dir, max_bytes=max_bytes
    )
    data = json.loads(content)

    # Filter scenarios
    scenarios = data.get("scenarios", [])
    filtered_scenarios = _filter_scenarios(scenarios, config)
    if scenarios and not filtered_scenarios:
        return all_items

    if "scenarios" in data:
        data["scenarios"] = filtered_scenarios

    eval_input = EvalDeaRequest(
        raw_dict=data
    )
    all_items["dea-format"].append(eval_input)

    return all_items


def _normalize_scenario_filters(config: dict) -> tuple[set[str], list[str]]:
    """Normalizes optional `scenarios` and `scenario_pattern` filters from config."""
    raw_scenarios = config.get("scenarios")
    allowed: set[str] = set()
    if raw_scenarios is not None and not isinstance(raw_scenarios, bool):
        if isinstance(raw_scenarios, str):
            allowed = {s.strip() for s in raw_scenarios.split(",") if s.strip()}
        elif isinstance(raw_scenarios, (list, tuple, set)):
            allowed = {
                str(s).strip()
                for s in raw_scenarios
                if s is not None and not isinstance(s, bool) and str(s).strip()
            }
        else:
            token = str(raw_scenarios).strip()
            if token:
                allowed = {token}

    raw_pattern = config.get("scenario_pattern")
    patterns: list[str] = []
    if raw_pattern is not None and not isinstance(raw_pattern, bool):
        if isinstance(raw_pattern, str):
            pat = raw_pattern.strip()
            if pat:
                patterns = [pat]
        elif isinstance(raw_pattern, (list, tuple, set)):
            patterns = [
                str(p).strip()
                for p in raw_pattern
                if p is not None and not isinstance(p, bool) and str(p).strip()
            ]
        else:
            pat = str(raw_pattern).strip()
            if pat:
                patterns = [pat]

    return allowed, patterns


def _matches_scenario_filters(
    raw_id: Any, allowed: set[str], patterns: list[str]
) -> bool:
    """Returns True if an item ID satisfies the normalized scenario filters."""
    if not allowed and not patterns:
        return True
    if raw_id is None or isinstance(raw_id, bool):
        return False
    item_id = str(raw_id).strip()
    if not item_id:
        return False
    if allowed and item_id not in allowed:
        return False
    if patterns and not any(fnmatch.fnmatchcase(item_id, pat) for pat in patterns):
        return False
    return True


def _filter_scenarios(scenarios: list[dict], config: dict) -> list[dict]:
    """Filters a list of scenarios based on explicit IDs or glob pattern in config."""
    allowed, patterns = _normalize_scenario_filters(config)

    # If no filters are specified, return the original list (run all)
    if not allowed and not patterns:
        return scenarios

    return [
        scenario
        for scenario in scenarios
        if _matches_scenario_filters(scenario.get("id"), allowed, patterns)
    ]


def load_cortado_json(
    json_file_path,
    config,
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
):
    all_items: dict[str, list[EvalCortadoRequest]] = {
        "cortado-format": [],
    }
    content = _read_dataset_text(
        json_file_path, session_dir=session_dir, max_bytes=max_bytes
    )
    data = json.loads(content)

    scenarios = data.get("scenarios", [])
    filtered_scenarios = _filter_scenarios(scenarios, config)
    for scenario in filtered_scenarios:
        eval_input = EvalCortadoRequest(
            raw_dict=scenario
        )
        all_items["cortado-format"].extend([eval_input])

    return all_items


def load_gemini_cli_json(
    json_file_path,
    config,
    allowed_env_names=None,
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
):
    all_items: dict[str, list[EvalGeminiCliRequest]] = {
        "gemini-cli-format": [],
    }
    json_item = _read_dataset_text(
        json_file_path, session_dir=session_dir, max_bytes=max_bytes
    )
    json_item = _expand_env_placeholders(
        json_item, str(json_file_path), allowed_env_names)
    item = json.loads(json_item)

    # Filter scenarios
    scenarios = item.get("scenarios", [])
    filtered_scenarios = _filter_scenarios(scenarios, config)
    if scenarios and not filtered_scenarios:
        return all_items

    item["scenarios"] = filtered_scenarios

    # Resolve work_dir for scenarios
    dataset_dir = os.path.dirname(os.path.normpath(os.fspath(json_file_path)))
    for scenario in item["scenarios"]:
        if "work_dir" in scenario:
            work_dir = scenario["work_dir"]
            # Resolve relative to dataset file
            if not os.path.isabs(work_dir):
                work_dir = os.path.abspath(os.path.join(dataset_dir, work_dir))
            scenario["resolved_work_dir"] = work_dir

    # Update payload with modified JSON
    updated_json_item = json.dumps(item)

    eval_input = EvalGeminiCliRequest(
        id=item.get("id", "0"),
        payload=updated_json_item,
    )
    all_items["gemini-cli-format"].extend([eval_input])
    return all_items


def load_dataset_quality_json(
    json_file_path,
    config,
    allowed_env_names=None,
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
):
    """Load a CUJ evalset as a single wrapper scenario for holistic grading.

    Dataset quality grades the whole dataset at once, but the agent pipeline scores
    per scenario. Bundling every CUJ into one wrapper scenario (under ``all_cujs``)
    makes the pipeline invoke the scorer exactly once with the full dataset. The
    ``dataset_quality`` scorer reads ``all_cujs`` back out.
    """
    all_items: dict[str, list[EvalGeminiCliRequest]] = {
        "dataset-quality-format": [],
    }
    raw_text = _read_dataset_text(
        json_file_path, session_dir=session_dir, max_bytes=max_bytes
    )
    json_item = _expand_env_placeholders(
        raw_text, str(json_file_path), allowed_env_names)
    item = json.loads(json_item)

    scenarios = _filter_scenarios(item.get("scenarios", []), config)
    # The wrapper id is a fixed placeholder for the one bundled scenario; the
    # scorer reads ``all_cujs``, not this id. It becomes the eval id on every
    # score row (the request id below does not propagate to the score rows).
    wrapper = {
        "id": "dataset_quality",
        "starting_prompt": "",
        "all_cujs": scenarios,
    }
    eval_input = EvalGeminiCliRequest(
        id=item.get("id", "0"),
        payload=json.dumps({"scenarios": [wrapper]}),
    )
    all_items["dataset-quality-format"].append(eval_input)
    return all_items


def load_json(
    json_file_path,
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
):
    all_items = []
    content = _read_dataset_text(
        json_file_path, session_dir=session_dir, max_bytes=max_bytes
    )
    all_items.extend(json.loads(content))
    return all_items


def load_dataset_from_json(
    json_file_path,
    config,
    allowed_env_names=None,
    *,
    session_dir: Optional[str] = None,
    max_bytes: Optional[int] = None,
):
    """Loads the dataset in the format of config["dataset_format"].

    allowed_env_names: the variables that a ${VAR} placeholder can read. None
    means all. The eval server gives server_env_names().
    session_dir: when set, confines every dataset file read to this directory
    using dir_fd and O_NOFOLLOW.
    """
    # No dataset path (e.g. orchestrators driven by their run config rather than a
    # prompt dataset): nothing to load. flatten_dataset({}) yields []. Log it so
    # a run that *did* expect a dataset (missing/misconfigured dataset_config)
    # doesn't fail silently.
    if json_file_path is None or json_file_path == "":
        logging.info(
            "load_dataset_from_json: no dataset path provided; returning an "
            "empty dataset. Expected only for orchestrators that drive their "
            "own inputs from the run config."
        )
        return {}
    if isinstance(json_file_path, dict):
        if "prompts_file" not in json_file_path:
            raise ValueError(
                "dataset_config mapping must specify 'prompts_file'."
            )
        json_file_path = json_file_path["prompts_file"]
        if session_dir is None and (
            json_file_path is None or json_file_path == ""
        ):
            return {}
        if not isinstance(json_file_path, str) or not json_file_path.strip():
            raise ValueError(
                "dataset_config.prompts_file must be a path string, got "
                f"{json_file_path!r}"
            )
    if session_dir is not None:
        if not isinstance(json_file_path, str):
            raise ValueError(
                "dataset_config must be a path string or mapping, got "
                f"{type(json_file_path).__name__}"
            )
    elif not isinstance(json_file_path, (str, os.PathLike)):
        raise ValueError(
            "dataset_config must be a path string, got "
            f"{type(json_file_path).__name__}"
        )

    dataset_format = config.get("dataset_format", "evalbench-standard-format")
    if (
        not isinstance(dataset_format, str)
        or dataset_format not in _RECOGNIZED_DATASET_FORMATS
    ):
        raise ValueError("Dataset not in any of the recognised formats")

    input_items = {}
    if dataset_format == "bird-interact-format":
        all_items = load_bird_interact_dataset(
            json_file_path, config, session_dir=session_dir, max_bytes=max_bytes
        )
    elif dataset_format in ("gemini-cli-format", "agent-format"):
        all_items = load_gemini_cli_json(
            json_file_path,
            config,
            allowed_env_names,
            session_dir=session_dir,
            max_bytes=max_bytes,
        )
    elif dataset_format == "dataset-quality-format":
        all_items = load_dataset_quality_json(
            json_file_path,
            config,
            allowed_env_names,
            session_dir=session_dir,
            max_bytes=max_bytes,
        )
    elif dataset_format == "cortado-format":
        all_items = load_cortado_json(
            json_file_path, config, session_dir=session_dir, max_bytes=max_bytes
        )
    elif dataset_format == "dea-format":
        all_items = load_dea_json(
            json_file_path, config, session_dir=session_dir, max_bytes=max_bytes
        )
    else:
        all_items = load_json(
            json_file_path, session_dir=session_dir, max_bytes=max_bytes
        )

    if dataset_format == "evalbench-standard-format":
        config["orchestrator"] = "oneshot"
        input_items = load_dataset(all_items, config)
    elif dataset_format == "bird-standard-format":
        config["orchestrator"] = "oneshot"
        input_items = load_dataset_from_bird_format(all_items, config)
    elif dataset_format == "bird-interact-format":
        if "orchestrator" not in config:
            config["orchestrator"] = "interact"
        input_items = all_items
    elif dataset_format == "cortado-format":
        if "orchestrator" not in config:
            config["orchestrator"] = "cortado"
        input_items = all_items
    elif dataset_format == "dea-format":
        if "orchestrator" not in config:
            config["orchestrator"] = "dea"
        input_items = all_items
    elif dataset_format in ("gemini-cli-format", "agent-format"):
        if "orchestrator" not in config:
            config["orchestrator"] = "agent" if dataset_format == "agent-format" else "geminicli"
        input_items = all_items
    elif dataset_format == "dataset-quality-format":
        config["orchestrator"] = "agent"
        input_items = all_items

    if dataset_format not in ["gemini-cli-format", "bird-interact-format", "agent-format", "cortado-format", "dataset-quality-format"]:
        totalEntries = sum(len(input_items.get(q, []))
                           for q in ["dql", "dml", "ddl"])
        logging.info(f"Converted {totalEntries} entries to EvalInput.")
    return input_items


def load_dataset_from_bird_format(dataset: Sequence[dict], config):
    input_items: dict[str, list[EvalInputRequest]] = {
        "dql": [], "dml": [], "ddl": []}
    dataset_config = config.get("dataset_config", "")
    if isinstance(dataset_config, dict):
        dataset_config = dataset_config.get("prompts_file", "")
    dataset_str = str(dataset_config).split("/")[-1].replace(".json", "")
    dialects = config["dialects"]
    query_type = "dql"
    for item in dataset:
        # Add "ifs" to handle situations when some keys do not in(or in different format of) the BIRD evaluation dataset
        if "question_id" not in item and "id" in item:
            item["question_id"] = item["id"]
        if "question" not in item and "other" in item:
            item["question"] = item["other"]["question"]
        if "evidence" not in item and "other" in item:
            item["evidence"] = item["other"]["evidence"]
        if "question" not in item and "other" in item:
            item["question"] = item["other"]["question"]
        if "db_id" not in item:
            item["db_id"] = dataset_str
        if "difficulty" not in item and "tags" in item:
            item["difficulty"] = item["tags"]

        golden_sql_dict = item.get("golden_sql", {})
        if not golden_sql_dict and item.get("SQL"):
            # Fallback to single SQL string mapped to all requested dialects
            golden_sql_dict = {d: item["SQL"] for d in config["dialects"]}

        if golden_sql_dict:
            eval_input = EvalInputRequest(
                id=item["question_id"],
                nl_prompt="".join([item["question"], item["evidence"]]).replace(
                    "`", '"'
                ),
                query_type=query_type,
                database=item["db_id"],
                dialects=config["dialects"],
                golden_sql=golden_sql_dict,
                eval_query="",
                setup_sql="",
                cleanup_sql="",
                tags=[item["difficulty"]],
                other={},
            )
            input_items[eval_input.query_type].append(eval_input)
    return input_items


def load_dataset(dataset: Sequence[dict], config):
    input_items: dict[str, list[EvalInputRequest]] = {
        "dql": [], "dml": [], "ddl": []}
    for item in dataset:
        if not _item_meets_config_filters(item, config):
            continue
        eval_input = EvalInputRequest(
            id=item["id"],
            nl_prompt=item.get("nl_prompt", ""),
            query_type=item.get("query_type", "dql").lower(),
            database=item.get("database", ""),
            dialects=_union_dialects(
                item.get("dialects", []), config.get("dialects", [])),
            golden_sql=item.get("golden_sql", []),
            eval_query=item.get("eval_query", ""),
            setup_sql=item.get("setup_sql", []),
            cleanup_sql=item.get("cleanup_sql", []),
            tags=item.get("tags", []),
            other=build_normalized_other(item.get("other")),
        )
        input_items[eval_input.query_type].append(eval_input)
    return input_items


def _union_dialects(item_dialects: list[str], config_dialects: list[str]):
    if not len(config_dialects):
        return item_dialects
    return list(set(item_dialects) & set(config_dialects))


def _item_meets_config_filters(item: dict, config: dict):
    allowed, patterns = _normalize_scenario_filters(config)
    if not _matches_scenario_filters(item.get("id"), allowed, patterns):
        return False

    if item["query_type"].lower() not in config.get(
        "query_types", ["dql", "dml", "ddl"]
    ):
        return False
    if len(config.get("databases", [])) and item["database"] not in config.get(
        "databases", []
    ):
        return False
    if len(config.get("dialects", [])):
        for dialect in item["dialects"]:
            if dialect in config.get("dialects", []):
                return True
    else:
        return True
    return False


def build_normalized_other(other: Optional[dict[str, Any]]):
    if not other:
        return {}
    return {key: json.dumps(value) for key, value in other.items()}


def breakdown_datasets(total_dataset: list[EvalInputRequest]):
    """
    The shape of the output will be dict[str, dict[str, list[EvalInputRequest]]]
    in the following format:
    {
      dialect (str):
      -> database (str):
          -> query_type (str; [dql,dml,ddl]):
              -> list[EvalInputRequest]
    }
    """
    total_dataset_len = 0
    total_db_len = 0
    datasets: dict[str, dict[str, dict[str, list[EvalInputRequest]]]] = {}
    for input in total_dataset:
        for dialect in input.dialects:
            if dialect not in datasets:
                datasets[dialect] = {}
        if input.database not in datasets[dialect]:
            datasets[dialect][input.database] = {}
        if input.query_type not in datasets[dialect][input.database]:
            datasets[dialect][input.database][input.query_type] = []
            total_db_len += 1
        datasets[dialect][input.database][input.query_type].append(
            input.copy_for_dialect(dialect)
        )
        total_dataset_len += 1
    return datasets, total_dataset_len, total_db_len


def flatten_dataset(dataset: dict[str, list]):
    if isinstance(dataset, list):
        return dataset
    return list(chain.from_iterable(dataset.values()))
