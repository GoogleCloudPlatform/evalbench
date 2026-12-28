import contextvars
import io
import json
import datetime
import logging
import math
import os
import csv
import random
import re
import string
from typing import List, Optional

from pyaml_env import parse_config
import pandas as pd
import yaml
from .context import (
    confined_session_dir_var,
    is_server_session_confinement_enabled,
)
from .safepath import (
    SessionConfinementContextError,
    SessionPathConfinementError,
    open_confined_dir,
    read_confined_text,
)
from .sessionmgr import SESSION_RESOURCES_PATH
from google.protobuf import text_format

logging.getLogger().setLevel(logging.INFO)

allow_yaml_env_var = contextvars.ContextVar("allow_yaml_env", default=True)
_yaml_env_expansion_disabled = False

# Matches the gRPC request limit. Container model configs have a lower limit.
MAX_YAML_RESOURCE_BYTES = 32 * 1024 * 1024
MAX_SETUP_FILE_BYTES = 32 * 1024 * 1024
SETUP_SCRIPT_FILES = frozenset({
    "pre_setup.sql", "setup.sql", "post_setup.sql", "setup.json", "post_setup.json",
})
YAML_CONFIG_KEYS = frozenset({
    "model_config",
    "simulated_user_model_config",
    "vuser_model_config",
    "tools_generator_config",
    "database_configs",
    "endpoints_config",
    "exceptions_config",
})


def iter_yaml_config_fields(config):
    """Yields the mapping and key for each YAML path field in a run config."""
    seen = set()
    pending = [config]
    while pending:
        node = pending.pop()
        if not isinstance(node, (dict, list)) or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, dict):
            for key, value in node.items():
                if key in YAML_CONFIG_KEYS:
                    yield node, key
                else:
                    pending.append(value)
        else:
            pending.extend(node)


def disable_yaml_env_expansion() -> None:
    """Disables !ENV expansion in load_yaml_config for the current process."""
    global _yaml_env_expansion_disabled
    _yaml_env_expansion_disabled = True


def is_yaml_env_expansion_enabled() -> bool:
    """Returns True if !ENV expansion is enabled in the current context."""
    return allow_yaml_env_var.get() and not _yaml_env_expansion_disabled


def is_session_resource_path(path: str) -> bool:
    """Returns True if path lies inside SESSION_RESOURCES_PATH."""
    for root, candidate in (
        (os.path.realpath(SESSION_RESOURCES_PATH), os.path.realpath(path)),
        (os.path.abspath(SESSION_RESOURCES_PATH), os.path.abspath(path)),
    ):
        try:
            if os.path.commonpath([root, candidate]) == root:
                return True
        except ValueError:
            continue
    return False


def _make_env_safe_loader():
    """Returns a SafeLoader subclass so pyaml_env does not mutate the global
    yaml.SafeLoader class."""
    class _EnvSafeLoader(yaml.SafeLoader):
        yaml_constructors = yaml.SafeLoader.yaml_constructors.copy()
        yaml_implicit_resolvers = {
            key: list(resolvers)
            for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }

    return _EnvSafeLoader


class InvalidContainerModelError(ValueError):
    """Model settings that cannot be sent to a case container."""


def load_yaml_text(text: str, *, expand_env: bool):
    """Parses a packaged config without changing the original YAML text."""
    if expand_env and is_yaml_env_expansion_enabled() and text:
        return parse_config(data=text, loader=_make_env_safe_loader())
    return yaml.safe_load(text)


def load_yaml_config(yaml_file, expand_env: Optional[bool] = None):
    """Loads YAML from the bound session directory or from the local CLI."""
    session_dir = confined_session_dir_var.get()
    if session_dir is not None:
        try:
            return yaml.safe_load(read_confined_text(
                session_dir, yaml_file, max_bytes=MAX_YAML_RESOURCE_BYTES
            ))
        except (OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as e:
            raise SessionPathConfinementError(
                "Cannot load a valid YAML file inside the session directory."
            ) from e
    if is_server_session_confinement_enabled():
        raise SessionConfinementContextError(
            "A session directory is required to load YAML in server mode."
        )
    current_directory = os.getcwd()
    path = os.path.join(current_directory, yaml_file)
    should_expand = (
        is_yaml_env_expansion_enabled()
        and not is_session_resource_path(path)
        if expand_env is None
        else expand_env
    )
    if not should_expand:
        with open(path, encoding="utf-8") as conf_data:
            return yaml.safe_load(conf_data)
    return parse_config(path, loader=_make_env_safe_loader())


def load_textproto(textproto_file, text_proto_object):
    with open(textproto_file, "r") as file:
        text_format.Merge(file.read(), text_proto_object)
    return text_proto_object


def load_db_data_from_csvs(data_directory: str):
    tables: dict[str, List[str]] = {}
    current_directory = os.getcwd()
    if not os.path.isdir(os.path.join(current_directory, data_directory)):
        return tables
    for filename in os.listdir(
        os.path.join(
            current_directory,
            data_directory)):
        if filename.endswith(".csv"):
            table_name = filename[:-4]
            with open(
                os.path.join(current_directory, data_directory, filename), "r"
            ) as csvfile:
                reader = csv.reader(csvfile, quotechar='"')
                rows = []
                for row in reader:
                    rows.append(row)
                tables[table_name] = rows
    return tables


def load_setup_scripts(setup_scripts_directory_path: str):
    current_directory = os.getcwd()
    pre_setup = _load_setup_sql(
        os.path.join(current_directory,
                     setup_scripts_directory_path, "pre_setup.sql"),
    )
    setup = _load_setup_sql(
        os.path.join(current_directory,
                     setup_scripts_directory_path, "setup.sql"),
    )
    # Check for setup.json and append it if exists
    setup_json_path = os.path.join(
        current_directory, setup_scripts_directory_path, "setup.json"
    )
    if os.path.exists(setup_json_path):
        with open(setup_json_path, "r") as f:
            setup.append(f.read())

    # Check for post_setup.json
    post_setup_json_path = os.path.join(
        current_directory, setup_scripts_directory_path, "post_setup.json"
    )
    if os.path.exists(post_setup_json_path):

        with open(post_setup_json_path, "r") as f:
            # Load as list of dicts, then convert back to strings for
            # batch_execute
            try:
                data = json.load(f)
                if isinstance(data, list):
                    post_setup = [json.dumps(item) for item in data]
                else:
                    post_setup = []
            except Exception:
                post_setup = []
    else:
        post_setup = _load_setup_sql(
            os.path.join(
                current_directory,
                setup_scripts_directory_path,
                "post_setup.sql"),
        )
    return (pre_setup, setup, post_setup)


def load_confined_db_setup(
    session_dir: str, setup_dir: str, db_name: str,
    db_type: str, dialect: Optional[str] = None,
):
    """Reads database setup files without leaving the caller's session."""
    parts = (db_name, db_type) if dialect is None else (db_name, db_type, dialect)
    for part in parts:
        if (
            not isinstance(part, str) or not part.strip()
            or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part
        ):
            raise SessionPathConfinementError("Invalid database setup directory name.")
    db_dir = os.path.join(setup_dir, db_name)
    scripts_dir = os.path.join(db_dir, db_type)
    try:
        os.close(open_confined_dir(session_dir, setup_dir))
        if dialect and dialect != db_type:
            dialect_dir = os.path.join(db_dir, dialect)
            try:
                os.close(open_confined_dir(session_dir, dialect_dir))
                scripts_dir = dialect_dir
            except FileNotFoundError:
                pass

        def read_optional(filename):
            try:
                return read_confined_text(
                    session_dir, os.path.join(scripts_dir, filename),
                    max_bytes=MAX_SETUP_FILE_BYTES,
                )
            except FileNotFoundError:
                return None

        def read_sql(filename):
            return [cmd.strip() for cmd in (read_optional(filename) or "").split(";")
                    if cmd.strip()]

        pre_setup = read_sql("pre_setup.sql")
        setup = read_sql("setup.sql")
        setup_json = read_optional("setup.json")
        if setup_json is not None:
            setup.append(setup_json)
        post_setup_json = read_optional("post_setup.json")
        if post_setup_json is None:
            post_setup = read_sql("post_setup.sql")
        else:
            items = json.loads(post_setup_json)
            if not isinstance(items, list):
                raise SessionPathConfinementError("Expected a list in post_setup.json.")
            post_setup = [json.dumps(item) for item in items]

        data_dir = os.path.join(db_dir, "data")
        try:
            dir_fd = open_confined_dir(session_dir, data_dir)
        except FileNotFoundError:
            filenames = []
        else:
            try:
                filenames = sorted(os.listdir(dir_fd))
            finally:
                os.close(dir_fd)
        tables = {}
        for filename in filenames:
            if filename.endswith(".csv"):
                text = read_confined_text(
                    session_dir, os.path.join(data_dir, filename),
                    max_bytes=MAX_SETUP_FILE_BYTES,
                )
                tables[filename[:-4]] = list(csv.reader(io.StringIO(text, newline="")))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError, csv.Error):
        raise SessionPathConfinementError(
            "Cannot read database setup files inside the session directory."
        ) from None
    return (pre_setup, setup, post_setup), tables


def _load_setup_sql(sql_file_path: str):
    try:
        with open(sql_file_path, "r") as file:
            sql_content = file.read()
        sql_commands = [cmd.strip()
                        for cmd in sql_content.split(";") if cmd.strip()]
        return sql_commands
    except Exception as e:
        return []


REDACTED = "[REDACTED]"
_SECRET_KEY_WORDS = frozenset({
    "password", "passwd", "pwd", "passphrase", "secret", "token",
    "credential", "credentials", "authorization", "cookie", "apikey",
})
# "key" is a secret only after one of these words, as in api_key.
_SECRET_KEY_QUALIFIERS = frozenset({
    "api", "private", "access", "secret", "ssh", "signing", "encryption",
    "client", "auth", "account",
})
# A word after the secret word that still names the secret value, as in
# private_key_pem. A key such as secret_path or secret_name is a reference.
_SECRET_VALUE_SUFFIXES = frozenset({"value", "str", "pem", "json", "b64"})
# An acronym at the start of a camelCase key is a word: DBPassword, SSHKey.
_ACRONYM_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_CASE_RE = re.compile(r"([a-z0-9])([A-Z])")
# The user name can be empty, as in redis://:password@host. The password can
# contain "@", so the match ends at the last "@" before "/" or a space.
_URL_PASSWORD_RE = re.compile(r"(://[^/\s:@]*:)[^\s/]+(@)")
# A Secret Manager resource name is a reference to a secret, not a secret.
_SECRET_REFERENCE_RE = re.compile(
    r"^projects/[^/\s]+/secrets/[^/\s]+(/versions/[^/\s]+)?$")


def _is_secret_key(key) -> bool:
    """Returns True if the last words of a config key name a secret.

    A value suffix after these words does not change the result.
    """
    text = _CAMEL_CASE_RE.sub(r"\1_\2", _ACRONYM_RE.sub(r"\1_\2", str(key)))
    words = [word for word in re.split(r"[^a-z0-9]+", text.lower()) if word]
    while len(words) > 1 and words[-1] in _SECRET_VALUE_SUFFIXES:
        words.pop()
    if not words:
        return False
    if words[-1] in _SECRET_KEY_WORDS:
        return True
    return (
        len(words) > 1
        and words[-1] == "key"
        and words[-2] in _SECRET_KEY_QUALIFIERS
    )


def _is_secret_value(value) -> bool:
    """Returns True if the value of a secret key must be redacted.

    An empty value, a boolean, and a Secret Manager reference stay.
    """
    if value is None or value == "" or isinstance(value, bool):
        return False
    return not (isinstance(value, str) and _SECRET_REFERENCE_RE.match(value))


def redact_secrets(config):
    """Returns a copy of a config without the values of secret keys.

    The copy is for reports (configs.csv, BigQuery) and for logs. It also
    removes the password from a URL of the form scheme://user:password@host.
    """
    if isinstance(config, dict):
        return {
            key: REDACTED
            if _is_secret_key(key) and _is_secret_value(value)
            else redact_secrets(value)
            for key, value in config.items()
        }
    if isinstance(config, (list, tuple)):
        return [redact_secrets(item) for item in config]
    if isinstance(config, str):
        return _URL_PASSWORD_RE.sub(
            lambda match: match.group(1) + REDACTED + match.group(2), config)
    return config


def config_to_df(
    job_id: str,
    run_time: datetime.datetime,
    experiment_config: dict,
    model_config: dict,
    db_configs: list[dict],
):
    configs = []
    config = redact_secrets({
        "experiment_config": experiment_config,
        "model_config": model_config,
        "db_configs": db_configs,
    })
    df = pd.json_normalize(config, sep=".")
    d_flat = df.to_dict(orient="records")[0]
    for key in d_flat:
        configs.append(
            {
                "job_id": job_id,
                "run_time": run_time,
                "config": key,
                "value": d_flat[key],
            }
        )
    df = pd.DataFrame.from_dict(configs)
    df[["job_id", "config", "value"]] = df[[
        "job_id", "config", "value"]].astype("string")
    return df


def with_agent_version(model_config: dict, orchestrator) -> dict:
    """Returns model_config plus the orchestrator's agent_version, if set."""
    version = getattr(orchestrator, "agent_version", None)
    if not isinstance(version, str) or not version:
        return model_config
    return {**(model_config or {}), "agent_version": version}


def with_containerization_override(
    experiment_config: dict, orchestrator
) -> dict:
    """Returns experiment_config reflecting a server kill-switch fallback.

    When `EVALBENCH_CONTAINERIZATION_ENABLED` forces a run that requested
    containerization to execute in-process, returns a shallow copy with
    `containerization: False` and `containerization_disabled_by_env: True`
    so reported configs distinguish fallback runs from containerized runs
    without mutating the caller's session config.
    """
    if getattr(orchestrator, "containerization_disabled_by_env", False) is not True:
        return experiment_config
    return {
        **(experiment_config or {}),
        "containerization": False,
        "containerization_disabled_by_env": True,
    }


def update_google3_relative_paths(
    experiment_config: dict, session_id: str, resource_map: dict
):
    pending = [experiment_config]
    seen = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, (dict, list)) or id(node) in seen:
            continue
        seen.add(id(node))
        items = node.items() if isinstance(node, dict) else enumerate(node)
        for key, value in items:
            if isinstance(value, (dict, list)):
                pending.append(value)
            elif isinstance(value, str) and value.startswith("google3/"):
                node[key] = get_google3_relative_path(value, session_id)
            elif isinstance(value, str) and value in resource_map:
                node[key] = get_google3_relative_path(
                    resource_map[value], session_id
                )


def get_google3_relative_path(value, session_id):
    return os.path.join(
        SESSION_RESOURCES_PATH,
        session_id,
        value,
    )


def set_session_configs(
    session, experiment_config: dict, expand_env: Optional[bool] = None,
    *, yaml_configs: Optional[dict] = None,
):
    session["config"] = experiment_config
    # Always set dataset_config so callers can subscript it unconditionally. Some
    # orchestrators (e.g. mcp_readability) drive their work from the run config
    # itself and have no prompt dataset, in which case this stays None and
    # load_dataset_from_json returns {}.
    session["dataset_config"] = None
    if "dataset_config" in experiment_config and experiment_config["dataset_config"]:
        # Handle both flat string paths and nested dicts (e.g. BIRD configs)
        dc = experiment_config["dataset_config"]
        if isinstance(dc, dict) and "prompts_file" in dc:
            session["dataset_config"] = dc["prompts_file"]
        else:
            session["dataset_config"] = dc
    if (
        "database_configs" in experiment_config
        and experiment_config["database_configs"]
        and len(experiment_config["database_configs"])
    ):
        session["db_configs"] = breakdown_db_configs_by_dialect(
            experiment_config["database_configs"], expand_env=expand_env,
            yaml_configs=yaml_configs,
        )
    else:
        session["db_configs"] = []
    if "model_config" in experiment_config and experiment_config["model_config"]:
        model_path = experiment_config["model_config"]
        session["model_config"] = (
            yaml_configs[model_path] if yaml_configs is not None
            else load_yaml_config(model_path, expand_env=expand_env)
        )
    session["setup_config"] = {}
    if "setup_directory" in experiment_config and experiment_config["setup_directory"]:
        session["setup_config"]["setup_directory"] = experiment_config[
            "setup_directory"
        ]


def generate_key(length=12):
    categories = [string.ascii_lowercase, string.digits, "_"]
    key = [random.choice(c) for c in random.sample(categories, 3)]
    key += random.choices("".join(categories), k=length - 3)
    return "".join(key)


def breakdown_db_configs_by_dialect(
    db_configs: list[dict], expand_env: Optional[bool] = None,
    *, yaml_configs: Optional[dict] = None,
):
    db_configs_by_dialect = {}
    for db_config_yaml in db_configs:
        db_config = (
            yaml_configs[db_config_yaml] if yaml_configs is not None
            else load_yaml_config(db_config_yaml, expand_env=expand_env)
        )
        if not db_config:
            continue
        dialect = db_config.get("dialect")
        if dialect in db_configs_by_dialect:
            db_configs_by_dialect[dialect].append(db_config)
        else:
            db_configs_by_dialect[dialect] = [db_config]
    return db_configs_by_dialect


def parse_timeout_seconds(val) -> Optional[float]:
    """Parses a timeout duration (int, float, or string like '300', '5m', '1h', '500ms') into seconds as float.

    Returns None if val is None or empty string.
    Raises ValueError if val is negative or has an invalid format string.
    Raises TypeError if val is not int, float, str, or None.
    """
    if val is None:
        return None
    if isinstance(val, bool):
        raise TypeError(f"Timeout cannot be a boolean: {val}")
    if isinstance(val, (int, float)):
        if val < 0:
            raise ValueError(f"Timeout cannot be negative: {val}")
        return float(val)
    if not isinstance(val, str):
        raise TypeError(
            f"Timeout must be int, float, str, or None, got {type(val).__name__}"
        )

    s = val.strip()
    if not s:
        return None

    try:
        f = float(s)
        if f < 0:
            raise ValueError(f"Timeout cannot be negative: {val}")
        return f
    except ValueError:
        pass

    matches = list(re.finditer(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)", s))
    if not matches:
        raise ValueError(f"Invalid timeout format: '{val}'")

    matched_len = sum(len(m.group(1)) + len(m.group(2)) for m in matches)
    if matched_len != len(re.sub(r"\s+", "", s)):
        raise ValueError(f"Invalid timeout format: '{val}'")

    unit_multipliers = {
        "ms": 0.001,
        "s": 1.0,
        "m": 60.0,
        "h": 3600.0,
        "d": 86400.0,
    }

    total = 0.0
    for m in matches:
        amount = float(m.group(1))
        unit = m.group(2)
        total += amount * unit_multipliers[unit]

    if total < 0:
        raise ValueError(f"Timeout cannot be negative: {val}")

    return total


def get_eval_case_timeout(config: dict) -> Optional[float]:
    """Extracts and parses eval_case_timeout setting from run config or scenario."""
    if not isinstance(config, dict):
        return None

    val = config.get("eval_case_timeout")
    return parse_timeout_seconds(val) if val is not None else None


def get_script_timeout(
    config: dict,
    default: Optional[float] = None,
    max_seconds: Optional[float] = None,
) -> Optional[float]:
    """Returns the `script_timeout` of the run config in seconds, or `default`.

    The limit applies to each run of set_up_script and of tear_down_script.
    If `max_seconds` is set, the returned timeout never exceeds it.
    Raises ValueError if the value is not a finite number greater than 0.
    """
    try:
        val = parse_timeout_seconds((config or {}).get("script_timeout"))
    except TypeError as e:
        raise ValueError(str(e)) from e
    if val is None:
        return default
    if not math.isfinite(val) or val <= 0:
        raise ValueError(
            "script_timeout must be a finite duration greater than 0."
        )
    if max_seconds is not None and val > max_seconds:
        logging.warning(
            "Clamping script_timeout %gs to server limit %gs.",
            val,
            max_seconds,
        )
        return max_seconds
    return val
