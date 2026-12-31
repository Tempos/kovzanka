# app/payments/payments.py
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Payment, PaymentProvider, PaymentStatus, QueueItem, QueueStatus

TERMINAL_PAYMENT_STATUSES = {PaymentStatus.REFUNDED}
REFUND_INTENT_KEY = "_refund_intent"
REFUNDED_TOTAL_KEY = "_refunded_total"


class PaymentError(Exception):
    """Domain error for invalid payment transitions or provider failures."""


class WebhookSignatureError(PaymentError):
    """Raised when an incoming provider webhook fails signature verification."""


@dataclass(frozen=True)
class CheckoutSessionResult:
    external_session_id: str
    checkout_url: str


@dataclass(frozen=True)
class WebhookEventResult:
    external_transaction_id: str
    status: PaymentStatus
    raw_payload: dict[str, Any]
    idempotency_key: str | None = None

    @property
    def raw_webhook_payload(self) -> dict[str, Any]:
        return self.raw_payload


class PaymentGateway(Protocol):
    provider: PaymentProvider

    def create_checkout(
        self,
        *,
        payment_id: int,
        ticket_id: int,
        amount: Decimal,
        currency: str,
        idempotency_key: str,
        return_url: str,
        cancel_url: str,
        description: str,
    ) -> CheckoutSessionResult:
        """Create a hosted checkout session or payment link."""
        ...

    def verify_and_parse_webhook(
        self,
        *,
        headers: dict[str, str],
        body: bytes,
    ) -> WebhookEventResult:
        """Verify authenticity and normalize provider callback into internal status."""
        ...

    def refund(
        self,
        *,
        external_transaction_id: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
    ) -> bool:
        """Issue a full or partial refund through the provider."""
        ...


class MockGateway:
    """
    HMAC-signed reference gateway useful for local development and tests.
    Sign webhook payloads with HMAC-SHA256 using PAYMENT_WEBHOOK_SECRET.
    """

    def __init__(
        self,
        webhook_secret: str,
        base_url: str = "http://localhost:8000",
        provider: PaymentProvider = PaymentProvider.MONOBANK,
    ) -> None:
        if not webhook_secret:
            raise PaymentError("PAYMENT_WEBHOOK_SECRET must be configured for MockGateway")
        self.provider = provider
        self._webhook_secret = webhook_secret.encode("utf-8")
        self._base_url = base_url.rstrip("/")

    def sign_payload(self, body: bytes) -> str:
        return hmac.new(self._webhook_secret, body, hashlib.sha256).hexdigest()

    def create_checkout(
        self,
        *,
        payment_id: int,
        ticket_id: int,
        amount: Decimal,
        currency: str,
        idempotency_key: str,
        return_url: str,
        cancel_url: str,
        description: str,
    ) -> CheckoutSessionResult:
        session_id = f"mock_sess_{payment_id}_{idempotency_key[-8:]}"
        checkout_url = (
            f"{self._base_url}/api/payments/mock-checkout"
            f"?payment_id={payment_id}&ticket_id={ticket_id}&session={session_id}"
        )
        return CheckoutSessionResult(
            external_session_id=session_id,
            checkout_url=checkout_url,
        )

    def verify_and_parse_webhook(
        self,
        *,
        headers: dict[str, str],
        body: bytes,
    ) -> WebhookEventResult:
        normalized_headers = {k.lower(): v for k, v in headers.items()}
        provided_sig = normalized_headers.get("x-signature", "")
        expected_sig = self.sign_payload(body)
        if not provided_sig or not hmac.compare_digest(provided_sig, expected_sig):
            raise WebhookSignatureError("Invalid webhook signature")

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PaymentError("Invalid JSON webhook payload") from exc

        tx_id = str(payload.get("external_transaction_id") or "").strip()
        if not tx_id:
            raise PaymentError("Missing external_transaction_id in webhook payload")

        raw_status = str(payload.get("status") or "").lower()
        status_map = {
            "paid": PaymentStatus.PAID,
            "success": PaymentStatus.PAID,
            "failed": PaymentStatus.FAILED,
            "error": PaymentStatus.FAILED,
            "refunded": PaymentStatus.REFUNDED,
        }
        status = status_map.get(raw_status)
        if status is None:
            raise PaymentError(f"Unsupported webhook status: {raw_status!r}")

        return WebhookEventResult(
            external_transaction_id=tx_id,
            status=status,
            raw_payload=payload,
            idempotency_key=payload.get("idempotency_key"),
        )

    def refund(
        self,
        *,
        external_transaction_id: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
    ) -> bool:
        return bool(external_transaction_id and amount > Decimal("0"))


def get_payment_gateway(provider: PaymentProvider) -> PaymentGateway:
    """Factory for resolving a configured gateway instance."""
    if provider == PaymentProvider.MONOBANK:
        if os.getenv("MONOBANK_TOKEN"):
            from app.payments.monobank import MonobankGateway

            return MonobankGateway()
    elif provider == PaymentProvider.LIQPAY:
        if os.getenv("LIQPAY_PUBLIC_KEY") and os.getenv("LIQPAY_PRIVATE_KEY"):
            from app.payments.liqpay import LiqPayGateway

            return LiqPayGateway()
    elif provider == PaymentProvider.PORTMONE:
        if os.getenv("PORTMONE_PAYEE_ID"):
            from app.payments.portmone import PortmoneGateway

            return PortmoneGateway()

    if os.getenv("ALLOW_MOCK_PAYMENT_GATEWAY", "").lower() in {"1", "true", "yes"}:
        if not (secret := os.getenv("PAYMENT_WEBHOOK_SECRET", "")):
            raise PaymentError("PAYMENT_WEBHOOK_SECRET is required when mock gateway is enabled")
        base_url = os.getenv("APP_BASE_URL", "http://localhost:8000")
        return MockGateway(webhook_secret=secret, base_url=base_url, provider=provider)

    raise PaymentError(f"Online checkout gateway not configured for provider: {provider.value}")


class PaymentService:
    """Coordinates checkout creation, webhook fulfillment, POS payments, and refunds."""

    def __init__(
        self,
        on_state_change: Callable[[str, dict[str, Any]], None] | None = None,
        amount_resolver: Callable[[QueueItem], Decimal] | None = None,
    ) -> None:
        self._on_state_change = on_state_change
        self._amount_resolver = amount_resolver

    def _emit(self, event_name: str, payload: dict[str, Any]) -> None:
        if self._on_state_change is not None:
            self._on_state_change(event_name, payload)

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None)

    def _resolve_amount(self, item: QueueItem) -> Decimal:
        if self._amount_resolver is not None:
            return self._amount_resolver(item)
        for attr in ("total_amount", "price", "amount"):
            val = getattr(item, attr, None)
            if val is not None:
                return Decimal(str(val))
        raise PaymentError("Unable to determine payment amount for queue item")

    @staticmethod
    def _get_payload_dict(payment: Payment) -> dict[str, Any]:
        raw = getattr(payment, "raw_webhook_payload", None)
        return dict(raw) if isinstance(raw, dict) else {}

    @classmethod
    def _get_refunded_total(cls, payment: Payment) -> Decimal:
        payload = cls._get_payload_dict(payment)
        raw_total = payload.get(REFUNDED_TOTAL_KEY)
        if raw_total is None:
            return Decimal("0")
        return Decimal(str(raw_total))

    def create_checkout_for_ticket(
        self,
        db: Session,
        *,
        ticket_id: int,
        provider: PaymentProvider,
        return_url: str,
        cancel_url: str,
        description: str | None = None,
        gateway: PaymentGateway | None = None,
    ) -> Payment:
        item = db.execute(select(QueueItem).where(QueueItem.id == ticket_id).with_for_update()).scalar_one_or_none()
        if item is None:
            raise PaymentError("Queue ticket not found")

        if item.status in (QueueStatus.CANCELLED, QueueStatus.RETURNED):
            raise PaymentError(f"Cannot pay for a ticket in status {item.status.value}")

        existing_payments = (
            db.execute(select(Payment).where(Payment.ticket_id == item.id).with_for_update()).scalars().all()
        )
        if any(p.status == PaymentStatus.PAID for p in existing_payments):
            raise PaymentError("Ticket is already paid")

        existing_pending = next(
            (p for p in existing_payments if p.status == PaymentStatus.PENDING and p.provider == provider),
            None,
        )
        if existing_pending is not None and existing_pending.checkout_url:
            return existing_pending

        attempt_no = len(existing_payments) + 1
        idempotency_key = f"queue:{item.id}:provider:{provider.value}:attempt:{attempt_no}"

        amount = self._resolve_amount(item)
        currency = getattr(item, "currency", None) or "UAH"

        payment = Payment(
            ticket_id=item.id,
            provider=provider,
            idempotency_key=idempotency_key,
            amount=amount,
            currency=currency,
            status=PaymentStatus.PENDING,
        )
        db.add(payment)
        db.commit()
        db.refresh(payment)

        active_gateway = gateway or get_payment_gateway(provider)
        try:
            session_info = active_gateway.create_checkout(
                payment_id=payment.id,
                ticket_id=item.id,
                amount=amount,
                currency=currency,
                idempotency_key=idempotency_key,
                return_url=return_url,
                cancel_url=cancel_url,
                description=description or f"Ice rink ticket #{item.ticket_number}",
            )
            payment.checkout_url = session_info.checkout_url
            payment.external_transaction_id = session_info.external_session_id
            db.commit()
            db.refresh(payment)
        except Exception as exc:
            payment.status = PaymentStatus.FAILED
            payload = self._get_payload_dict(payment)
            payload["_checkout_error"] = str(exc)
            payment.raw_webhook_payload = payload
            db.commit()
            if isinstance(exc, PaymentError):
                raise
            raise PaymentError(f"Checkout creation failed: {exc}") from exc

        return payment

    def handle_webhook(
        self,
        db: Session,
        *,
        provider: PaymentProvider,
        headers: dict[str, str],
        body: bytes,
        gateway: PaymentGateway | None = None,
    ) -> Payment:
        active_gateway = gateway or get_payment_gateway(provider)
        event = active_gateway.verify_and_parse_webhook(headers=headers, body=body)

        stmt = select(Payment).where(
            Payment.provider == provider,
            Payment.external_transaction_id == event.external_transaction_id,
        )
        payment = db.execute(stmt.with_for_update()).scalar_one_or_none()

        if payment is None and event.idempotency_key:
            payment = db.execute(
                select(Payment).where(Payment.idempotency_key == event.idempotency_key).with_for_update()
            ).scalar_one_or_none()

        if payment is None:
            raise PaymentError(f"No matching payment found for transaction {event.external_transaction_id}")

        # Idempotent replay guard
        if payment.status == event.status:
            return payment

        # Reject transitions out of terminal states
        if payment.status in TERMINAL_PAYMENT_STATUSES:
            raise PaymentError(
                f"Cannot transition payment from terminal status {payment.status.value} to {event.status.value}"
            )

        # Prevent stale/lower-precedence events from overwriting PAID
        if payment.status == PaymentStatus.PAID and event.status in (PaymentStatus.PENDING, PaymentStatus.FAILED):
            raise PaymentError(f"Ignoring stale {event.status.value} webhook for already PAID payment")

        item = db.execute(
            select(QueueItem).where(QueueItem.id == payment.ticket_id).with_for_update()
        ).scalar_one_or_none()
        if item is None:
            raise PaymentError("Associated queue ticket not found")

        if event.status == PaymentStatus.PAID and item.status in (QueueStatus.CANCELLED, QueueStatus.RETURNED):
            payload = self._get_payload_dict(payment)
            payload.update(event.raw_payload)
            payload["_conflict"] = "paid_webhook_for_cancelled_ticket"
            payment.raw_webhook_payload = payload
            db.commit()
            raise PaymentError("Cannot mark cancelled/returned ticket as paid; manual refund required")

        payment.external_transaction_id = event.external_transaction_id
        payment.status = event.status
        merged_payload = self._get_payload_dict(payment)
        merged_payload.update(event.raw_payload)
        payment.raw_webhook_payload = merged_payload

        if event.status == PaymentStatus.PAID:
            payment.paid_at = payment.paid_at or self._now()
            db.commit()
            db.refresh(payment)
            self._emit(
                "payment.paid",
                {
                    "payment_id": payment.id,
                    "ticket_id": item.id,
                    "ticket_number": item.ticket_number,
                    "queue_status": item.status.value,
                },
            )
            return payment

        if event.status == PaymentStatus.FAILED:
            db.commit()
            db.refresh(payment)
            self._emit(
                "payment.failed",
                {"payment_id": payment.id, "ticket_id": item.id},
            )
            return payment

        if event.status == PaymentStatus.REFUNDED:
            merged_payload[REFUNDED_TOTAL_KEY] = str(payment.amount)
            payment.raw_webhook_payload = merged_payload
            if item.status == QueueStatus.WAITING:
                item.status = QueueStatus.CANCELLED
            db.commit()
            db.refresh(payment)
            self._emit(
                "payment.refunded",
                {
                    "payment_id": payment.id,
                    "ticket_id": item.id,
                    "queue_status": item.status.value,
                },
            )
            return payment

        db.commit()
        db.refresh(payment)
        return payment

    def record_pos_payment(
        self,
        db: Session,
        *,
        ticket_id: int,
        method: PaymentProvider,
        external_transaction_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Payment:
        if method not in (PaymentProvider.CASH, PaymentProvider.POS_TERMINAL):
            raise PaymentError("POS endpoint only accepts cash or pos_terminal methods")

        item = db.execute(select(QueueItem).where(QueueItem.id == ticket_id).with_for_update()).scalar_one_or_none()
        if item is None:
            raise PaymentError("Queue ticket not found")

        if item.status in (QueueStatus.CANCELLED, QueueStatus.RETURNED):
            raise PaymentError(f"Cannot record payment for a {item.status.value} ticket")

        if idempotency_key:
            existing_by_key = db.execute(
                select(Payment).where(Payment.idempotency_key == idempotency_key)
            ).scalar_one_or_none()
            if existing_by_key is not None:
                return existing_by_key

        existing_payments = (
            db.execute(select(Payment).where(Payment.ticket_id == item.id).with_for_update()).scalars().all()
        )
        if any(p.status == PaymentStatus.PAID for p in existing_payments):
            raise PaymentError("Ticket is already paid")

        amount = self._resolve_amount(item)
        currency = getattr(item, "currency", None) or "UAH"
        resolved_key = idempotency_key or f"pos:queue:{item.id}:{method.value}:{external_transaction_id or 'direct'}"

        payment = Payment(
            ticket_id=item.id,
            provider=method,
            external_transaction_id=external_transaction_id,
            idempotency_key=resolved_key,
            amount=amount,
            currency=currency,
            status=PaymentStatus.PAID,
            paid_at=self._now(),
        )
        db.add(payment)
        db.commit()
        db.refresh(payment)

        self._emit(
            "payment.paid",
            {
                "payment_id": payment.id,
                "ticket_id": item.id,
                "ticket_number": item.ticket_number,
                "queue_status": item.status.value,
            },
        )
        return payment

    def refund_payment(
        self,
        db: Session,
        *,
        payment_id: int,
        amount: Decimal | None = None,
        reason: str | None = None,
        gateway: PaymentGateway | None = None,
    ) -> Payment:
        payment = db.execute(select(Payment).where(Payment.id == payment_id).with_for_update()).scalar_one_or_none()
        if payment is None:
            raise PaymentError("Payment not found")

        if payment.status not in (PaymentStatus.PAID, PaymentStatus.PARTIALLY_REFUNDED):
            raise PaymentError(f"Cannot refund payment in status {payment.status.value}")

        already_refunded = self._get_refunded_total(payment)
        remaining_refundable = payment.amount - already_refunded
        if remaining_refundable <= Decimal("0"):
            raise PaymentError("Payment has no remaining refundable balance")

        refund_amount = amount if amount is not None else remaining_refundable
        if refund_amount <= Decimal("0") or refund_amount > remaining_refundable:
            raise PaymentError("Invalid refund amount")

        # Persist refund intent before calling external gateway
        payload = self._get_payload_dict(payment)
        payload[REFUND_INTENT_KEY] = {
            "amount": str(refund_amount),
            "reason": reason,
            "requested_at": self._now().isoformat(),
        }
        payment.raw_webhook_payload = payload
        db.commit()

        if payment.provider not in (PaymentProvider.CASH, PaymentProvider.POS_TERMINAL):
            active_gateway = gateway or get_payment_gateway(payment.provider)
            ok = active_gateway.refund(
                external_transaction_id=payment.external_transaction_id or "",
                amount=refund_amount,
                currency=payment.currency,
                reason=reason,
            )
            if not ok:
                payload.pop(REFUND_INTENT_KEY, None)
                payment.raw_webhook_payload = payload
                db.commit()
                raise PaymentError("Gateway rejected refund request")

        new_refunded_total = already_refunded + refund_amount
        payload.pop(REFUND_INTENT_KEY, None)
        payload[REFUNDED_TOTAL_KEY] = str(new_refunded_total)
        payment.raw_webhook_payload = payload
        payment.status = (
            PaymentStatus.REFUNDED if new_refunded_total >= payment.amount else PaymentStatus.PARTIALLY_REFUNDED
        )

        item = db.execute(
            select(QueueItem).where(QueueItem.id == payment.ticket_id).with_for_update()
        ).scalar_one_or_none()
        # Do not cancel SERVED tickets while skates are still in use
        if item is not None and payment.status == PaymentStatus.REFUNDED and item.status == QueueStatus.WAITING:
            item.status = QueueStatus.CANCELLED

        db.commit()
        db.refresh(payment)

        # Hook your skate/slot inventory release logic here (e.g., release_ticket_skates(db, ticket))
        self._emit(
            "payment.refunded",
            {
                "payment_id": payment.id,
                "ticket_id": payment.ticket_id,
                "refund_amount": str(refund_amount),
                "status": payment.status.value,
            },
        )
        return payment
