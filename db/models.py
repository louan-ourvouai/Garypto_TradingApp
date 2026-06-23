"""
Database models — SQLite via SQLAlchemy.
Two tables: Trade (every opened/closed trade) and PnLSnapshot (periodic P&L curve data).
"""

from sqlalchemy import create_engine, Column, Integer, Float, String, DateTime
from sqlalchemy.orm import DeclarativeBase, Session
from datetime import datetime, timezone


class Base(DeclarativeBase):
    pass


class Trade(Base):
    __tablename__ = "trades"

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String, nullable=False)
    side = Column(String, nullable=False)          # "BUY"
    entry_price = Column(Float, nullable=False)
    exit_price = Column(Float, nullable=True)
    quantity = Column(Float, nullable=False)
    entry_time = Column(DateTime, nullable=False)
    exit_time = Column(DateTime, nullable=True)
    pnl_usdt = Column(Float, nullable=True)
    pnl_pct = Column(Float, nullable=True)
    # STOP_LOSS | TAKE_PROFIT | TIME_STOP | MANUAL | KILL_SWITCH
    exit_reason = Column(String, nullable=True)
    mode = Column(String, nullable=False)          # "paper" | "live"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "symbol": self.symbol,
            "side": self.side,
            "entry_price": self.entry_price,
            "exit_price": self.exit_price,
            "quantity": self.quantity,
            "entry_time": self.entry_time.isoformat() if self.entry_time else None,
            "exit_time": self.exit_time.isoformat() if self.exit_time else None,
            "pnl_usdt": round(self.pnl_usdt, 4) if self.pnl_usdt is not None else None,
            "pnl_pct": round(self.pnl_pct, 4) if self.pnl_pct is not None else None,
            "exit_reason": self.exit_reason,
            "mode": self.mode,
        }


class PnLSnapshot(Base):
    __tablename__ = "pnl_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    capital = Column(Float, nullable=False)
    total_pnl = Column(Float, nullable=False)
    total_pnl_pct = Column(Float, nullable=False)
    realized_pnl = Column(Float, nullable=True, default=0.0)
    open_positions = Column(Integer, nullable=False, default=0)
    mode = Column(String, nullable=False)

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "capital": round(self.capital, 2),
            "total_pnl": round(self.total_pnl, 4),
            "total_pnl_pct": round(self.total_pnl_pct, 4),
            "realized_pnl": round(self.realized_pnl, 4) if self.realized_pnl is not None else 0.0,
            "open_positions": self.open_positions,
            "mode": self.mode,
        }


_engine = None


def init_db(db_path: str = "data/garypto.db"):
    global _engine
    _engine = create_engine(f"sqlite:///{db_path}", echo=False)
    Base.metadata.create_all(_engine)
    # Migrate existing DB: add realized_pnl column if absent
    with _engine.connect() as conn:
        try:
            conn.execute(
                __import__("sqlalchemy").text(
                    "ALTER TABLE pnl_snapshots ADD COLUMN realized_pnl REAL DEFAULT 0.0"
                )
            )
            conn.commit()
        except Exception:
            pass  # column already exists
    return _engine


def get_session() -> Session:
    if _engine is None:
        init_db()
    return Session(_engine)
