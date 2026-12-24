from contextlib import contextmanager
from queue import Empty, Queue
from copy import deepcopy
import os
from databases import DB, get_database
from util.config import (
    load_confined_db_setup,
    load_db_data_from_csvs,
    load_setup_scripts,
)
from util.context import (
    confined_session_dir_var,
    is_server_session_confinement_enabled,
)
from util.safepath import SessionConfinementContextError
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Optional
import logging


@contextmanager
def managed_core_db(core_db: DB):
    """Runs both optional cleanup hooks without masking a batch failure."""
    completed = False
    try:
        yield
        completed = True
    finally:
        first_error = None
        for name in ("clean_tmp_creations", "close_connections"):
            try:
                hook = getattr(core_db, name, None)
                if hook is not None:
                    hook()
            except Exception as exc:
                logging.warning("Database cleanup failed in %s", name)
                if first_error is None:
                    first_error = exc
        if completed and first_error is not None:
            raise first_error


def close_db_queue(db_queue: Optional[Queue[DB]], *, raise_on_error: bool = False) -> None:
    """Closes each queued connector once, optionally raising the first failure."""
    if db_queue is None:
        return
    # DQL and DML can enqueue the same connector more than once.
    seen = set()
    first_error = None
    while True:
        try:
            db = db_queue.get(block=False)
        except Empty:
            break
        except Exception as exc:
            logging.warning("Failed to drain the database queue")
            if first_error is None:
                first_error = exc
            break
        if id(db) in seen:
            continue
        seen.add(id(db))
        try:
            db.close_connections()
        except Exception as exc:
            logging.warning("Failed to close a queued database connection")
            if first_error is None:
                first_error = exc
    if raise_on_error and first_error is not None:
        raise first_error


def build_db_queue(
    core_db: DB, db_name, db_config, setup_config, query_type: str,
    num_dbs: int
):
    logging.info(
        f"Building DB queue (query_type='{query_type}') with {num_dbs} "
        f"pools for {db_name}..."
    )
    if query_type == "dql":
        return _prepare_db_queue_for_dql(
            core_db, db_name, db_config, setup_config, num_dbs
        )
    elif query_type == "dml":
        return _prepare_db_queue_for_dml(
            core_db, db_name, db_config, setup_config, num_dbs
        )
    elif query_type == "ddl":
        return _prepare_db_queue_for_ddl(
            core_db, db_name, db_config, setup_config, num_dbs
        )

    logging.info(
        f"Finished building DB queue for query_type '{query_type}' on "
        f"{db_name}"
    )
    return Queue[DB]()


def _prepare_db_queue_for_dql(
    core_db: DB, db_name, db_config, setup_config, num_dbs
):

    """For DQL, use the same single DB with a user that has only DQL access."""
    db_queue = Queue[DB]()
    dql_db_config = deepcopy(db_config)
    if setup_config:
        setup_scripts, data = _get_setup_values(
            setup_config, db_name, db_config.get("db_type"),
            db_config.get("dialect")
        )
        core_db.set_setup_instructions(setup_scripts, data)
        core_db.resetup_database(False, True)
        dql_db_config["user_name"] = core_db.get_dql_user()
        dql_db_config["password"] = core_db.get_tmp_user_password()
    singular_db = get_database(dql_db_config, db_name)
    for _ in range(num_dbs):
        db_queue.put(singular_db)
    return db_queue


def _prepare_db_queue_for_dml(
    core_db: DB, db_name, db_config, setup_config, num_dbs
):
    """For DML, use the same single DB with a user that has only DQL/DML
    access.
    """
    db_queue = Queue[DB]()
    dml_db_config = deepcopy(db_config)
    if setup_config:
        setup_scripts, data = _get_setup_values(
            setup_config, db_name, db_config.get("db_type"),
            db_config.get("dialect")
        )

        core_db.set_setup_instructions(setup_scripts, data)
        core_db.resetup_database(False, True)
        dml_db_config["user_name"] = core_db.get_dml_user()
        dml_db_config["password"] = core_db.get_tmp_user_password()
    singular_db = get_database(dml_db_config, db_name)
    for _ in range(num_dbs):
        db_queue.put(singular_db)
    return db_queue


def _prepare_db_queue_for_ddl(
    core_db: DB, db_name, db_config, setup_config, num_dbs
):
    """For DDL, use the same single DB with a user that has only DDL access."""
    if setup_config:
        setup_scripts, _ = _get_setup_values(
            setup_config, db_name, db_config.get("db_type"),
            db_config.get("dialect")
        )
    core_db.set_setup_instructions(setup_scripts, None)
    core_db.resetup_database(False, False)
    db_queue = Queue[DB]()
    if not setup_config:
        raise ValueError("No Setup Config was provided for DDL")
    setup_scripts, _ = _get_setup_values(
        setup_config, db_name, db_config.get("db_type"),
        db_config.get("dialect")
    )
    tmp_dbs = core_db.create_tmp_databases(num_dbs)
    with ThreadPoolExecutor() as executor:
        create_ddl_tmp_db_p = partial(
            _create_ddl_tmp_db, db_config=db_config,
            setup_scripts=setup_scripts
        )

        results = executor.map(create_ddl_tmp_db_p, tmp_dbs)
        for tmp_db in results:
            db_queue.put(tmp_db)
    return db_queue


def _create_ddl_tmp_db(tmp_db, db_config, setup_scripts):
    tmp_ddl_db_config = deepcopy(db_config)
    tmp_ddl_db_config["is_tmp_db"] = True
    tmp_db = get_database(tmp_ddl_db_config, tmp_db)
    tmp_db.set_setup_instructions(setup_scripts, None)
    return tmp_db


def _get_setup_values(
    setup_config, db_name: str, db_type: str,
    dialect: Optional[str] = None
):
    session_dir = confined_session_dir_var.get()
    if session_dir is not None or is_server_session_confinement_enabled():
        if not isinstance(session_dir, str) or not session_dir.strip():
            raise SessionConfinementContextError(
                "Database setup requires a bound session directory in server mode."
            )
        return load_confined_db_setup(
            session_dir, setup_config["setup_directory"], db_name, db_type, dialect
        )
    current_directory = os.getcwd()
    setup_dir = os.path.join(
        current_directory, setup_config["setup_directory"], db_name
    )

    # 1. Try dialect path if dialect is provided and exists
    if dialect:
        dialect_path = os.path.join(setup_dir, dialect)
        if os.path.isdir(dialect_path):
            setup_scripts_dir = os.path.relpath(
                dialect_path, current_directory
            )
            try:
                setup_scripts = load_setup_scripts(setup_scripts_dir)
                data = load_db_data_from_csvs(
                    setup_config["setup_directory"] + "/" + db_name + "/data"
                )
                return setup_scripts, data
            except Exception:
                pass

    # 2. Try db_type path as fallback
    try:
        scripts_path = (
            setup_config["setup_directory"] + "/" + db_name + "/" + db_type
        )
        data_path = setup_config["setup_directory"] + "/" + db_name + "/data"

        logging.info(f"Loading DB setup files from location: {scripts_path}")
        setup_scripts = load_setup_scripts(scripts_path)

        logging.info(f"Loading data populate files from location: {data_path}")
        data = load_db_data_from_csvs(data_path)

        return setup_scripts, data
    except Exception as e:
        raise FileNotFoundError(
            f"Could not find setup files for database {db_name} on "
            f"{db_type}/{dialect} due to: {e}"
        )
