import threading

from .db import DB
from .postgres import PGDB
import sqlalchemy
from sqlalchemy.pool import NullPool
from google.cloud.alloydb.connector import Connector as AlloyDBConnector
from google.cloud.alloydb.connector import IPTypes as AlloyDBIPTypes

_DEFAULT_API_ENDPOINT = "alloydb.googleapis.com"
_CONNECTORS: dict[str, AlloyDBConnector] = {}
_CONNECTOR_LOCK = threading.Lock()
_SUPPORTED_IP_TYPES = ", ".join(t.name for t in AlloyDBIPTypes)


def _normalize_api_endpoint(raw_endpoint) -> str:
    """Normalizes an AlloyDB API endpoint for connector and cache keying."""
    if not raw_endpoint:
        return _DEFAULT_API_ENDPOINT
    endpoint = str(raw_endpoint).strip()
    for prefix in ("https://", "http://"):
        if endpoint.lower().startswith(prefix):
            endpoint = endpoint[len(prefix):]
            break
    endpoint = endpoint.rstrip("/")
    return endpoint or _DEFAULT_API_ENDPOINT


def get_connector(api_endpoint: str | None = None):
    # Built on first use: the constructor resolves ADC, which would make
    # importing evalbench fail on machines without credentials.
    endpoint = _normalize_api_endpoint(api_endpoint)
    with _CONNECTOR_LOCK:
        connector = _CONNECTORS.get(endpoint)
        if connector is None:
            connector = AlloyDBConnector(alloydb_api_endpoint=endpoint)
            _CONNECTORS[endpoint] = connector
        return connector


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
        self.nl_config = db_config.get("nl_config") or ""
        super().__init__(db_config)

        self.api_endpoint = _normalize_api_endpoint(
            db_config.get("api_endpoint")
        )

        def get_conn_alloydb():
            return get_connector(self.api_endpoint).connect(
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

    def _cache_scope(self) -> tuple[str, ...]:
        return (
            *super()._cache_scope(),
            _normalize_api_endpoint(getattr(self, "api_endpoint", None)),
        )
