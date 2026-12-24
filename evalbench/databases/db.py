from abc import ABC, abstractmethod
import logging
from typing import Any, Optional, Tuple, List
from threading import Semaphore
from util.config import generate_key
from util.secretauth import SecretNotPermittedError
from .util import (
    Column,
    DatabaseSchema,
    Table,
    get_cache_client,
    get_db_secret,
    is_cloud_sql_connection_name,
)
from sqlalchemy.engine.base import Connection

# Managed connectors that always authenticate over GCP-managed mTLS channels.
_MANAGED_SECRET_DB_TYPES = frozenset({"alloydb", "sqlserver"})
# Connectors that support Cloud SQL mTLS or direct host connections.
_CLOUD_SQL_SECRET_DB_TYPES = frozenset({"postgres", "mysql"})
# Connectors that never transmit `self.password` over the wire.
_NOOP_PASSWORD_DB_TYPES = frozenset({
    "sqlite",
    "bigquery",
    "bigtable",
    "spanner",
    "mongodb",
})


def _resolve_db_password(db_config: dict) -> Optional[str]:
    """Resolves `password` or guards `secret_manager_path` before fetching."""
    if "password" in db_config and db_config["password"]:
        return db_config["password"]
    secret_path = db_config.get("secret_manager_path")
    if not secret_path:
        return None
    if db_config.get("connector_class"):
        raise SecretNotPermittedError(
            "secret_manager_path is not permitted when connector_class is set."
        )

    db_type = db_config.get("db_type")
    if db_type in _NOOP_PASSWORD_DB_TYPES:
        logging.debug(
            "Skipping secret_manager_path for db_type '%s': password is not "
            "sent over the wire.",
            db_type,
        )
        return None
    if db_type in _MANAGED_SECRET_DB_TYPES:
        return get_db_secret(secret_path)
    if db_type in _CLOUD_SQL_SECRET_DB_TYPES:
        use_cloud_sql = db_config.get("use_cloud_sql")
        db_path = db_config.get("database_path")
        if use_cloud_sql is True or (
            use_cloud_sql is None and is_cloud_sql_connection_name(db_path)
        ):
            return get_db_secret(secret_path)
        raise SecretNotPermittedError(
            f"secret_manager_path for db_type '{db_type}' requires the Cloud "
            "SQL connector (use_cloud_sql=True or a valid "
            "project:region:instance database_path)."
        )
    raise SecretNotPermittedError(
        f"secret_manager_path is not permitted for db_type '{db_type}'."
    )


class DB(ABC):

    def __init__(self, db_config):
        self.db_path = db_config["database_path"]
        self.db_name = db_config["database_name"]
        self.db_type = db_config["db_type"]
        self.username = db_config.get("user_name") or ""
        if self.db_type == "sqlite":
            self.extension = db_config.get("extension") or ".db"
        self.password = _resolve_db_password(db_config)

        # Setup the concurrency requirements
        self.execs_per_minute = db_config["max_executions_per_minute"]
        self.max_attempts = 3
        self.semaphore = Semaphore(self.execs_per_minute)

        # Maintain setup / teardown information
        self.tmp_dbs = []
        self.tmp_users = []
        self.was_re_setup_this_session = False

        # Initialize the Redis cache client
        self.cache_client = get_cache_client(db_config)

    def _cache_scope(self) -> Tuple[str, ...]:
        """Returns the identity of this database for the query cache key.

        The engine URL is not sufficient. With a Cloud SQL connector, the URL
        has no host, no user, and no database name.
        """
        return (
            str(self.db_type),
            str(self.db_path),
            str(self.db_name),
            str(self.username),
        )

    def clean_tmp_creations(self) -> None:
        self.drop_tmp_databases(self.tmp_dbs.copy())
        self.delete_tmp_users(self.tmp_users.copy())

    def set_setup_instructions(self, setup_scripts, data) -> None:
        self.setup_scripts = setup_scripts
        self.data = data

    def resetup_database(self, force=False, setup_users=False) -> None:
        if not self.setup_scripts:
            raise ValueError("Setup sql is required for setup.")
        if self.was_re_setup_this_session and not force:
            # If database was already re-setup (for DQL, DML, etc.)
            # and it can be re-used, don't re-run setup unless forced.
            return
        pre_setup, setup, post_setup = self.setup_scripts

        self.drop_all_tables()
        self.batch_execute(pre_setup)
        self.batch_execute(setup)
        self.insert_data(self.data, setup)
        self.batch_execute(post_setup)
        if setup_users:
            self.setup_tmp_users()
        self.was_re_setup_this_session = True

    def get_ddl_from_db(self):
        db_schema = DatabaseSchema(name=self.db_name)
        metadata = self.get_metadata()
        for table_name, columns in metadata.items():
            tmp_table = Table(name=table_name)
            for column in columns:
                tmp_table.columns.append(
                    Column(name=column["name"], type=column["type"])
                )
            db_schema.tables.append(tmp_table)
        return self.generate_ddl(db_schema)

    def create_tmp_databases(self, num_dbs: int) -> list[str]:
        tmp_dbs = []
        for _ in range(num_dbs):
            base_db_name = self.db_name
            tmp_db_name = f"tmp_{base_db_name}_{generate_key()}"
            self.create_tmp_database(tmp_db_name)
            tmp_dbs.append(tmp_db_name)
        return tmp_dbs

    def drop_tmp_databases(self, databases) -> None:
        for database_name in databases:
            self.drop_tmp_database(database_name)

    def setup_tmp_users(self):
        self.dql_user = "tmp_dql_user_" + generate_key()
        self.dml_user = "tmp_dml_user_" + generate_key()
        self.tmp_user_password = generate_key()
        self.create_tmp_users(self.dql_user, self.dml_user,
                              self.tmp_user_password)
        self.tmp_users.extend([self.dql_user, self.dml_user])

    def delete_tmp_users(self, users) -> None:
        for username in users:
            self.delete_tmp_user(username)

    def get_dql_user(self) -> str:
        if not self.dql_user:
            raise RuntimeError("No DQL user was created by this connection.")
        return self.dql_user

    def get_dml_user(self) -> str:
        if not self.dql_user:
            raise RuntimeError("No DML user was created by this connection.")
        return self.dml_user

    def get_tmp_user_password(self) -> str:
        if not self.dql_user:
            raise RuntimeError("No users were created by this connection.")
        return self.tmp_user_password

    @abstractmethod
    def execute(
        self,
        query: str,
        eval_query: Optional[str] = None,
        use_cache=False,
        rollback=False,
    ) -> Tuple[Any, Any, Any]:
        """
        Executes a database query.

        Args:
            query (str): The SQL query to execute.
            eval_query (Optional[str], optional): An optional query to evaluate the result of the main query. Defaults to None.
            use_cache (bool, optional): Whether to use caching for the query result. Defaults to False.
            rollback (bool, optional): Whether to rollback the transaction after execution. Defaults to False.

        Returns:
            Tuple[Any, Any, Any]: A tuple containing the result of the main query, the result of the eval query (if provided), and any error that occurred.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def batch_execute(self, commands: list[str]) -> None:
        """
        Executes a batch of SQL commands.
         * Raises RuntimeError if it cannot execute any command in batch.

        Args:
            commands (list[str]): A list of SQL commands to execute.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def get_metadata(self) -> dict:
        """
        Retrieves metadata about the database schema.

        Returns:
            dict: A dictionary containing metadata about the database schema.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def create_tmp_database(self, database_name: str) -> None:
        """
        Creates a temporary database.
        * Raises RuntimeError if it cannot create databases.

        Args:
            database_name (str): The name of the temporary database to create.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def drop_tmp_database(self, database_name: str) -> None:
        """
        Drops a temporary database.

        Args:
            database_name (str): The name of the temporary database to drop.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def ensure_database_exists(self, database_name: str) -> None:
        """
        Ensures a permanent database exists, creating it if necessary.
        * Connects using an administrative context if required to create the DB.

        Args:
            database_name (str): The name of the database.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def drop_all_tables(self) -> None:
        """
        Drops all tables in the database.
        * Raises RuntimeError if it cannot drop tables.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def insert_data(self, data: dict[str, List[str]], setup: Optional[List[str]] = None) -> None:
        """
        Inserts data into the database tables.
        * Raises RuntimeError if it cannot insert data.

        Args:
            data (dict[str, List[str]]): A dictionary mapping table names to lists of rows to insert.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def create_tmp_users(self, dql_user: str, dml_user: str, tmp_password: str) -> None:
        """
        Creates temporary database users for DQL and DML.
        * Raises RuntimeError if cannot create user.

        Args:
            dql_user (str): The name of the DQL (Data Query Language) user.
            dml_user (str): The name of the DML (Data Manipulation Language) user.
            tmp_password (str): The password for the temporary users.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def delete_tmp_user(self, username: str) -> None:
        """
        Deletes a temporary database user.

        Args:
            username (str): The name of the user to delete.
        """
        raise NotImplementedError("Subclasses must implement this method")

    def _format_boolean_value(self, val: str) -> Any:
        return val

    def _clean_insert_value(self, val: Any) -> Any:
        if val is None or str(val).strip().lower() in ("", "null", "none"):
            return None
        v = str(val).strip()
        if v.startswith("'") and v.endswith("'"):
            v = v[1:-1]

        lower_v = v.lower()
        if lower_v in ("true", "false"):
            return self._format_boolean_value(lower_v)
        return v

    @abstractmethod
    def close_connections(self) -> None:
        """
        Closes all database connections.
        """
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def generate_ddl(
        self,
        schema: DatabaseSchema,
    ) -> list[str]:
        """
        Generates Data Definition Language (DDL) statements for the given schema.

        Args:
            schema (DatabaseSchema): Details of the Database Schema.

        Returns:
            list[str]: The generated DDL statements.
        """
        raise NotImplementedError("Subclasses must implement this method")
