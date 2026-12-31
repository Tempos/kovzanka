import hashlib
import hmac
import json
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.models import PaymentProvider, PaymentStatus
from app.payments.payments import PaymentError, WebhookSignatureError, get_payment_gateway
from app.payments.portmone import (
    PortmoneApiError,
    PortmoneClient,
    PortmoneConfigError,
    PortmoneGateway,
    format_amount,
    map_portmone_status,
    normalize_currency,
)


def test_portmone_helpers_and_status_mapping():
    assert normalize_currency("eur") == "EUR"
    assert format_amount(Decimal("50")) == "50.00"
    with pytest.raises(PortmoneConfigError):
        format_amount(Decimal("-1"))

    assert map_portmone_status("PAYED", None) == PaymentStatus.PAID
    assert map_portmone_status(None, "0") == PaymentStatus.PAID
    assert map_portmone_status("REJECTED", None) == PaymentStatus.FAILED
    assert map_portmone_status("REFUNDED", None) == PaymentStatus.REFUNDED
    assert map_portmone_status("CREATED", None) == PaymentStatus.PENDING


def test_portmone_checkout_and_signed_webhook():
    client = PortmoneClient(payee_id="payee_1", webhook_secret="pm_secret")
    gateway = PortmoneGateway(client=client)

    session = gateway.create_checkout(
        payment_id=5,
        ticket_id=9,
        amount=Decimal("150.00"),
        currency="UAH",
        idempotency_key="queue:9:provider:portmone:attempt:1",
        return_url="https://rink.example.test/ok",
        cancel_url="https://rink.example.test/cancel",
        description="Ticket #9",
    )
    qs = parse_qs(urlparse(session.checkout_url).query)
    assert qs["payee_id"] == ["payee_1"]
    assert qs["bill_amount"] == ["150.00"]

    body = json.dumps(
        {
            "SHOPORDERNUMBER": "queue:9:provider:portmone:attempt:1",
            "BILL_ID": "pm_bill_1",
            "status": "PAYED",
        }
    ).encode("utf-8")
    sig = hmac.new(b"pm_secret", body, hashlib.sha256).hexdigest()

    event = gateway.verify_and_parse_webhook(headers={"X-Signature": sig}, body=body)
    assert event.external_transaction_id == "pm_bill_1"
    assert event.status == PaymentStatus.PAID
    assert event.idempotency_key == "queue:9:provider:portmone:attempt:1"

    with pytest.raises(WebhookSignatureError):
        gateway.verify_and_parse_webhook(headers={"X-Signature": "bad"}, body=body)


def test_portmone_refund_requires_url_and_handles_response():
    client_no_url = PortmoneClient(payee_id="payee_1", login="u", password="p")
    with pytest.raises(PortmoneApiError):
        client_no_url.refund_order("ord_1", Decimal("50.00"))

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["shopOrderNumber"] == "fail_ord":
            return httpx.Response(200, json={"status": "REJECTED"})
        return httpx.Response(200, json={"status": "RETURNED"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = PortmoneClient(
            payee_id="payee_1",
            login="u",
            password="p",
            refund_url="https://portmone.example.test/refund",
            http_client=http_client,
        )
        gateway = PortmoneGateway(client=client)
        assert gateway.refund(external_transaction_id="ord_1", amount=Decimal("50.00"), currency="UAH") is True
        assert gateway.refund(external_transaction_id="fail_ord", amount=Decimal("50.00"), currency="UAH") is False


def test_get_payment_gateway_portmone(monkeypatch):
    monkeypatch.setenv("PORTMONE_PAYEE_ID", "payee_1")
    gw = get_payment_gateway(PaymentProvider.PORTMONE)
    assert isinstance(gw, PortmoneGateway)

    monkeypatch.delenv("PORTMONE_PAYEE_ID", raising=False)
    monkeypatch.delenv("ALLOW_MOCK_PAYMENT_GATEWAY", raising=False)
    with pytest.raises(PaymentError):
        get_payment_gateway(PaymentProvider.PORTMONE)
