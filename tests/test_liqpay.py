import base64
import json
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.models import PaymentProvider, PaymentStatus
from app.payments.liqpay import (
    LiqPayApiError,
    LiqPayClient,
    LiqPayConfigError,
    LiqPayGateway,
    encode_liqpay_data,
    format_amount,
    map_liqpay_status,
    normalize_currency,
    sign_liqpay_data,
)
from app.payments.payments import PaymentError, WebhookSignatureError, get_payment_gateway


def test_liqpay_helpers_and_status_mapping():
    assert normalize_currency("uah") == "UAH"
    assert normalize_currency("USD") == "USD"
    with pytest.raises(LiqPayConfigError):
        normalize_currency("PLN")

    assert format_amount(Decimal("12.345")) == 12.35
    with pytest.raises(LiqPayConfigError):
        format_amount(Decimal("0"))

    assert map_liqpay_status("success") == PaymentStatus.PAID
    assert map_liqpay_status("failure") == PaymentStatus.FAILED
    assert map_liqpay_status("error") == PaymentStatus.FAILED
    assert map_liqpay_status("reversed") == PaymentStatus.REFUNDED
    assert map_liqpay_status("wait_secure") == PaymentStatus.PENDING


def test_liqpay_client_requires_keys(monkeypatch):
    monkeypatch.delenv("LIQPAY_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LIQPAY_PRIVATE_KEY", raising=False)
    with pytest.raises(LiqPayConfigError):
        LiqPayClient()


def test_liqpay_checkout_and_form_webhook_verification():
    client = LiqPayClient(public_key="pub_test", private_key="priv_test")
    gateway = LiqPayGateway(client=client, webhook_url="https://rink.example.test/webhooks/liqpay")

    session = gateway.create_checkout(
        payment_id=10,
        ticket_id=20,
        amount=Decimal("200.00"),
        currency="UAH",
        idempotency_key="queue:20:provider:liqpay:attempt:1",
        return_url="https://rink.example.test/ok",
        cancel_url="https://rink.example.test/cancel",
        description="Ticket #20",
    )
    assert session.external_session_id == "queue:20:provider:liqpay:attempt:1"

    parsed = urlparse(session.checkout_url)
    qs = parse_qs(parsed.query)
    data_b64 = qs["data"][0]
    sig_b64 = qs["signature"][0]
    assert sign_liqpay_data("priv_test", data_b64) == sig_b64

    callback_payload = {
        "order_id": "queue:20:provider:liqpay:attempt:1",
        "payment_id": "lp_tx_999",
        "status": "success",
    }
    cb_data = encode_liqpay_data(callback_payload)
    cb_sig = sign_liqpay_data("priv_test", cb_data)
    form_body = f"data={cb_data}&signature={cb_sig}".encode("utf-8")

    event = gateway.verify_and_parse_webhook(
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=form_body,
    )
    assert event.external_transaction_id == "lp_tx_999"
    assert event.status == PaymentStatus.PAID
    assert event.idempotency_key == "queue:20:provider:liqpay:attempt:1"

    bad_body = f"data={cb_data}&signature={base64.b64encode(b'bad').decode('ascii')}".encode("utf-8")
    with pytest.raises(WebhookSignatureError):
        gateway.verify_and_parse_webhook(headers={}, body=bad_body)


def test_liqpay_refund_and_api_error():
    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        payload = json.loads(base64.b64decode(form["data"][0]).decode("utf-8"))
        if payload["order_id"] == "err_order":
            return httpx.Response(200, json={"result": "error", "err_code": "err_refund"})
        return httpx.Response(200, json={"result": "ok", "status": "reversed"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = LiqPayClient(public_key="pub_test", private_key="priv_test", http_client=http_client)
        gateway = LiqPayGateway(client=client)

        assert gateway.refund(external_transaction_id="lp_tx_1", amount=Decimal("100.00"), currency="UAH") is True
        with pytest.raises(LiqPayApiError):
            gateway.refund(external_transaction_id="err_order", amount=Decimal("100.00"), currency="UAH")


def test_get_payment_gateway_liqpay(monkeypatch):
    monkeypatch.setenv("LIQPAY_PUBLIC_KEY", "pub_test")
    monkeypatch.setenv("LIQPAY_PRIVATE_KEY", "priv_test")
    gw = get_payment_gateway(PaymentProvider.LIQPAY)
    assert isinstance(gw, LiqPayGateway)

    monkeypatch.delenv("LIQPAY_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("ALLOW_MOCK_PAYMENT_GATEWAY", raising=False)
    with pytest.raises(PaymentError):
        get_payment_gateway(PaymentProvider.LIQPAY)
