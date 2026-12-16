from .db import DB
from .postgres import PGDB
import sqlalchemy
from sqlalchemy.pool import NullPool
from google.cloud.alloydb.connector import Connector as AlloyDBConnector
from google.cloud.alloydb.connector import IPTypes as AlloyDBIPTypes

_CONNECTOR = None
_SUPPORTED_IP_TYPES = ", ".join(t.name for t in AlloyDBIPTypes)


def get_connector():
    # Built on first use: the constructor resolves ADC, which would make
    # importing evalbench fail on machines without credentials.
    global _CONNECTOR
    if _CONNECTOR is None:
        _CONNECTOR = AlloyDBConnector()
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
        self.nl_config = db_config.get("nl_config") or ""
        super().__init__(db_config)

        self.api_endpoint = db_config.get("api_endpoint") or ""
        if "api_endpoint" in db_config:
            get_connector()._alloydb_api_endpoint = db_config["api_endpoint"]

        def get_conn_alloydb():
            return get_connector().connect(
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
            str(getattr(self, "api_endpoint", "") or ""),
        )
