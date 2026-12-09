import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.api.queue as queue_api_module
import app.bot as bot_module
from app.api.auth import verify_kasa1, verify_kasa2
from app.bot import contact_handler, try_send_session_reminder
from app.inventory import process_range_expansion, revert_unfulfillable_calling_tickets
from app.models import QueueItem, QueueStatus, SkateInventory
from app.stats import build_statistics
from main import app


def _set_queue_now(monkeypatch, dt: datetime):
    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return dt.replace(tzinfo=None)
            return dt.astimezone(tz)

    monkeypatch.setattr(queue_api_module, "datetime", _DT)


def test_update_ticket_details_shifts_session_end_and_clears_issue_note(client: TestClient, db_session):
    app.dependency_overrides[verify_kasa2] = lambda: True
    try:
        start = datetime.now(timezone.utc).replace(tzinfo=None)
        end = start + timedelta(minutes=70)
        item = QueueItem(
            ticket_number=601,
            phone="380991110001",
            people_count=1,
            shoe_sizes=["37 (фігурні)"],
            status=QueueStatus.SERVED,
            duration_minutes=60,
            session_start=start,
            session_end=end,
            issue_status="warning",
            issue_note="Стара примітка",
        )
        db_session.add(item)
        db_session.commit()

        res = client.patch(
            f"/api/queue/{item.id}",
            json={
                "duration_minutes": 90,
                "shoe_sizes": ["37 (фігурні)", "38 (фігурні)"],
                "issue_status": None,
                "issue_note": "Має бути очищено",
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["duration_minutes"] == 90
        assert body["people_count"] == 2
        assert body["issue_status"] is None
        assert body["issue_note"] is None

        db_session.refresh(item)
        assert item.session_end == end + timedelta(minutes=30)
    finally:
        app.dependency_overrides.pop(verify_kasa2, None)


def test_skip_lacing_and_stop_resume_timer_adjust_session_end(client: TestClient, db_session, monkeypatch):
    app.dependency_overrides[verify_kasa2] = lambda: True
    try:
        t0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
        # Duration 60m + 5m entry lacing + 5m exit unlacing = 70m total window
        item = QueueItem(
            ticket_number=602,
            phone="380991110002",
            people_count=1,
            shoe_sizes=["38 (фігурні)"],
            status=QueueStatus.SERVED,
            duration_minutes=60,
            session_start=t0.replace(tzinfo=None),
            session_end=(t0 + timedelta(minutes=70)).replace(tzinfo=None),
        )
        db_session.add(item)
        db_session.commit()

        # At t0 + 2m, entry lacing (first 5m) is still active -> skip-lacing moves end to (t0+2m) + 65m
        t_skip = t0 + timedelta(minutes=2)
        _set_queue_now(monkeypatch, t_skip)
        skip_res = client.post(f"/api/queue/{item.id}/skip-lacing")
        assert skip_res.status_code == 200
        db_session.refresh(item)
        expected_after_skip = (t_skip + timedelta(minutes=65)).replace(tzinfo=None)
        assert item.session_end == expected_after_skip

        # At t_skip + 10m, pause timer
        t_pause = t_skip + timedelta(minutes=10)
        _set_queue_now(monkeypatch, t_pause)
        pause_res = client.post(f"/api/queue/{item.id}/stop-timer")
        assert pause_res.status_code == 200
        db_session.refresh(item)
        assert item.overtime_stopped_at is not None

        # At t_pause + 7m, resume timer -> session_end shifts forward by 7m
        t_resume = t_pause + timedelta(minutes=7)
        _set_queue_now(monkeypatch, t_resume)
        resume_res = client.post(f"/api/queue/{item.id}/stop-timer")
        assert resume_res.status_code == 200
        db_session.refresh(item)
        assert item.overtime_stopped_at is None
        assert item.session_end == expected_after_skip + timedelta(minutes=7)

        # Calling skip-lacing after entry lacing window already ended returns 409
        t_late = t_resume + timedelta(minutes=10)
        _set_queue_now(monkeypatch, t_late)
        late_res = client.post(f"/api/queue/{item.id}/skip-lacing")
        assert late_res.status_code == 409
    finally:
        app.dependency_overrides.pop(verify_kasa2, None)


def test_cancel_cleans_duplicate_prefix_and_revert_handles_returned_and_cancelled(
    client: TestClient, db_session
):
    app.dependency_overrides[verify_kasa2] = lambda: True
    try:
        item = QueueItem(
            ticket_number=603,
            phone="380991110003",
            people_count=1,
            shoe_sizes=["39 (фігурні)"],
            status=QueueStatus.SERVED,
            comment="[СКАСОВАНО] Стара причина | Початковий коментар",
        )
        db_session.add(item)
        db_session.commit()

        cancel_res = client.post(f"/api/queue/{item.id}/cancel", json={"reason": "Нова причина"})
        assert cancel_res.status_code == 200
        db_session.refresh(item)
        assert item.status == QueueStatus.CANCELLED
        assert item.comment == "[СКАСОВАНО] Нова причина | Початковий коментар"

        rev_cancelled = client.post(f"/api/queue/{item.id}/revert")
        assert rev_cancelled.status_code == 200
        assert rev_cancelled.json()["status"] == QueueStatus.WAITING.value

        item.status = QueueStatus.RETURNED
        item.returned_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db_session.commit()

        rev_returned = client.post(f"/api/queue/{item.id}/revert")
        assert rev_returned.status_code == 200
        db_session.refresh(item)
        assert item.status == QueueStatus.SERVED
        assert item.returned_at is None
    finally:
        app.dependency_overrides.pop(verify_kasa2, None)


def test_extend_resets_reminder_when_remaining_exceeds_five_minutes(
    client: TestClient, db_session, monkeypatch
):
    app.dependency_overrides[verify_kasa2] = lambda: True
    try:
        now = datetime(2026, 12, 8, 14, 0, 0, tzinfo=timezone.utc)
        _set_queue_now(monkeypatch, now)

        item = QueueItem(
            ticket_number=604,
            phone="380991110004",
            people_count=1,
            shoe_sizes=["40 (фігурні)"],
            status=QueueStatus.SERVED,
            duration_minutes=60,
            session_end=(now + timedelta(minutes=2)).replace(tzinfo=None),
            reminder_sent=True,
        )
        db_session.add(item)
        db_session.commit()

        res = client.patch(f"/api/queue/{item.id}/extend", json={"minutes": 15})
        assert res.status_code == 200
        db_session.refresh(item)
        assert item.reminder_sent is False
    finally:
        app.dependency_overrides.pop(verify_kasa2, None)


def test_session_reminder_respects_five_minute_unlacing_buffer_and_contact_linking(
    db_session, monkeypatch
):
    async def _run():
        sent_messages: list[tuple[str, str]] = []

        async def _fake_send(chat_id: str, text: str):
            sent_messages.append((chat_id, text))

        monkeypatch.setattr(bot_module, "send_telegram_notification", _fake_send)

        # session_end is 12:00; skating_end (5m exit buffer) is 11:55.
        # At 11:51, remaining skating time is 4m (240s) -> within (0, 300s].
        session_end = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
        item = QueueItem(
            ticket_number=701,
            phone="+38 (099) 444-55-66",
            people_count=1,
            shoe_sizes=["38 (фігурні)"],
            status=QueueStatus.SERVED,
            session_end=session_end.replace(tzinfo=None),
            telegram_chat_id="987654321",
            reminder_sent=False,
        )
        db_session.add(item)
        db_session.commit()

        # Too early (10m before skating_end -> 15m before session_end)
        assert await try_send_session_reminder(db_session, item, session_end - timedelta(minutes=15)) is False
        assert sent_messages == []

        # Inside 5m skating window before session_end (4m before skating_end -> 9m before session_end)
        assert await try_send_session_reminder(db_session, item, session_end - timedelta(minutes=9)) is True
        assert len(sent_messages) == 1
        assert item.reminder_sent is True

        # Second call does not duplicate
        assert await try_send_session_reminder(db_session, item, session_end - timedelta(minutes=9)) is False
        assert len(sent_messages) == 1

        # Contact handler links matching normalized phone (last 9 digits) to active tickets
        ticket_waiting = QueueItem(
            ticket_number=702,
            phone="+380994445566",
            people_count=1,
            shoe_sizes=["39 (фігурні)"],
            status=QueueStatus.WAITING,
            telegram_chat_id=None,
        )
        db_session.add(ticket_waiting)
        db_session.commit()

        replies: list[str] = []

        class _FakeMessage:
            def __init__(self, phone_number: str):
                self.contact = SimpleNamespace(phone_number=phone_number)

            async def reply_text(self, text: str, reply_markup=None):
                replies.append(text)

        monkeypatch.setattr(bot_module, "SessionLocal", lambda: db_session)
        monkeypatch.setattr(db_session, "close", lambda: None)

        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=111),
            effective_chat=SimpleNamespace(id=555000111),
            message=_FakeMessage("+380994445566"),
        )
        await contact_handler(update, SimpleNamespace())

        db_session.refresh(ticket_waiting)
        assert ticket_waiting.telegram_chat_id == "555000111"
        assert len(replies) >= 1
        assert any("702" in r for r in replies)

    asyncio.run(_run())


def test_range_expansion_and_oldest_calling_ticket_priority(client: TestClient, db_session):
    # Soft-deleted size restored by range expansion
    deleted_inv = SkateInventory(size="26 (фігурні)", total_stock=0, maintenance_count=0, is_deleted=True)
    db_session.add(deleted_inv)
    db_session.commit()

    res = process_range_expansion(db_session, "26-27", " (фігурні)", total_stock=4)
    assert res == {"success": True, "created_count": 2}
    db_session.expire_all()
    restored_26 = db_session.query(SkateInventory).filter(SkateInventory.size == "26 (фігурні)").first()
    assert restored_26 is not None and restored_26.is_deleted is False

    with pytest.raises(Exception):
        process_range_expansion(db_session, "30-28", " (фігурні)", total_stock=3)

    # Reuse the "27 (фігурні)" row created by process_range_expansion:
    # ticket A called earlier (4 pairs) stays CALLING; ticket B called later (2 pairs) reverts to WAITING.
    inv27 = db_session.query(SkateInventory).filter(SkateInventory.size == "27 (фігурні)").first()
    assert inv27 is not None
    inv27.total_stock = 4
    inv27.maintenance_count = 0
    inv27.is_deleted = False

    t_earlier = QueueItem(
        ticket_number=801,
        people_count=4,
        shoe_sizes=["27 (фігурні)"] * 4,
        status=QueueStatus.CALLING,
        called_at=datetime(2026, 12, 8, 10, 0, 0),
    )
    t_later = QueueItem(
        ticket_number=802,
        people_count=2,
        shoe_sizes=["27 (фігурні)"] * 2,
        status=QueueStatus.CALLING,
        called_at=datetime(2026, 12, 8, 10, 5, 0),
    )
    db_session.add_all([t_earlier, t_later])
    db_session.commit()

    assert revert_unfulfillable_calling_tickets(db_session) is True
    db_session.refresh(t_earlier)
    db_session.refresh(t_later)
    assert t_earlier.status == QueueStatus.CALLING
    assert t_later.status == QueueStatus.WAITING

    # Public status endpoint returns status & wait estimate
    app.dependency_overrides[verify_kasa1] = lambda: True
    try:
        created = client.post(
            "/api/queue",
            json={"phone": "380997778899", "shoe_sizes": ["27 (фігурні)"], "duration_minutes": 60},
        )
        assert created.status_code == 200
        token = created.json()["tracking_token"]
        status_res = client.get(f"/api/public/status/{token}")
        assert status_res.status_code == 200
        assert status_res.json()["ticket_number"] == created.json()["ticket_number"]
    finally:
        app.dependency_overrides.pop(verify_kasa1, None)


def test_build_statistics_kpis_and_size_analysis(db_session):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    inv = SkateInventory(size="41 (фігурні)", total_stock=3, maintenance_count=1, is_deleted=False)
    # 3 waiting + 1 served = 4 concurrent demand against 2 usable_stock -> queue_shortage / period_deficit
    t1 = QueueItem(
        ticket_number=901,
        people_count=1,
        shoe_sizes=["41 (фігурні)"],
        status=QueueStatus.SERVED,
        duration_minutes=60,
        session_start=now - timedelta(minutes=80),
        session_end=now - timedelta(minutes=10),  # overdue
        created_at=now - timedelta(minutes=90),
    )
    t2 = QueueItem(
        ticket_number=902,
        people_count=2,
        shoe_sizes=["41 (фігурні)", "41 (фігурні)"],
        status=QueueStatus.WAITING,
        created_at=now - timedelta(minutes=15),
    )
    t3 = QueueItem(
        ticket_number=903,
        people_count=1,
        shoe_sizes=["41 (фігурні)"],
        status=QueueStatus.WAITING,
        created_at=now - timedelta(minutes=5),
    )
    db_session.add_all([inv, t1, t2, t3])
    db_session.commit()

    stats = build_statistics(db_session, period="today")
    assert stats["kpis"]["tickets_count"] == 3
    assert stats["kpis"]["guests_count"] == 4
    assert stats["kpis"]["total_stock"] == 3
    assert stats["kpis"]["total_maintenance"] == 1
    assert stats["extra"]["overdue_count"] == 1

    row_41 = next((r for r in stats["extra"]["size_analysis"] if r["group_key"] == "41|fig"), None)
    assert row_41 is not None
    assert row_41["usable_stock"] == 2
    assert row_41["in_use"] == 1
    assert row_41["waiting_count"] == 3
    assert row_41["priority"] == "high"
