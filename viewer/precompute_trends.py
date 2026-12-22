import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
import csv
from datetime import datetime
import heapq
import json
import logging
import os
import re
import tempfile

import pandas as pd

from precompute_lease import PrecomputeLease
from run_index import is_run_directory, list_run_directories
from goal_completion_rollup import goal_completion_scores

csv.field_size_limit(10**9)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

BATCH_SIZE = int(os.environ.get("PRECOMPUTE_BATCH_SIZE", 50))

MAX_WORKERS = int(os.environ.get("PRECOMPUTE_WORKERS", 50))

# Only one model request runs at a time, after all core metrics are on disk.
# Set the limit to zero to keep indexing runs without making paid requests.
AI_LIMIT = int(os.environ.get("PRECOMPUTE_AI_LIMIT", 8))
AI_MAX_ATTEMPTS = int(os.environ.get("PRECOMPUTE_AI_MAX_ATTEMPTS", 3))
AI_TIMEOUT_SECONDS = max(1, int(os.environ.get("PRECOMPUTE_AI_TIMEOUT_SECONDS", 90)))

# ai_summary is ~96% of trends_cache.csv, which is read in full on every render.
# Only the recent window stays inline; every summary is also written beside its
# own run so nothing is lost.
AI_SUMMARY_FILENAME = "ai_summary.txt"
AI_SUMMARY_CACHE_DAYS = int(os.environ.get("AI_SUMMARY_CACHE_DAYS", 7))


def ai_summary_path(results_dir, job_id):
    return os.path.join(results_dir, job_id, AI_SUMMARY_FILENAME)


def parse_ai_score(summary):
    """Read the required first line, including older Markdown variants."""
    if not isinstance(summary, str) or not summary.strip():
        return None
    line = summary.strip().partition("\n")[0]
    line = line.strip("*`# ").replace("**", "").replace("`", "").strip()
    match = re.fullmatch(r"General Score\s*:\s*(\d+(?:\.\d+)?)\s*(?:%|/\s*100)?", line, re.I)
    if match and 0 <= (score := float(match[1])) <= 100:
        return score
    return None


@contextmanager
def _replace_file(path, lease=None):
    """Leave the previous checkpoint readable until the new file is closed."""
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(path) or ".", mode="w", newline="",
                                     delete=False) as tmp:
        try:
            yield tmp
            tmp.close()
            if lease is not None:
                lease.check()
            os.replace(tmp.name, path)
        finally:
            _discard(tmp.name)


def write_ai_summary(run_dir, summary):
    """Publish a non-empty sidecar before the index can refer to it."""
    if not isinstance(summary, str) or not summary.strip() or summary == "N/A":
        return
    with _replace_file(os.path.join(run_dir, AI_SUMMARY_FILENAME)) as f:
        f.write(summary)


def read_ai_summary(results_dir, job_id):
    """Return the stored summary for a run, or "" if it has none."""
    if not is_run_directory(results_dir, job_id):
        return ""
    path = ai_summary_path(results_dir, job_id)
    try:
        if not os.path.islink(path):
            with open(path) as f:
                return f.read()
    except (OSError, UnicodeError):
        pass
    return ""


def _is_recent(run_time, days=AI_SUMMARY_CACHE_DAYS):
    """Whether a run is inside the window that keeps its summary inline."""
    ts = pd.to_datetime(run_time, errors='coerce')
    if pd.isna(ts):
        # Cannot be aged out safely, so treat as old and let the sidecar serve it.
        return False
    return ts >= pd.Timestamp.now(tz=ts.tz) - pd.Timedelta(days=days)


def get_results_dir():
    # Try to read from environment variable
    res_dir = os.environ.get("RESULTS_DIR")
    if res_dir:
        return res_dir

    # Check multiple locations for results directory
    results_dir_candidates = [
        "/tmp_session_files/results",
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "results"),
        os.path.join(os.getcwd(), "results"),
    ]

    for candidate in results_dir_candidates:
        if os.path.exists(candidate) and os.path.isdir(candidate):
            return candidate

    return results_dir_candidates[1]  # Fallback to default


# Stat calls on the GCS FUSE mount are network round trips, so the ordering
# pass fans them out. Only unprocessed directories are stat'ed, so once the
# backlog is drained this is a handful of calls per pass.
ORDER_STAT_WORKERS = int(os.environ.get("PRECOMPUTE_ORDER_STAT_WORKERS", 32))


def _completion_time(results_dir, d):
    """mtime of a run's summary.csv, or 0.0 if it has none or is unreadable."""
    try:
        return os.stat(os.path.join(results_dir, d, "summary.csv")).st_mtime
    except OSError:
        return 0.0


def order_newest_first(results_dir, directories):
    """Order run directories by completion time, most recent first.

    The listing comes back in name order, and run directories are named by
    UUID, so a backlog otherwise drains in effectively random time order.
    Runs still in progress have no summary.csv yet and sort last.
    """
    directories = list(directories)
    if len(directories) <= 1:
        return directories

    times = []
    # Python 3.11's map submits the whole iterable at once. Bound queued futures.
    window = 4 * ORDER_STAT_WORKERS
    with ThreadPoolExecutor(max_workers=ORDER_STAT_WORKERS) as executor:
        for start in range(0, len(directories), window):
            batch = directories[start:start + window]
            times.extend(executor.map(lambda d: _completion_time(results_dir, d), batch))
    order = sorted(range(len(directories)), key=lambda i: times[i], reverse=True)
    return [directories[i] for i in order]


class UnparsableRun(Exception):
    """A run whose CSVs are present but structurally unusable.

    Distinct from "not ready yet" (no summary.csv), which returns None so a
    later pass retries. A missing column looks the same on every pass, so such
    a run is recorded as processed rather than retried forever.
    """

    def __init__(self, job_id, reason):
        super().__init__(reason)
        self.job_id = job_id
        self.reason = reason


def process_directory(d, results_dir):
    run_dir = os.path.join(results_dir, d)
    configs_file = os.path.join(run_dir, "configs.csv")
    summary_file = os.path.join(run_dir, "summary.csv")

    logging.info(f"Checking files for {d}: configs={os.path.exists(configs_file)}, summary={os.path.exists(summary_file)}")
    if not (os.path.exists(configs_file) and os.path.exists(summary_file)):
        return None

    try:
        # Read configs
        configs_df = pd.read_csv(configs_file)
        if 'config' not in configs_df.columns:
            raise UnparsableRun(d, "configs.csv has no 'config' column")

        # Extract requester, product, dataset and generator
        requester_row = configs_df[configs_df['config'].str.contains('guitar_requester', na=False)]
        product_row = configs_df[configs_df['config'].isin(['experiment_config.product_name', 'experiment_config.poduct_name'])]
        generator_row = configs_df[configs_df['config'] == 'model_config.generator']

        requester = requester_row['value'].values[0] if not requester_row.empty else "unknown"
        product = product_row['value'].values[0] if not product_row.empty else "unknown"
        dataset_path = configs_df[configs_df['config'] == 'experiment_config.dataset_config']['value'].values[0] if 'experiment_config.dataset_config' in configs_df['config'].values else "unknown"
        dataset = os.path.basename(dataset_path) if dataset_path != "unknown" else "unknown"
        generator = generator_row['value'].values[0] if not generator_row.empty else "unknown"

        # Read summary
        summary_df = pd.read_csv(summary_file)
        if 'metric_name' not in summary_df.columns:
            raise UnparsableRun(d, "summary.csv has no 'metric_name' column")

        # Extract metrics
        latency_row = summary_df[summary_df['metric_name'] == 'end_to_end_latency']
        token_row = summary_df[summary_df['metric_name'] == 'token_consumption']
        trajectory_row = summary_df[summary_df['metric_name'] == 'trajectory_matcher']
        executable_row = summary_df[summary_df['metric_name'] == 'executable']
        turn_count_row = summary_df[summary_df['metric_name'] == 'turn_count']
        exact_match_row = summary_df[summary_df['metric_name'] == 'exact_match']
        llmrater_row = summary_df[summary_df['metric_name'] == 'llmrater']
        goal_completion_row = summary_df[summary_df['metric_name'] == 'goal_completion']

        latency = float(latency_row['metric_score'].values[0]) if not latency_row.empty else 0.0
        tokens = float(token_row['metric_score'].values[0]) if not token_row.empty else 0.0
        turn_count = float(turn_count_row['metric_score'].values[0]) if not turn_count_row.empty else 0.0

        def get_metric_pct(row):
            if not row.empty:
                correct = float(row['correct_results_count'].values[0])
                total = float(row['total_results_count'].values[0])
                return (correct / total) * 100 if total > 0 else 0.0
            return 0.0

        trajectory = get_metric_pct(trajectory_row)
        executable = get_metric_pct(executable_row)
        exact_match = get_metric_pct(exact_match_row)
        llmrater = get_metric_pct(llmrater_row)
        goal_completion = get_metric_pct(goal_completion_row)

        if goal_completion == 0.0 and goal_completion_row.empty:
            # Fallback to results.csv or scores.csv if goal_completion is missing from summary.csv
            results_file = os.path.join(results_dir, d, "results.csv")
            scores_file = os.path.join(results_dir, d, "scores.csv")

            file_to_read = None
            if os.path.exists(results_file):
                file_to_read = results_file
            elif os.path.exists(scores_file):
                file_to_read = scores_file

            if file_to_read:
                try:
                    # Only the two columns needed. These files carry per-row
                    # comparison_logs blobs orders of magnitude larger than the
                    # scores, and every worker thread reading one in full is the
                    # largest allocation a batch makes.
                    columns = pd.read_csv(file_to_read, nrows=0).columns
                    if 'comparator' in columns and 'score' in columns:
                        usecols = ['comparator', 'score']
                        if 'prompt_id' in columns:
                            usecols.append('prompt_id')
                        df = pd.read_csv(file_to_read, usecols=usecols)
                        gc_scores = goal_completion_scores(df)
                        if not gc_scores.empty:
                            goal_completion = float(gc_scores.mean())
                            logging.info(f"Computed goal_completion from {os.path.basename(file_to_read)} for {d}: {goal_completion}")
                except Exception as e:
                    logging.warning(f"Error reading {os.path.basename(file_to_read)} for {d}: {e}")

        run_time = (
            summary_df['run_time'].values[0]
            if 'run_time' in summary_df.columns and not summary_df.empty
            else "unknown"
        )
        if run_time != "unknown":
            try:
                run_time = pd.to_datetime(run_time).strftime('%Y-%m-%d %H:%M:%S')
            except Exception as e:
                logging.warning(f"Failed to parse run_time '{run_time}': {e}")

        # An empty score is missing. Zero is a real model score. The attempt
        # count distinguishes new work from legacy rows without an AI score.
        return {
            'run_time': run_time,
            'requester': requester,
            'product': product,
            'dataset': dataset,
            'model_config.generator': generator,
            'latency': latency,
            'tokens': tokens,
            'trajectory': trajectory,
            'executable': executable,
            'turn_count': turn_count,
            'exact_match': exact_match,
            'llmrater': llmrater,
            'goal_completion': goal_completion,
            'job_id': d,
            'ai_score': '',
            'ai_summary': '',
            'ai_attempts': 0,
        }
    except UnparsableRun:
        # Must precede the catch-all: returning None would requeue the run.
        raise
    except (pd.errors.ParserError, pd.errors.EmptyDataError, OSError) as e:
        # Mid-write or a transient FUSE read; may well parse on a later pass.
        logging.warning(f"Deferring {d}, artifacts not readable yet: {e}")
        return None
    except Exception as e:
        # Both files parsed, so the fault is in their shape and will recur on
        # every pass. Requeueing it is what jammed the backlog.
        logging.exception(f"Error reading data from {d}")
        raise UnparsableRun(d, f"{type(e).__name__}: {e}") from e


def _read_json(path, default):
    try:
        with open(path, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        logging.error(f"Error reading {path}: {e}")
        return default


def _write_json(path, data):
    with _replace_file(path) as f:
        json.dump(data, f)


def filter_valid_cache_rows(df):
    """Drop malformed cache rows (e.g. spilled multiline summary fragments)."""
    if df is None or df.empty:
        return df
    mask = pd.Series(True, index=df.index)
    if 'job_id' in df.columns:
        job_ids = df['job_id'].astype(str).str.strip()
        mask &= df['job_id'].notna() & (job_ids != '') & (job_ids != 'nan')
    if 'run_time' in df.columns:
        valid_time = (
            pd.to_datetime(
                df['run_time'], format='mixed', errors='coerce'
            ).notna()
            | (df['run_time'] == 'unknown')
        )
        mask &= valid_time
    return df[mask]


def _is_valid_run_time(run_time):
    if run_time == 'unknown':
        return True
    try:
        datetime.fromisoformat(run_time)
        return True
    except ValueError:
        return pd.notna(pd.to_datetime(run_time, format='mixed', errors='coerce'))


def _is_valid_cache_row(row):
    """Whether a csv.DictReader row has a valid job_id, run_time, and column count."""
    if None in row or None in row.values():
        return False
    job_id = (row.get('job_id') or '').strip()
    if not job_id or job_id == 'nan':
        return False
    run_time = (row.get('run_time') or '').strip()
    return bool(run_time) and _is_valid_run_time(run_time)


def _truncate_torn_row(cache_file):
    """Truncate any incomplete trailing CSV row left by an interrupted write.

    A process killed mid-flush can leave cache_file ending inside a multi-line
    quoted ai_summary (odd quote parity) or mid-line without a newline. Every
    complete CSV record ends with a newline at even quote parity; truncating to
    the last such boundary prevents the next append from fusing into the
    unclosed quote and spilling markdown lines as fake CSV rows.
    """
    try:
        size = os.path.getsize(cache_file)
    except FileNotFoundError:
        return
    if size == 0:
        return

    chunk_size = 1024 * 1024
    try:
        with open(cache_file, "rb+") as f:
            parity = 0
            last_byte = b""
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                parity = (parity + chunk.count(b'"')) % 2
                last_byte = chunk[-1:]

            if parity == 0 and last_byte == b"\n":
                return

            # Slow path: locate the last complete record boundary (newline with
            # even cumulative quote count).
            f.seek(0)
            pos = 0
            parity = 0
            boundaries = 0
            target = 0
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                for line in chunk.splitlines(keepends=True):
                    parity = (parity + line.count(b'"')) % 2
                    pos += len(line)
                    if line.endswith(b"\n") and parity == 0:
                        boundaries += 1
                        target = pos

            # Need at least the header plus one complete data row; otherwise
            # reset to empty so _append_rows writes a fresh header.
            if boundaries < 2:
                target = 0
            logging.warning(
                "Truncating torn trailing row in %s from %d to %d bytes",
                cache_file, size, target,
            )
            f.truncate(target)
    except OSError:
        logging.exception("Could not check/repair %s", cache_file)
        raise


def _parse_attempts(value):
    """Return non-negative attempt count, or None for legacy blank cells."""
    text = '' if value is None else str(value).strip()
    if not text:
        return None
    if text.isdecimal():
        return int(text)
    try:
        number = float(text)
    except ValueError:
        return None
    if number >= 0 and number.is_integer():
        return int(number)
    return None


class _MaxKey:
    """Invert ordering so heapq retains the oldest items in O(k) memory."""

    __slots__ = ('value',)

    def __init__(self, value):
        self.value = value

    def __lt__(self, other):
        return self.value > other.value


class _TrendIndex:
    """Recover metadata from committed rows without retaining their summaries."""

    def __init__(self, cache_file, results_dir=None):
        self.results_dir = results_dir
        self.header = []
        self.ids = set()
        self.filters = {key: set() for key in ('product', 'requester', 'dataset')}
        self.needs_trim = False
        self.newest = []
        self.oldest = []
        self.pending = 0
        _truncate_torn_row(cache_file)
        try:
            src = open(cache_file, newline='')
        except FileNotFoundError:
            return
        with src:
            reader = csv.DictReader(src)
            self.header = reader.fieldnames or []
            if self.header and not {'job_id', 'run_time'} <= set(self.header):
                raise ValueError('Cannot identify jobs in the trends cache')
            for row in reader:
                if not _is_valid_cache_row(row) or row['job_id'] in self.ids:
                    self.needs_trim = True
                    continue
                self.add(row)

    def add(self, row):
        job_id = row['job_id']
        self.ids.add(job_id)
        for key, values in self.filters.items():
            value = row.get(key)
            if pd.notna(value) and str(value).strip() not in ('', 'unknown'):
                values.add(str(value))
        if row.get('ai_summary') and not _is_recent(row['run_time']):
            if self.results_dir is None or is_run_directory(self.results_dir, job_id):
                self.needs_trim = True

        # Only the new writer marks work as pending. Never bill for legacy
        # rows with missing scores, or retry a real zero.
        raw_score = row.get('ai_score')
        has_score = raw_score not in ('', None) and pd.notna(raw_score) and str(raw_score).strip() != ''
        attempts = _parse_attempts(row.get('ai_attempts'))
        if has_score or attempts is None or attempts >= AI_MAX_ATTEMPTS:
            return
        self.pending += 1
        if AI_LIMIT <= 0:
            return
        # Reserve part of each pass for the oldest pending runs so steady new
        # arrivals cannot starve older runs.
        timestamp = row['run_time'] if row['run_time'] != 'unknown' else ''
        item = (timestamp, job_id, attempts)
        heapq.heappush(self.newest, item)
        if len(self.newest) > AI_LIMIT:
            heapq.heappop(self.newest)
        old_quota = max(1, AI_LIMIT // 4) if AI_LIMIT >= 2 else 0
        if old_quota:
            heapq.heappush(self.oldest, (_MaxKey((timestamp, job_id)), item))
            if len(self.oldest) > old_quota:
                heapq.heappop(self.oldest)

    def candidates(self):
        if AI_LIMIT <= 0:
            return []
        oldest = sorted(item for _, item in self.oldest)
        oldest_ids = {job_id for _, job_id, _ in oldest}
        newest = [
            item for item in sorted(self.newest, reverse=True)
            if item[1] not in oldest_ids
        ]
        # Run newest first so a mid-backfill kill still favors fresh runs.
        return (newest[:AI_LIMIT - len(oldest)] + oldest)[:AI_LIMIT]


def _append_rows(cache_file, rows, header, lease):
    """Append without re-reading history, except during a schema migration."""
    columns = list(dict.fromkeys([*header, *rows[0]]))
    lease.check()
    if header and columns != header:
        # Keep extra legacy columns. Missing ai_attempts stays blank, not zero.
        seen = set()
        with _replace_file(cache_file, lease) as dst, open(cache_file, newline='') as src:
            writer = csv.DictWriter(dst, fieldnames=columns, lineterminator='\n')
            writer.writeheader()
            for row in csv.DictReader(src):
                if _is_valid_cache_row(row) and row['job_id'] not in seen:
                    seen.add(row['job_id'])
                    writer.writerow(row)
            writer.writerows(r for r in rows if r['job_id'] not in seen)
    else:
        with open(cache_file, 'a', newline='') as dst:
            writer = csv.DictWriter(dst, fieldnames=columns, lineterminator='\n')
            if not header:
                writer.writeheader()
            writer.writerows(rows)
    return columns


def _discard(path):
    try:
        os.remove(path)
    except OSError as e:
        logging.debug("Best-effort discard failed for %s: %s", path, e)


def _backfill(results_dir, candidates, lease):
    """Generate at most one summary at a time. Only the caller writes the CSV."""
    updates = {}
    for _, job_id, attempts in candidates:
        lease.check()
        if not is_run_directory(results_dir, job_id):
            logging.warning("Cannot summarize missing or invalid run %r", job_id)
            updates[job_id] = {'ai_attempts': attempts + 1}
            continue
        run_dir = os.path.join(results_dir, job_id)
        attempt_file = os.path.join(run_dir, 'ai_summary_attempts.json')
        try:
            # Charge the attempt before the model call. A kill before the CSV
            # merge must not reset the budget or discard a completed sidecar.
            saved = _read_json(attempt_file, 0)
            if isinstance(saved, int) and not isinstance(saved, bool) and saved > attempts:
                attempts = saved
            summary = read_ai_summary(results_dir, job_id)
            score = parse_ai_score(summary)
            if score is None and attempts < AI_MAX_ATTEMPTS:
                attempts += 1
                _write_json(attempt_file, attempts)
                from summarizer import summarize_eval_scoring
                summary = summarize_eval_scoring(run_dir, timeout_seconds=AI_TIMEOUT_SECONDS)
                score = parse_ai_score(summary)
                if score is not None:
                    write_ai_summary(run_dir, summary)
            if score is not None:
                updates[job_id] = dict(ai_attempts=attempts, ai_score=score, ai_summary=summary)
                continue
        except Exception:
            logging.exception("Could not backfill AI summary for %s", job_id)
        logging.warning("AI summary unavailable for %s (attempt %d/%d)",
                        job_id, attempts, AI_MAX_ATTEMPTS)
        updates[job_id] = {'ai_attempts': attempts}
    return updates


class _NoChange(Exception):
    """Nothing in the cache changed; keep the existing file untouched."""


def _trim_stale_summaries(results_dir, cache_file, updates=None, lease=None):
    """Merge summaries by exact job ID and age out inline copies in one pass."""
    _truncate_torn_row(cache_file)
    if not os.path.exists(cache_file) or os.path.getsize(cache_file) == 0:
        return
    updates = updates or {}
    seen = set()
    applied = dropped = trimmed = 0
    try:
        with _replace_file(cache_file, lease) as dst, open(cache_file, newline='') as src:
            reader = csv.DictReader(src)
            if not reader.fieldnames or not {'job_id', 'run_time'} <= set(reader.fieldnames):
                raise _NoChange
            extra = [k for patch in updates.values() for k in patch if k not in reader.fieldnames]
            fieldnames = list(dict.fromkeys([*reader.fieldnames, *extra]))
            writer = csv.DictWriter(dst, fieldnames=fieldnames, lineterminator='\n')
            writer.writeheader()
            for row in reader:
                if not _is_valid_cache_row(row) or row['job_id'] in seen:
                    dropped += 1
                    continue
                job_id = row['job_id']
                seen.add(job_id)
                if job_id in updates:
                    row.update(updates[job_id])
                    applied += 1
                if row.get('ai_summary') and not _is_recent(row['run_time']):
                    try:
                        if is_run_directory(results_dir, job_id):
                            if not read_ai_summary(results_dir, job_id):
                                write_ai_summary(os.path.join(results_dir, job_id), row['ai_summary'])
                            row['ai_summary'] = ''
                            trimmed += 1
                    except OSError:
                        logging.exception("Keeping inline summary for %s", job_id)
                writer.writerow(row)
            if not (applied or trimmed or dropped):
                raise _NoChange
    except _NoChange:
        return
    logging.info("Merged %d AI updates, trimmed %d summaries, dropped %d invalid or duplicate rows",
                 applied, trimmed, dropped)


def precompute(*, clean=False, lease=None):
    """Share the service's lease or acquire it before any standalone writes."""
    results_dir = get_results_dir()
    if not os.path.isdir(results_dir):
        logging.warning("Results directory not found at %s", results_dir)
        return False
    guard = PrecomputeLease(results_dir) if lease is None else nullcontext(lease)
    with guard as writer:
        if not writer:
            return False
        writer.check()
        _precompute(results_dir, writer, clean)
        return True


def _precompute(results_dir, lease, clean):
    processed_file = os.path.join(results_dir, 'processed_dirs.json')
    cache_file = os.path.join(results_dir, 'trends_cache.csv')
    filters_file = os.path.join(results_dir, 'filters_cache.json')
    if clean:
        # Clear derived state first. If interrupted before deleting the CSV,
        # the next pass recovers the previous rows rather than skipping them.
        for path in (processed_file, filters_file, cache_file):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass

    index = _TrendIndex(cache_file, results_dir)
    processed = set(_read_json(processed_file, []))
    checkpoint = len(processed)
    # An interrupted pass can leave the CSV ahead of both JSON files.
    processed.update(index.ids)
    filters = _read_json(filters_file, {})
    all_dirs = sorted(list_run_directories(results_dir, force=True))
    new_dirs = order_newest_first(results_dir, [d for d in all_dirs if d not in processed])
    logging.info("Indexing %d new directories in batches of %d with %d workers",
                 len(new_dirs), BATCH_SIZE, MAX_WORKERS)

    def save_metadata():
        nonlocal checkpoint, filters
        if len(processed) != checkpoint:
            lease.check()
            _write_json(processed_file, sorted(processed))
            checkpoint = len(processed)
        current = {key + 's': sorted(values) for key, values in index.filters.items()}
        current['eval_ids'] = all_dirs
        if current != filters:
            lease.check()
            _write_json(filters_file, current)
            filters = current

    if new_dirs:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            for start in range(0, len(new_dirs), BATCH_SIZE):
                batch = new_dirs[start:start + BATCH_SIZE]
                futures = {executor.submit(process_directory, d, results_dir): d for d in batch}
                rows = []
                for future in as_completed(futures):
                    try:
                        row = future.result()
                    except UnparsableRun as e:
                        logging.warning("Skipping %s: %s", e.job_id, e.reason)
                        processed.add(e.job_id)
                        continue
                    except Exception:
                        logging.exception("Error processing %s", futures[future])
                        continue
                    if row is not None and row['job_id'] not in processed:
                        rows.append(row)
                        processed.add(row['job_id'])

                if rows:
                    index.header = _append_rows(cache_file, rows, index.header, lease)
                    for row in rows:
                        index.add(row)
                # Each append is a checkpoint. On a large backlog, amortize the
                # full JSON snapshots over at least 1,000 additional directories.
                if len(processed) < 1000 or len(processed) - checkpoint >= 1000:
                    save_metadata()
                logging.info("Metrics checkpoint: appended %d rows, %d processed, %d/%d scanned",
                             len(rows), len(processed), start + len(batch), len(new_dirs))
    save_metadata()

    candidates = index.candidates()
    logging.info("Core metrics saved. Backfilling %d of %d pending AI summaries",
                 len(candidates), index.pending)
    updates = _backfill(results_dir, candidates, lease)
    if updates or index.needs_trim:
        _trim_stale_summaries(results_dir, cache_file, updates, lease)
        for job_id in updates:
            if is_run_directory(results_dir, job_id):
                _discard(os.path.join(results_dir, job_id, 'ai_summary_attempts.json'))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--clean", action="store_true", help="Delete cache files before processing")
    args = parser.parse_args()

    if not precompute(clean=args.clean):
        raise SystemExit('Precompute skipped: results directory or lease unavailable')
