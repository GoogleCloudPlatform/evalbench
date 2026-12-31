from sqlalchemy.pool import NullPool
import sqlalchemy
from sqlalchemy import text, MetaData
from sqlalchemy.engine.base import Connection
import logging
import os
from .db import DB
from google.cloud.sql.connector import Connector
from util.auth import get_adc_user_email
from .util import (
    rows_to_dicts,
    get_db_secret,
    validate_rollback_queries,
    is_cloud_sql_connection_name,
    with_cache_execute,
    DatabaseSchema,
)
from util.rate_limit import rate_limit, ResourceExhaustedError
from typing import Any, List, Optional, Tuple

DROP_ALL_TABLES_QUERY = """
DROP SCHEMA public CASCADE;
CREATE SCHEMA public;
"""

DELETE_USER_QUERY = """
REVOKE USAGE ON SCHEMA public FROM {USERNAME};
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {USERNAME};
DROP USER IF EXISTS {USERNAME};
"""

CREATE_USER_QUERY = """
CREATE USER {DQL_USERNAME} WITH PASSWORD '{PASSWORD}';
GRANT USAGE ON SCHEMA public TO {DQL_USERNAME};
GRANT SELECT ON ALL TABLES IN SCHEMA public TO {DQL_USERNAME};

CREATE USER {DML_USERNAME} WITH PASSWORD '{PASSWORD}';
GRANT USAGE ON SCHEMA public TO {DML_USERNAME};
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {DML_USERNAME};
"""

_CONNECTOR = None


def get_connector():
    # Built on first use: the constructor resolves ADC, which would make
    # importing evalbench fail on machines without credentials.
    global _CONNECTOR
    if _CONNECTOR is None:
        _CONNECTOR = Connector()
    return _CONNECTOR


class PGDB(DB):
    #####################################################
    #####################################################
    # Database Connection Setup Logic
    #####################################################
    #####################################################

    def __init__(self, db_config):
        super().__init__(db_config)

        # Auto-deduce use_cloud_sql: format is PROJECT:REGION:INSTANCE
        self.use_cloud_sql = db_config.get("use_cloud_sql")
        if self.use_cloud_sql is None:
            self.use_cloud_sql = is_cloud_sql_connection_name(self.db_path)

        # Normalize password for drivers that dislike None
        if self.password is None:
            self.password = ""

        self.use_adc = not self.username and not self.password
        if self.use_adc:
            self.username = get_adc_user_email()
            if self.username and self.username.endswith(".gserviceaccount.com"):
                self.username = self.username.replace(".gserviceaccount.com", "")

        def get_conn():
            # Only used for Cloud SQL Connector path
            conn = get_connector().connect(
                self.db_path,
                "pg8000",
                user=self.username,
                password=self.password,
                db=self.db_name,
                enable_iam_auth=self.use_adc,
            )
            return conn

        def get_engine_config():
            """Returns (db_url, engine_args)"""
            args = {
                "connect_args": {},
            }
            url = ""

            if self.use_cloud_sql:
                args["creator"] = get_conn
                args["connect_args"]["command_timeout"] = 60
                url = "postgresql+pg8000://"
            else:
                # Standard local connection via URL
                args["connect_args"]["timeout"] = 60
                # Check for local UNIX socket
                socket_path = "/var/run/postgresql/.s.PGSQL.5432"
                if self.db_path == "localhost" and os.path.exists(socket_path):
                    args["connect_args"]["unix_sock"] = socket_path
                    # Use a slash-only URL so SQLAlchemy doesn't force a TCP host
                    url = f"postgresql+pg8000://{self.username}:{self.password}@/{self.db_name}"
                else:
                    url = f"postgresql+pg8000://{self.username}:{self.password}@{self.db_path}/{self.db_name}"

            if "is_tmp_db" in db_config:
                args["poolclass"] = NullPool
            else:
                args["pool_size"] = 50
                args["pool_recycle"] = 300

            return url, args

        db_url, engine_args = get_engine_config()
        self.engine = sqlalchemy.create_engine(db_url, **engine_args)

    def close_connections(self):
        try:
            self.engine.dispose()
        except Exception:
            logging.warning(
                f"Failed to close connections. This may result in idle unused connections."
            )

    #####################################################
    #####################################################
    # Database Specific Execution Logic and Handling
    #####################################################
    #####################################################

    def batch_execute(self, commands: list[str]):
        _, _, error = self.execute(";\n".join(commands))
        if error:
            raise RuntimeError(f"{error}")

    def execute(
        self,
        query: str,
        eval_query: Optional[str] = None,
        use_cache=False,
        rollback=False,
    ) -> Tuple[Any, Any, Any]:
        if query.strip() == "":
            return None, None, None
        if rollback:
            error = validate_rollback_queries(
                query, eval_query, dialect="postgres"
            )
            if error:
                return [], [], error
        if not use_cache or not self.cache_client or eval_query:
            return self._execute(query, eval_query, rollback)
        return with_cache_execute(
            query,
            self._cache_scope(),
            self._execute,
            self.cache_client,
            rollback=rollback,
            dialect="postgres",
        )

    def _execute(
        self, query: str, eval_query: Optional[str] = None, rollback=False
    ) -> Tuple[Any, Any, Any]:
        if rollback:
            error = validate_rollback_queries(
                query, eval_query, dialect="postgres"
            )
            if error:
                return [], [], error

        def _run_execute(query: str, eval_query: Optional[str] = None, rollback=False):
            result: List = []
            eval_result: List = []
            error = None
            try:
                with self.engine.connect() as connection:
                    with connection.begin() as transaction:
                        resultset = connection.execute(text(query))
                        if resultset.returns_rows:
                            rows = resultset.fetchall()
                            result.extend(rows_to_dicts(resultset.keys(), rows))

                        if eval_query:
                            eval_resultset = connection.execute(
                                text(eval_query))
                            if eval_resultset.returns_rows:
                                eval_rows = eval_resultset.fetchall()
                                eval_result.extend(rows_to_dicts(
                                    eval_resultset.keys(), eval_rows))

                        if rollback:
                            transaction.rollback()
            except Exception as e:
                error = str(e)
                if "57P03" in error:
                    raise ResourceExhaustedError("DB Exhausted") from e
            return result, eval_result, error

        try:
            return rate_limit(
                (query, eval_query, rollback),
                _run_execute,
                self.execs_per_minute,
                self.semaphore,
                self.max_attempts,
            )
        except ResourceExhaustedError as e:
            logging.error(
                "Resource Exhausted on Postgres DB. Giving up execution. Try reducing execs_per_minute."
            )
            return None, None, None

    def get_metadata(self) -> dict:
        db_metadata = {}

        try:
            with self.engine.connect() as connection:
                metadata = MetaData()
                metadata.reflect(bind=connection, schema="public")
                for table in metadata.tables.values():
                    columns = []
                    for column in table.columns:
                        columns.append(
                            {"name": column.name, "type": str(column.type)})
                    db_metadata[table.name] = columns
        except Exception as e:
            logging.warning(f"Failed to reflect database metadata: {e}")

        return db_metadata

    #####################################################
    #####################################################
    # Setup / Teardown of temporary databases
    #####################################################
    #####################################################

    def generate_ddl(
        self,
        schema: DatabaseSchema,
    ) -> list[str]:
        create_statements = []
        for table in schema.tables:
            columns = ", ".join(
                [f"{column.name} {column.type}" for column in table.columns]
            )
            create_statements.append(
                f"CREATE TABLE public.{table.name} ({columns});")
        return create_statements

    def create_tmp_database(self, database_name: str):
        _, error = self._execute_auto_commit(
            f"CREATE DATABASE {database_name};")
        if error:
            raise RuntimeError(f"Could not create database: {error}")
        self.tmp_dbs.append(database_name)

    def drop_tmp_database(self, database_name: str):
        if database_name in self.tmp_dbs:
            self.tmp_dbs.remove(database_name)
        _, error = self._execute_auto_commit(f"DROP DATABASE {database_name};")
        if error:
            logging.error(f"Could not delete database: {error}")

    def ensure_database_exists(self, database_name: str) -> None:

        connector = Connector()
        try:
            def get_conn():
                return connector.connect(self.db_path, "pg8000", user=self.username, password=self.password, db="postgres")
            engine = sqlalchemy.create_engine("postgresql+pg8000://", creator=get_conn, isolation_level="AUTOCOMMIT")
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"CREATE DATABASE {database_name};"))
                except sqlalchemy.exc.ProgrammingError as e:
                    if 'already exists' not in str(e):
                        raise RuntimeError(f"Failed to create Postgres DB {database_name}: {e}") from e
                except Exception as e:
                    raise RuntimeError(f"Failed to connect and create Postgres DB {database_name}: {e}") from e
        finally:
            connector.close()

    def drop_all_tables(self):
        _, _, error = self.execute(DROP_ALL_TABLES_QUERY)
        if error:
            raise RuntimeError(error)

    def insert_data(self, data: dict[str, List[str]], setup: Optional[List[str]] = None) -> None:
        if not data:
            return

        try:
            with self.engine.begin() as connection:
                for table_name in data:
                    rows = data[table_name]
                    if not rows:
                        continue

                    num_cols = len(rows[0])
                    param_placeholders = ", ".join([f":v{i}" for i in range(num_cols)])
                    stmt = text(f"INSERT INTO public.\"{table_name}\" VALUES ({param_placeholders})")

                    params = []
                    for row in rows:
                        p = {}
                        for i, val in enumerate(row):
                            p[f"v{i}"] = self._clean_insert_value(val)
                        params.append(p)

                    connection.execute(stmt, params)
        except Exception as error:
            raise RuntimeError(f"Could not insert data into database: {error}")

    def _format_boolean_value(self, val: str) -> Any:
        return val
    ######################################################
    #####################################################
    # Database User Management
    #####################################################
    #####################################################

    def create_tmp_users(self, dql_user: str, dml_user: str, tmp_password: str):
        _, _, error = self.execute(
            CREATE_USER_QUERY.format(
                DQL_USERNAME=dql_user,
                DML_USERNAME=dml_user,
                PASSWORD=tmp_password,
            )
        )
        if error:
            raise RuntimeError(f"Could not setup users. {error}")

    def delete_tmp_user(self, username: str):
        if username in self.tmp_users:
            self.tmp_users.remove(username)
        _, _, error = self.execute(DELETE_USER_QUERY.format(USERNAME=username))
        if error:
            logging.error(f"Could not delete tmp user due to {error}")

    #####################################################
    #####################################################
    # Internal helpers
    #####################################################
    #####################################################

    def _execute_auto_commit(self, query: str):
        error = None
        try:
            with self.engine.connect() as connection:
                connection.execution_options(isolation_level="AUTOCOMMIT").execute(
                    text(query)
                )
        except Exception as e:
            error = str(e)
        return error is None, error
