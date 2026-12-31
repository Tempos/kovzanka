import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import parse_qs, urlencode

import httpx

from app.models import PaymentProvider, PaymentStatus
from app.payments.payments import (
    CheckoutSessionResult,
    PaymentError,
    PaymentGateway,
    WebhookEventResult,
    WebhookSignatureError,
)

PORTMONE_GATEWAY_URL = "https://www.portmone.com.ua/gateway/"
SUPPORTED_CURRENCIES = {"UAH", "USD", "EUR"}


class PortmoneConfigError(PaymentError):
    """Raised when Portmone configuration is missing or invalid."""


class PortmoneApiError(PaymentError):
    """Raised when Portmone API returns an error or invalid response."""


@dataclass(frozen=True)
class PortmoneCheckoutData:
    checkout_url: str
    order_number: str
    params: dict[str, str]


def normalize_currency(currency: str) -> str:
    code = currency.strip().upper()
    if code not in SUPPORTED_CURRENCIES:
        raise PortmoneConfigError(f"Unsupported currency for Portmone: {currency}")
    return code


def format_amount(amount: Decimal) -> str:
    quantized = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if quantized <= Decimal("0"):
        raise PortmoneConfigError("Payment amount must be greater than zero")
    return f"{quantized:.2f}"


def map_portmone_status(status: str | None, result_code: str | None = None) -> PaymentStatus:
    normalized = (status or "").strip().upper()
    code = (result_code or "").strip().upper()

    if normalized in {"PAYED", "PAID", "SUCCESS", "APPROVED"} or code in {"0", "OK"}:
        return PaymentStatus.PAID
    if normalized in {"REJECTED", "FAILED", "ERROR", "DECLINED", "EXPIRED"}:
        return PaymentStatus.FAILED
    if normalized in {"REFUNDED", "RETURNED", "REVERSED"}:
        return PaymentStatus.REFUNDED
    return PaymentStatus.PENDING


def _extract_callback_payload(headers: dict[str, str], body: bytes) -> dict[str, Any]:
    text = body.decode("utf-8").strip()
    if not text:
        raise PaymentError("Empty Portmone webhook payload")

    content_type = {k.lower(): v for k, v in headers.items()}.get("content-type", "").lower()
    if "application/json" in content_type or text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PaymentError("Invalid JSON Portmone webhook payload") from exc
        if not isinstance(parsed, dict):
            raise PaymentError("Unexpected Portmone webhook JSON structure")
        return parsed

    form = parse_qs(text, keep_blank_values=False)
    return {k: v[0] for k, v in form.items() if v}


class PortmoneClient:
    def __init__(
        self,
        payee_id: str | None = None,
        login: str | None = None,
        password: str | None = None,
        webhook_secret: str | None = None,
        gateway_url: str = PORTMONE_GATEWAY_URL,
        refund_url: str | None = None,
        timeout: float = 10.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        resolved_payee = payee_id if payee_id is not None else os.getenv("PORTMONE_PAYEE_ID", "")
        if not resolved_payee:
            raise PortmoneConfigError("PORTMONE_PAYEE_ID is not configured")

        resolved_refund_url = refund_url if refund_url is not None else os.getenv("PORTMONE_REFUND_URL", "")
        self.payee_id = resolved_payee
        self.login = login if login is not None else os.getenv("PORTMONE_LOGIN", "")
        self.password = password if password is not None else os.getenv("PORTMONE_PASSWORD", "")
        self.webhook_secret = webhook_secret if webhook_secret is not None else os.getenv("PORTMONE_WEBHOOK_SECRET", "")
        self.gateway_url = gateway_url
        self.refund_url = resolved_refund_url.strip()
        self.timeout = timeout
        self._http_client = http_client

    def verify_webhook_signature(self, headers: dict[str, str], body: bytes, payload: dict[str, Any]) -> bool:
        if not self.webhook_secret:
            return True

        normalized_headers = {k.lower(): v for k, v in headers.items()}
        provided = (
            normalized_headers.get("x-signature")
            or normalized_headers.get("x-portmone-signature")
            or str(payload.get("signature") or "")
        ).strip()
        if not provided:
            raise WebhookSignatureError("Missing Portmone webhook signature")

        expected = hmac.new(self.webhook_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.lower(), provided.lower()):
            raise WebhookSignatureError("Invalid Portmone webhook signature")
        return True

    def build_checkout(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        description: str,
        success_url: str,
        failure_url: str,
        exp_time: str | None = None,
    ) -> PortmoneCheckoutData:
        params: dict[str, str] = {
            "payee_id": self.payee_id,
            "shop_order_number": order_number,
            "bill_amount": format_amount(amount),
            "curr": normalize_currency(currency),
            "description": description,
            "success_url": success_url,
            "failure_url": failure_url,
        }
        if exp_time:
            params["exp_time"] = exp_time

        sep = "&" if "?" in self.gateway_url else "?"
        checkout_url = f"{self.gateway_url}{sep}{urlencode(params)}"
        return PortmoneCheckoutData(
            checkout_url=checkout_url,
            order_number=order_number,
            params=params,
        )

    def refund_order(self, order_number: str, amount: Decimal, reason: str | None = None) -> dict[str, Any]:
        if not self.refund_url:
            raise PortmoneApiError("PORTMONE_REFUND_URL is not configured for automated refunds")
        if not self.login or not self.password:
            raise PortmoneConfigError("PORTMONE_LOGIN and PORTMONE_PASSWORD are required for refunds")

        request_body = {
            "payee": {
                "payeeId": self.payee_id,
                "login": self.login,
                "password": self.password,
            },
            "shopOrderNumber": order_number,
            "returnAmount": format_amount(amount),
            **({"reason": reason} if reason else {}),
        }

        if self._http_client is not None:
            resp = self._http_client.post(self.refund_url, json=request_body, timeout=self.timeout)
        else:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(self.refund_url, json=request_body)

        if resp.status_code >= 400:
            raise PortmoneApiError(f"Portmone refund error ({resp.status_code}): {resp.text}")

        data = resp.json()
        if not isinstance(data, dict):
            raise PortmoneApiError("Unexpected Portmone refund response format")
        return data


class PortmoneGateway(PaymentGateway):
    provider = PaymentProvider.PORTMONE

    def __init__(
        self,
        client: PortmoneClient | None = None,
        webhook_url: str | None = None,
        require_webhook_url: bool = False,
    ) -> None:
        self.client = client or PortmoneClient()
        resolved_webhook = webhook_url if webhook_url is not None else os.getenv("PORTMONE_WEBHOOK_URL")
        self.webhook_url = (
            resolved_webhook.strip() if isinstance(resolved_webhook, str) and resolved_webhook.strip() else None
        )
        self.require_webhook_url = require_webhook_url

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
            raise PortmoneConfigError("PORTMONE_WEBHOOK_URL is required for Portmone checkout")

        order_number = idempotency_key[:64]
        checkout = self.client.build_checkout(
            order_number=order_number,
            amount=amount,
            currency=currency,
            description=description,
            success_url=return_url,
            failure_url=cancel_url,
        )
        return CheckoutSessionResult(
            external_session_id=order_number,
            checkout_url=checkout.checkout_url,
        )

    def verify_and_parse_webhook(self, *, headers: dict[str, str], body: bytes) -> WebhookEventResult:
        payload = _extract_callback_payload(headers, body)
        self.client.verify_webhook_signature(headers, body, payload)

        order_number = str(
            payload.get("SHOPORDERNUMBER") or payload.get("shop_order_number") or payload.get("order_number") or ""
        ).strip()
        tx_id = str(payload.get("BILL_ID") or payload.get("bill_id") or order_number).strip()
        if not tx_id:
            raise PaymentError("Missing bill_id/order_number in Portmone callback")

        raw_status = payload.get("status") or payload.get("STATUS")
        result_code = payload.get("RESULT") or payload.get("result")
        status = map_portmone_status(
            str(raw_status) if raw_status is not None else None,
            str(result_code) if result_code is not None else None,
        )

        return WebhookEventResult(
            external_transaction_id=tx_id,
            status=status,
            raw_payload=payload,
            idempotency_key=order_number or None,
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
        resp = self.client.refund_order(external_transaction_id, amount, reason=reason)
        status_val = str(resp.get("status") or resp.get("result") or "").upper()
        return status_val not in {"ERROR", "FAILED", "REJECTED"}
