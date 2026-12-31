from datetime import datetime
from decimal import Decimal
from typing import Any, List, Literal, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from app.models import PaymentProvider, PaymentStatus, QueueStatus

ALLOWED_SESSION_DURATIONS = Literal[30, 45, 60, 90, 120]


class CreateQueueRequest(BaseModel):
    phone: Optional[str] = None
    shoe_sizes: List[str]
    duration_minutes: int = 60
    comment: Optional[str] = None


class CancelTicketRequest(BaseModel):
    reason: str = Field(..., min_length=3, description="Причина скасування є обов'язковою")


class ExtendSessionRequest(BaseModel):
    minutes: int = 15


class InventoryItemCreate(BaseModel):
    size: str = Field(..., max_length=64)
    category: str = Field("figure", max_length=32)
    total_stock: int = Field(..., ge=0)
    maintenance_count: int = Field(0, ge=0)
    expand_range: bool = Field(False, validation_alias=AliasChoices("expand_range", "expandRange"))


class InventoryItemUpdate(BaseModel):
    total_stock: Optional[int] = None
    maintenance_count: Optional[int] = None


class InventoryUpdatePayload(BaseModel):
    size: str
    total_stock: Optional[int] = None
    maintenance_count: Optional[int] = None


class IssueStatusRequest(BaseModel):
    issue_status: Optional[str] = Field(None, description="Статус проблеми: warning, danger або null")
    issue_note: Optional[str] = Field(None, description="Необов'язкова примітка до проблеми")


class LoginRequest(BaseModel):
    username: str
    password: str
    role: Optional[str] = None


class MassExtendRequest(BaseModel):
    username: str
    password: str
    minutes: int = 10


class QueueItemResponse(BaseModel):
    id: int
    ticket_number: int
    tracking_token: str
    phone: Optional[str] = None
    people_count: int
    shoe_sizes: List[str]
    comment: Optional[str] = None
    status: QueueStatus

    issue_status: Optional[str] = None
    issue_note: Optional[str] = None

    called_at: Optional[datetime] = None
    duration_minutes: int
    overtime_stopped_at: Optional[datetime] = None
    session_start: Optional[datetime] = None
    session_end: Optional[datetime] = None
    reminder_sent: bool = False

    @field_validator("shoe_sizes", mode="before")
    @classmethod
    def coerce_shoe_sizes(cls, v: Any) -> List[str]:
        return [str(item) for item in v] if isinstance(v, list) else v

    model_config = ConfigDict(from_attributes=True)


class SqlQueryRequest(BaseModel):
    sql: str
    read_only: bool = False


class UserStatusResponse(BaseModel):
    ticket_number: int
    status: QueueStatus
    people_count: int
    shoe_sizes: List[str]
    position_in_queue: int
    estimated_wait_minutes: int

    @field_validator("shoe_sizes", mode="before")
    @classmethod
    def coerce_shoe_sizes(cls, v: Any) -> List[str]:
        return [str(item) for item in v] if isinstance(v, list) else v


class UpdateTicketRequest(BaseModel):
    duration_minutes: int | None = None
    shoe_sizes: List[str] | None = None
    comment: Optional[str] = None
    issue_status: Optional[str] = None
    issue_note: Optional[str] = None


class CheckoutCreateRequest(BaseModel):
    ticket_id: int = Field(..., gt=0)
    provider: PaymentProvider = PaymentProvider.MONOBANK
    return_url: str = Field(..., min_length=1, max_length=2048)
    cancel_url: str = Field(..., min_length=1, max_length=2048)
    description: str | None = Field(default=None, max_length=255)


class CheckoutCreateResponse(BaseModel):
    payment_id: int
    ticket_id: int
    provider: PaymentProvider
    status: PaymentStatus
    checkout_url: str | None = None


class PosPaymentCreateRequest(BaseModel):
    ticket_id: int = Field(..., gt=0)
    method: PaymentProvider = PaymentProvider.CASH
    external_transaction_id: str | None = Field(default=None, max_length=255)


class PaymentRefundRequest(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0, decimal_places=2)
    reason: str | None = Field(default=None, max_length=255)


class PaymentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    ticket_id: int
    provider: PaymentProvider
    status: PaymentStatus
    amount: Decimal
    currency: str
    external_transaction_id: str | None = None
    checkout_url: str | None = None
    created_at: datetime
    paid_at: datetime | None = None


class PublicReserveRequest(BaseModel):
    phone: str = Field(..., min_length=9)
    shoe_sizes: List[str] = Field(..., min_length=1)
    duration_minutes: ALLOWED_SESSION_DURATIONS = 60
    comment: Optional[str] = None
    return_url: str
    cancel_url: str
    idempotency_key: Optional[str] = Field(default=None, max_length=128)


class PublicReserveResponse(BaseModel):
    ticket_id: int
    ticket_number: int
    tracking_token: str
    payment_id: int
    checkout_url: str | None


class WebhookAckResponse(BaseModel):
    status: str = "ok"
    payment_id: int
    payment_status: PaymentStatus
