from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models import QueueItem, QueueStatus, SkateInventory

PeriodKey = Literal["today", "7d", "30d", "all"]
KYIV_TZ = ZoneInfo("Europe/Kyiv")

ACTIVE_STATUSES = {
    QueueStatus.WAITING,
    QueueStatus.CALLING,
    QueueStatus.SERVED,
}


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _as_kyiv(dt: datetime | None) -> datetime | None:
    utc_dt = _as_utc(dt)
    return utc_dt.astimezone(KYIV_TZ) if utc_dt else None


def _period_start(period: PeriodKey, now_kyiv: datetime) -> datetime | None:
    if period == "today":
        return now_kyiv.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "7d":
        return now_kyiv - timedelta(days=7)
    return now_kyiv - timedelta(days=30) if period == "30d" else None


def _is_hockey_size(size_label: str) -> bool:
    low = size_label.lower()
    return "хок" in low or "hok" in low


def build_statistics(db: Session, period: PeriodKey = "today") -> dict:
    now_kyiv = datetime.now(timezone.utc).astimezone(KYIV_TZ)
    start_dt = _period_start(period, now_kyiv)

    all_items = db.query(QueueItem).all()
    if start_dt is not None:
        items = [
            item for item in all_items
            if (_as_kyiv(item.created_at) or now_kyiv) >= start_dt
        ]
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

    avg_duration = (
        round(sum(item.duration_minutes or 60 for item in items) / total_tickets)
        if total_tickets > 0
        else 0
    )

    inventory_rows = (
        db.query(SkateInventory)
        .filter(SkateInventory.is_deleted.is_(False))
        .all()
    )
    total_stock = sum(row.total_stock or 0 for row in inventory_rows)
    total_maintenance = sum(row.maintenance_count or 0 for row in inventory_rows)

    series = []
    if period == "today":
        by_hour: dict[str, dict[str, int]] = {
            f"{h:02d}:00": {"tickets": 0, "guests": 0} for h in range(8, 23)
        }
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
            series.append({
                "label": short_label,
                "tickets": by_day[day_key]["tickets"],
                "guests": by_day[day_key]["guests"],
            })

    figure_pairs = 0
    hockey_pairs = 0
    size_counter: Counter[str] = Counter()
    duration_counter: Counter[str] = Counter()

    for item in items:
        dur_label = f"{item.duration_minutes or 60} хв"
        duration_counter[dur_label] += 1
        for sz in (item.shoe_sizes or []):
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
        for idx, (label, count) in enumerate(
            sorted(duration_counter.items(), key=lambda x: (-x[1], x[0]))
        )
    ]

    top_sizes = [
        {"size": sz, "count": cnt}
        for sz, cnt in size_counter.most_common(10)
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
    }
