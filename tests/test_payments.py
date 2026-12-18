from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.payments import _require_staff, get_db, get_payment_service
from app.api.payments import router as payments_router
from app.models import Base, PaymentStatus, QueueItem, QueueStatus
from app.payments.payments import (
    CheckoutSessionResult,
    MockGateway,
    PaymentError,
    PaymentService,
    WebhookEventResult,
)


class FakeGateway:
    """Deterministic gateway for testing checkouts, webhooks, and refunds."""

    def __init__(self, *, should_refund_succeed: bool = True) -> None:
        self.should_refund_succeed = should_refund_succeed
        self.created_checkouts: list[dict[str, Any]] = []
        self.refunds_issued: list[dict[str, Any]] = []
        self._webhook_event: WebhookEventResult | None = None
        self._webhook_error: Exception | None = None

    def set_webhook_event(self, event: WebhookEventResult) -> None:
        self._webhook_event = event
        self._webhook_error = None

    def set_webhook_error(self, exc: Exception) -> None:
        self._webhook_error = exc
        self._webhook_event = None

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
        session_id = f"ext_sess_{payment_id}"
        self.created_checkouts.append(
            {
                "payment_id": payment_id,
                "ticket_id": ticket_id,
                "amount": amount,
                "currency": currency,
                "idempotency_key": idempotency_key,
            }
        )
        return CheckoutSessionResult(
            external_session_id=session_id,
            checkout_url=f"https://pay.example.test/checkout/{session_id}",
        )

    def verify_and_parse_webhook(
        self,
        *,
        headers: dict[str, str],
        body: bytes,
    ) -> WebhookEventResult:
        if self._webhook_error is not None:
            raise self._webhook_error
        assert self._webhook_event is not None
        return self._webhook_event

    def refund(
        self,
        *,
        external_transaction_id: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
    ) -> bool:
        self.refunds_issued.append(
            {
                "external_transaction_id": external_transaction_id,
                "amount": amount,
                "currency": currency,
                "reason": reason,
            }
        )
        return self.should_refund_succeed


@pytest.fixture()
def db_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@pytest.fixture()
def db(db_session_factory):
    session = db_session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def events_log() -> list[tuple[str, dict[str, Any]]]:
    return []


@pytest.fixture()
def fake_gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture()
def payment_service(monkeypatch, events_log, fake_gateway) -> PaymentService:
    def _on_state_change(event_name: str, payload: dict[str, Any]) -> None:
        events_log.append((event_name, payload))

    def _amount_resolver(item: QueueItem) -> Decimal:
        return Decimal("150.00") * Decimal(item.people_count)

    import app.payments.payments as payments_mod

    monkeypatch.setattr(payments_mod, "get_payment_gateway", lambda _provider: fake_gateway)
    return PaymentService(
        on_state_change=_on_state_change,
        amount_resolver=_amount_resolver,
    )


@pytest.fixture()
def client(db_session_factory, payment_service) -> TestClient:
    app = FastAPI()
    app.include_router(payments_router)

    def _override_db():
        session = db_session_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_payment_service] = lambda: payment_service
    app.dependency_overrides[_require_staff] = lambda: None
    return TestClient(app)


def _create_queue_item(
    db: Session,
    *,
    ticket_number: int = 101,
    people_count: int = 1,
    status: QueueStatus = QueueStatus.WAITING,
) -> QueueItem:
    item = QueueItem(
        ticket_number=ticket_number,
        people_count=people_count,
        shoe_sizes=["42"] * people_count,
        status=status,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def test_create_checkout_success(client: TestClient, db: Session, fake_gateway: FakeGateway):
    item = _create_queue_item(db, ticket_number=101, people_count=2)

    res = client.post(
        "/api/payments/checkout",
        json={
            "ticket_id": item.id,
            "provider": "liqpay",
            "return_url": "https://rink.example.test/return",
            "cancel_url": "https://rink.example.test/cancel",
            "description": "Evening skate session",
        },
    )

    assert res.status_code == 201
    data = res.json()
    assert data["ticket_id"] == item.id
    assert data["provider"] == "liqpay"
    assert data["status"] == "pending"
    assert data["checkout_url"].startswith("https://pay.example.test/checkout/ext_sess_")
    assert len(fake_gateway.created_checkouts) == 1
    assert fake_gateway.created_checkouts[0]["amount"] == Decimal("300.00")


def test_create_checkout_rejects_cancelled_ticket(client: TestClient, db: Session):
    item = _create_queue_item(db, ticket_number=102, status=QueueStatus.CANCELLED)

    res = client.post(
        "/api/payments/checkout",
        json={
            "ticket_id": item.id,
            "provider": "liqpay",
            "return_url": "https://rink.example.test/return",
            "cancel_url": "https://rink.example.test/cancel",
        },
    )

    assert res.status_code == 400


def test_webhook_marks_paid_and_emits_event(
    client: TestClient,
    db: Session,
    fake_gateway: FakeGateway,
    events_log: list[tuple[str, dict[str, Any]]],
):
    item = _create_queue_item(db, ticket_number=103, people_count=1)
    payment_id = client.post(
        "/api/payments/checkout",
        json={
            "ticket_id": item.id,
            "provider": "liqpay",
            "return_url": "https://rink.example.test/return",
            "cancel_url": "https://rink.example.test/cancel",
        },
    ).json()["payment_id"]

    fake_gateway.set_webhook_event(
        WebhookEventResult(
            external_transaction_id=f"ext_sess_{payment_id}",
            status=PaymentStatus.PAID,
            raw_payload={"order_id": f"ext_sess_{payment_id}", "status": "success"},
        )
    )

    body = json.dumps({"order_id": f"ext_sess_{payment_id}", "status": "success"}).encode("utf-8")
    wh_res = client.post(
        "/api/payments/webhooks/liqpay",
        content=body,
        headers={"X-Signature": "test-sig"},
    )

    assert wh_res.status_code == 200
    assert wh_res.json()["payment_status"] == "paid"
    assert any(name == "payment.paid" and payload["ticket_id"] == item.id for name, payload in events_log)


def test_webhook_idempotent_replay_does_not_duplicate_events(
    client: TestClient,
    db: Session,
    fake_gateway: FakeGateway,
    events_log: list[tuple[str, dict[str, Any]]],
):
    item = _create_queue_item(db, ticket_number=104)
    payment_id = client.post(
        "/api/payments/checkout",
        json={
            "ticket_id": item.id,
            "provider": "liqpay",
            "return_url": "https://rink.example.test/return",
            "cancel_url": "https://rink.example.test/cancel",
        },
    ).json()["payment_id"]

    fake_gateway.set_webhook_event(
        WebhookEventResult(
            external_transaction_id=f"ext_sess_{payment_id}",
            status=PaymentStatus.PAID,
            raw_payload={"status": "paid"},
        )
    )

    first = client.post("/api/payments/webhooks/liqpay", content=b'{"status":"paid"}')
    second = client.post("/api/payments/webhooks/liqpay", content=b'{"status":"paid"}')

    assert first.status_code == 200
    assert second.status_code == 200
    paid_events = [e for e in events_log if e[0] == "payment.paid"]
    assert len(paid_events) == 1


def test_webhook_invalid_signature_raises_payment_error():
    gateway = MockGateway(webhook_secret="super-secret")
    with pytest.raises(PaymentError):
        gateway.verify_and_parse_webhook(
            headers={"x-signature": "wrong"},
            body=b'{"external_transaction_id":"tx_1","status":"paid"}',
        )


def test_pos_cash_payment_and_partial_full_refund(
    client: TestClient,
    db: Session,
    events_log: list[tuple[str, dict[str, Any]]],
):
    item = _create_queue_item(db, ticket_number=105, people_count=2)

    pos_res = client.post(
        "/api/payments/pos",
        json={"ticket_id": item.id, "method": "cash"},
    )
    assert pos_res.status_code == 201
    assert pos_res.json()["status"] == "paid"
    assert Decimal(str(pos_res.json()["amount"])) == Decimal("300.00")

    payment_id = pos_res.json()["payment_id"]
    partial_res = client.post(
        f"/api/payments/{payment_id}/refund",
        json={"amount": "150.00", "reason": "One person left"},
    )
    assert partial_res.status_code == 200
    assert partial_res.json()["status"] == "partially_refunded"

    # Full refund of remaining balance
    full_res = client.post(
        f"/api/payments/{payment_id}/refund",
        json={"reason": "Full refund"},
    )
    assert full_res.status_code == 200
    assert full_res.json()["status"] == "refunded"

    db.refresh(item)
    assert item.status == QueueStatus.CANCELLED
    assert any(name == "payment.refunded" for name, _ in events_log)
