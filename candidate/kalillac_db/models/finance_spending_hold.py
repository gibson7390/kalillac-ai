"""The operator's database-wide spending hold: append-only history (0031).

The latest row decides; no row means open. The application role may only
read it; the operator command inserts as the owner role.
"""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Integer
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class FinanceSpendingHold(Base):
    __tablename__ = "finance_spending_holds"

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    paused: Mapped[bool] = mapped_column(Boolean, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
