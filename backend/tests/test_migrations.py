import sqlite3
import json
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from app.database import initialize_database
from app.migrations import LATEST_VERSION, run_migrations
from app.models import TradeRecord  # register metadata for create_all tests


LEGACY_SCHEMA = """CREATE TABLE trade_records (
    id INTEGER PRIMARY KEY, state VARCHAR(32), call_symbol VARCHAR(64),
    put_symbol VARCHAR(64), strike FLOAT, expiry VARCHAR(16), quantity INTEGER,
    entry_premium FLOAT, exit_premium FLOAT, realised_pnl FLOAT,
    order_ids TEXT, created_at DATETIME, closed_at DATETIME)"""


def database_connection(path):
    return sqlite3.connect(path)


def make_legacy_database(path, *, records=True, wal=False, unrelated=False):
    connection = database_connection(path)
    try:
        if wal:
            connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(LEGACY_SCHEMA)
        connection.execute("CREATE INDEX idx_trade_state ON trade_records(state)")
        if records:
            connection.execute(
                "INSERT INTO trade_records "
                "(id,state,call_symbol,put_symbol,strike,expiry,quantity,entry_premium,order_ids) "
                "VALUES (1,'open','C1','P1',1,'2030-01-01',3,NULL,'[]')"
            )
            connection.execute(
                "INSERT INTO trade_records "
                "(id,state,call_symbol,put_symbol,strike,expiry,quantity,entry_premium,order_ids) "
                "VALUES (2,'closed','C2','P2',2,'2030-01-01',NULL,NULL,'[]')"
            )
        if unrelated:
            connection.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY, value TEXT)")
            connection.execute("INSERT INTO unrelated VALUES (9,'preserve me')")
        connection.commit()
    finally:
        connection.close()


class MigrationTests(unittest.TestCase):
    def test_strategy_exit_settings_migrate_with_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "strategy.db"
            connection = database_connection(path)
            try:
                connection.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
                connection.execute("INSERT INTO schema_migrations VALUES (3, 'prior-phase')")
                connection.execute("CREATE TABLE strategy_config (id INTEGER PRIMARY KEY, exit_condition VARCHAR(32))")
                connection.execute("INSERT INTO strategy_config VALUES (1, 'target_or_stop')")
                connection.commit()
            finally:
                connection.close()
            engine = create_engine(f"sqlite:///{path}")
            try:
                run_migrations(engine)
                with engine.connect() as check:
                    settings = check.exec_driver_sql(
                        "SELECT exit_z_score_threshold, exit_volatility_ratio_threshold, "
                        "exit_momentum_reversal_min_return, exit_confirmation_observations "
                        "FROM strategy_config WHERE id=1"
                    ).one()
                    version = check.exec_driver_sql("SELECT MAX(version) FROM schema_migrations").scalar_one()
                self.assertEqual(settings, (2.0, 1.5, 0.001, 2))
                self.assertEqual(version, 6)
            finally:
                engine.dispose()

    def test_empty_database_and_repeated_application_startup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fresh.db"
            engine = create_engine(f"sqlite:///{path}")
            try:
                initialize_database(engine)
                initialize_database(engine)
                with engine.connect() as connection:
                    versions = connection.exec_driver_sql(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    ).scalars().all()
                    tables = {row[0] for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertEqual(versions, [1, 2, 3, 4, 5, 6])
                self.assertEqual(LATEST_VERSION, 6)
                self.assertIn("trade_records", tables)
                self.assertIn("strategy_config", tables)
            finally:
                engine.dispose()

    def test_multiple_legacy_records_null_fields_and_unrelated_schema_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            make_legacy_database(path, records=True, unrelated=True)
            engine = create_engine(f"sqlite:///{path}")
            try:
                backup = run_migrations(engine)
                self.assertIsNotNone(backup)
                with engine.connect() as connection:
                    rows = connection.exec_driver_sql(
                    "SELECT id,quantity,entry_premium,call_filled_quantity,put_filled_quantity," 
                        "call_entry_reconciled_quantity,put_entry_reconciled_quantity,call_entry_average_fill_price "
                        "FROM trade_records ORDER BY id"
                    ).all()
                    indexes = {row[0] for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='index'")}
                    unrelated = connection.exec_driver_sql("SELECT * FROM unrelated").one()
                self.assertEqual(rows[0], (1, 3, None, None, None, None, None, None))
                self.assertEqual(rows[1], (2, None, None, None, None, None, None, None))
                self.assertIn("idx_trade_state", indexes)
                self.assertEqual(unrelated, (9, "preserve me"))
            finally:
                engine.dispose()

    def test_repeated_migration_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repeat.db"
            make_legacy_database(path)
            engine = create_engine(f"sqlite:///{path}")
            try:
                first_backup = run_migrations(engine)
                second_backup = run_migrations(engine)
                self.assertTrue(first_backup.is_file())
                self.assertIsNone(second_backup)
                with engine.connect() as connection:
                    self.assertEqual(connection.exec_driver_sql(
                        "SELECT COUNT(*) FROM schema_migrations").scalar_one(), 6)
                    names = [row[1] for row in connection.exec_driver_sql(
                        "PRAGMA table_info(trade_records)")]
                self.assertEqual(names.count("call_entry_reconciled_quantity"), 1)
                self.assertIn("paper_exit_log", names)
                self.assertIn("paper_signal_log", names)
                self.assertIn("paper_realised_gross_pnl", names)
                self.assertIn("paper_realised_net_pnl", names)
            finally:
                engine.dispose()

    def test_legacy_unequal_fills_are_recovered_only_from_explicit_order_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fills.db"
            make_legacy_database(path, records=False)
            call_order = {"client_order_id": "call-123", "symbol": "C1",
                          "filled_size": 5, "average_fill_price": "12.5",
                          "created_at": "1725865012000000", "commission": "4.0"}
            put_order = {"client_order_id": "put-456", "symbol": "P1",
                         "filled_size": 3, "average_fill_price": "10.0",
                         "paid_commission": "0.2"}
            connection = database_connection(path)
            try:
                connection.execute(
                    "INSERT INTO trade_records "
                    "(id,state,call_symbol,put_symbol,strike,expiry,quantity,entry_premium,order_ids) "
                    "VALUES (11,'open','C1','P1',1,'2030-01-01',3,2.5,?)",
                    (json.dumps([call_order, put_order]),),
                )
                connection.commit()
            finally:
                connection.close()
            engine = create_engine(f"sqlite:///{path}")
            try:
                run_migrations(engine)
                with engine.connect() as check:
                    row = check.exec_driver_sql(
                        "SELECT call_filled_quantity,put_filled_quantity," 
                        "call_entry_average_fill_price,put_entry_average_fill_price," 
                        "call_entry_commission,put_entry_commission," 
                        "call_entry_filled_at,put_entry_filled_at,call_entry_reconciled_quantity,put_entry_reconciled_quantity "
                        "FROM trade_records WHERE id=11"
                    ).one()
                self.assertEqual(row, (5, 3, 12.5, 10.0, None, 0.2, None, None, None, None))
            finally:
                engine.dispose()

    def test_v1_quantity_backfill_is_replaced_by_explicit_order_fill_sizes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "v1.db"
            make_legacy_database(path, records=False)
            orders = [
                {"client_order_id": "call-old", "symbol": "C1", "filled_size": 5,
                 "average_fill_price": "12.5"},
                {"client_order_id": "put-old", "symbol": "P1", "filled_size": 3,
                 "average_fill_price": "10"},
            ]
            connection = database_connection(path)
            try:
                connection.execute(
                    "INSERT INTO trade_records "
                    "(id,state,call_symbol,put_symbol,strike,expiry,quantity,order_ids) "
                    "VALUES (12,'open','C1','P1',1,'2030-01-01',3,?)", (json.dumps(orders),)
                )
                for name, sql_type in (
                    ("call_entry_average_fill_price", "FLOAT NULL"),
                    ("put_entry_average_fill_price", "FLOAT NULL"),
                    ("call_filled_quantity", "INTEGER NOT NULL DEFAULT 0"),
                    ("put_filled_quantity", "INTEGER NOT NULL DEFAULT 0"),
                    ("call_entry_filled_at", "DATETIME NULL"),
                    ("put_entry_filled_at", "DATETIME NULL"),
                    ("call_entry_commission", "FLOAT NULL"),
                    ("put_entry_commission", "FLOAT NULL"),
                    ("call_entry_fee_total", "FLOAT NULL"),
                    ("put_entry_fee_total", "FLOAT NULL"),
                ):
                    connection.execute(f"ALTER TABLE trade_records ADD COLUMN {name} {sql_type}")
                connection.execute("UPDATE trade_records SET call_filled_quantity=3,put_filled_quantity=3")
                connection.execute("CREATE TABLE schema_migrations "
                                   "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
                connection.execute("INSERT INTO schema_migrations VALUES (1,'prior-phase')")
                connection.commit()
            finally:
                connection.close()
            engine = create_engine(f"sqlite:///{path}")
            try:
                run_migrations(engine)
                with engine.connect() as check:
                    row = check.exec_driver_sql(
                        "SELECT call_filled_quantity,put_filled_quantity," 
                        "call_entry_average_fill_price,put_entry_average_fill_price," 
                        "call_entry_reconciled_quantity,put_entry_reconciled_quantity FROM trade_records WHERE id=12"
                    ).one()
                self.assertEqual(row, (5, 3, 12.5, 10.0, None, None))
            finally:
                engine.dispose()

    def test_migration_failure_rolls_back_ddl_and_keeps_backup_restorable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "failure.db"
            make_legacy_database(path)
            connection = database_connection(path)
            try:
                connection.execute("CREATE TABLE schema_migrations "
                                   "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
                connection.execute("INSERT INTO schema_migrations VALUES (0,'test')")
                connection.execute("CREATE TRIGGER reject_migration BEFORE INSERT ON schema_migrations "
                                   "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END")
                connection.commit()
            finally:
                connection.close()
            engine = create_engine(f"sqlite:///{path}")
            try:
                with self.assertRaises(IntegrityError):
                    run_migrations(engine)
                with engine.connect() as check:
                    names = {row[1] for row in check.exec_driver_sql("PRAGMA table_info(trade_records)")}
                    version = check.exec_driver_sql("SELECT MAX(version) FROM schema_migrations").scalar_one()
                self.assertNotIn("call_entry_average_fill_price", names)
                self.assertEqual(version, 0)
            finally:
                engine.dispose()
            backups = list(Path(directory).glob("failure.pre-migration-*.db"))
            self.assertEqual(len(backups), 1)
            restored = Path(directory) / "restored.db"
            source = database_connection(backups[0])
            target = database_connection(restored)
            try:
                source.backup(target)
                self.assertEqual(target.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(target.execute("SELECT COUNT(*) FROM trade_records").fetchone()[0], 2)
                self.assertNotIn("call_entry_average_fill_price", {
                    row[1] for row in target.execute("PRAGMA table_info(trade_records)")
                })
            finally:
                source.close()
                target.close()

    def test_wal_database_backup_contains_committed_data(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "wal.db"
            make_legacy_database(path, wal=True)
            engine = create_engine(f"sqlite:///{path}")
            try:
                # A simultaneously open, idle application connection is safe.
                with engine.connect():
                    backup = run_migrations(engine)
                self.assertIsNotNone(backup)
                connection = database_connection(backup)
                try:
                    self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM trade_records").fetchone()[0], 2)
                finally:
                    connection.close()
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
