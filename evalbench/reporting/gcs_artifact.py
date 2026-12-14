import logging
import math
import os
import re
import stat
import tempfile
from typing import Any, Optional
import zipfile

from google.cloud import storage
import pandas as pd

from reporting.report import Reporter, STORETYPE

DEFAULT_PATH_PREFIX = "results"
# Directories never worth shipping: dependency trees and caches that dwarf the
# agent's actual work product.
EXCLUDED_DIRS = frozenset({".venv", "__pycache__", "node_modules", "venv"})

_UNSAFE_COMPONENT_CHARS = re.compile(r"(?:[/\\\s\x00-\x1f\x7f]|\.{2,})+")
_UNSAFE_BLOB_NAME_CHARS = re.compile(r"[\\\s\x00-\x1f\x7f]")


def _is_nan_like(value: Any) -> bool:
    """Returns True when `value` is a NaN numeric scalar."""
    try:
        return math.isnan(value)
    except (TypeError, OverflowError):
        return False


def _as_text(value: Any) -> str:
    """Converts a scalar value to stripped text, treating null/NA/NaN as ''."""
    if value is None or value is pd.NA or value is pd.NaT or _is_nan_like(value):
        return ""
    return str(value).strip()


def _normalize_prefix(path_prefix: Optional[str]) -> str:
    """Normalizes a GCS path prefix, dropping traversal and empty segments."""
    parts = []
    for raw_part in re.split(r"[/\\]+", _as_text(path_prefix)):
        part = raw_part.strip()
        if not part or part in (".", ".."):
            continue
        cleaned = _UNSAFE_COMPONENT_CHARS.sub("_", part)
        if cleaned and cleaned.strip("_. "):
            parts.append(cleaned)
    return "/".join(parts) or DEFAULT_PATH_PREFIX


def _sanitize_component(value: Any, fallback: str) -> str:
    """Sanitizes a single GCS path component without altering normal IDs."""
    cleaned = _UNSAFE_COMPONENT_CHARS.sub("_", _as_text(value))
    if not cleaned or cleaned in (".", "..") or not cleaned.strip("_. "):
        return fallback
    return cleaned


def artifact_blob_name(
    path_prefix: Optional[str], job_id: str, name: str
) -> str:
    """Returns the GCS object name for a run's sandbox zip."""
    prefix = _normalize_prefix(path_prefix)
    safe_job = _sanitize_component(job_id, fallback="job")
    safe_name = _sanitize_component(name, fallback="case")
    return f"{prefix}/{safe_job}/{safe_name}.zip"


class GcsReporter(Reporter):
    """Reporter that zips and uploads scenario working directories to GCS.

    This reporter only processes `STORETYPE.EVALS` data. It captures the
    sandboxed workspace (`fake_home`) of an agent evaluation and uploads it
    as a zip file.

    Example `run_config.yaml` usage:
    ```yaml
    reporting:
      gcs_artifacts:
        bucket: 'my-evaluation-artifacts-bucket'
        path_prefix: 'optional_prefix'  # Defaults to 'results'
    ```
    """

    _DEFAULT_PATH_PREFIX = DEFAULT_PATH_PREFIX
    _EXCLUDED_DIRS = EXCLUDED_DIRS

    def __init__(
        self,
        reporting_config: dict[str, Any] | None,
        job_id: str,
        run_time: Any,
    ):
        """Initializes the GcsReporter.

        Args:
            reporting_config: Configuration dictionary for reporting.
            job_id: Unique identifier for the current evaluation job.
            run_time: Timestamp of the run.
        """
        super().__init__(reporting_config, job_id, run_time)
        self.bucket_name: str | None = (
            reporting_config.get("bucket") if reporting_config else None
        )
        logging.info(
            "GcsReporter: Initializing with bucket=%s", self.bucket_name
        )
        self.client = storage.Client()
        self.path_prefix: str = (
            (self.config or {}).get("path_prefix") or self._DEFAULT_PATH_PREFIX
        )

    def store(self, results: pd.DataFrame, type: STORETYPE) -> None:
        """Zips and uploads working directories for completed evaluations.

        Args:
            results: DataFrame containing evaluation results.
            type: The type of data being stored (only EVALS is processed).
        """
        if type != STORETYPE.EVALS:
            return

        logging.info(
            "GcsReporter.store: processing type=%s, results len=%d",
            type,
            len(results) if results is not None else 0,
        )

        if not self.bucket_name:
            logging.warning("GCS bucket name not provided in config.")
            return

        if not isinstance(results, pd.DataFrame):
            logging.warning("Results is not a DataFrame, skipping GCS upload.")
            return

        if results.empty:
            logging.info("GcsReporter.store: empty results dataframe; skipping.")
            return

        pending = results
        if "artifact_uri" in results.columns:
            # Rows uploaded by a case pod already carry their GCS URI.
            already_uploaded = pd.Series(
                [bool(_as_text(v)) for v in results["artifact_uri"]],
                index=results.index,
                dtype=bool,
            )
            pending = results[~already_uploaded]
            if pending.empty:
                logging.info(
                    "GcsReporter.store: all artifacts already uploaded; "
                    "skipping."
                )
                return

        if "fake_home" not in pending.columns:
            logging.warning("No fake_home in results dataframe.")
            return

        if "eval_id" not in pending.columns:
            logging.warning("No eval_id in results dataframe.")
            return

        logging.info(
            "GcsReporter.store: results columns: %s", pending.columns.tolist()
        )

        unique_dirs = [
            d
            for d in pending["fake_home"].dropna().unique()
            if str(d).strip()
        ]
        if not unique_dirs:
            logging.info(
                "GcsReporter.store: no local fake_home directories to upload."
            )
            return

        bucket = self.client.bucket(self.bucket_name)

        if len(unique_dirs) == 1:
            fake_home = unique_dirs[0]
            self._zip_and_upload(fake_home, "fake_home", bucket)
        else:
            for fake_home in unique_dirs:
                rows = pending[pending["fake_home"] == fake_home]
                eval_id = rows["eval_id"].iloc[0]
                self._zip_and_upload(fake_home, eval_id, bucket)

    @staticmethod
    def _is_regular_file(path: str) -> bool:
        """Returns True for a regular, non-hardlinked file."""
        return _is_regular_file(path)

    def _zip_and_upload(
        self, src_dir: str, eval_id: str, bucket: storage.Bucket
    ) -> Optional[str]:
        """Zips the contents of src_dir and uploads it to the GCS bucket."""
        return zip_and_upload_dir(
            src_dir,
            bucket,
            artifact_blob_name(self.path_prefix, self.job_id, eval_id),
        )


def _is_safe_blob_name(blob_name: Any) -> bool:
    """Returns True if `blob_name` is a clean relative GCS object path."""
    if not isinstance(blob_name, str) or not blob_name:
        return False
    if _UNSAFE_BLOB_NAME_CHARS.search(blob_name):
        return False
    return all(part and part not in (".", "..") for part in blob_name.split("/"))


def _is_symlink_path(path: str) -> bool:
    """Returns True if `path` (even with trailing '/' or '/.') is a symlink."""
    norm = os.path.normpath(path)
    return os.path.islink(path) or os.path.islink(norm)


def _regular_file_size(path: str) -> Optional[int]:
    """Returns st_size for a regular, non-hardlinked file, or None otherwise.

    The agent under test writes the sandbox. A symlink or same-filesystem
    hardlink there can reference a file outside the sandbox, and zipfile
    would copy its contents. A FIFO blocks the read.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
        return None
    return st.st_size


def _is_regular_file(path: str) -> bool:
    """Returns True for a regular, non-hardlinked file."""
    return _regular_file_size(path) is not None


def zip_and_upload_dir(
    src_dir: str,
    bucket: storage.Bucket,
    blob_name: str,
    *,
    timeout: Optional[float] = None,
    max_bytes: Optional[int] = None,
) -> Optional[str]:
    """Zips `src_dir` and uploads it to `bucket` as `blob_name`.

    Skips hidden files/directories, `EXCLUDED_DIRS`, symlinks, hardlinks,
    special files, and (when `max_bytes` is set) files that would push total
    uncompressed input past `max_bytes`. Shared by `GcsReporter` (in-process
    runs on the eval server) and the containerized case runner (inside the
    case pod).

    Args:
        src_dir: Local directory to zip.
        bucket: Target GCS bucket.
        blob_name: Destination object name in `bucket`.
        timeout: Optional upload timeout in seconds passed to GCS.
        max_bytes: Optional cap on total uncompressed bytes archived.

    Returns:
        The `gs://` URI on success, or None on any failure. Never raises.
    """
    logging.info("zip_and_upload_dir: src_dir=%s, blob=%s", src_dir, blob_name)
    if not _is_safe_blob_name(blob_name):
        logging.warning(
            "Unsafe GCS blob name %r; refusing to upload.", blob_name
        )
        return None
    if _is_symlink_path(src_dir):
        logging.warning(
            "Source directory %s is a symlink; refusing to upload.", src_dir
        )
        return None
    if not os.path.isdir(src_dir):
        logging.warning(
            "Source directory %s does not exist or is not a directory.",
            src_dir,
        )
        return None

    zip_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            suffix=".zip", delete=False
        ) as tmp_file:
            zip_path = tmp_file.name

        skipped = 0
        skipped_oversized = 0
        total_bytes = 0
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
            # os.walk does not enter a symlinked directory, and
            # _regular_file_size rejects symlinks, hardlinks, and special
            # files. Thus each file in the zip is a standalone file inside
            # src_dir.
            for root, dirs, files in os.walk(src_dir, followlinks=False):
                # Exclude hidden directories and common heavy/cache directories
                dirs[:] = [
                    d
                    for d in dirs
                    if not d.startswith(".")
                    and d not in EXCLUDED_DIRS
                ]
                for file in files:
                    # Exclude hidden files for privacy and size
                    if file.startswith("."):
                        continue
                    file_path = os.path.join(root, file)
                    file_size = _regular_file_size(file_path)
                    if file_size is None:
                        skipped += 1
                        continue
                    if (
                        max_bytes is not None
                        and total_bytes + file_size > max_bytes
                    ):
                        skipped_oversized += 1
                        continue
                    arcname = os.path.relpath(file_path, src_dir)
                    zipf.write(file_path, arcname)
                    total_bytes += file_size

        if skipped:
            logging.warning(
                "zip_and_upload_dir: skipped %d symlinks, hardlinks, or "
                "special files in %s.",
                skipped,
                src_dir,
            )
        if skipped_oversized:
            logging.warning(
                "zip_and_upload_dir: skipped %d oversized file(s) exceeding "
                "%d-byte limit in %s.",
                skipped_oversized,
                max_bytes,
                src_dir,
            )

        logging.info(
            "zip_and_upload_dir: Zip created. Size=%d bytes. Uploading to "
            "gs://%s/%s ...",
            os.path.getsize(zip_path),
            bucket.name,
            blob_name,
        )
        blob = bucket.blob(blob_name)
        if timeout is None:
            blob.upload_from_filename(zip_path)
        else:
            blob.upload_from_filename(zip_path, timeout=timeout)
        uri = f"gs://{bucket.name}/{blob_name}"
        logging.info("Uploaded %s to %s", src_dir, uri)
        return uri

    except Exception:
        logging.exception("Failed to upload %s to GCS", src_dir)
        return None
    finally:
        if zip_path and os.path.exists(zip_path):
            os.remove(zip_path)
