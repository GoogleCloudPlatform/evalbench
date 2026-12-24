# EvalBench architecture checklist

Contracts a change must satisfy. Each item names the file that defines the
contract — cite it when reporting a violation.

Background: `AGENTS.md` (architecture overview, lifecycle diagrams, config
schemas) and `docs/architecture.md` (external dependency graph).

## Contents

- [Layering](#layering)
- [Scorers](#scorers)
- [Generators](#generators)
- [Databases](#databases)
- [Per-case container runner](#per-case-container-runner-evalbenchcontainer)
- [Multi-trial execution & run stats](#multi-trial-execution--run-stats)
- [Work items and concurrency](#work-items-and-concurrency)
- [Security & isolation contracts](#security--isolation-contracts)
- [Imports and packaging](#imports-and-packaging)
- [Configuration](#configuration)
- [Datasets](#datasets)
- [Reporting](#reporting)
- [Viewer](#viewer)
- [Dependencies](#dependencies)
- [Docs](#docs)

## Layering

The pipeline is `Orchestrator → Evaluator → Work items → Generator/Scorer → Reporting`.
Logic belongs to exactly one layer:

| Layer | Directory | Owns |
|---|---|---|
| Orchestrator | `evaluator/*orchestrator.py` | Dataset breakdown, per-dialect/DB fan-out, parallel stages |
| Evaluator | `evaluator/*evaluator.py` | One scenario's lifecycle, turn loop, termination, trial resets (`trialsnapshot.py`) |
| Container runner | `container/` | Per-case Kubernetes Job dispatch, pool routing, cancellation, log-blob result collection |
| Work | `work/` | A single unit dispatched to the runner pool |
| Generator | `generators/models/` | Driving the *tested* system (CLI or SDK) |
| Scorer | `scorers/` | Turning a completed eval into a number |
| Reporting | `reporting/` | CSV, multi-trial run stats (`runstats.py`), BigQuery, GCS artifacts |
| Viewer | `viewer/` | Mesop UI and trend precomputation |

Findings to look for: scoring logic inside an evaluator; a generator deciding
whether a scenario is finished; an orchestrator reaching into a generator's
internals; a work item that talks to reporting directly.

## Scorers

**Base class:** `scorers/comparator.py` — `Comparator`.

- Subclass `Comparator` and set `self.name` in `__init__` to the config key
  string (e.g. `self.name = "trajectory_matcher"` in
  `scorers/trajectorymatcher.py`). The name is what surfaces in CSV and
  BigQuery output.
- Implement `compare(...)` with the **full positional signature** from the base
  class: `nl_prompt, golden_query, query_type, golden_execution_result,
  golden_eval_result, golden_error, generated_query, generated_execution_result,
  generated_eval_result, generated_error, database="", **kwargs`. Callers pass
  positionally — reordering, renaming or dropping a parameter silently shifts
  every argument. Agentic scorers reuse the golden/generated slots for
  trajectories rather than adding parameters.
- Return `Tuple[float, str]` — score and human-readable analysis (or a list of
  `(name, score, logs)` rows for whole-dataset scorers like `dataset_quality`).
  The analysis string is what a user reads when debugging a low score; "0" with
  an empty explanation is a finding.
- `__init__` takes the scorer's config dict (plus optional `global_models`
  injected by `inspect.signature` in `_build_instances`). Read options with
  `.get()` and a documented default so an empty `{}` config works.
- **Register the config key** in `DEFAULT_SCORERS` in `scorers/score.py` (used
  both for direct lookup and `NamedScorer` `type:` aliases; `delegated: true`
  routes through `RemoteScorerProxy`). Multi-trial comparators register
  separately in `scorers/multi_trial_score.py`. An unregistered key is silently
  ignored at runtime.
- **Document it** in `docs/scorers.md`: a row in the right category table, and
  an options table if it takes config. `docs/configs/run-config.md` lists the
  NL2SQL-relevant subset.
- Workflow-specific scoring should use the existing `python_scorer` rather than
  adding a scorer to the framework — see `docs/scorers.md#custom-scorers`. A new
  first-class scorer needs a general-purpose justification.
- **LLM judge decoding and schemas (#508, #626, #701).**
  - Prefer `generate_json` (`response_schema`, `temperature=0`, as in
    `scorers/goalcompletionrate.py`) over `GeminiGenerator.generate()`, which
    runs `sanitize_sql`. Do not hardcode `max_output_tokens=65536` because older
    models reject it (`#626`).
  - Place `"reasoning"` before the verdict field (such as `"met"`) in judge JSON
    schemas so reasoning precedes the decision (`#626`).
  - Raise `RuntimeError` (writing `comparison_error` and marking the trial
    unscored) on empty or malformed judge replies instead of returning `0`
    (`#508`, `#626`, `#701`).
- **Judge prompt fidelity and batching (#508, #626, #685, #766).**
  - When `include_tool_calls=True`, instruct the judge to verify actual tool
    calls and outputs instead of trusting agent self-reports. Failed tool calls
    must not count as success.
  - Pass `starting_prompt` when conversation plans reference it, include skills
    alongside MCP tools, provide examples for generic shell tools, and require
    verifiable reachability so criteria cannot game coverage.
  - Watch for whole-dataset judge prompts emitting per-item tags that hit max
    output token limits on large datasets (`#508`).
- **Scorer caching, aliases, fan-out, and metric continuity (#533, #568, #712, #713, #716, #766).**
  - In-process caches do not span per-case container pods. Gate in-process
    optimizations explicitly so containerized runs and `num_trials: 1` runs do
    not make wasted extra judge calls (`#766`). Cache keys must include
    `self.model_config`, a non-empty `job_id`, and hashable values (for example
    `str(conversation_plan)`, since plans can be lists).
  - Named aliases (`NamedScorer`) wrapping fan-out scorers (such as
    `binary_rubric_scorer`) must preserve per-criterion rows rather than
    collapsing them (`#533`).
  - Keep `reporting/runstats.py`, `reporting/analyzer.py`, and `viewer/` aligned
    on nested scorer configs, partial credit, qualitative-only scorers
    (`behavioral_metrics`, `parameter_analysis`), and `delegated: true` caveats
    (`#626`, `#712`, `#713`, `#716`).
  - Flag denominator or metric-key renames that break historical BigQuery
    queries or viewer trend continuity (`#568`).

## Generators

**Base class:** `generators/models/generator.py` — `QueryGenerator`.
**CLI agent base class:** `generators/models/agent_cli.py` — `AgentCliGenerator`.

- Implement **`generate_internal`**, never override `generate`. The base
  `generate` wraps the call in `util/rate_limit.rate_limit` with the semaphore,
  `execs_per_minute` and `max_attempts` from config. Overriding `generate`
  bypasses rate limiting and retry, and shows up in production as
  `ResourceExhaustedError` storms.
- Call `super().__init__(config)` so the semaphore and attempt budget are set up.
- **Register in the `generators` dict** in `generators/models/__init__.py`
  (`get_generator`). The dict key is the `generator:` value in the model config
  YAML. Unknown keys raise `ValueError: Unknown Generator`.
- Instances are cached per `model_config_path` under a lock in `get_generator`
  and shared across worker threads — a generator holding per-scenario mutable
  state is a concurrency bug (see Concurrency below).
- Agent CLI generators (`gemini_cli`, `claude_code`, `codex_cli`, `agy_cli`,
  `agent_grpc_proxy`) **must subclass `AgentCliGenerator`**:
  - `AgentEvaluator` keys off `AgentCliGenerator` membership (`create_command`,
    `safe_generate`, `parse_response`, `extract_tools`, `extract_skills`,
    `version`, `model_api_error`).
  - Use `_setup_gcloud_credentials` and `write_owner_only_file`
    (`generators/models/agent_cli.py`, #724, #779): in shared server sandboxes
    (`_is_shared_sandbox()`), never copy host ADC or `~/.claude/.credentials.json`
    files or bake static gcloud bearer tokens into `mcp_servers.json` on the
    shared `/tmp_sessions` volume (rely on `headersHelper` per connection),
    while still honoring explicit `GOOGLE_APPLICATION_CREDENTIALS` and Workload
    Identity / metadata fallback (#630, #703).
  - For Google Managed MCP endpoints (`authProviderType: google_credentials`):
    preserve ADC-only bearer tokens (no OAuth DCR), per-connection/per-turn
    refresh (`headersHelper` in `claude_code.py`, `EVALBENCH_GCLOUD_MCP_TOKEN`
    in `codex_cli.py`, #485), `X-Goog-User-Project` headers, validated
    `oauth.scopes` forwarding (`mcp_client.extract_mcp_oauth_scopes`, #647) with
    the `oauth` block stripped for Claude Code/Codex, and verbatim `httpUrl`
    paths (never append `/mcp`, #583).
  - Override `model_api_error` for quota/server errors so infrastructure errors
    mark the trial unscored rather than polluting pass rates (#702). Keep
    infra-error regexes specific to model API error formats (not tool errors,
    retry logs, `"limit of 500"`, or content-filter stops), and reset API error
    flags if a run recovers (`#702`).
  - Handle CLI exit codes and headless requirements accurately (#577, #777):
    non-zero exit codes do not always mean timeout or failure (`agy_cli` can
    return valid output with a non-zero exit), Gemini timeout exit `124` must
    still preserve partial NDJSON trajectories instead of losing them to
    `JSONDecodeError`, and `@google/gemini-cli >= 0.39.1` requires
    `GEMINI_CLI_TRUST_WORKSPACE=true` in headless mode or exits `55`.
  - Parse shared config blocks (`oauth.scopes`, `session_id` resume,
    `skills_dir`) with one shared helper across all four harnesses, including
    AGY's plugin skills path `.gemini/config/plugins/<plugin>/skills/`
    (`#617`, `#631`, `#647`).
  - Protect shared files rewritten per turn across `agent_runners` threads
    (such as `mcp_config.json`) with a `threading.Lock`, temp file, and atomic
    `os.replace`, and cache tokens to avoid spawning a subprocess per turn
    (`#707`).
  - Reject silent fallbacks that hide broken configs: `git clone --branch <sha>`
    falling back to the default branch (`#568`), `--scopes` falling back to
    unscoped ADC on token refresh (`#707`), or partial `skills:` misses
    shrinking denominators silently (`#568`). Raise `ValueError` instead of
    `assert` for runtime config checks (`#647`).
  - Run inside the sandboxed home (`.venv/fake_home*` reused across local runs,
    `/tmp_sessions/<session_id>/fake_home` per session on `eval_server.py`) —
    never the real `$HOME`. Keep `agy_cli` auto-update disabled and update-once
    version locking intact for local runs (#666).
  - Install MCP servers / extensions / skills **idempotently**; a re-run must
    not duplicate or fail.
  - Emit tool names in canonical `<server>__<tool>` form via
    `generators/models/tool_naming.py`. Trajectory scorers are
    generator-agnostic and expect canonical names; per-harness normalization
    belongs in the adapter, not the scorer.
  - Pass `--` before untrusted prompts/arguments in subprocess argv when the
    target CLI supports option parsing, so prompt text starting with `-` cannot
    inject flags. When `--` is not supported, reject flag-like arguments
    starting with `-` (`#699`).
  - Have a per-harness doc: `docs/{gemini,claude_code,codex,agy}_cli_agent_testing.md`.

## Databases

**Base class:** `databases/db.py` — `DB`.
**Factory:** `databases/__init__.py` — `get_database`.

- **Least-privilege DQL/DML users (`create_tmp_users`, #774).** The read-only
  DQL user executes untrusted model-generated SQL. Grant only what the target
  database requires — never grant access to system schemas (such as
  `GRANT SELECT ON mysql.*`, `#774`) or elevated instance roles.
- **Factory registration and custom connectors (`databases/__init__.py`, #734).**
  Built-in dialects register in `get_database`. Custom `connector_class`
  implementations load through `util/class_loader.py` (restricted by
  `EVALBENCH_CUSTOM_CLASS_MODULES` on server and case pods) and must return
  `(result, eval_result, error)` where `result` is `list[dict[str, Any]]` (or
  `None`/`[]`).
- **Path containment, cleanup, and cache isolation (#732).** Validate file-backed
  DB paths via `util/safepath.py:contained_path` (including callers such as
  `db_manager.py:_get_setup_values`), clean up temporary databases, users, and
  connections (`clean_tmp_creations`, `close_connections`), and keep database
  identity in `_cache_scope()` / Redis cache keys.

## Per-case container runner (`evalbench/container/`)

When `containerization:` is enabled, each eval case runs as a short-lived
Kubernetes Job (`container/config.py`, `backend.py`, `case_runner.py`,
`k8s_backend.py`, `pool_router.py`, `cancellation.py`, `spec.py`):

- **Lazy `kubernetes` import.** `kubernetes>=36.0.3,<37` is imported lazily in
  `container/k8s_backend.py` so non-containerized runs never load it. Do not add
  a top-level `import kubernetes` in hot startup modules.
- **Server-owned cluster settings, kill switch & slot-wait pushback (#763, #771, #781).**
  Remote run configs may set only `containerization: true|false` (or
  `{enabled: ...}`); `reject_server_owned_settings()` in `container/config.py`
  blocks client overrides of worker pools, concurrency, `slot_wait_timeout`,
  resources, images, namespaces, or service accounts. Cluster pools come from
  `EVALBENCH_WORKER_POOLS` and `EVALBENCH_MAX_CONCURRENT_PER_POOL`. A falsy
  `EVALBENCH_CONTAINERIZATION_ENABLED` runs `AgentEvaluator` in process on
  `get_eval_executor()` instead of stopping evaluation. Unrecognized values
  raise `ValueError`. When `EVALBENCH_MAX_SLOT_WAIT_SECONDS`
  (or local `containerization.slot_wait_timeout`) is set, enforce it on initial
  run admission in `ContainerAgentEvaluator` / `WorkerPoolRouter` so saturated RPCs
  fail cleanly with `SlotWaitTimedOut` → `grpc.StatusCode.RESOURCE_EXHAUSTED`
  and zero reported rows (running `tear_down_script` if `set_up_script` ran)
  without self-starving admitted multi-case/multi-trial runs; invalid env
  values log a startup `WARNING` and return `INTERNAL` before `set_up_script`.
- **Server policy propagation into case pods (#734, #769).**
  `ContainerAgentEvaluator` must reject `generator_class` when
  `containerization: true` (#734), and `EvalCaseSpec` must propagate
  `allow_yaml_env` in `meta.json` so `case_runner.py` calls
  `disable_yaml_env_expansion()` for server-originated cases while preserving
  `!ENV` for local CLI containerized runs (#769).
- **Dedicated RBAC-free KSA & worker pool isolation (#761).** Case pods run
  untrusted agent output and must use `DEFAULT_SERVICE_ACCOUNT`
  (`evalbench-case-ksa`, `automountServiceAccountToken: false`, zero K8s RBAC in
  `evalbench_service/k8s/worker_rbac.yaml`) — never the dispatcher's
  `evalbench-ksa`. Keep node selection pinned to `evalbench.io/worker-pool` +
  taint `evalbench.io/dedicated=eval-worker:NoSchedule`.
- **Local kubeconfig guard (#752).** Local CLI runs must refuse to submit
  Kubernetes Jobs via local kubeconfig unless `EVALBENCH_ALLOW_LOCAL_KUBECONFIG=1`
  is explicitly set, and must never sweep Jobs belonging to other runs.
- **No secrets in plaintext Job `env:`.** Job specs are readable by anyone with
  `get jobs` in the namespace. `DEFAULT_INHERITED_ENV` carries only non-secret
  config (`EVAL_GCP_PROJECT_ID`, etc.); credentials must go through `secrets:`
  (Kubernetes Secret refs).
- **Garbage collection via `ownerReferences`.** Jobs and ConfigMaps must carry
  `ownerReferences` derived from Downward API `POD_NAME` / `POD_UID` /
  `POD_NAMESPACE` so Kubernetes cleans them up if the eval server dies mid-run.
- **Bounded resources, timeouts, and polling.** Keep memory limit == request
  (no bursting to OOM-kill neighbors), enforce `MIN_POLL_INTERVAL_SECONDS` (no
  spin-loop LIST calls), preserve API request timeouts, and honor image-pull /
  unschedulable grace windows.

## Multi-trial execution & run stats

- **Trial isolation (`evaluator/trialsnapshot.py`).** When `num_trials > 1`,
  `TrialSnapshot` saves and restores `fake_home` (skipping `HOME_SKIP =
  {".npm", ".cache", ".local"}`) and scenario `work_dir`s between trials using
  `0700` `tempfile.mkdtemp` next to `fake_home`. New per-trial state or caches
  must not leak across trials or leave credential copies behind on error. If
  `TrialSnapshot.restore` fails partway, keep the backup snapshot and log its
  path instead of deleting the only copy (`#709`). Scope snapshot cleanup (for
  example by PID) or document limits so concurrent local runs do not delete
  another live job's snapshot (`#709`).
- **Startup validation regardless of top-level flags (#700, #709).** Validate
  scenario `num_trials` and `pass_threshold` even when run-level
  `num_trials == 1`, and support both string and dict (`prompts_file`) forms of
  `dataset_config`.
- **Unscored infrastructure errors and incomplete runs.** Model API quota/server
  errors and simulated-user errors mark a trial unscored so they are excluded
  from pass-rate denominators (`reporting/analyzer.py`, `reporting/runstats.py`).
  Do not silently coerce infrastructure failures into `0` scores. An early stop
  or reset failure (`incomplete_reason`) must not exit `0` or write `status=PASS`
  in `run_stats.csv` with missing trials (`#709`, `#713`).
- **Run stats reporting.** Multi-trial agent runs produce per-scenario stats in
  `run_stats.csv` (`CsvReporter`), suite stats in `summary.csv`, and BigQuery
  run stats rows (`reporting/runstats.py`, `reporting/bqstore.py`).
  `compute_run_stats` must still emit missing-scenario rows when `scores_df` is
  empty if `expected_trials` is non-empty for an agent orchestrator (#775).
  Changes to `runstats.py` columns require checking CSV, BigQuery schema, and
  viewer compatibility together.

## Work items and concurrency

**Base class:** `work/work.py` — `Work`, with `run(work_config)`.
**Runners:** `mp/mprunner.py` (`ThreadPoolExecutor`, sized by `runners:` in the
run config, default 10 agent runners) and `util/eval_executor.py` (dedicated
server RPC pools: CPU-bounded `get_eval_executor()` vs. 512-thread
`get_container_eval_executor()`, #682).

Despite the `mp` name these are **threads sharing one address space**, which
makes shared mutable state the dominant risk:

- Never run blocking evals or long scripts directly on `eval_server.py`'s
  single asyncio event loop or default executor (blocks `/healthz` heartbeats
  and can deadlock `Interact` queue polling, #682).
- `GrpcProxyModel` must route strictly to its server-assigned owning session ID
  (never read `session_id` from client model config and never fall back to
  another active session, #736).

- No mutable module-level state, no writing to shared dicts without a lock. The
  reference pattern is `get_generator` in `generators/models/__init__.py`:
  acquire `global_models["lock"]` before touching `registered_models`.
- Generator instances are cached and shared across worker threads. Anything
  derived per scenario (temp dirs, sandbox paths, session IDs, conversation
  history) must be a local or keyed by scenario — never an attribute mutated on
  the shared instance.
- Per-run ambient state propagates via `contextvars` (`util/context.py`), not
  globals. A value stashed in a module global leaks between concurrent scenarios.
  In `Interact` and `AgentInteract`, reset `ContextVar` tokens before yielding.
  An async generator can resume in a different context.
- `os.chdir`, `os.environ` mutation and other process-global calls are unsafe
  here: they affect every in-flight scenario. Pass `cwd`/`env` to the subprocess
  instead.
- Rate-limited external calls go through `util/rate_limit.py`, not a bare
  `time.sleep` retry loop.
- Values written to the Redis result cache must include the database identity in
  the cache key (preventing cross-DB poisoning) and are read back through
  `util/safe_pickle.py`, whose allowlist rejects unknown globals. Store a
  primitive representation instead of widening the allowlist.
- Reviewing a concurrency change: ask whether it still behaves with
  `agent_runners: 1` **and** with the default 10.
- **Daemon loop resilience (`util/sessionmgr.py:reap_expired`, #708).** Catch
  `OSError` per session, prune disk files before deleting session metadata so
  failed prunes retry on the next pass, and log at `WARNING` rather than
  `ERROR` with a traceback (the release gate rolls back on startup `ERROR`
  logs).

## Security & isolation contracts

Every multi-turn execution runs in a sandboxed home directory to keep the
developer's machine clean and isolate concurrent server sessions:

- **Path, symlink, and FIFO containment (#657, #732, #762, #764).** Validate
  session IDs and resource paths via `util/sessionmgr.py`
  (`validate_session_id`, `safe_resource_path`). Validate all uploaded resource
  paths and detect file-vs-directory conflicts (`a` and `a/b`) before writing
  any file (`_check_path_conflicts`) so clients receive `INVALID_ARGUMENT`
  instead of partial writes and `UNKNOWN` (`#657`). Test repeated separators
  inside relative paths separately from leading `//`. Preserve compatibility
  with clients that send `a//b` without accepting absolute paths. Containment helpers
  (`util/safepath.py:contained_path`) must return the normalized `real_path` —
  returning unnormalized `os.path.join(base, name)` lets
  `sub/../../outside/../base/a.txt` create `outside` via `os.makedirs`
  (`#732`). Always audit sibling entry points before the patched site (for
  example `db_manager.py:_get_setup_values` before `SQLiteDB`, `#732`). Skip
  symlinks, hardlinks, and special files when zipping or uploading artifacts
  (`reporting/gcs_artifact.py`, `#764`), reject symlinks/FIFOs when reading
  `SKILL.md` (`scorers/skillsbestpractices.py`, `#762`), and unlink symlinked
  session entries instead of walking them.
- **Explicit server-mode enforcement — never `sys.argv[0]` alone (#733, #734, #769).**
  Do not gate security checks on `sys.argv[0].endswith("eval_server.py")`: it
  fails on empty `sys.argv`, fails open under wrappers or
  `container/case_runner.py`, and over-matches `my_eval_server.py`. Likewise,
  `ContainerAgentEvaluator._session_dir()` returns `.venv` locally when present,
  so never use `session_dir is not None` as a server-mode switch. Pass
  explicit parameters, startup flags, or `ContextVar`s, enforce them in both
  `EvalServicer` and `case_runner.py` (and `ContainerAgentEvaluator`), and check
  `DEFAULT_INHERITED_ENV` when server env vars must reach case pods. On the eval
  server:
  - Dataset `${VAR}` expansion stays restricted to `EVALBENCH_DATASET_ENV_VARS`
    (`#733`).
  - YAML `!ENV` expansion is disabled via `disable_yaml_env_expansion()` at
    `eval_server.py` startup, disabled under `SESSION_RESOURCES_PATH`
    (`is_session_resource_path()` checks both the absolute and resolved paths
    so a symlink cannot change the expansion policy), and propagated via
    `EvalCaseSpec.allow_yaml_env` (`#769`). `EvalConfig` must validate the run
    config, `.yaml`/`.yml` uploads, and already-uploaded session resources
    referenced by YAML config keys with `yaml.safe_load` before mutating session
    state (returning `INVALID_ARGUMENT`). Local CLI `${VAR}` and `!ENV`
    expansion remains intact via an isolated `yaml.SafeLoader` subclass
    (`_make_env_safe_loader()`) so `pyaml_env` never mutates the global
    `yaml.SafeLoader`.
- **Custom class loading allowlists (`util/class_loader.py`, #734).**
  `EvalServicer.__init__` and `container/case_runner.py:main` call
  `restrict_custom_classes()`, limiting `load_custom_class()` to
  `EVALBENCH_CUSTOM_CLASS_MODULES` (comma-separated, defaults to `""` in
  `evalbench.yaml`, `evalbench-test.yaml`, and `util/class_loader.py`, failing
  closed, and forwarded to case pods via `DEFAULT_INHERITED_ENV`). Verify both the requested module path and `loaded.__module__` (to
  block re-exports such as `from subprocess import Popen`) plus
  `inspect.isclass(loaded)`, map `CustomClassNotPermittedError` to non-retriable
  gRPC `PERMISSION_DENIED` in `eval_service.py`, reject `generator_class` in
  `ContainerAgentEvaluator`, and never swallow `PermissionError` in DB
  orchestrators.
- **Credentials, file permissions, and secret redaction (#731, #735, #779).**
  Write credential and sandbox auth/config files with
  `write_owner_only_file(path, content, base_dir)` (`agent_cli.py`), which walks
  directory segments with `O_DIRECTORY | O_NOFOLLOW`, opens with
  `O_NOFOLLOW | O_NONBLOCK`, rejects non-regular files and hardlinks
  (`st_nlink > 1`), and enforces `0o600`. Prefer Workload Identity over static
  service account keys, and never copy host ADC/`~/.claude/.credentials.json` or
  bake static gcloud bearer tokens into `mcp_servers.json` on shared
  `/tmp_sessions`. Check `util/config.py:redact_secrets` edge cases: acronym
  camelCase (`DBPassword`, `JWTToken`, `SSHKey`), value suffixes
  (`api_key_value`, `private_key_pem`), URL passwords containing `@`, and logged
  MCP server headers on warning or error paths.
- **Network, SSRF, REST path safety, binding, and release attestations (#644, #722, #739, #740, #772).**
  Verify TLS certificates on downloads (never disable SSL verification). Apply
  SSRF checks to both initial URLs and HTTP redirects, block RFC 6598
  `100.64.0.0/10`, `not ip.is_global`, `ip.is_unspecified`, and unwrapped
  `ip.ipv4_mapped`, connect to the validated IP to prevent DNS rebinding, and
  keep `*.sandbox.googleapis.com` allowlists narrowly scoped (`#644`, `#740`).
  For outbound authenticated GCP REST requests (such as `QueryDataAPIGenerator`,
  `#772`), validate `project_id` and `location` via `util/gcp.py`
  (`validate_gcp_project_id`, `validate_gcp_location`) both at init and before
  URL construction, percent-encode path segments (`urllib.parse.quote(..., safe="")`),
  and pass `allow_redirects=False` while rejecting `3xx` responses so untrusted
  inputs cannot traverse paths or redirect ADC bearer tokens. Bind loopback
  (`127.0.0.1`) under `--localhost` via `util/bindhost.py`. Document release
  attestation checks with `--signer-workflow` and `--source-ref` (`#739`).
- **Viewer safety (`viewer/`).** Keep Mesop debug mode disabled in production,
  escape run data rendered in trend charts/HTML, restrict model configs and run
  directories to trusted roots, and bound prompt sizes in AI comparison calls.
- **Sandbox cleanliness.** No writes outside the run's sandbox and `results/`;
  no mutation of the user's real `~/.gemini`, `~/.claude`, `~/.codex`, or
  `~/.config`; no global CLI installs as a side effect of a run; sandbox state
  must be recreatable after `rm -rf .venv/fake_home*`.

## Imports and packaging

- Imports are relative to the `evalbench/` directory on `PYTHONPATH`:
  `from scorers import trajectorymatcher`, `from util.config import load_yaml_config`.
  **Not** `from evalbench.scorers import ...` — that breaks CI, `run.sh`, and
  the PyInstaller binary.
- New top-level modules under `evalbench/` are picked up by
  `[tool.setuptools.packages.find] include = ["evalbench*"]` and exposed via the
  `google-evalbench = "evalbench.evalbench:run"` console script. A new package
  directory needs an `__init__.py`, and any non-`.py` runtime data must be
  declared in `[tool.setuptools.package-data]` and verified via
  `.ci/verify_package.py` from outside the source tree.
- A dependency loaded dynamically, or one shipping data files or requiring
  package metadata, needs an entry in `pyinstaller.spec`
  (`packages_to_collect` / `packages_needing_metadata`) or the `make binary` /
  `Release` workflow produces a binary that fails at runtime.

## Configuration

- **Nothing environment-specific is hardcoded.** GCP projects, regions, model
  IDs, CLI versions, dataset paths, MCP URLs all come from the run config, the
  model config, or a scenario's `env` block.
- Config is loaded with `util/config.load_yaml_config` — do not add a bespoke
  YAML loader or call `pyaml_env.parse_config` with the global `yaml.SafeLoader`.
  `load_yaml_config` expands `!ENV` via an isolated `SafeLoader` subclass
  (`_make_env_safe_loader()`) for local runs, and disables `!ENV` on
  `eval_server.py`, under `SESSION_RESOURCES_PATH`, and in server-originated
  case pods (`#769`).
- New config keys need: a `.get()` default that keeps existing configs working,
  documentation in the matching `docs/configs/*.md`, and a note in the run
  config example if it's commonly used.
- Config keys live at the level that owns them. Precedent: `product_name` moved
  from scorer-specific settings up to top-level experiment config (#539) because
  more than one scorer needed it. A key duplicated across two scorers belongs
  one level up.
- Removing or renaming a key is a breaking change for every checked-in dataset
  in `datasets/` — search before accepting it.

## Datasets

- Agentic scenarios carry `id`, `starting_prompt`, `conversation_plan`,
  `expected_trajectory`, optional `env`, and `max_turns` (see `AGENTS.md`
  and `docs/configs/agentic-dataset-config.md`).
- `expected_trajectory` entries use canonical `<server>__<tool>` names.
- Parsing lives in `dataset/` (`evalinput.py`, `evalgeminicliinput.py`, …); a
  new dataset format needs a parser there plus a `dataset_format` value, not
  special-casing inside an evaluator.
- Datasets must not embed real credentials, internal project IDs, or customer
  data.

## Reporting

- A scorer's output reaches CSV and BigQuery through the standard score path in
  `reporting/report.py` / `csv.py` / `bqstore.py`. Don't add bespoke columns.
- **Reporting errors must not silently return `OK` (#729, #753).** Isolate
  reporters so healthy reporters and temp-file cleanup still finish in
  `finally`, then surface reporting failures unless a caller explicitly opts
  out. Reject invalid non-dict `reporting:` configs instead of disabling
  reporting silently.
- **BigQuery streaming, schema, and column safety (`reporting/bqstore.py`, #716, #729, #758).**
  - BigQuery writes default to streaming inserts (`tabledata.insertAll`, `#729`)
    instead of per-eval load jobs (1,500 load jobs/table/day quota) and are
    append-only against an existing schema. Treat any new field as a schema
    migration, not a code detail, and flag it.
  - Column names must start with a letter or `_` (`_column_name` prefixes `_`
    for digit-first names), and sanitization must watch for case-insensitive or
    punctuation collisions (`my-scorer` vs. `my.scorer` vs. `MyScorer`, `#716`).
  - Recurse into `RECORD`/`STRUCT` subfields during JSON coercion, pass
    per-request timeouts (`_STREAMING_REQUEST_TIMEOUT_SECONDS`), stay within
    BigQuery's 50,000-row and 10 MB wire limits
    (`_MAX_STREAMING_REQUEST_BYTES`), and account for streaming-buffer lag (and
    `bigquery.jobs.create` IAM requirements for any load write mode, `#758`).
- `reporting/gcs_artifact.py` handles artifact upload (shared by `GcsReporter`
  and in-pod `case_runner.py`, #757, #764) — check for leaked absolute local
  paths, validated blob names, and skipped symlinks, hardlinks, and special
  files.

## Viewer

- **Preserve string ID dtypes in pandas (#741, #744).** Pass `dtype=str` on ID
  columns (`prompt_id`, `eval_id`, `scenario_id`, `id`) so pandas does not strip
  leading zeros or coerce IDs to floats (`"101.0"` vs. `"101"`) when `NaN` is
  present.
- **Bound GCS FUSE I/O, memory, and concurrent AI calls (#741, #744).** Use
  `nrows=0` plus `usecols` and `(path, mtime)` caching on large CSVs
  (`evals.csv`), bound CSV memory usage, and deduplicate concurrent AI
  comparison calls.
- **Keep metric aggregation consistent across reporting and viewer (#674).**
  `reporting/analyzer.py`, `viewer/dashboard.py`, and
  `viewer/precompute_trends.py` must handle `NaN` consistently (for example
  `pd.to_numeric(..., errors="coerce").fillna(0).mean()` rather than `mean()`
  silently skipping `NaN`).
- **In-flight runs and raw judge log fallbacks (#531, #744).**
  `viewer/precompute_dataset_quality.py` must not mark in-flight run directories
  that lack `scores.csv` as permanently processed (`#531`). When structured
  judge markers (`[MET]`/`[UNMET]`) are absent, fall back to showing truncated
  raw judge logs instead of blank output (`#744`).

## Dependencies

- Every pin in `pyproject.toml` gets a comment saying *why* it's pinned and what
  lifts it. The existing `mcp>=1.8,<2` and `kubernetes>=36.0.3,<37` entries are
  the template. An unexplained pin is a finding.
- A new dependency needs an edge in the `docs/architecture.md` graph and a real
  import under `evalbench/` — the graph is documented as "no unused deps".
- New deps also affect `uv.lock`, the container build (`Makefile`,
  `.ci/build.cloudbuild.yaml`), wheel verification (`verify-package.yml`), and
  the PyInstaller binary (`release.yml`). A lockfile that wasn't regenerated is
  a finding.

## Docs

`docs/` is the canonical user-facing reference; `AGENTS.md` is the
agent/onboarding overview. Both go stale silently.

Check that the change updated:

- `docs/scorers.md` — new or changed scorer, or changed config options
- `docs/configs/*.md` — new or changed config keys
- `docs/{harness}_agent_testing.md` — generator behavior changes
- `docs/architecture.md` — dependency changes
- `AGENTS.md` — new component in the module layout or a lifecycle change
- `README.md` — only for user-visible entry-point changes

Docs that now contradict the code are a `docs` finding, not a nit.
