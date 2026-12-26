from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class StrategyConfig(Base):
    __tablename__ = "strategy_config"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    timeframe: Mapped[str] = mapped_column(String(8), default="5m")
    max_combined_premium: Mapped[float] = mapped_column(Float, default=3.0)
    quantity: Mapped[int] = mapped_column(Integer, default=100)
    max_daily_loss: Mapped[float] = mapped_column(Float, default=25.0)
    max_trades_per_day: Mapped[int] = mapped_column(Integer, default=2)
    max_holding_minutes: Mapped[int] = mapped_column(Integer, default=240)
    entry_condition: Mapped[str] = mapped_column(String(32), default="manual_signal")
    exit_condition: Mapped[str] = mapped_column(String(32), default="target_or_stop")
    exit_z_score_threshold: Mapped[float] = mapped_column(Float, default=2.0)
    exit_volatility_ratio_threshold: Mapped[float] = mapped_column(Float, default=1.5)
    exit_momentum_reversal_min_return: Mapped[float] = mapped_column(Float, default=0.001)
    exit_confirmation_observations: Mapped[int] = mapped_column(Integer, default=2)
    exit_strategy_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    stop_loss_percent: Mapped[float] = mapped_column(Float, default=30.0)
    profit_target_percent: Mapped[float] = mapped_column(Float, default=30.0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)


class TradeRecord(Base):
    __tablename__ = "trade_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    state: Mapped[str] = mapped_column(String(32), default="created")
    call_symbol: Mapped[str] = mapped_column(String(64))
    put_symbol: Mapped[str] = mapped_column(String(64))
    strike: Mapped[float] = mapped_column(Float)
    expiry: Mapped[str] = mapped_column(String(16))
    quantity: Mapped[int] = mapped_column(Integer)
    entry_premium: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Per-leg fill facts are nullable for legacy records where Delta fill detail
    # was not persisted. Quantities are independent because leg fills can differ.
    call_entry_average_fill_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    put_entry_average_fill_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    call_filled_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    put_filled_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    call_entry_reconciled_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    put_entry_reconciled_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    call_entry_filled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    put_entry_filled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    call_entry_commission: Mapped[float | None] = mapped_column(Float, nullable=True)
    put_entry_commission: Mapped[float | None] = mapped_column(Float, nullable=True)
    call_entry_fee_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    put_entry_fee_total: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_premium: Mapped[float | None] = mapped_column(Float, nullable=True)
    realised_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    paper_exit_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    paper_exit_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    paper_exit_log: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    paper_signal_log: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    paper_realised_gross_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    paper_realised_net_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_strategy: Mapped[str | None] = mapped_column(String(32), nullable=True)
    exit_strategy_settings: Mapped[str | None] = mapped_column(Text, nullable=True)
    order_ids: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
