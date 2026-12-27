from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.inventory import _resolve_size_key, calculate_live_inventory
from app.models import QueueItem, QueueStatus, SkateInventory

PeriodKey = Literal["today", "7d", "30d", "all"]

try:
    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except ZoneInfoNotFoundError:
    KYIV_TZ = timezone(timedelta(hours=2))

ACTIVE_STATUSES = {
    QueueStatus.WAITING,
    QueueStatus.CALLING,
    QueueStatus.SERVED,
}

# Non-canceled tickets represent real skate demand;
# canceled tickets are tracked separately as a potential drop-off / friction signal.
DEMAND_STATUSES = {
    QueueStatus.WAITING,
    QueueStatus.CALLING,
    QueueStatus.SERVED,
    QueueStatus.RETURNED,
}

WAITING_QUEUE_STATUSES = {
    QueueStatus.WAITING,
    QueueStatus.CALLING,
}

LACING_BUFFER = 10  # 5m entry lacing + 5m exit unlacing in queue.py


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _as_kyiv(dt: datetime | None) -> datetime | None:
    utc_dt = _as_utc(dt)
    return utc_dt.astimezone(KYIV_TZ) if utc_dt else None


def _parse_iso_date(raw: str | None, field_name: str) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Невірний формат {field_name} (очікується YYYY-MM-DD)",
        ) from exc


def _period_start(period: PeriodKey, now_kyiv: datetime) -> datetime | None:
    if period == "today":
        return now_kyiv.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "7d":
        return now_kyiv - timedelta(days=7)
    return now_kyiv - timedelta(days=30) if period == "30d" else None


def _is_hockey_size(size_label: str) -> bool:
    low = size_label.lower()
    return "хок" in low or "hok" in low


def _normalize_size_group_key(raw_label: str) -> tuple[str, str]:
    """Normalize size + category into a canonical grouping key and display label.

    Examples:
      "38 (фігурні)" / "38 фіг." -> ("38|fig", "38 (фігурні)")
      "42 (хокейні)" / "42 хок." -> ("42|hok", "42 (хокейні)")
    """
    cleaned = " ".join(str(raw_label or "").strip().split())
    is_hok = _is_hockey_size(cleaned)
    cat_tag = "hok" if is_hok else "fig"
    cat_label = "хокейні" if is_hok else "фігурні"

    num_part = ""
    for ch in cleaned:
        if ch.isdigit() or ch == ".":
            num_part += ch
        elif num_part:
            break
    num_norm = num_part.rstrip(".") if num_part else cleaned.lower()
    display = f"{num_norm} ({cat_label})" if num_norm else cleaned
    return f"{num_norm}|{cat_tag}", display


def _is_overdue(item: QueueItem, now_utc: datetime) -> bool:
    if item.status != QueueStatus.SERVED:
        return False
    if item.overtime_stopped_at is not None:
        return False

    end_utc = _as_utc(item.session_end)
    if end_utc is None:
        start_utc = _as_utc(item.session_start) or _as_utc(item.created_at)
        if start_utc is None:
            return False
        duration = item.duration_minutes or 60
        end_utc = start_utc + timedelta(minutes=LACING_BUFFER + duration)

    return now_utc > end_utc


def _wait_to_ice_minutes(item: QueueItem) -> float | None:
    created_utc = _as_utc(item.created_at)
    start_utc = _as_utc(item.session_start)
    if not created_utc or not start_utc or start_utc < created_utc:
        return None
    return round((start_utc - created_utc).total_seconds() / 60.0, 1)


def _ticket_cycle_minutes(item: QueueItem) -> float | None:
    if item.status != QueueStatus.RETURNED:
        return None
    created_utc = _as_utc(item.created_at)
    returned_utc = _as_utc(getattr(item, "returned_at", None))
    if not created_utc or not returned_utc or returned_utc < created_utc:
        return None
    return round((returned_utc - created_utc).total_seconds() / 60.0, 1)


def _serialize_ticket_row(item: QueueItem, now_utc: datetime) -> dict:
    created_kyiv = _as_kyiv(item.created_at)
    end_kyiv = _as_kyiv(item.session_end)

    status_val = item.status.value if hasattr(item.status, "value") else str(item.status)
    sizes = [str(s).strip() for s in (item.shoe_sizes or []) if str(s).strip()]

    return {
        "id": item.id,
        "ticket_number": item.ticket_number,
        "tracking_token": item.tracking_token,
        "phone": item.phone or "",
        "people_count": item.people_count or len(sizes),
        "shoe_sizes": sizes,
        "status": status_val,
        "duration_minutes": item.duration_minutes or 60,
        "created_at": created_kyiv.strftime("%d.%m %H:%M") if created_kyiv else "—",
        "created_iso": created_kyiv.date().isoformat() if created_kyiv else None,
        "session_end": end_kyiv.strftime("%H:%M") if end_kyiv else "—",
        "wait_minutes": _wait_to_ice_minutes(item),
        "cycle_minutes": _ticket_cycle_minutes(item),
        "is_overdue": _is_overdue(item, now_utc),
        "is_stopped": item.overtime_stopped_at is not None,
        "issue_status": item.issue_status or "",
        "issue_note": item.issue_note or "",
        "comment": item.comment or "",
        "has_telegram": bool(item.telegram_chat_id),
    }


def _build_size_analysis(
    items: list[QueueItem],
    active_items: list[QueueItem],
    inventory_rows: list[SkateInventory],
    live_inventory: dict,
    overdue_pairs_by_key: Counter[str],
) -> list[dict]:
    """Build a unified owner/maintainer size demand & deficit table for the period.

    Key formulas per normalized size + category:
      usable_stock   = max(0, total_stock - maintenance_count)
      load_ratio     = demand_count / max(1, usable_stock) (historical turnover)
      period_deficit = max(0, (waiting_count + in_use) - usable_stock)
      queue_shortage = max(0, waiting_count - available)
    """
    live_by_group: dict[str, dict[str, int]] = defaultdict(lambda: {"available": 0, "in_use": 0})
    for raw_key, entry in (live_inventory or {}).items():
        g_key, _ = _normalize_size_group_key(str(raw_key))
        if not g_key:
            continue
        live_by_group[g_key]["available"] += int((entry or {}).get("available", 0))
        live_by_group[g_key]["in_use"] += int((entry or {}).get("in_use", 0))

    overdue_by_group: Counter[str] = Counter()
    for raw_key, cnt in (overdue_pairs_by_key or {}).items():
        g_key, _ = _normalize_size_group_key(str(raw_key))
        if g_key:
            overdue_by_group[g_key] += int(cnt or 0)

    stock_by_group: dict[str, dict] = {}
    for row in inventory_rows:
        g_key, g_label = _normalize_size_group_key(row.size)
        if g_key not in stock_by_group:
            live_vals = live_by_group.get(g_key, {"available": 0, "in_use": 0})
            stock_by_group[g_key] = {
                "group_key": g_key,
                "size": g_label,
                "total_stock": 0,
                "maintenance_count": 0,
                "available": live_vals["available"],
                "in_use": live_vals["in_use"],
                "overdue_pairs": int(overdue_by_group.get(g_key, 0)),
            }
        entry = stock_by_group[g_key]
        entry["total_stock"] += int(row.total_stock or 0)
        entry["maintenance_count"] += int(row.maintenance_count or 0)

    demand_by_group: Counter[str] = Counter()
    waiting_by_group: Counter[str] = Counter()
    cancelled_by_group: Counter[str] = Counter()
    waits_by_group: defaultdict[str, list[float]] = defaultdict(list)
    labels_by_group: dict[str, str] = {}

    for item in items:
        wait_min = _wait_to_ice_minutes(item)
        for raw_sz in item.shoe_sizes or []:
            s_str = str(raw_sz).strip()
            if not s_str:
                continue
            g_key, g_label = _normalize_size_group_key(s_str)
            labels_by_group.setdefault(g_key, g_label)

            if item.status in DEMAND_STATUSES:
                demand_by_group[g_key] += 1
            if item.status == QueueStatus.CANCELLED:
                cancelled_by_group[g_key] += 1
            if wait_min is not None:
                waits_by_group[g_key].append(wait_min)

    for item in active_items:
        if item.status not in WAITING_QUEUE_STATUSES:
            continue
        for raw_sz in item.shoe_sizes or []:
            s_str = str(raw_sz).strip()
            if not s_str:
                continue
            g_key, g_label = _normalize_size_group_key(s_str)
            labels_by_group.setdefault(g_key, g_label)
            waiting_by_group[g_key] += 1

    all_keys = (
        set(stock_by_group.keys())
        | set(demand_by_group.keys())
        | set(waiting_by_group.keys())
        | set(cancelled_by_group.keys())
    )
    rows: list[dict] = []

    for g_key in all_keys:
        inv = stock_by_group.get(g_key, {})
        live_vals = live_by_group.get(g_key, {"available": 0, "in_use": 0})
        label = inv.get("size") or labels_by_group.get(g_key) or g_key
        total_stock = int(inv.get("total_stock", 0))
        maintenance_count = int(inv.get("maintenance_count", 0))
        usable_stock = max(0, total_stock - maintenance_count)
        available = int(inv.get("available", live_vals["available"]))
        in_use = int(inv.get("in_use", live_vals["in_use"]))
        overdue_pairs = int(inv.get("overdue_pairs", overdue_by_group.get(g_key, 0)))

        demand_count = int(demand_by_group.get(g_key, 0))
        waiting_count = int(waiting_by_group.get(g_key, 0))
        cancelled_count = int(cancelled_by_group.get(g_key, 0))

        # Account for sequential pair reuse via load_ratio (turnover), while measuring
        # deficit against concurrent active demand rather than cumulative period requests.
        period_deficit = max(0, (waiting_count + in_use) - usable_stock)
        load_ratio = round(demand_count / max(1, usable_stock), 2)
        queue_shortage = max(0, waiting_count - available)
        maintenance_share = round((maintenance_count / total_stock) * 100) if total_stock > 0 else 0

        waits = waits_by_group.get(g_key, [])
        avg_wait = round(sum(waits) / len(waits), 1) if waits else None

        if queue_shortage > 0 or ((waiting_count > 0 or demand_count > 0) and usable_stock == 0):
            priority = "high"
            priority_label = "Критично"
        elif period_deficit > 0 or maintenance_share >= 40:
            priority = "medium"
            priority_label = "Посилити"
        elif demand_count > 0 or waiting_count > 0:
            priority = "ok"
            priority_label = "Норма"
        else:
            priority = "idle"
            priority_label = "Без попиту"

        rows.append(
            {
                "group_key": g_key,
                "size": label,
                "demand_count": demand_count,
                "total_stock": total_stock,
                "maintenance_count": maintenance_count,
                "maintenance_share": maintenance_share,
                "usable_stock": usable_stock,
                "available": available,
                "in_use": in_use,
                "overdue_pairs": overdue_pairs,
                "waiting_count": waiting_count,
                "cancelled_count": cancelled_count,
                "period_deficit": period_deficit,
                "load_ratio": load_ratio,
                "queue_shortage": queue_shortage,
                "avg_wait_minutes": avg_wait,
                "priority": priority,
                "priority_label": priority_label,
            }
        )

    priority_rank = {"high": 0, "medium": 1, "ok": 2, "idle": 3}
    rows.sort(
        key=lambda r: (
            priority_rank.get(r["priority"], 9),
            -r["queue_shortage"],
            -r["period_deficit"],
            -r["load_ratio"],
            -r["demand_count"],
            r["size"],
        )
    )
    return rows


def build_statistics(
    db: Session, period: PeriodKey = "today", date_from: str | None = None, date_to: str | None = None
) -> dict:
    now_utc = datetime.now(timezone.utc)
    now_kyiv = now_utc.astimezone(KYIV_TZ)

    d_from = _parse_iso_date(date_from, "date_from")
    d_to = _parse_iso_date(date_to, "date_to")
    if d_from and d_to and d_from > d_to:
        d_from, d_to = d_to, d_from

    has_custom_dates = bool(d_from or d_to)
    all_items = db.query(QueueItem).all()

    if has_custom_dates:
        items = []
        for item in all_items:
            kyiv_dt = _as_kyiv(item.created_at)
            if kyiv_dt is None:
                continue
            item_date = kyiv_dt.date()
            if d_from and item_date < d_from:
                continue
            if d_to and item_date > d_to:
                continue
            items.append(item)
    else:
        start_dt = _period_start(period, now_kyiv)
        if start_dt is not None:
            items = [item for item in all_items if (_as_kyiv(item.created_at) or now_kyiv) >= start_dt]
        else:
            items = all_items

    total_tickets = len(items)
    total_guests = sum(item.people_count or len(item.shoe_sizes or []) for item in items)

    returned_count = sum(item.status == QueueStatus.RETURNED for item in items)
    cancelled_count = sum(item.status == QueueStatus.CANCELLED for item in items)
    closed_count = returned_count + cancelled_count
    completion_rate = round((returned_count / closed_count) * 100) if closed_count > 0 else 0

    active_count = sum(item.status in ACTIVE_STATUSES for item in items)
    issue_count = sum(item.issue_status is not None for item in items)
    stopped_count = sum(item.overtime_stopped_at is not None for item in items)

    non_cancelled_items = [item for item in items if item.status != QueueStatus.CANCELLED]
    avg_duration = (
        round(sum(item.duration_minutes or 60 for item in non_cancelled_items) / len(non_cancelled_items))
        if non_cancelled_items
        else 0
    )

    inventory_rows = db.query(SkateInventory).filter(SkateInventory.is_deleted.is_(False)).all()
    total_stock = sum(row.total_stock or 0 for row in inventory_rows)
    total_maintenance = sum(row.maintenance_count or 0 for row in inventory_rows)

    is_single_day = (period == "today" and not has_custom_dates) or (
        d_from is not None and d_to is not None and d_from == d_to
    )

    series = []
    if is_single_day:
        by_hour: dict[str, dict[str, int]] = {f"{h:02d}:00": {"tickets": 0, "guests": 0} for h in range(8, 23)}
        for item in items:
            kyiv_dt = _as_kyiv(item.created_at)
            if kyiv_dt is None:
                continue
            key = f"{kyiv_dt.hour:02d}:00"
            if key not in by_hour:
                by_hour[key] = {"tickets": 0, "guests": 0}
            by_hour[key]["tickets"] += 1
            by_hour[key]["guests"] += item.people_count or len(item.shoe_sizes or [])
        series.extend(
            {
                "label": label,
                "date": None,
                "tickets": by_hour[label]["tickets"],
                "guests": by_hour[label]["guests"],
            }
            for label in sorted(by_hour.keys())
        )
    else:
        by_day: dict[str, dict[str, int]] = {}
        for item in items:
            kyiv_dt = _as_kyiv(item.created_at)
            if kyiv_dt is None:
                continue
            local_date = kyiv_dt.date().isoformat()
            if local_date not in by_day:
                by_day[local_date] = {"tickets": 0, "guests": 0}
            by_day[local_date]["tickets"] += 1
            by_day[local_date]["guests"] += item.people_count or len(item.shoe_sizes or [])
        for day_key in sorted(by_day.keys()):
            parts = day_key.split("-")
            short_label = f"{parts[2]}.{parts[1]}" if len(parts) == 3 else day_key
            series.append(
                {
                    "label": short_label,
                    "date": day_key,
                    "tickets": by_day[day_key]["tickets"],
                    "guests": by_day[day_key]["guests"],
                }
            )

    figure_pairs = 0
    hockey_pairs = 0
    size_counter: Counter[str] = Counter()
    duration_counter: Counter[str] = Counter()

    for item in items:
        dur_label = f"{item.duration_minutes or 60} хв"
        duration_counter[dur_label] += 1
        for sz in item.shoe_sizes or []:
            s_str = str(sz).strip()
            if not s_str:
                continue
            size_counter[s_str] += 1
            if _is_hockey_size(s_str):
                hockey_pairs += 1
            else:
                figure_pairs += 1

    category_breakdown = [
        {"label": "Фігурні", "value": figure_pairs, "color": "#2563eb"},
        {"label": "Хокейні", "value": hockey_pairs, "color": "#10b981"},
    ]

    duration_palette = ["#f59e0b", "#3b82f6", "#10b981", "#8b5cf6", "#ec4899"]
    duration_breakdown = [
        {
            "label": label,
            "value": count,
            "color": duration_palette[idx % len(duration_palette)],
        }
        for idx, (label, count) in enumerate(sorted(duration_counter.items(), key=lambda x: (-x[1], x[0])))
    ]

    top_sizes = [{"size": sz, "count": cnt} for sz, cnt in size_counter.most_common(10)]

    overdue_items = [item for item in items if _is_overdue(item, now_utc)]
    overdue_count = len(overdue_items)
    overdue_guests = sum(item.people_count or len(item.shoe_sizes or []) for item in overdue_items)

    wait_to_ice_mins: list[float] = []
    wait_to_call_mins: list[float] = []
    call_to_ice_mins: list[float] = []
    actual_session_mins: list[float] = []
    ticket_cycle_mins: list[float] = []
    overdue_mins: list[float] = []

    for item in items:
        created_utc = _as_utc(item.created_at)
        called_utc = _as_utc(item.called_at)
        start_utc = _as_utc(item.session_start)
        end_utc = _as_utc(item.session_end)
        returned_utc = _as_utc(getattr(item, "returned_at", None))
        stopped_utc = _as_utc(getattr(item, "overtime_stopped_at", None))

        wait_min = _wait_to_ice_minutes(item)
        if wait_min is not None:
            wait_to_ice_mins.append(wait_min)
        if created_utc and called_utc and called_utc >= created_utc:
            wait_to_call_mins.append((called_utc - created_utc).total_seconds() / 60.0)
        if called_utc and start_utc and start_utc >= called_utc:
            call_to_ice_mins.append((start_utc - called_utc).total_seconds() / 60.0)
        if start_utc and end_utc and end_utc >= start_utc:
            actual_session_mins.append((end_utc - start_utc).total_seconds() / 60.0)

        cycle_min = _ticket_cycle_minutes(item)
        if cycle_min is not None:
            ticket_cycle_mins.append(cycle_min)

        if end_utc is not None:
            ref_utc = stopped_utc or returned_utc or (now_utc if item.status == QueueStatus.SERVED else None)
            if ref_utc is not None and ref_utc > end_utc:
                overdue_mins.append((ref_utc - end_utc).total_seconds() / 60.0)

    avg_wait_to_ice = round(sum(wait_to_ice_mins) / len(wait_to_ice_mins), 1) if wait_to_ice_mins else 0.0
    median_wait_to_ice = round(float(median(wait_to_ice_mins)), 1) if wait_to_ice_mins else 0.0
    avg_wait_to_call = round(sum(wait_to_call_mins) / len(wait_to_call_mins), 1) if wait_to_call_mins else 0.0
    avg_call_to_ice = round(sum(call_to_ice_mins) / len(call_to_ice_mins), 1) if call_to_ice_mins else 0.0
    avg_actual_session = round(sum(actual_session_mins) / len(actual_session_mins), 1) if actual_session_mins else 0.0
    avg_ticket_cycle = round(sum(ticket_cycle_mins) / len(ticket_cycle_mins), 1) if ticket_cycle_mins else 0.0
    median_ticket_cycle = round(float(median(ticket_cycle_mins)), 1) if ticket_cycle_mins else 0.0
    avg_overdue = round(sum(overdue_mins) / len(overdue_mins), 1) if overdue_mins else 0.0

    status_counts = {
        "waiting": sum(item.status == QueueStatus.WAITING for item in items),
        "calling": sum(item.status == QueueStatus.CALLING for item in items),
        "served": sum(item.status == QueueStatus.SERVED for item in items),
        "returned": returned_count,
        "cancelled": cancelled_count,
    }

    warning_count = sum(item.issue_status == "warning" for item in items)
    danger_count = sum(item.issue_status == "danger" for item in items)
    telegram_linked_count = sum(bool(item.telegram_chat_id) for item in items)
    telegram_linked_rate = round((telegram_linked_count / total_tickets) * 100) if total_tickets > 0 else 0
    reminder_sent_count = sum(bool(item.reminder_sent) for item in items)
    with_phone_count = sum(bool((item.phone or "").strip()) for item in items)
    with_comment_count = sum(bool((item.comment or "").strip()) for item in items)
    avg_group_size = round(total_guests / total_tickets, 1) if total_tickets > 0 else 0.0

    all_active_items = [item for item in all_items if item.status in ACTIVE_STATUSES]
    live_inventory = calculate_live_inventory(all_active_items, inventory_rows)

    all_overdue_items = [item for item in all_active_items if _is_overdue(item, now_utc)]
    overdue_pairs_by_key: Counter[str] = Counter()
    for item in all_overdue_items:
        for raw_sz in item.shoe_sizes or []:
            s_str = str(raw_sz).strip()
            if not s_str:
                continue
            resolved_key = _resolve_size_key(s_str, live_inventory)
            overdue_pairs_by_key[resolved_key] += 1

    usable_stock = max(0, total_stock - total_maintenance)
    live_available_stock = sum(max(0, int(inv.get("available", 0))) for inv in live_inventory.values())
    maintenance_rate = round((total_maintenance / total_stock) * 100, 1) if total_stock > 0 else 0.0

    unmatched_sizes: list[str] = []
    seen_zero_sizes: set[str] = set()

    busy_sizes: list[dict] = []
    seen_busy_sizes: set[str] = set()

    for sz in size_counter:
        resolved_key = _resolve_size_key(sz, live_inventory)
        inv_entry = live_inventory.get(resolved_key)
        live_available = int(inv_entry.get("available", 0)) if inv_entry else 0
        in_use = int(inv_entry.get("in_use", 0)) if inv_entry else 0
        overdue_pairs = int(overdue_pairs_by_key.get(resolved_key, 0))

        if inv_entry is None or live_available <= 0:
            if sz not in seen_zero_sizes:
                seen_zero_sizes.add(sz)
                unmatched_sizes.append(sz)

        if in_use > 0 and sz not in seen_busy_sizes:
            seen_busy_sizes.add(sz)
            busy_sizes.append(
                {
                    "size": sz,
                    "in_use": in_use,
                    "overdue_pairs": overdue_pairs,
                    "available": live_available,
                }
            )

    unmatched_sizes.sort()
    busy_sizes.sort(key=lambda x: (-x["overdue_pairs"], -x["in_use"], x["size"]))

    size_analysis = _build_size_analysis(items, all_active_items, inventory_rows, live_inventory, overdue_pairs_by_key)

    tickets_list = [
        _serialize_ticket_row(item, now_utc)
        for item in sorted(
            items,
            key=lambda x: (
                _as_utc(x.created_at) or datetime.min.replace(tzinfo=timezone.utc),
                x.id,
            ),
            reverse=True,
        )
    ]

    return {
        "period": period,
        "kpis": {
            "tickets_count": total_tickets,
            "guests_count": total_guests,
            "returned_count": returned_count,
            "cancelled_count": cancelled_count,
            "completion_rate": completion_rate,
            "active_count": active_count,
            "avg_duration_minutes": avg_duration,
            "issue_count": issue_count,
            "stopped_count": stopped_count,
            "total_stock": total_stock,
            "total_maintenance": total_maintenance,
        },
        "series": series,
        "category_breakdown": category_breakdown,
        "duration_breakdown": duration_breakdown,
        "top_sizes": top_sizes,
        "tickets": tickets_list,
        "extra": {
            "overdue_count": overdue_count,
            "overdue_guests": overdue_guests,
            "avg_wait_to_ice_minutes": avg_wait_to_ice,
            "median_wait_to_ice_minutes": median_wait_to_ice,
            "wait_sample_count": len(wait_to_ice_mins),
            "avg_wait_to_call_minutes": avg_wait_to_call,
            "avg_call_to_ice_minutes": avg_call_to_ice,
            "avg_actual_session_minutes": avg_actual_session,
            "avg_overdue_minutes": avg_overdue,
            "avg_ticket_cycle_minutes": avg_ticket_cycle,
            "median_ticket_cycle_minutes": median_ticket_cycle,
            "ticket_cycle_sample_count": len(ticket_cycle_mins),
            "status_counts": status_counts,
            "warning_count": warning_count,
            "danger_count": danger_count,
            "telegram_linked_count": telegram_linked_count,
            "telegram_linked_rate": telegram_linked_rate,
            "reminder_sent_count": reminder_sent_count,
            "with_phone_count": with_phone_count,
            "with_comment_count": with_comment_count,
            "avg_group_size": avg_group_size,
            "usable_stock": usable_stock,
            "live_available_stock": live_available_stock,
            "maintenance_rate": maintenance_rate,
            "unmatched_sizes": unmatched_sizes,
            "busy_sizes": busy_sizes,
            "size_analysis": size_analysis,
        },
    }
