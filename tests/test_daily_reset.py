from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.api.queue as queue_mod
from app.api.auth import verify_kasa1
from app.models import QueueItem, QueueStatus
from main import app
from tests.conftest import TestSessionLocal, today_ticket_day


@pytest.fixture(autouse=True)
def _allow_kasa1_and_mock_broadcast(monkeypatch):
    app.dependency_overrides[verify_kasa1] = lambda: True
    monkeypatch.setattr(queue_mod.manager, "broadcast", AsyncMock())
    try:
        yield
    finally:
        app.dependency_overrides.pop(verify_kasa1, None)


def _seed_ticket(
    db,
    ticket_number: int,
    created_at_utc_naive: datetime,
    ticket_day: str | None = None,
) -> QueueItem:
    item = QueueItem(
        ticket_day=ticket_day or today_ticket_day(created_at_utc_naive),
        ticket_number=ticket_number,
        people_count=1,
        shoe_sizes=["42"],
        duration_minutes=60,
        status=QueueStatus.WAITING,
        created_at=created_at_utc_naive,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def test_today_midnight_utc_naive_kyiv_winter():
    # 2026-12-14 23:59 EET (UTC+2) == 2026-12-14 21:59 UTC
    # Local midnight for Dec 14 EET is 2026-12-13 22:00 UTC
    before_midnight = datetime(2026, 12, 14, 21, 59, 0, tzinfo=timezone.utc)
    assert queue_mod._today_midnight_utc_naive(before_midnight) == datetime(2026, 12, 13, 22, 0, 0)

    # 2 minutes later: 2026-12-15 00:01 EET (UTC+2) == 2026-12-14 22:01 UTC
    # Local midnight for Dec 15 EET is 2026-12-14 22:00 UTC
    after_midnight = datetime(2026, 12, 14, 22, 1, 0, tzinfo=timezone.utc)
    assert queue_mod._today_midnight_utc_naive(after_midnight) == datetime(2026, 12, 14, 22, 0, 0)


def test_today_midnight_utc_naive_kyiv_summer_dst():
    # 2026-07-01 01:00 EEST (UTC+3) == 2026-06-30 22:00 UTC
    # Local midnight for July 1 EEST is 2026-06-30 21:00 UTC
    after_midnight_summer = datetime(2026, 6, 30, 22, 0, 0, tzinfo=timezone.utc)
    assert queue_mod._today_midnight_utc_naive(after_midnight_summer) == datetime(2026, 6, 30, 21, 0, 0)


def test_create_queue_increments_within_same_day(client: TestClient):
    payload = {"shoe_sizes": ["40", "41"], "duration_minutes": 60}

    r1 = client.post("/api/queue", json=payload)
    assert r1.status_code == 200
    assert r1.json()["ticket_number"] == 101

    r2 = client.post("/api/queue", json=payload)
    assert r2.status_code == 200
    assert r2.json()["ticket_number"] == 102


def test_create_queue_resets_to_101_after_local_midnight(client: TestClient, db_session, monkeypatch):
    # Yesterday in Kyiv (2026-12-14 18:00 EET = 16:00 UTC) had tickets up to #142
    _seed_ticket(db_session, 101, datetime(2026, 12, 14, 10, 0, 0), ticket_day="2026-12-14")
    _seed_ticket(db_session, 142, datetime(2026, 12, 14, 16, 0, 0), ticket_day="2026-12-14")

    # Simulate current time just after Kyiv midnight: 2026-12-15 00:05 EET (2026-12-14 22:05 UTC)
    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = datetime(2026, 12, 14, 22, 5, 0, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    monkeypatch.setattr(queue_mod, "datetime", FakeDateTime)

    r1 = client.post("/api/queue", json={"shoe_sizes": ["39"], "duration_minutes": 60})
    assert r1.status_code == 200
    assert r1.json()["ticket_number"] == 101

    r2 = client.post("/api/queue", json={"shoe_sizes": ["43"], "duration_minutes": 60})
    assert r2.status_code == 200
    assert r2.json()["ticket_number"] == 102


def test_create_queue_retries_on_integrity_error(client: TestClient, db_session, monkeypatch):
    now_utc_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    today_day = today_ticket_day(now_utc_naive)
    _seed_ticket(db_session, 101, now_utc_naive, ticket_day=today_day)

    original_commit = Session.commit
    race_state = {"triggered": False, "attempts": 0}

    def flaky_commit(self):
        has_new_queue_item = any(isinstance(obj, QueueItem) for obj in self.new)
        if has_new_queue_item and not race_state["triggered"]:
            race_state["triggered"] = True
            race_state["attempts"] += 1
            self.rollback()
            other_db = TestSessionLocal()
            try:
                other_db.add(
                    QueueItem(
                        ticket_day=today_day,
                        ticket_number=102,
                        people_count=1,
                        shoe_sizes=["40"],
                        duration_minutes=60,
                        status=QueueStatus.WAITING,
                        created_at=now_utc_naive,
                    )
                )
                other_db.commit()
            finally:
                other_db.close()
            raise IntegrityError("simulated race", params=None, orig=Exception("duplicate"))

        if has_new_queue_item and race_state["triggered"]:
            race_state["attempts"] += 1

        return original_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)

    res = client.post("/api/queue", json={"shoe_sizes": ["42"], "duration_minutes": 60})
    assert res.status_code == 200
    assert res.json()["ticket_number"] == 103
    assert race_state["triggered"] is True
    assert race_state["attempts"] >= 2
