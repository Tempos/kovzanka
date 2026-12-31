import base64
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import urlencode, urljoin

import httpx

from app.models import PaymentProvider, PaymentStatus
from app.payments.payments import (
    CheckoutSessionResult,
    PaymentError,
    PaymentGateway,
    WebhookEventResult,
    WebhookSignatureError,
)

LIQPAY_API_BASE_URL = "https://www.liqpay.ua/api"
LIQPAY_CHECKOUT_URL = "https://www.liqpay.ua/api/3/checkout"
SUPPORTED_CURRENCIES = {"UAH", "USD", "EUR"}


class LiqPayConfigError(PaymentError):
    """Raised when LiqPay configuration is missing or invalid."""


class LiqPayApiError(PaymentError):
    """Raised when LiqPay API returns an error or invalid response."""


@dataclass(frozen=True)
class LiqPayCheckoutData:
    data: str
    signature: str
    checkout_url: str
    order_id: str


def normalize_currency(currency: str) -> str:
    code = currency.strip().upper()
    if code not in SUPPORTED_CURRENCIES:
        raise LiqPayConfigError(f"Unsupported currency for LiqPay: {currency}")
    return code


def format_amount(amount: Decimal) -> float:
    quantized = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if quantized <= Decimal("0"):
        raise LiqPayConfigError("Payment amount must be greater than zero")
    return float(quantized)


def map_liqpay_status(status: str) -> PaymentStatus:
    match status.strip().lower():
        case "success":
            return PaymentStatus.PAID
        case "failure" | "error":
            return PaymentStatus.FAILED
        case "reversed":
            return PaymentStatus.REFUNDED
        case _:
            return PaymentStatus.PENDING


def encode_liqpay_data(payload: dict[str, Any]) -> str:
    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.b64encode(raw_json).decode("ascii")


def sign_liqpay_data(private_key: str, data_b64: str) -> str:
    digest = hashlib.sha1(f"{private_key}{data_b64}{private_key}".encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def _extract_callback_fields(headers: dict[str, str], body: bytes) -> tuple[str, str]:
    normalized_headers = {k.lower(): v for k, v in headers.items()}
    content_type = normalized_headers.get("content-type", "").lower()

    data_val: str | None = None
    sig_val: str | None = None

    text = body.decode("utf-8").strip()
    if not text:
        raise PaymentError("Empty LiqPay webhook payload")

    if "application/json" in content_type or text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PaymentError("Invalid JSON LiqPay webhook payload") from exc
        if isinstance(parsed, dict):
            data_val = parsed.get("data")
            sig_val = parsed.get("signature")
    else:
        from urllib.parse import parse_qs

        form = parse_qs(text, keep_blank_values=False)
        data_list = form.get("data")
        sig_list = form.get("signature")
        data_val = data_list[0] if data_list else None
        sig_val = sig_list[0] if sig_list else None

    if not isinstance(data_val, str) or not data_val.strip():
        raise PaymentError("Missing data field in LiqPay webhook payload")
    if not isinstance(sig_val, str) or not sig_val.strip():
        raise WebhookSignatureError("Missing signature field in LiqPay webhook payload")

    return data_val.strip(), sig_val.strip()


class LiqPayClient:
    def __init__(
        self,
        public_key: str | None = None,
        private_key: str | None = None,
        api_base_url: str = LIQPAY_API_BASE_URL,
        checkout_url: str = LIQPAY_CHECKOUT_URL,
        timeout: float = 10.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        resolved_public = public_key if public_key is not None else os.getenv("LIQPAY_PUBLIC_KEY", "")
        resolved_private = private_key if private_key is not None else os.getenv("LIQPAY_PRIVATE_KEY", "")
        if not resolved_public:
            raise LiqPayConfigError("LIQPAY_PUBLIC_KEY is not configured")
        if not resolved_private:
            raise LiqPayConfigError("LIQPAY_PRIVATE_KEY is not configured")

        self.public_key = resolved_public
        self.private_key = resolved_private
        self.api_base_url = api_base_url.rstrip("/")
        self.checkout_url = checkout_url
        self.timeout = timeout
        self._http_client = http_client

    def verify_signature(self, data_b64: str, signature_b64: str) -> bool:
        expected = sign_liqpay_data(self.private_key, data_b64)
        if not hmac.compare_digest(expected.encode("ascii"), signature_b64.encode("ascii")):
            raise WebhookSignatureError("Invalid LiqPay webhook signature")
        return True

    def build_checkout(
        self,
        *,
        order_id: str,
        amount: Decimal,
        currency: str,
        description: str,
        result_url: str | None = None,
        server_url: str | None = None,
        sandbox: bool = False,
    ) -> LiqPayCheckoutData:
        payload: dict[str, Any] = {
            "version": 3,
            "public_key": self.public_key,
            "action": "pay",
            "amount": format_amount(amount),
            "currency": normalize_currency(currency),
            "description": description,
            "order_id": order_id,
        }
        if result_url:
            payload["result_url"] = result_url
        if server_url:
            payload["server_url"] = server_url
        if sandbox:
            payload["sandbox"] = 1

        data_b64 = encode_liqpay_data(payload)
        signature_b64 = sign_liqpay_data(self.private_key, data_b64)
        query = urlencode({"data": data_b64, "signature": signature_b64})
        checkout_url = f"{self.checkout_url}?{query}"

        return LiqPayCheckoutData(
            data=data_b64,
            signature=signature_b64,
            checkout_url=checkout_url,
            order_id=order_id,
        )

    def _post_request(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        request_payload = {"version": 3, "public_key": self.public_key, **payload}
        data_b64 = encode_liqpay_data(request_payload)
        signature_b64 = sign_liqpay_data(self.private_key, data_b64)
        form_data = {"data": data_b64, "signature": signature_b64}

        url = urljoin(f"{self.api_base_url}/", path.lstrip("/"))
        if self._http_client is not None:
            resp = self._http_client.post(url, data=form_data, timeout=self.timeout)
        else:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(url, data=form_data)

        if resp.status_code >= 400:
            raise LiqPayApiError(f"LiqPay API error ({resp.status_code}): {resp.text}")

        data = resp.json()
        if not isinstance(data, dict):
            raise LiqPayApiError("Unexpected LiqPay response format")
        return data

    def refund_order(self, order_id: str, amount: Decimal) -> dict[str, Any]:
        payload = {
            "action": "refund",
            "order_id": order_id,
            "amount": format_amount(amount),
        }
        response = self._post_request("request", payload)
        if str(response.get("result") or "").lower() == "error":
            raise LiqPayApiError(f"LiqPay refund failed: {response}")
        return response


class LiqPayGateway(PaymentGateway):
    provider = PaymentProvider.LIQPAY

    def __init__(
        self,
        client: LiqPayClient | None = None,
        webhook_url: str | None = None,
        require_webhook_url: bool = False,
        sandbox: bool | None = None,
    ) -> None:
        self.client = client or LiqPayClient()
        resolved_webhook = webhook_url if webhook_url is not None else os.getenv("LIQPAY_WEBHOOK_URL")
        self.webhook_url = (
            resolved_webhook.strip() if isinstance(resolved_webhook, str) and resolved_webhook.strip() else None
        )
        self.require_webhook_url = require_webhook_url
        if sandbox is None:
            self.sandbox = os.getenv("LIQPAY_SANDBOX", "").lower() in {"1", "true", "yes"}
        else:
            self.sandbox = sandbox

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
        if self.require_webhook_url and not self.webhook_url:
            raise LiqPayConfigError("LIQPAY_WEBHOOK_URL is required for LiqPay checkout")

        order_id = idempotency_key[:128]
        checkout = self.client.build_checkout(
            order_id=order_id,
            amount=amount,
            currency=currency,
            description=description,
            result_url=return_url,
            server_url=self.webhook_url,
            sandbox=self.sandbox,
        )
        return CheckoutSessionResult(
            external_session_id=order_id,
            checkout_url=checkout.checkout_url,
        )

    def verify_and_parse_webhook(self, *, headers: dict[str, str], body: bytes) -> WebhookEventResult:
        data_b64, signature_b64 = _extract_callback_fields(headers, body)
        self.client.verify_signature(data_b64, signature_b64)

        try:
            decoded = base64.b64decode(data_b64).decode("utf-8")
            payload = json.loads(decoded)
        except Exception as exc:
            raise PaymentError("Invalid LiqPay callback data encoding") from exc

        if not isinstance(payload, dict):
            raise PaymentError("Unexpected LiqPay callback JSON structure")

        order_id = str(payload.get("order_id") or "").strip()
        tx_id = str(payload.get("payment_id") or payload.get("liqpay_order_id") or order_id).strip()
        if not tx_id:
            raise PaymentError("Missing payment_id/order_id in LiqPay callback")

        status = map_liqpay_status(str(payload.get("status") or ""))
        return WebhookEventResult(
            external_transaction_id=tx_id,
            status=status,
            raw_payload=payload,
            idempotency_key=order_id or None,
        )

    def refund(
        self,
        *,
        external_transaction_id: str,
        amount: Decimal,
        currency: str,
        reason: str | None = None,
    ) -> bool:
        if not external_transaction_id or amount <= Decimal("0"):
            return False
        normalize_currency(currency)
        resp = self.client.refund_order(external_transaction_id, amount)
        return str(resp.get("result") or "").lower() != "error"
