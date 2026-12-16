from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from app import bot
from app.i18n import DEFAULT_LOCALE, LOCALE_COOKIE_NAME, load_catalog, normalize_locale, resolve_locale, t
from app.models import QueueItem, QueueStatus
from main import app


def test_normalize_locale_skips_empty_comma_segments():
    assert normalize_locale(" , en-US , ") == "en"


def test_resolve_locale_uses_accept_language_when_no_query_or_cookie():
    request = Request(
        {
            "type": "http",
            "query_string": b"",
            "headers": [(b"accept-language", b"en-GB,en;q=0.8")],
        }
    )
    assert resolve_locale(request) == "en"


def test_t_missing_key_in_default_locale_returns_key():
    assert t("totally.missing.default_key", locale="uk") == "totally.missing.default_key"


def test_t_invalid_format_spec_returns_template(monkeypatch):
    load_catalog.cache_clear()
    monkeypatch.setattr("app.i18n.load_catalog", lambda _locale: {"test": {"bad_fmt": "{count:d}"}})
    assert t("test.bad_fmt", locale="uk", count="not-an-int") == "{count:d}"
    load_catalog.cache_clear()


def test_t_nested_missing_segment_returns_key():
    assert t("payment.nonexistent.nested_key", locale="en") == "payment.nonexistent.nested_key"
    assert t("payment.nonexistent.nested_key", locale="uk") == "payment.nonexistent.nested_key"


def test_load_catalog_missing_file_falls_back_to_default(monkeypatch, tmp_path):
    load_catalog.cache_clear()
    monkeypatch.setattr("app.i18n.LOCALES_DIR", tmp_path)
    default_file = tmp_path / f"{DEFAULT_LOCALE}.json"
    default_file.write_text('{"payment": {"pay_now": "Fallback Pay"}}', encoding="utf-8")

    data = load_catalog("en")
    assert data["payment"]["pay_now"] == "Fallback Pay"
    load_catalog.cache_clear()


def test_normalize_locale_handles_tags_and_fallbacks():
    assert normalize_locale("uk") == "uk"
    assert normalize_locale("uk-UA,uk;q=0.9,en-US;q=0.8") == "uk"
    assert normalize_locale("en-US,en;q=0.9") == "en"
    assert normalize_locale("fr-FR,de;q=0.8") is None
    assert normalize_locale(None) is None
    assert normalize_locale("") is None


def test_translate_interpolation_and_fallback():
    assert t("common.ticket_number", locale="uk", number=42) == "Квиток #42"
    assert t("common.ticket_number", locale="en", number=42) == "Ticket #42"
    # Missing placeholder kwarg safely returns unformatted template rather than crashing
    assert t("common.ticket_number", locale="en") == "Ticket #{number}"
    # Unknown key returns the key itself
    assert t("does.not.exist", locale="en") == "does.not.exist"


def test_i18n_catalog_endpoint_and_cookie_middleware():
    client = TestClient(app)

    res_en = client.get("/api/i18n/en.json")
    assert res_en.status_code == 200
    assert res_en.headers["cache-control"] == "public, max-age=300"
    assert res_en.json()["payment"]["pay_now"] == "Pay now"

    res_uk = client.get("/api/i18n/uk.json")
    assert res_uk.status_code == 200
    assert res_uk.json()["payment"]["pay_now"] == "Оплатити"

    # Unsupported locale falls back to default catalog
    res_fallback = client.get("/api/i18n/xx.json")
    assert res_fallback.status_code == 200
    assert res_fallback.json()["payment"]["pay_now"] == "Оплатити"

    # Query param ?lang=en sets locale cookie
    res_lang = client.get("/api/i18n/en.json?lang=en")
    assert res_lang.cookies.get(LOCALE_COOKIE_NAME) == "en"


@pytest.mark.anyio
async def test_bot_session_reminder_uses_ticket_locale(db_session):
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    # session_end is 9 minutes away -> skating_end (minus 5m unlacing buffer) is 4 minutes away (<= 300s)
    item = QueueItem(
        ticket_number=205,
        people_count=1,
        shoe_sizes=["42"],
        status=QueueStatus.SERVED,
        telegram_chat_id="999888777",
        session_end=now + timedelta(minutes=9),
        reminder_sent=False,
    )
    if hasattr(item, "locale"):
        item.locale = "en"

    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)

    with patch.object(bot, "send_telegram_notification", new=AsyncMock()) as mock_send:
        sent = await bot.try_send_session_reminder(db_session, item, now=now)
        assert sent is True
        assert item.reminder_sent is True
        mock_send.assert_awaited_once()
        chat_id, msg = mock_send.await_args.args
        assert chat_id == "999888777"
        expected_locale = getattr(item, "locale", None) or DEFAULT_LOCALE
        assert msg == t("bot.session_ending_soon", locale=expected_locale, number=205)


def test_locale_cookie_precedence_and_query_override(client):
    client.cookies.set(LOCALE_COOKIE_NAME, "en")
    res_cookie = client.get("/api/i18n/en.json")
    assert res_cookie.status_code == 200
    assert res_cookie.json()["payment"]["pay_now"] == "Pay now"

    res_override = client.get("/api/i18n/uk.json?lang=uk")
    assert res_override.status_code == 200
    assert res_override.cookies.get(LOCALE_COOKIE_NAME) == "uk"
    assert res_override.json()["payment"]["pay_now"] == "Оплатити"


def test_invalid_locale_cookie_falls_back_to_default(client):
    client.cookies.set(LOCALE_COOKIE_NAME, "invalid-locale")
    res = client.get("/api/i18n/uk.json")
    assert res.status_code == 200
    assert res.json()["payment"]["pay_now"] == "Оплатити"


def test_catalog_keys_match_between_uk_and_en(client):
    def _collect_keys(obj, prefix=""):
        keys = set()
        if isinstance(obj, dict):
            for k, v in obj.items():
                full = f"{prefix}.{k}" if prefix else str(k)
                keys.add(full)
                keys.update(_collect_keys(v, full))
        return keys

    uk_keys = _collect_keys(client.get("/api/i18n/uk.json").json())
    en_keys = _collect_keys(client.get("/api/i18n/en.json").json())
    assert uk_keys == en_keys


@pytest.mark.anyio
async def test_bot_session_reminder_skips_if_already_sent(db_session):
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    item = QueueItem(
        ticket_number=206,
        people_count=1,
        shoe_sizes=["42"],
        status=QueueStatus.SERVED,
        telegram_chat_id="999888777",
        session_end=now + timedelta(minutes=8),
        reminder_sent=True,
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)

    with patch.object(bot, "send_telegram_notification", new=AsyncMock()) as mock_send:
        sent = await bot.try_send_session_reminder(db_session, item, now=now)
        assert sent is False
        mock_send.assert_not_awaited()
