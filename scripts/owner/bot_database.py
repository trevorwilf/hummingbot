"""Opens the database of a bot for the owner's tools, only to read.

It is a SQLite file that is named as an argument, or the database of DATABASE_URL in the environment. That address has a
password in it, so it is no argument and is never printed. The bot's own SQLConnectionManager is not used, because it
creates and migrates tables.
"""

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from tool_output import ToolError  # the first one, because it lets Python find the code of the bot

# isort: split
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

# These three tables name each other, so SQLAlchemy needs all of them for a query on one.
import hummingbot.model.order  # noqa: F401
import hummingbot.model.order_status  # noqa: F401
import hummingbot.model.trade_fill  # noqa: F401


def add_argument(parser):
    parser.add_argument("--database", type=Path, metavar="FILE",
                        help="a SQLite file; without it the database of DATABASE_URL in the environment is read")


def _engine(file, seconds):
    if file is not None:
        if not file.is_file():
            raise ToolError("the file of the database does not exist")
        address = f"{file.resolve().as_uri()}?mode=ro"
        # A file that is locked is an error after 5 seconds, which is the default.
        return create_engine("sqlite://", creator=lambda: sqlite3.connect(address, uri=True), poolclass=NullPool)
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise ToolError("name a file with --database, or set DATABASE_URL in the environment")
    return create_engine(
        url.replace("postgresql+asyncpg://", "postgresql+psycopg2://"), poolclass=NullPool,
        connect_args={
            "connect_timeout": seconds,
            "options": f"-c default_transaction_read_only=on -c statement_timeout={seconds * 1000}"})


@contextmanager
def reading(file, seconds=60):
    """A connection that cannot write. Whatever goes wrong, only a fixed text is left of it. PostgreSQL may take that
    many seconds for the connection, and for each query with the time that it waits for a lock."""
    try:
        with _engine(file, seconds).connect() as connection:
            yield connection
    except (SQLAlchemyError, ImportError, sqlite3.Error):
        raise ToolError("the database cannot be read") from None
