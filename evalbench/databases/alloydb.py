import logging
import re
import threading
from typing import Any

from .db import DB
from .postgres import PGDB
import sqlalchemy
from sqlalchemy.pool import NullPool
from google.cloud.alloydb.connector import Connector as AlloyDBConnector
from google.cloud.alloydb.connector import IPTypes as AlloyDBIPTypes

_DEFAULT_API_ENDPOINT = "alloydb.googleapis.com"
_CONNECTOR = None
_CONNECTOR_LOCK = threading.Lock()
_SUPPORTED_IP_TYPES = ", ".join(t.name for t in AlloyDBIPTypes)

# Permitted AlloyDB Admin API hostnames (matching query_data_api.py's host
# discipline). Only bare hostnames or https://<host>[/] are accepted so
# client-supplied api_endpoint cannot redirect ADC tokens or DB credentials to
# an arbitrary host.
_ALLOWED_API_ENDPOINT_RE = re.compile(
    r"\A(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*"
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?-)?"
    r"alloydb(?:\.sandbox)?\.googleapis\.com\Z",
    re.ASCII,
)


def _validate_api_endpoint(raw_endpoint: Any) -> str:
    """Validates and normalizes an AlloyDB API endpoint hostname.

    Treats missing, None, or empty/whitespace strings as unset and returns the
    default production endpoint. Explicit values must be bare hostnames or
    `https://<host>[/]` matching `*.alloydb(.sandbox).googleapis.com`.
    """
    if raw_endpoint is None:
        return _DEFAULT_API_ENDPOINT
    if not isinstance(raw_endpoint, str):
        raise ValueError(
            f"Invalid AlloyDB api_endpoint {raw_endpoint!r}: must be a string."
        )
    endpoint = raw_endpoint.strip()
    if not endpoint:
        return _DEFAULT_API_ENDPOINT
    lower = endpoint.lower()
    if lower.startswith("https://"):
        lower = lower[len("https://"):]
        if lower.endswith("/"):
            lower = lower[:-1]
    elif lower.startswith("http://"):
        raise ValueError(
            f"Invalid AlloyDB api_endpoint {raw_endpoint!r}: plaintext http:// "
            "is not permitted."
        )
    if not _ALLOWED_API_ENDPOINT_RE.fullmatch(lower):
        raise ValueError(
            f"Invalid AlloyDB api_endpoint {raw_endpoint!r}: must be a "
            "*.alloydb.googleapis.com or *.alloydb.sandbox.googleapis.com "
            "hostname."
        )
    return lower


def _normalize_api_endpoint(raw_endpoint: Any) -> str:
    """Normalizes and validates an AlloyDB API endpoint."""
    return _validate_api_endpoint(raw_endpoint)


def get_connector(api_endpoint: str | None = None):
    """Returns an AlloyDBConnector for `api_endpoint`.

    Returns the shared module-level singleton for the default endpoint, and a
    new uncached connector (owned by the caller, who is responsible for closing
    it) for non-default validated endpoints.
    """
    # Built on first use: the constructor resolves ADC, which would make
    # importing evalbench fail on machines without credentials.
    endpoint = _validate_api_endpoint(api_endpoint)
    if endpoint != _DEFAULT_API_ENDPOINT:
        return AlloyDBConnector(alloydb_api_endpoint=endpoint)
    global _CONNECTOR
    with _CONNECTOR_LOCK:
        if _CONNECTOR is None:
            _CONNECTOR = AlloyDBConnector(
                alloydb_api_endpoint=_DEFAULT_API_ENDPOINT
            )
        return _CONNECTOR


def _resolve_ip_type(raw_ip_type) -> AlloyDBIPTypes:
    """Resolve an AlloyDB ip_type config value to an AlloyDBIPTypes enum."""
    if raw_ip_type is None:
        return AlloyDBIPTypes.PUBLIC
    if isinstance(raw_ip_type, AlloyDBIPTypes):
        return raw_ip_type
    if isinstance(raw_ip_type, str):
        key = raw_ip_type.strip().upper()
        if not key:
            return AlloyDBIPTypes.PUBLIC
        try:
            return AlloyDBIPTypes[key]
        except KeyError:
            pass
    raise ValueError(
        f"Unsupported AlloyDB ip_type {raw_ip_type!r}. "
        f"Expected one of: {_SUPPORTED_IP_TYPES}."
    )


class AlloyDB(PGDB):
    def __init__(self, db_config):
        """
        Initializes the AlloyDB connection, overriding the PGDB's
        default Google Cloud SQL connection mechanism.
        """
        self.ip_type = _resolve_ip_type(db_config.get("ip_type"))
        self.api_endpoint = _validate_api_endpoint(
            db_config.get("api_endpoint")
        )
        self.nl_config = db_config.get("nl_config") or ""
        super().__init__(db_config)

        # Keep a per-instance connector for non-default validated endpoints so
        # we never mutate a shared connector or grow an unbounded module cache
        # of background event loops and daemon threads.
        self._connector_lock = threading.Lock()
        self._owns_connector = self.api_endpoint != _DEFAULT_API_ENDPOINT
        self.connector: AlloyDBConnector | None = None

        def get_conn_alloydb():
            return self._get_connector().connect(
                self.db_path,
                "pg8000",
                user=self.username,
                password=self.password,
                db=self.db_name,
                enable_iam_auth=self.use_adc,  # handled in PGDB
                ip_type=self.ip_type,
            )

        def get_engine_args_alloydb():
            common_args = {
                "creator": get_conn_alloydb,
                "connect_args": {"command_timeout": 60},
            }
            if "is_tmp_db" in db_config:
                common_args["poolclass"] = NullPool
            else:
                common_args["pool_size"] = 50
                common_args["pool_recycle"] = 300
            return common_args

        self.engine = sqlalchemy.create_engine(
            "postgresql+pg8000://", **get_engine_args_alloydb()
        )

    def _get_connector(self) -> AlloyDBConnector:
        if not self._owns_connector:
            return get_connector()
        with self._connector_lock:
            if self.connector is None:
                self.connector = AlloyDBConnector(
                    alloydb_api_endpoint=self.api_endpoint
                )
            return self.connector

    def close_connections(self):
        super().close_connections()
        if getattr(self, "_owns_connector", False):
            with self._connector_lock:
                connector = self.connector
                self.connector = None
            if connector is not None:
                try:
                    connector.close()
                except Exception:
                    logging.warning(
                        "Failed to close AlloyDB connector. This may leave a "
                        "background event loop running."
                    )

    def _cache_scope(self) -> tuple[str, ...]:
        return (
            *super()._cache_scope(),
            _normalize_api_endpoint(getattr(self, "api_endpoint", None)),
        )
