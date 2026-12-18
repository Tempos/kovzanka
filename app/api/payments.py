# app/api/payments.py
import os
from decimal import Decimal
from urllib.parse import urlparse

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.api.auth import has_any_role
from app.db import get_db
from app.limiter import limiter
from app.models import PaymentProvider, PaymentStatus
from app.payments.payments import PaymentError, PaymentService, WebhookSignatureError

router = APIRouter(prefix="/api/payments", tags=["Payments"])

MAX_WEBHOOK_BYTES = int(os.getenv("PAYMENT_WEBHOOK_MAX_BYTES", str(256 * 1024)))
STAFF_ROLES = {"admin", "kasa1", "kasa2"}


def get_payment_service() -> PaymentService:
    """
    Override in main.py or tests to wire WebSocket broadcasts / Telegram bot notifications:
        def _on_state_change(event: str, payload: dict):
            # e.g., schedule ws_manager.broadcast(...) or bot notification
            ...
    """
    return PaymentService()


def _require_staff(
    admin_session: str | None = Cookie(None),
    kasa1_session: str | None = Cookie(None),
    kasa2_session: str | None = Cookie(None),
) -> None:
    if not has_any_role(STAFF_ROLES, admin_session, kasa1_session, kasa2_session):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Доступ заборонено")


def _allowed_redirect_hosts() -> set[str]:
    raw = os.getenv("MONOBANK_ALLOWED_REDIRECT_HOSTS", "")
    hosts = {h.strip().lower() for h in raw.split(",") if h.strip()}
    if not hosts:
        base_host = urlparse(os.getenv("APP_BASE_URL", "")).hostname
        if base_host:
            hosts.add(base_host.lower())
    return hosts


def _validate_redirect_url(value: str, field_name: str) -> str:
    parsed = urlparse(value.strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"{field_name} must be a valid HTTPS URL")
    host = (parsed.hostname or "").lower()
    allowed = _allowed_redirect_hosts()
    if allowed and host not in allowed:
        raise ValueError(f"{field_name} host is not allowed")
    return value.strip()


async def _read_bounded_body(request: Request, max_bytes: int = MAX_WEBHOOK_BYTES) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared = int(content_length)
        except ValueError:
            declared = None
        if declared is not None and declared > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Webhook payload too large",
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Webhook payload too large",
            )
        chunks.append(chunk)
    return b"".join(chunks)


class CheckoutRequest(BaseModel):
    ticket_id: int
    provider: PaymentProvider = PaymentProvider.LIQPAY
    return_url: str
    cancel_url: str
    description: str | None = None

    @field_validator("return_url")
    @classmethod
    def _check_return_url(cls, v: str) -> str:
        return _validate_redirect_url(v, "return_url")

    @field_validator("cancel_url")
    @classmethod
    def _check_cancel_url(cls, v: str) -> str:
        return _validate_redirect_url(v, "cancel_url")


class CheckoutResponse(BaseModel):
    payment_id: int
    ticket_id: int
    provider: PaymentProvider
    status: PaymentStatus
    checkout_url: str | None


class PosPayRequest(BaseModel):
    ticket_id: int
    method: PaymentProvider = PaymentProvider.CASH
    external_transaction_id: str | None = None


class RefundRequest(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0)
    reason: str | None = Field(default=None, max_length=255)


class PaymentSummaryResponse(BaseModel):
    payment_id: int
    ticket_id: int
    provider: PaymentProvider
    status: PaymentStatus
    amount: Decimal
    currency: str
    external_transaction_id: str | None


@router.post("/checkout", response_model=CheckoutResponse, status_code=status.HTTP_201_CREATED)
def create_checkout(
    payload: CheckoutRequest,
    db: Session = Depends(get_db),
    service: PaymentService = Depends(get_payment_service),
    _: None = Depends(_require_staff),
) -> CheckoutResponse:
    try:
        payment = service.create_checkout_for_ticket(
            db,
            ticket_id=payload.ticket_id,
            provider=payload.provider,
            return_url=payload.return_url,
            cancel_url=payload.cancel_url,
            description=payload.description,
        )
    except PaymentError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return CheckoutResponse(
        payment_id=payment.id,
        ticket_id=payment.ticket_id,
        provider=payment.provider,
        status=payment.status,
        checkout_url=payment.checkout_url,
    )


@router.post("/webhooks/{provider}", status_code=status.HTTP_200_OK)
@limiter.limit("60/minute")
async def payment_webhook(
    provider: PaymentProvider,
    request: Request,
    db: Session = Depends(get_db),
    service: PaymentService = Depends(get_payment_service),
) -> dict[str, str | int]:
    body = await _read_bounded_body(request)
    headers = dict(request.headers)
    try:
        payment = service.handle_webhook(db, provider=provider, headers=headers, body=body)
    except WebhookSignatureError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except PaymentError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return {"status": "ok", "payment_id": payment.id, "payment_status": payment.status.value}


@router.post("/pos", response_model=PaymentSummaryResponse, status_code=status.HTTP_201_CREATED)
def record_pos_payment(
    payload: PosPayRequest,
    db: Session = Depends(get_db),
    service: PaymentService = Depends(get_payment_service),
    _: None = Depends(_require_staff),
) -> PaymentSummaryResponse:
    try:
        payment = service.record_pos_payment(
            db,
            ticket_id=payload.ticket_id,
            method=payload.method,
            external_transaction_id=payload.external_transaction_id,
        )
    except PaymentError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return PaymentSummaryResponse(
        payment_id=payment.id,
        ticket_id=payment.ticket_id,
        provider=payment.provider,
        status=payment.status,
        amount=payment.amount,
        currency=payment.currency,
        external_transaction_id=payment.external_transaction_id,
    )


@router.post("/{payment_id}/refund", response_model=PaymentSummaryResponse)
def refund_payment(
    payment_id: int,
    payload: RefundRequest,
    db: Session = Depends(get_db),
    service: PaymentService = Depends(get_payment_service),
    _: None = Depends(_require_staff),
) -> PaymentSummaryResponse:
    try:
        payment = service.refund_payment(db, payment_id=payment_id, amount=payload.amount, reason=payload.reason)
    except PaymentError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return PaymentSummaryResponse(
        payment_id=payment.id,
        ticket_id=payment.ticket_id,
        provider=payment.provider,
        status=payment.status,
        amount=payment.amount,
        currency=payment.currency,
        external_transaction_id=payment.external_transaction_id,
    )
