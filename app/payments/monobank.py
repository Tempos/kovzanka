import base64
import json
import os
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.models import PaymentProvider, PaymentStatus
from app.payments.payments import (
    CheckoutSessionResult,
    PaymentError,
    PaymentGateway,
    WebhookEventResult,
    WebhookSignatureError,
)

MONOBANK_API_BASE_URL = "https://api.monobank.ua"
DEFAULT_PUBKEY_REFRESH_COOLDOWN_SECONDS = 60.0
CURRENCY_ISO_NUMERIC: dict[str, int] = {
    "UAH": 980,
    "USD": 840,
    "EUR": 978,
}


class MonobankConfigError(PaymentError):
    """Raised when Monobank configuration is missing or invalid."""


class MonobankApiError(PaymentError):
    """Raised when Monobank API returns an error or invalid response."""


@dataclass(frozen=True)
class MonobankInvoiceResult:
    invoice_id: str
    page_url: str
    raw_response: dict[str, Any]


def to_minor_units(amount: Decimal) -> int:
    quantized = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int((quantized * 100).to_integral_value(rounding=ROUND_HALF_UP))


def currency_to_iso_code(currency: str) -> int:
    code = currency.upper()
    if code not in CURRENCY_ISO_NUMERIC:
        raise MonobankConfigError(f"Unsupported currency for Monobank: {currency}")
    return CURRENCY_ISO_NUMERIC[code]


def map_monobank_status(status: str) -> PaymentStatus:
    normalized = status.lower()
    if normalized == "success":
        return PaymentStatus.PAID
    if normalized in {"failure", "expired"}:
        return PaymentStatus.FAILED
    if normalized == "reversed":
        return PaymentStatus.REFUNDED
    return PaymentStatus.PENDING


def _validate_redirect_url(redirect_url: str | None) -> str | None:
    if not redirect_url:
        return None
    parsed = urlparse(redirect_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise MonobankConfigError("Monobank redirectUrl must be a valid HTTPS URL")

    allowed_hosts_raw = os.getenv("MONOBANK_ALLOWED_REDIRECT_HOSTS", "")
    allowed_hosts = {h.strip().lower() for h in allowed_hosts_raw.split(",") if h.strip()}
    if not allowed_hosts:
        app_base = os.getenv("APP_BASE_URL", "")
        base_host = urlparse(app_base).hostname
        if base_host:
            allowed_hosts.add(base_host.lower())

    host = (parsed.hostname or "").lower()
    if allowed_hosts and host not in allowed_hosts:
        raise MonobankConfigError(f"Redirect host {host!r} is not in allowlist")
    return redirect_url


class MonobankClient:
    def __init__(
        self,
        token: str | None = None,
        base_url: str = MONOBANK_API_BASE_URL,
        timeout: float = 10.0,
        http_client: httpx.Client | None = None,
        pubkey_refresh_cooldown: float = DEFAULT_PUBKEY_REFRESH_COOLDOWN_SECONDS,
    ) -> None:
        resolved_token = token if token is not None else os.getenv("MONOBANK_TOKEN", "")
        if not resolved_token:
            raise MonobankConfigError("MONOBANK_TOKEN is not configured")
        self.token = resolved_token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._http_client = http_client
        self._cached_pubkey_pem: bytes | None = None
        self._last_pubkey_refresh_at: float = 0.0
        self._pubkey_refresh_cooldown = max(0.0, float(pubkey_refresh_cooldown))

    def _headers(self) -> dict[str, str]:
        return {
            "X-Token": self.token,
            "Content-Type": "application/json",
        }

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = urljoin(f"{self.base_url}/", path.lstrip("/"))
        if self._http_client is not None:
            resp = self._http_client.request(
                method,
                url,
                headers=self._headers(),
                json=json_body,
                params=params,
                timeout=self.timeout,
            )
        else:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.request(
                    method,
                    url,
                    headers=self._headers(),
                    json=json_body,
                    params=params,
                )

        if resp.status_code >= 400:
            raise MonobankApiError(f"Monobank API error ({resp.status_code}): {resp.text}")

        data = resp.json()
        if not isinstance(data, dict):
            raise MonobankApiError("Unexpected Monobank response format")
        return data

    def get_public_key_pem(self, *, force_refresh: bool = False) -> bytes:
        now = time.monotonic()
        if self._cached_pubkey_pem is not None:
            if not force_refresh:
                return self._cached_pubkey_pem
            if (now - self._last_pubkey_refresh_at) < self._pubkey_refresh_cooldown:
                return self._cached_pubkey_pem

        data = self._request_json("GET", "/api/merchant/pubkey")
        key_b64 = data.get("key")
        if not isinstance(key_b64, str) or not key_b64:
            raise MonobankApiError("Monobank public key missing in response")

        der_bytes = base64.b64decode(key_b64)
        pubkey = serialization.load_der_public_key(der_bytes)
        pem_bytes = pubkey.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        self._cached_pubkey_pem = pem_bytes
        self._last_pubkey_refresh_at = now
        return pem_bytes

    def verify_webhook_signature(self, raw_body: bytes, x_sign_b64: str | None) -> bool:
        if not x_sign_b64:
            raise WebhookSignatureError("Missing X-Sign header")

        try:
            signature = base64.b64decode(x_sign_b64)
        except Exception as exc:
            raise WebhookSignatureError("Invalid base64 in X-Sign header") from exc

        for refresh in (False, True):
            try:
                pem_bytes = self.get_public_key_pem(force_refresh=refresh)
                pubkey = serialization.load_pem_public_key(pem_bytes)
                if not isinstance(pubkey, ec.EllipticCurvePublicKey):
                    raise WebhookSignatureError("Unsupported Monobank public key type")
                pubkey.verify(signature, raw_body, ec.ECDSA(hashes.SHA256()))
                return True
            except InvalidSignature:
                if refresh:
                    raise WebhookSignatureError("Invalid Monobank webhook signature") from None
        return False

    def create_invoice(
        self,
        *,
        amount: Decimal,
        currency: str = "UAH",
        reference: str,
        destination: str | None = None,
        redirect_url: str | None = None,
        webhook_url: str | None = None,
    ) -> MonobankInvoiceResult:
        payload: dict[str, Any] = {
            "amount": to_minor_units(amount),
            "ccy": currency_to_iso_code(currency),
            "merchantPaymInfo": {
                "reference": reference,
                **({"destination": destination} if destination else {}),
            },
        }
        validated_redirect = _validate_redirect_url(redirect_url)
        if validated_redirect:
            payload["redirectUrl"] = validated_redirect
        if webhook_url:
            payload["webHookUrl"] = webhook_url

        data = self._request_json("POST", "/api/merchant/invoice/create", json_body=payload)
        invoice_id = data.get("invoiceId")
        page_url = data.get("pageUrl")
        if not isinstance(invoice_id, str) or not isinstance(page_url, str):
            raise MonobankApiError("Monobank invoice response missing invoiceId or pageUrl")

        return MonobankInvoiceResult(
            invoice_id=invoice_id,
            page_url=page_url,
            raw_response=data,
        )

    def cancel_invoice(
        self,
        invoice_id: str,
        ext_ref: str | None = None,
        amount: Decimal | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"invoiceId": invoice_id}
        if ext_ref:
            payload["extRef"] = ext_ref
        if amount is not None:
            payload["amount"] = to_minor_units(amount)
        return self._request_json("POST", "/api/merchant/invoice/cancel", json_body=payload)

    def refund_invoice(
        self,
        invoice_id: str,
        *,
        amount: Decimal,
        ext_ref: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "invoiceId": invoice_id,
            "amount": to_minor_units(amount),
        }
        if ext_ref:
            payload["extRef"] = ext_ref
        return self._request_json("POST", "/api/merchant/invoice/cancel", json_body=payload)


class MonobankGateway(PaymentGateway):
    provider = PaymentProvider.MONOBANK

    def __init__(
        self,
        client: MonobankClient | None = None,
        webhook_url: str | None = None,
        require_webhook_url: bool = True,
    ) -> None:
        self.client = client or MonobankClient()
        resolved_webhook_url = webhook_url if webhook_url is not None else os.getenv("MONOBANK_WEBHOOK_URL")
        self.webhook_url = resolved_webhook_url.strip() if isinstance(resolved_webhook_url, str) else None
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
            raise MonobankConfigError("MONOBANK_WEBHOOK_URL is required for Monobank checkout")

        invoice = self.client.create_invoice(
            amount=amount,
            currency=currency,
            reference=idempotency_key,
            destination=description,
            redirect_url=return_url,
            webhook_url=self.webhook_url,
        )
        return CheckoutSessionResult(
            external_session_id=invoice.invoice_id,
            checkout_url=invoice.page_url,
        )

    def verify_and_parse_webhook(
        self,
        *,
        headers: dict[str, str],
        body: bytes,
    ) -> WebhookEventResult:
        normalized_headers = {k.lower(): v for k, v in headers.items()}
        self.client.verify_webhook_signature(body, normalized_headers.get("x-sign"))

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PaymentError("Invalid JSON webhook payload") from exc

        invoice_id = str(payload.get("invoiceId") or "").strip()
        if not invoice_id:
            raise PaymentError("Missing invoiceId in Monobank webhook payload")

        reference = payload.get("reference")
        return WebhookEventResult(
            external_transaction_id=invoice_id,
            status=map_monobank_status(str(payload.get("status") or "")),
            raw_payload=payload,
            idempotency_key=reference if isinstance(reference, str) and reference else None,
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
        currency_to_iso_code(currency)
        self.client.refund_invoice(
            external_transaction_id,
            amount=amount,
            ext_ref=reason,
        )
        return True
