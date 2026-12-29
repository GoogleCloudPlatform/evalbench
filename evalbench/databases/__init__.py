import logging
from util.class_loader import load_custom_class
from util.secretauth import SecretNotPermittedError
from .postgres import PGDB
from .mysql import MySQLDB
from .sqlserver import SQLServerDB
from .sqlite import SQLiteDB
from .db import DB
from .bigquery import BQDB
from .bigtable import BigtableDB
from .alloydb import AlloyDB
from .alloydb_omni import AlloyDBOmni
from .spanner import SpannerDB
from .mongodb import MongoDB

# Backward compatibility alias
_load_custom_class = load_custom_class


def get_database(db_config, db_name) -> DB:
    """Initializes and returns a database connector instance.

    If 'connector_class' is specified in db_config, the custom class is
    dynamically loaded and instantiated with db_config. Custom connector
    classes do not need to inherit from DB, but must implement the duck-typed
    interface expected by EvalBench:
      - execute(query, eval_query=None, **kwargs) -> (result, eval_result, error)
        where result must be list[dict[str, Any]] (mapping column names to values)
        or None/[] for 0 rows. Non-dict rows raise TypeError at the boundary.
      - clean_tmp_creations() (optional)
      - close_connections() (optional)
    """
    # if db_name is provided:
    #   - It will override the provided default database_name
    #   - This is useful as the default db may be "postgres" or a default only used for setup
    if db_name:
        suffix = db_config.get("db_name_suffix", "")
        db_config["database_name"] = f"{db_name}{suffix}"

    db_type = db_config.get("db_type")
    connector_class = db_config.get("connector_class")

    if connector_class:
        if db_config.get("secret_manager_path"):
            raise SecretNotPermittedError(
                "secret_manager_path is not permitted when connector_class is set."
            )
        if db_type and db_type != "custom":
            logging.warning(
                f"Using custom connector class '{connector_class}' "
                f"(overriding db_type '{db_type}')."
            )
        return _load_custom_class(connector_class)(db_config)

    if db_type == "custom":
        raise ValueError(
            "db_type 'custom' specified, but 'connector_class' is missing from"
            " db_config."
        )

    if db_config["db_type"] == "postgres":
        return PGDB(db_config)
    if db_config["db_type"] == "spanner":
        return SpannerDB(db_config)
    if db_config["db_type"] == "mysql":
        return MySQLDB(db_config)
    if db_config["db_type"] == "sqlserver":
        return SQLServerDB(db_config)
    if db_config["db_type"] == "sqlite":
        return SQLiteDB(db_config)
    if db_config["db_type"] == "bigquery":
        return BQDB(db_config)
    if db_config["db_type"] == "alloydb":
        return AlloyDB(db_config)
    if db_config["db_type"] == "alloydb_omni":
        return AlloyDBOmni(db_config)
    if db_config["db_type"] == "bigtable":
        return BigtableDB(db_config)
    if db_config["db_type"] == "mongodb":
        return MongoDB(db_config)
    raise ValueError("DB Type not Supported")
