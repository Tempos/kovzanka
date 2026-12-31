import enum
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

KYIV_TZ = ZoneInfo("Europe/Kyiv")


def _default_ticket_day() -> str:
    return datetime.now(timezone.utc).astimezone(KYIV_TZ).strftime("%Y-%m-%d")


class Base(DeclarativeBase):
    pass


class InventoryItem(Base):
    __tablename__ = "inventory_items"

    id = Column(Integer, primary_key=True, index=True)
    size = Column(String(64), nullable=False, index=True)
    category = Column(String(32), nullable=False, default="figure")
    total_stock = Column(Integer, nullable=False, default=0)
    maintenance_count = Column(Integer, nullable=False, default=0)


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(64), unique=True, index=True, nullable=False)
    password = Column(String(255), nullable=False)  # Зберігаємо тільки хеш!
    role = Column(String(32), default="kasa1")


class SkateInventory(Base):
    __tablename__ = "skate_inventory"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    size: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    total_stock: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    maintenance_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    def __init__(self, size: str, total_stock: int = 0, maintenance_count: int = 0, **kwargs):
        super().__init__(**kwargs)
        self.size = size
        self.total_stock = total_stock
        self.maintenance_count = maintenance_count


class DailyTicketCounter(Base):
    __tablename__ = "daily_ticket_counters"

    ticket_day: Mapped[str] = mapped_column(String(10), primary_key=True)
    last_ticket_number: Mapped[int] = mapped_column(Integer, nullable=False, default=100)


class QueueStatus(str, enum.Enum):
    WAITING = "ЧЕКАЄ"
    CALLING = "ВИКЛИКАЄТЬСЯ"
    SERVED = "ОБСЛУГОВУЄТЬСЯ"
    RETURNED = "ПОВЕРНЕНО"
    CANCELLED = "СКАСОВАНО"


class QueueItem(Base):
    __tablename__ = "queue"
    __table_args__ = (
        UniqueConstraint("ticket_day", "ticket_number", name="uq_queue_ticket_day_number"),
        Index("ix_queue_created_at_ticket_number", "created_at", "ticket_number"),
        Index("ix_queue_ticket_day_number", "ticket_day", "ticket_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    ticket_day: Mapped[str] = mapped_column(String(10), index=True, nullable=False, default=_default_ticket_day)
    ticket_number: Mapped[int] = mapped_column(Integer, index=True, nullable=False)
    tracking_token: Mapped[str] = mapped_column(String(64), unique=True, default=lambda: str(uuid.uuid4())[:8])
    phone: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    people_count: Mapped[int] = mapped_column(Integer)
    shoe_sizes: Mapped[list] = mapped_column(JSON)
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[QueueStatus] = mapped_column(Enum(QueueStatus), default=QueueStatus.WAITING, index=True)

    issue_status: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, default=None)
    issue_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default=None)

    # time
    called_at = Column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    returned_at = Column(DateTime, nullable=True)
    duration_minutes: Mapped[int] = mapped_column(Integer, default=60)
    overtime_stopped_at = Column(DateTime, nullable=True)
    session_start: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    session_end: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # telegram bot
    telegram_chat_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)


class PaymentProvider(str, enum.Enum):
    STRIPE = "stripe"
    LIQPAY = "liqpay"
    MONOBANK = "monobank"
    PORTMONE = "portmone"
    CASH = "cash"
    POS_TERMINAL = "pos_terminal"


class PaymentStatus(str, enum.Enum):
    PENDING = "pending"
    PAID = "paid"
    FAILED = "failed"
    REFUNDED = "refunded"
    PARTIALLY_REFUNDED = "partially_refunded"


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "external_transaction_id",
            name="uq_payments_provider_external_tx",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(
        ForeignKey("queue.id", ondelete="CASCADE"),
        index=True,
    )

    provider: Mapped[PaymentProvider] = mapped_column(
        Enum(PaymentProvider, name="payment_provider"),
        nullable=False,
    )
    status: Mapped[PaymentStatus] = mapped_column(
        Enum(PaymentStatus, name="payment_status"),
        default=PaymentStatus.PENDING,
        nullable=False,
        index=True,
    )

    # Populated when a gateway checkout session or payment is created/confirmed
    external_transaction_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    checkout_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    # Use Numeric rather than Float to avoid floating-point rounding on currency
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="UAH", nullable=False)

    # Audit payload from provider webhooks / callback handlers
    raw_webhook_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Optional relationship if you want `ticket.payments` and `payment.ticket`
    # ticket: Mapped["Ticket"] = relationship(back_populates="payments")
