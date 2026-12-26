"""Versioned SQLite schema upgrades with an online pre-upgrade backup."""

from __future__ import annotations

import sqlite3
import json
import math
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.engine import Engine


LATEST_VERSION = 6


def _table_exists(connection, name: str) -> bool:
    return connection.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).first() is not None


def _columns(connection, table: str) -> set[str]:
    return {row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")}


def _add_columns(connection, table: str, additions: dict[str, str]) -> None:
    present = _columns(connection, table)
    for name, sql_type in additions.items():
        if name not in present:
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")


def _actual_fill_value(order_log, side: str, symbol: str, field: str):
    if not isinstance(order_log, list):
        return None
    for item in order_log:
        if not isinstance(item, dict) or item.get("recovery"):
            continue
        client_id = str(item.get("client_order_id") or "")
        if not client_id.startswith(f"{side}-") or item.get("symbol") != symbol:
            continue
        value = item.get(field)
        if field == "filled_size":
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                return None
            return parsed if parsed >= 0 else None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(parsed):
            return None
        if field == "average_fill_price" and parsed <= 0:
            return None
        return parsed
    return None


def _repair_legacy_entry_fills(connection) -> None:
    """Recover only explicit per-leg values found in stored entry order logs."""
    rows = connection.exec_driver_sql(
        "SELECT id, call_symbol, put_symbol, order_ids FROM trade_records"
    ).all()
    for row in rows:
        try:
            order_log = json.loads(row[3] or "[]")
        except (TypeError, ValueError):
            order_log = None
        call_qty = _actual_fill_value(order_log, "call", row[1], "filled_size")
        put_qty = _actual_fill_value(order_log, "put", row[2], "filled_size")
        call_price = _actual_fill_value(order_log, "call", row[1], "average_fill_price")
        put_price = _actual_fill_value(order_log, "put", row[2], "average_fill_price")
        call_commission = _actual_fill_value(order_log, "call", row[1], "paid_commission")
        put_commission = _actual_fill_value(order_log, "put", row[2], "paid_commission")
        connection.exec_driver_sql(
            "UPDATE trade_records SET call_filled_quantity=?, put_filled_quantity=?, "
            "call_entry_average_fill_price=?, put_entry_average_fill_price=?, "
            "call_entry_commission=?, put_entry_commission=?, "
            "call_entry_filled_at=NULL, put_entry_filled_at=NULL, "
            "call_entry_fee_total=NULL, put_entry_fee_total=NULL, "
            "call_entry_reconciled_quantity=NULL, put_entry_reconciled_quantity=NULL WHERE id=?",
            (call_qty, put_qty, call_price, put_price, call_commission, put_commission, row[0]),
        )


def _backup_database(engine: Engine) -> Path | None:
    database = engine.url.database
    if not database or database == ":memory:":
        return None
    source_path = Path(database).resolve()
    if not source_path.is_file():
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = source_path.with_name(
        f"{source_path.stem}.pre-migration-{stamp}-{uuid.uuid4().hex[:8]}{source_path.suffix or '.db'}"
    )
    # SQLite's online backup API includes committed WAL pages in its snapshot.
    with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(backup_path)) as backup:
        source.backup(backup)
        result = backup.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"SQLite backup integrity check failed: {result}")
    return backup_path


def run_migrations(engine: Engine) -> Path | None:
    """Apply pending migrations atomically; return backup path if one was made."""
    if engine.dialect.name != "sqlite":
        raise RuntimeError("The current explicit migrations support SQLite only")

    with engine.connect() as connection:
        if _table_exists(connection, "schema_migrations"):
            row = connection.exec_driver_sql("SELECT MAX(version) FROM schema_migrations").first()
            current = row[0] or 0
        else:
            current = 0
    if current > LATEST_VERSION:
        raise RuntimeError(f"Database version {current} is newer than supported version {LATEST_VERSION}")
    backup_path = _backup_database(engine) if current < LATEST_VERSION else None

    with engine.begin() as connection:
        # Force a real SQLite transaction before DDL. Some sqlite3 legacy
        # transaction modes otherwise autocommit ALTER TABLE statements.
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        connection.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        row = connection.exec_driver_sql("SELECT MAX(version) FROM schema_migrations").first()
        current = row[0] or 0
        if current > LATEST_VERSION:
            raise RuntimeError(f"Database version {current} is newer than supported version {LATEST_VERSION}")

        if current < 1:
            if _table_exists(connection, "trade_records"):
                _add_columns(connection, "trade_records", {
                    "call_entry_average_fill_price": "FLOAT NULL",
                    "put_entry_average_fill_price": "FLOAT NULL",
                    "call_filled_quantity": "INTEGER NULL",
                    "put_filled_quantity": "INTEGER NULL",
                    "call_entry_filled_at": "DATETIME NULL",
                    "put_entry_filled_at": "DATETIME NULL",
                    "call_entry_commission": "FLOAT NULL",
                    "put_entry_commission": "FLOAT NULL",
                    "call_entry_fee_total": "FLOAT NULL",
                    "put_entry_fee_total": "FLOAT NULL",
                })
                # The legacy shared quantity is only the matched pair size; it
                # cannot reconstruct each order's actual gross fill quantities.
            connection.exec_driver_sql(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (1, datetime.now(timezone.utc).isoformat()),
            )
            current = 1

        if current < 2:
            if _table_exists(connection, "trade_records"):
                _add_columns(connection, "trade_records", {
                    "call_entry_reconciled_quantity": "INTEGER NULL",
                    "put_entry_reconciled_quantity": "INTEGER NULL",
                })
                # Current leg exposure cannot be inferred from an old record.
                _repair_legacy_entry_fills(connection)
            connection.exec_driver_sql(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (2, datetime.now(timezone.utc).isoformat()),
            )
            current = 2

        if current < 3:
            if _table_exists(connection, "trade_records"):
                _add_columns(connection, "trade_records", {
                    "paper_exit_status": "VARCHAR(24) NULL",
                    "paper_exit_reason": "VARCHAR(64) NULL",
                    "paper_exit_log": "TEXT NOT NULL DEFAULT '[]'",
                })
            connection.exec_driver_sql(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (3, datetime.now(timezone.utc).isoformat()),
            )
            current = 3

        if current < 4:
            if _table_exists(connection, "strategy_config"):
                _add_columns(connection, "strategy_config", {
                    "exit_z_score_threshold": "FLOAT NOT NULL DEFAULT 2.0",
                    "exit_volatility_ratio_threshold": "FLOAT NOT NULL DEFAULT 1.5",
                    "exit_momentum_reversal_min_return": "FLOAT NOT NULL DEFAULT 0.001",
                    "exit_confirmation_observations": "INTEGER NOT NULL DEFAULT 2",
                })
            connection.exec_driver_sql(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (4, datetime.now(timezone.utc).isoformat()),
            )
            current = 4

        if current < 5:
            if _table_exists(connection, "strategy_config"):
                _add_columns(connection, "strategy_config", {
                    "exit_strategy_enabled": "BOOLEAN NOT NULL DEFAULT 0",
                })
            if _table_exists(connection, "trade_records"):
                _add_columns(connection, "trade_records", {
                    "exit_strategy": "VARCHAR(32) NULL",
                    "exit_strategy_settings": "TEXT NULL",
                })
            connection.exec_driver_sql(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (5, datetime.now(timezone.utc).isoformat()),
            )
            current = 5

        if current < 6:
            if _table_exists(connection, "trade_records"):
                _add_columns(connection, "trade_records", {
                    "paper_signal_log": "TEXT NOT NULL DEFAULT '[]'",
                    "paper_realised_gross_pnl": "FLOAT NULL",
                    "paper_realised_net_pnl": "FLOAT NULL",
                })
            connection.exec_driver_sql(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (6, datetime.now(timezone.utc).isoformat()),
            )
    return backup_path
