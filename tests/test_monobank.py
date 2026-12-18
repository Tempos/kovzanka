import base64
import json
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import payments as payments_router
from app.db import get_db
from app.models import Base, Payment, PaymentProvider, PaymentStatus, QueueItem, QueueStatus
from app.payments.monobank import (
    MonobankApiError,
    MonobankClient,
    MonobankConfigError,
    MonobankGateway,
    currency_to_iso_code,
    map_monobank_status,
    to_minor_units,
)
from app.payments.payments import (
    CheckoutSessionResult,
    MockGateway,
    PaymentError,
    PaymentService,
    WebhookEventResult,
    WebhookSignatureError,
    get_payment_gateway,
)
from main import app


def _generate_ec_keypair() -> tuple[ec.EllipticCurvePrivateKey, str]:
    private_key = ec.generate_private_key(ec.SECP256R1())
    der_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_key, base64.b64encode(der_bytes).decode("ascii")


def _sign_body(private_key: ec.EllipticCurvePrivateKey, body: bytes) -> str:
    sig = private_key.sign(body, ec.ECDSA(hashes.SHA256()))
    return base64.b64encode(sig).decode("ascii")


@pytest.fixture()
def db_session() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture()
def ticket(db_session: Session) -> QueueItem:
    item = QueueItem(
        ticket_day="2026-12-18",
        ticket_number=101,
        phone="+380501234567",
        people_count=2,
        shoe_sizes=["41", "42"],
        status=QueueStatus.WAITING,
    )
    item.total_amount = Decimal("250.00")
    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)
    return item


# ---------------------------------------------------------------------------
# Unit tests: conversions & status mapping
# ---------------------------------------------------------------------------


def test_to_minor_units_rounding_and_precision():
    assert to_minor_units(Decimal("100")) == 10000
    assert to_minor_units(Decimal("100.5")) == 10050
    assert to_minor_units(Decimal("19.995")) == 2000
    assert to_minor_units(Decimal("0.01")) == 1


def test_currency_to_iso_code():
    assert currency_to_iso_code("uah") == 980
    assert currency_to_iso_code("USD") == 840
    assert currency_to_iso_code("EUR") == 978
    with pytest.raises(MonobankConfigError):
        currency_to_iso_code("PLN")


def test_map_monobank_status():
    assert map_monobank_status("success") == PaymentStatus.PAID
    assert map_monobank_status("SUCCESS") == PaymentStatus.PAID
    assert map_monobank_status("failure") == PaymentStatus.FAILED
    assert map_monobank_status("expired") == PaymentStatus.FAILED
    assert map_monobank_status("reversed") == PaymentStatus.REFUNDED
    assert map_monobank_status("processing") == PaymentStatus.PENDING
    assert map_monobank_status("") == PaymentStatus.PENDING


# ---------------------------------------------------------------------------
# Unit tests: MonobankClient & signature verification
# ---------------------------------------------------------------------------


def test_monobank_client_requires_token(monkeypatch):
    monkeypatch.delenv("MONOBANK_TOKEN", raising=False)
    with pytest.raises(MonobankConfigError):
        MonobankClient()


def test_monobank_client_create_invoice_and_cancel_with_injected_client():
    seen_requests: list[tuple[str, str, dict | None, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen_requests.append((request.method, request.url.path, body, dict(request.url.params)))
        assert request.headers["X-Token"] == "test-token"
        if request.url.path == "/api/merchant/invoice/create":
            return httpx.Response(200, json={"invoiceId": "inv_123", "pageUrl": "https://pay.mono/inv_123"})
        if request.url.path == "/api/merchant/invoice/cancel":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = MonobankClient(token="test-token", http_client=http_client)
        invoice = client.create_invoice(
            amount=Decimal("150.50"),
            currency="UAH",
            reference="ref-1",
            destination="Skates",
            redirect_url="https://example.com/ok",
            webhook_url="https://example.com/hook",
        )
        assert invoice.invoice_id == "inv_123"
        assert invoice.page_url == "https://pay.mono/inv_123"

        cancel_res = client.cancel_invoice("inv_123", ext_ref="refund-1")
        assert cancel_res == {"status": "ok"}

    assert seen_requests[0][2]["amount"] == 15050
    assert seen_requests[0][2]["ccy"] == 980
    assert seen_requests[0][2]["webHookUrl"] == "https://example.com/hook"
    assert seen_requests[1][2] == {"invoiceId": "inv_123", "extRef": "refund-1"}


def test_monobank_client_api_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fail-http":
            return httpx.Response(422, text="bad invoice")
        if request.url.path == "/fail-shape":
            return httpx.Response(200, json=["not", "a", "dict"])
        return httpx.Response(200, json={"pageUrl": "https://pay.mono/missing-id"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = MonobankClient(token="test-token", http_client=http_client)
        with pytest.raises(MonobankApiError, match="422"):
            client._request_json("GET", "/fail-http")
        with pytest.raises(MonobankApiError, match="Unexpected Monobank response"):
            client._request_json("GET", "/fail-shape")
        with pytest.raises(MonobankApiError, match="missing invoiceId or pageUrl"):
            client.create_invoice(amount=Decimal("10.00"), reference="r1")


def test_verify_webhook_signature_caches_and_refreshes_on_key_rotation():
    key_old, pub_old_b64 = _generate_ec_keypair()
    key_new, pub_new_b64 = _generate_ec_keypair()
    pubkey_calls = 0
    current_key_b64 = pub_old_b64

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal pubkey_calls
        assert request.url.path == "/api/merchant/pubkey"
        pubkey_calls += 1
        return httpx.Response(200, json={"key": current_key_b64})

    body = b'{"invoiceId":"inv_1","status":"success"}'

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = MonobankClient(token="test-token", http_client=http_client, pubkey_refresh_cooldown=0.0)

        sig_old = _sign_body(key_old, body)
        assert client.verify_webhook_signature(body, sig_old) is True
        assert pubkey_calls == 1

        # Cached key still validates another payload without extra pubkey fetch
        assert client.verify_webhook_signature(body, sig_old) is True
        assert pubkey_calls == 1

        # Key rotation: signature made with key_new fails cached key_old, triggers refresh, succeeds
        current_key_b64 = pub_new_b64
        sig_new = _sign_body(key_new, body)
        assert client.verify_webhook_signature(body, sig_new) is True
        assert pubkey_calls == 2

        # Forged signature fails both cached and refreshed key
        with pytest.raises(WebhookSignatureError, match="Invalid Monobank webhook signature"):
            client.verify_webhook_signature(body, sig_old)
        assert pubkey_calls == 3


def test_verify_webhook_signature_missing_or_malformed_header():
    client = MonobankClient(token="test-token")
    with pytest.raises(WebhookSignatureError, match="Missing X-Sign"):
        client.verify_webhook_signature(b"{}", None)
    with pytest.raises(WebhookSignatureError, match="Invalid base64"):
        client.verify_webhook_signature(b"{}", "%%%not-base64%%%")


def test_verify_webhook_signature_rejects_non_ec_key():
    from cryptography.hazmat.primitives.asymmetric import rsa

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    der = rsa_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    b64_key = base64.b64encode(der).decode("ascii")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"key": b64_key})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = MonobankClient(token="test-token", http_client=http_client)
        with pytest.raises(WebhookSignatureError, match="Unsupported Monobank public key type"):
            client.verify_webhook_signature(b"{}", base64.b64encode(b"sig").decode("ascii"))


# ---------------------------------------------------------------------------
# Unit tests: MonobankGateway & get_payment_gateway
# ---------------------------------------------------------------------------


def test_monobank_gateway_checkout_webhook_and_refund():
    priv_key, pub_b64 = _generate_ec_keypair()
    refund_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/merchant/pubkey":
            return httpx.Response(200, json={"key": pub_b64})
        if request.url.path == "/api/merchant/invoice/create":
            return httpx.Response(200, json={"invoiceId": "inv_gw_1", "pageUrl": "https://pay.mono/gw_1"})
        if request.url.path == "/api/merchant/invoice/cancel":
            payload = json.loads(request.content.decode("utf-8"))
            if "amount" not in payload:
                return httpx.Response(400, text="cancel without amount is not allowed as refund")
            refund_payloads.append(payload)
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = MonobankClient(token="test-token", http_client=http_client)
        gateway = MonobankGateway(client=client, webhook_url="https://example.com/api/payments/webhooks/monobank")

        session = gateway.create_checkout(
            payment_id=1,
            ticket_id=2,
            amount=Decimal("250.00"),
            currency="UAH",
            idempotency_key="queue:2:provider:monobank:attempt:1",
            return_url="https://example.com/ok",
            cancel_url="https://example.com/cancel",
            description="Ticket #101",
        )
        assert isinstance(session, CheckoutSessionResult)
        assert session.external_session_id == "inv_gw_1"
        assert session.checkout_url == "https://pay.mono/gw_1"

        webhook_body = json.dumps(
            {
                "invoiceId": "inv_gw_1",
                "status": "success",
                "reference": "queue:2:provider:monobank:attempt:1",
            }
        ).encode("utf-8")
        sig = _sign_body(priv_key, webhook_body)

        event = gateway.verify_and_parse_webhook(headers={"X-Sign": sig}, body=webhook_body)
        assert isinstance(event, WebhookEventResult)
        assert event.external_transaction_id == "inv_gw_1"
        assert event.status == PaymentStatus.PAID
        assert event.idempotency_key == "queue:2:provider:monobank:attempt:1"

        assert gateway.refund(external_transaction_id="inv_gw_1", amount=Decimal("250.00"), currency="UAH") is True
        assert refund_payloads == [{"invoiceId": "inv_gw_1", "amount": 25000}]
        assert gateway.refund(external_transaction_id="", amount=Decimal("250.00"), currency="UAH") is False


def test_monobank_gateway_webhook_rejects_invalid_json_and_missing_invoice_id():
    priv_key, pub_b64 = _generate_ec_keypair()

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"key": pub_b64})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        gateway = MonobankGateway(client=MonobankClient(token="test-token", http_client=http_client))

        bad_json = b"{not-json"
        with pytest.raises(PaymentError, match="Invalid JSON"):
            gateway.verify_and_parse_webhook(
                headers={"x-sign": _sign_body(priv_key, bad_json)},
                body=bad_json,
            )

        no_id = b'{"status":"success"}'
        with pytest.raises(PaymentError, match="Missing invoiceId"):
            gateway.verify_and_parse_webhook(
                headers={"x-sign": _sign_body(priv_key, no_id)},
                body=no_id,
            )


def test_get_payment_gateway_dispatch(monkeypatch):
    monkeypatch.setenv("MONOBANK_TOKEN", "mono-secret")
    gw = get_payment_gateway(PaymentProvider.MONOBANK)
    assert isinstance(gw, MonobankGateway)

    monkeypatch.delenv("MONOBANK_TOKEN", raising=False)
    monkeypatch.delenv("ALLOW_MOCK_PAYMENT_GATEWAY", raising=False)
    with pytest.raises(PaymentError):
        get_payment_gateway(PaymentProvider.MONOBANK)

    monkeypatch.setenv("ALLOW_MOCK_PAYMENT_GATEWAY", "1")
    monkeypatch.setenv("PAYMENT_WEBHOOK_SECRET", "hmac-secret")
    fallback = get_payment_gateway(PaymentProvider.LIQPAY)
    assert isinstance(fallback, MockGateway)

    monkeypatch.delenv("ALLOW_MOCK_PAYMENT_GATEWAY", raising=False)
    with pytest.raises(PaymentError):
        get_payment_gateway(PaymentProvider.CASH)


# ---------------------------------------------------------------------------
# Integration tests: PaymentService lifecycle, idempotency, refunds
# ---------------------------------------------------------------------------


def test_payment_service_checkout_webhook_idempotency_and_refund(db_session: Session, ticket: QueueItem):
    events: list[tuple[str, dict]] = []
    service = PaymentService(on_state_change=lambda name, payload: events.append((name, payload)))

    mock_gateway = MagicMock()
    mock_gateway.create_checkout.return_value = CheckoutSessionResult(
        external_session_id="inv_900",
        checkout_url="https://pay.mono/900",
    )
    mock_gateway.refund.return_value = True

    payment = service.create_checkout_for_ticket(
        db_session,
        ticket_id=ticket.id,
        provider=PaymentProvider.MONOBANK,
        return_url="https://example.com/ok",
        cancel_url="https://example.com/cancel",
        gateway=mock_gateway,
    )
    assert payment.status == PaymentStatus.PENDING
    assert payment.external_transaction_id == "inv_900"
    assert payment.idempotency_key == f"queue:{ticket.id}:provider:monobank:attempt:1"

    # First PAID webhook
    mock_gateway.verify_and_parse_webhook.return_value = WebhookEventResult(
        external_transaction_id="inv_900",
        status=PaymentStatus.PAID,
        raw_payload={"invoiceId": "inv_900", "status": "success"},
    )
    paid_payment = service.handle_webhook(
        db_session,
        provider=PaymentProvider.MONOBANK,
        headers={"x-sign": "valid"},
        body=b"{}",
        gateway=mock_gateway,
    )
    assert paid_payment.status == PaymentStatus.PAID
    assert paid_payment.paid_at is not None
    assert events[-1][0] == "payment.paid"

    # Duplicate PAID webhook is idempotent and does not emit a second event
    replay_payment = service.handle_webhook(
        db_session,
        provider=PaymentProvider.MONOBANK,
        headers={"x-sign": "valid"},
        body=b"{}",
        gateway=mock_gateway,
    )
    assert replay_payment.id == paid_payment.id
    assert len(events) == 1

    # Cannot create another checkout for an already-paid ticket
    with pytest.raises(PaymentError, match="already paid"):
        service.create_checkout_for_ticket(
            db_session,
            ticket_id=ticket.id,
            provider=PaymentProvider.MONOBANK,
            return_url="https://example.com/ok",
            cancel_url="https://example.com/cancel",
            gateway=mock_gateway,
        )

    # Full refund cancels waiting ticket and calls gateway.refund
    refunded = service.refund_payment(
        db_session,
        payment_id=paid_payment.id,
        reason="guest cancelled",
        gateway=mock_gateway,
    )
    assert refunded.status == PaymentStatus.REFUNDED
    db_session.refresh(ticket)
    assert ticket.status == QueueStatus.CANCELLED
    assert events[-1][0] == "payment.refunded"
    mock_gateway.refund.assert_called_once()


def test_payment_service_guards_and_pos_flow(db_session: Session, ticket: QueueItem):
    service = PaymentService()

    # POS payment
    pos_payment = service.record_pos_payment(
        db_session,
        ticket_id=ticket.id,
        method=PaymentProvider.CASH,
        external_transaction_id="drawer-1",
    )
    assert pos_payment.status == PaymentStatus.PAID
    assert pos_payment.paid_at is not None

    # Partial refund keeps ticket non-cancelled
    partial = service.refund_payment(db_session, payment_id=pos_payment.id, amount=Decimal("50.00"))
    assert partial.status == PaymentStatus.PARTIALLY_REFUNDED
    db_session.refresh(ticket)
    assert ticket.status == QueueStatus.WAITING

    # Invalid refund amount
    with pytest.raises(PaymentError, match="Invalid refund amount"):
        service.refund_payment(db_session, payment_id=pos_payment.id, amount=Decimal("9999.00"))

    # Cancelled ticket cannot start checkout
    ticket.status = QueueStatus.CANCELLED
    db_session.commit()
    with pytest.raises(PaymentError, match="Cannot pay"):
        service.create_checkout_for_ticket(
            db_session,
            ticket_id=ticket.id,
            provider=PaymentProvider.MONOBANK,
            return_url="https://example.com/ok",
            cancel_url="https://example.com/cancel",
            gateway=MagicMock(),
        )


# ---------------------------------------------------------------------------
# API router tests: raw body forwarding & HTTP status mapping
# ---------------------------------------------------------------------------


def test_payment_router_checkout_and_webhook_status_codes(db_session: Session, ticket: QueueItem):
    class StubService:
        def create_checkout_for_ticket(self, db, *, ticket_id, provider, return_url, cancel_url, description=None):
            p = Payment(
                ticket_id=ticket_id,
                provider=provider,
                idempotency_key=f"test:{ticket_id}:1",
                amount=Decimal("250.00"),
                currency="UAH",
                status=PaymentStatus.PENDING,
                external_transaction_id="inv_api_1",
                checkout_url="https://pay.mono/api_1",
            )
            db.add(p)
            db.commit()
            db.refresh(p)
            return p

        def handle_webhook(self, db, *, provider, headers, body):
            if headers.get("x-sign") == "bad":
                raise WebhookSignatureError("bad sig")
            if body == b"invalid":
                raise PaymentError("bad payload")
            p = db.query(Payment).filter(Payment.external_transaction_id == "inv_api_1").first()
            p.status = PaymentStatus.PAID
            p.paid_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
            db.refresh(p)
            return p

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[payments_router.get_payment_service] = lambda: StubService()
    app.dependency_overrides[payments_router._require_staff] = lambda: None
    try:
        client = TestClient(app)

        res = client.post(
            "/api/payments/checkout",
            json={
                "ticket_id": ticket.id,
                "provider": "monobank",
                "return_url": "https://example.com/ok",
                "cancel_url": "https://example.com/cancel",
            },
        )
        assert res.status_code == 201
        assert res.json()["checkout_url"] == "https://pay.mono/api_1"

        bad_sig = client.post(
            "/api/payments/webhooks/monobank",
            content=b'{"invoiceId":"inv_api_1"}',
            headers={"X-Sign": "bad"},
        )
        assert bad_sig.status_code == 401

        bad_body = client.post(
            "/api/payments/webhooks/monobank",
            content=b"invalid",
            headers={"X-Sign": "good"},
        )
        assert bad_body.status_code == 400

        ok_hook = client.post(
            "/api/payments/webhooks/monobank",
            content=b'{"invoiceId":"inv_api_1","status":"success"}',
            headers={"X-Sign": "good"},
        )
        assert ok_hook.status_code == 200
        assert ok_hook.json()["payment_status"] == "paid"
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(payments_router.get_payment_service, None)
        app.dependency_overrides.pop(payments_router._require_staff, None)
