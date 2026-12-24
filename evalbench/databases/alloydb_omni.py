
from .db import DB
from .postgres import PGDB
from util.secretauth import SecretNotPermittedError
import sqlalchemy
import pg8000
from sqlalchemy.pool import NullPool


class AlloyDBOmni(PGDB):
    def __init__(self, db_config):
        """
        Initializes the AlloyDB connection, overriding the PGDB's
        default Google Cloud SQL connection mechanism.
        """
        if db_config.get("secret_manager_path") and not db_config.get("password"):
            raise SecretNotPermittedError(
                "secret_manager_path is not permitted for db_type 'alloydb_omni'."
            )
        super().__init__(db_config)
        self.nl_config = db_config['nl_config']
        self.host = db_config.get("host", "localhost")
        self.port = db_config.get("port", 5432)

        def get_conn_alloydb():
            return pg8000.connect(
                user=self.username,
                password=self.password,
                host=self.host,
                port=self.port,
                database=self.db_name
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
            str(getattr(self, "host", "")),
            str(getattr(self, "port", "")),
        )
