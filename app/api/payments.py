from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import PaymentProvider, PaymentStatus
from app.payments.payments import PaymentError, PaymentService, WebhookSignatureError

router = APIRouter(prefix="/api/payments", tags=["Payments"])


def get_payment_service() -> PaymentService:
    """
    Override in main.py or tests to wire WebSocket broadcasts / Telegram bot notifications:
        def _on_state_change(event: str, payload: dict):
            # e.g., schedule ws_manager.broadcast(...) or bot notification
            ...
    """
    return PaymentService()


class CheckoutRequest(BaseModel):
    ticket_id: int
    provider: PaymentProvider = PaymentProvider.LIQPAY
    return_url: str
    cancel_url: str
    description: str | None = None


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
async def payment_webhook(
    provider: PaymentProvider,
    request: Request,
    db: Session = Depends(get_db),
    service: PaymentService = Depends(get_payment_service),
) -> dict[str, str | int]:
    body = await request.body()
    headers = dict(request.headers)
    try:
        payment = service.handle_webhook(
            db,
            provider=provider,
            headers=headers,
            body=body,
        )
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
    # Add your staff/cashier auth dependency here, e.g. _staff = Depends(require_staff)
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
    # Add your staff/admin auth dependency here, e.g. _admin = Depends(require_admin)
) -> PaymentSummaryResponse:
    try:
        payment = service.refund_payment(
            db,
            payment_id=payment_id,
            amount=payload.amount,
            reason=payload.reason,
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
