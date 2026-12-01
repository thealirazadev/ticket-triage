"""Database engine and session factory built from DATABASE_URL.

SQLite is used in dev and needs ``check_same_thread=False`` (the worker thread
and request threadpool share one engine) and foreign-key enforcement turned on.
Bound parameters are hidden from error messages so ticket text never reaches a
log through an exception.
"""

import os

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker


def _ensure_sqlite_dir(url: str) -> None:
    """Create the parent directory for a file-backed SQLite database."""
    prefix = "sqlite:///"
    if url.startswith(prefix):
        path = url[len(prefix) :]
        if path and path != ":memory:":
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)


def make_engine(url: str) -> Engine:
    connect_args = {}
    if url.startswith("sqlite"):
        _ensure_sqlite_dir(url)
        connect_args["check_same_thread"] = False
    # hide_parameters keeps bound values out of DBAPI error messages. Without it
    # an IntegrityError or OperationalError raised while writing a ticket embeds
    # the subject, body, and sender in its text, and that text reaches the logs
    # through log.exception in the worker and the unhandled-error handler.
    engine = create_engine(url, connect_args=connect_args, future=True, hide_parameters=True)
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _enable_fk(dbapi_conn, _record):  # pragma: no cover - trivial pragma
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
