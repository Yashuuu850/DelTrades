"""Commit-driven option candidate subscription updates; no database poller."""

import asyncio
import logging

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models import TradeRecord
from app.services.market_stream import market_stream

log = logging.getLogger(__name__)
_installed = False


def install_trade_quote_lifecycle_hooks() -> None:
    """Schedule symbol updates after committed TradeRecord changes.

    The hook only observes local platform state and labels symbols as candidates.
    It never queries exchange positions or blocks a database commit on WebSocket IO.
    """
    global _installed
    if _installed:
        return

    @event.listens_for(Session, "after_flush")
    def capture_trade_updates(session: Session, _flush_context):
        updates = session.info.setdefault("option_candidate_updates", {})
        changed = set(session.new) | set(session.dirty) | set(session.deleted)
        for row in changed:
            if not isinstance(row, TradeRecord):
                continue
            if row not in session.new and row not in session.deleted and not session.is_modified(row, include_collections=False):
                continue
            if row in session.deleted:
                updates[row.id] = (None, None, None)
            elif row.id is not None:
                updates[row.id] = (row.state, row.call_symbol, row.put_symbol)

    @event.listens_for(Session, "after_commit")
    def schedule_committed_updates(session: Session):
        updates = session.info.pop("option_candidate_updates", {})
        for trade_id, (state, call_symbol, put_symbol) in updates.items():
            if trade_id is not None:
                market_stream.schedule_trade_candidate(trade_id, state, call_symbol, put_symbol)

    @event.listens_for(Session, "after_rollback")
    def discard_rolled_back_updates(session: Session):
        session.info.pop("option_candidate_updates", None)

    _installed = True
