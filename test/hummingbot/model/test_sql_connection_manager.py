"""The bot can share its database with another program, such as Hummingbot API, and leaves the tables of that one alone."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import Column, ForeignKey, Integer, MetaData, Table, create_engine, event, inspect

from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType


def tables_of(owner):
    """Two tables of one program. The second one has a foreign key to the first one."""
    metadata = MetaData()
    Table(f"{owner}_orders", metadata, Column("id", Integer, primary_key=True))
    Table(
        f"{owner}_fills",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("order_id", Integer, ForeignKey(f"{owner}_orders.id", name=f"{owner}_fills_to_orders")),
    )
    return metadata


class TestForeignKeysInASharedDatabase(unittest.TestCase):
    def test_only_the_foreign_keys_of_the_bot_are_dropped(self):
        # A database in memory that says it can drop a foreign key, like PostgreSQL. SQLite cannot, so the statement is
        # written down and another one without an effect is executed.
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        tables_of("api").create_all(engine)
        engine.dialect.supports_alter = True
        altered = []

        @event.listens_for(engine, "before_cursor_execute", retval=True)
        def record(conn, cursor, statement, parameters, context, executemany):
            if statement.strip().upper().startswith("ALTER"):
                altered.append(" ".join(statement.split()))
                return "DELETE FROM bot_fills WHERE 1 = 0", ()
            return statement, parameters

        client_config_map = SimpleNamespace(db_mode=SimpleNamespace(get_url=lambda path: "not used"))
        bot = SimpleNamespace(metadata=tables_of("bot"))
        with (
            patch("hummingbot.model.sql_connection_manager.create_engine", return_value=engine),
            patch.object(SQLConnectionManager, "get_declarative_base", return_value=bot),
        ):
            SQLConnectionManager(
                client_config_map, SQLConnectionType.TRADE_FILLS, db_path="not used", called_from_migrator=True
            )

        self.assertEqual(["ALTER TABLE bot_fills DROP CONSTRAINT bot_fills_to_orders"], altered)
        # The database did show the bot both foreign keys.
        found = [name for name, keys in inspect(engine).get_sorted_table_and_fkc_names() if name and keys]
        self.assertEqual(["api_fills", "bot_fills"], sorted(found))


if __name__ == "__main__":
    unittest.main()
