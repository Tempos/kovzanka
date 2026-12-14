import time

from fastapi.testclient import TestClient

import app.api.auth as auth_module
import app.api.db_admin as db_admin_module
from app.api.auth import get_password_hash, verify_password
from app.models import QueueItem, QueueStatus, SkateInventory, User
from tests.conftest import login_as, today_ticket_day


def _seed_admin_and_data(db_session):
    admin = User(username="admin", password=get_password_hash("admin-pass"), role="admin")
    staff = User(username="cashier1", password=get_password_hash("old-pass"), role="kasa1")
    inv = SkateInventory(size="39 (фігурні)", total_stock=5, maintenance_count=1, is_deleted=False)
    ticket = QueueItem(
        ticket_day=today_ticket_day(),
        ticket_number=101,
        phone="+380991112233",
        people_count=1,
        shoe_sizes=["39 (фігурні)"],
        status=QueueStatus.SERVED,
        duration_minutes=60,
    )
    db_session.add_all([admin, staff, inv, ticket])
    db_session.commit()
    db_session.refresh(admin)
    db_session.refresh(staff)
    db_session.refresh(inv)
    db_session.refresh(ticket)
    return admin, staff, inv, ticket


def test_session_ttl_expires_and_prunes_token(client: TestClient, db_session, monkeypatch):
    _seed_admin_and_data(db_session)
    login_as(client, "admin", "admin-pass")

    assert client.get("/api/db/tables").status_code == 200

    # Advance monotonic clock past SESSION_TTL_SECONDS
    future_now = time.monotonic() + auth_module.SESSION_TTL_SECONDS + 5
    monkeypatch.setattr(time, "monotonic", lambda: future_now)

    expired_res = client.get("/api/db/tables")
    assert expired_res.status_code == 401
    assert len(auth_module.ADMIN_SESSIONS) == 0


def test_read_only_sql_blocks_mutating_cte_and_pragma(client: TestClient, db_session):
    _, _, inv, _ = _seed_admin_and_data(db_session)
    login_as(client, "admin", "admin-pass")

    cte_write = client.post(
        "/api/db/query",
        json={
            "sql": (
                "WITH updated AS ("
                "UPDATE skate_inventory SET total_stock = 99 "
                f"WHERE id = {inv.id} RETURNING id"
                ") SELECT * FROM updated;"
            ),
            "read_only": True,
        },
    )
    assert cte_write.status_code == 400

    pragma_write = client.post(
        "/api/db/query",
        json={"sql": "PRAGMA cache_size = -8000;", "read_only": True},
    )
    assert pragma_write.status_code == 400

    db_session.refresh(inv)
    assert inv.total_stock == 5


def test_sql_write_with_returning_commits_changes(client: TestClient, db_session):
    _, _, inv, _ = _seed_admin_and_data(db_session)
    login_as(client, "admin", "admin-pass")

    res = client.post(
        "/api/db/query",
        json={
            "sql": (
                f"UPDATE skate_inventory SET maintenance_count = 2 WHERE id = {inv.id} RETURNING id, maintenance_count;"
            ),
            "read_only": False,
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["kind"] == "rows"
    assert body["rows"][0]["maintenance_count"] == 2

    db_session.expire_all()
    refreshed = db_session.get(SkateInventory, inv.id)
    assert refreshed is not None
    assert refreshed.maintenance_count == 2


def test_sql_query_caps_rows_at_max_sql_rows(client: TestClient, db_session, monkeypatch):
    _seed_admin_and_data(db_session)
    login_as(client, "admin", "admin-pass")
    monkeypatch.setattr(db_admin_module, "MAX_SQL_ROWS", 2)

    ticket_day = today_ticket_day()
    db_session.add_all(
        [
            QueueItem(
                ticket_day=ticket_day,
                ticket_number=102,
                people_count=1,
                shoe_sizes=["38"],
                status=QueueStatus.WAITING,
            ),
            QueueItem(
                ticket_day=ticket_day,
                ticket_number=103,
                people_count=1,
                shoe_sizes=["38"],
                status=QueueStatus.WAITING,
            ),
        ]
    )
    db_session.commit()

    res = client.post(
        "/api/db/query",
        json={"sql": "SELECT id, ticket_number FROM queue ORDER BY id ASC;", "read_only": True},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["kind"] == "rows"
    assert len(body["rows"]) == 2
    assert body["total"] == 2
    assert body["truncated"] is True


def test_update_row_syncs_people_count_validates_inventory_and_hashes_password(client: TestClient, db_session):
    _, staff, inv, ticket = _seed_admin_and_data(db_session)
    login_as(client, "admin", "admin-pass")

    # 1. Updating queue.shoe_sizes syncs people_count
    q_res = client.patch(
        f"/api/db/tables/queue/rows/{ticket.id}",
        json={"shoe_sizes": ["39 (фігурні)", "39 (фігурні)"]},
    )
    assert q_res.status_code == 200
    db_session.refresh(ticket)
    assert ticket.people_count == 2

    # 2. Inventory invariants: below in-use (2), maintenance > total_stock, or negative
    below_in_use = client.patch(
        f"/api/db/tables/skate_inventory/rows/{inv.id}",
        json={"total_stock": 1},
    )
    assert below_in_use.status_code == 422

    maint_too_high = client.patch(
        f"/api/db/tables/skate_inventory/rows/{inv.id}",
        json={"maintenance_count": 6},
    )
    assert maint_too_high.status_code == 422

    negative_stock = client.patch(
        f"/api/db/tables/skate_inventory/rows/{inv.id}",
        json={"total_stock": -1},
    )
    assert negative_stock.status_code == 422

    # Valid inventory update succeeds
    valid_inv = client.patch(
        f"/api/db/tables/skate_inventory/rows/{inv.id}",
        json={"total_stock": 6, "maintenance_count": 2},
    )
    assert valid_inv.status_code == 200
    db_session.refresh(inv)
    assert inv.total_stock == 6
    assert inv.maintenance_count == 2

    # 3. Password update hashes plain text so login works with new password
    pwd_res = client.patch(
        f"/api/db/tables/users/rows/{staff.id}",
        json={"password": "new-secret-password"},
    )
    assert pwd_res.status_code == 200
    db_session.refresh(staff)
    assert staff.password != "new-secret-password"
    assert verify_password("new-secret-password", staff.password)

    relogin_res = client.post(
        "/api/login",
        json={"username": "cashier1", "password": "new-secret-password"},
    )
    assert relogin_res.status_code == 200


def test_delete_inventory_row_soft_deletes_and_broadcasts_events(client: TestClient, db_session, monkeypatch):
    _, _, inv, _ = _seed_admin_and_data(db_session)
    login_as(client, "admin", "admin-pass")

    events: list[str] = []
    monkeypatch.setattr(db_admin_module, "_schedule_broadcast", lambda event: events.append(event))

    del_res = client.delete(f"/api/db/tables/skate_inventory/rows/{inv.id}")
    assert del_res.status_code == 200
    assert "INVENTORY_UPDATED" in events

    db_session.expire_all()
    soft_deleted = db_session.get(SkateInventory, inv.id)
    assert soft_deleted is not None
    assert soft_deleted.is_deleted is True

    events.clear()
    sql_res = client.post(
        "/api/db/query",
        json={
            "sql": "UPDATE queue SET comment = 'sync-test' WHERE id = 1;",
            "read_only": False,
        },
    )
    assert sql_res.status_code == 200
    assert "QUEUE_UPDATED" in events
