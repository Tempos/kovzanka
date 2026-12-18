import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api import payments
from app.api.auth import has_any_role, verify_kasa1, verify_kasa2, verify_password
from app.bot import send_telegram_notification, try_send_session_reminder
from app.db import DBSession, get_db
from app.inventory import revert_unfulfillable_calling_tickets
from app.limiter import limiter
from app.models import (
    DailyTicketCounter,
    InventoryItem,
    Payment,
    PaymentProvider,
    PaymentStatus,
    QueueItem,
    QueueStatus,
    User,
)
from app.payments.payments import PaymentError, PaymentService
from app.schemas import (
    CancelTicketRequest,
    CreateQueueRequest,
    ExtendSessionRequest,
    IssueStatusRequest,
    MassExtendRequest,
    PublicReserveRequest,
    PublicReserveResponse,
    QueueItemResponse,
    UpdateTicketRequest,
)
from app.ws_manager import manager

router = APIRouter(prefix="/api", tags=["API Endpoints"])

ALLOWED_ISSUE_STATUSES = {"warning", "danger"}

LACING_TIME = 5
DEFAULT_TIME = 60
TICKET_START_NUMBER = 101
RINK_LOCAL_TZ = ZoneInfo("Europe/Kyiv")


def _local_day_str(now_utc: datetime | None = None) -> str:
    base_utc = now_utc or datetime.now(timezone.utc)
    if base_utc.tzinfo is None:
        base_utc = base_utc.replace(tzinfo=timezone.utc)
    return base_utc.astimezone(RINK_LOCAL_TZ).date().isoformat()


def _today_midnight_utc_naive(now_utc: datetime | None = None) -> datetime:
    base_utc = now_utc or datetime.now(timezone.utc)
    if base_utc.tzinfo is None:
        base_utc = base_utc.replace(tzinfo=timezone.utc)
    local_now = base_utc.astimezone(RINK_LOCAL_TZ)
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(timezone.utc).replace(tzinfo=None)


def _allocate_daily_ticket_number(db: Session, ticket_day: str) -> int:
    is_mysql = db.get_bind().dialect.name == "mysql"
    if is_mysql:
        counter = (
            db.query(DailyTicketCounter).filter(DailyTicketCounter.ticket_day == ticket_day).with_for_update().first()
        )
        if counter is None:
            max_existing = (
                db.query(QueueItem.ticket_number)
                .filter(QueueItem.ticket_day == ticket_day, QueueItem.ticket_number >= TICKET_START_NUMBER)
                .order_by(QueueItem.ticket_number.desc())
                .first()
            )
            seed_num = max_existing[0] if max_existing else (TICKET_START_NUMBER - 1)
            counter = DailyTicketCounter(ticket_day=ticket_day, last_ticket_number=seed_num)
            db.add(counter)
            db.flush()
        counter.last_ticket_number = max(TICKET_START_NUMBER - 1, counter.last_ticket_number) + 1
        return counter.last_ticket_number

    # SQLite: serialize write reservation with BEGIN IMMEDIATE
    db.execute(text("BEGIN IMMEDIATE"))
    counter = db.get(DailyTicketCounter, ticket_day)
    if counter is None:
        max_existing = (
            db.query(QueueItem.ticket_number)
            .filter(QueueItem.ticket_day == ticket_day, QueueItem.ticket_number >= TICKET_START_NUMBER)
            .order_by(QueueItem.ticket_number.desc())
            .first()
        )
        seed_num = max_existing[0] if max_existing else (TICKET_START_NUMBER - 1)
        counter = DailyTicketCounter(ticket_day=ticket_day, last_ticket_number=seed_num)
        db.add(counter)
        db.flush()
    counter.last_ticket_number = max(TICKET_START_NUMBER - 1, counter.last_ticket_number) + 1
    return counter.last_ticket_number


def _lookup_telegram_chat_id(db: Session, phone: Optional[str]) -> Optional[str]:
    if not phone:
        return None
    norm_phone = "".join(filter(str.isdigit, phone))
    norm_phone_key = norm_phone[-9:] if len(norm_phone) >= 9 else norm_phone
    if not norm_phone_key:
        return None

    linked_items = db.query(QueueItem).filter(QueueItem.telegram_chat_id.isnot(None)).all()
    for r in linked_items:
        if r.phone:
            r_norm = "".join(filter(str.isdigit, r.phone))
            r_norm_key = r_norm[-9:] if len(r_norm) >= 9 else r_norm
            if r_norm_key == norm_phone_key:
                return r.telegram_chat_id
    return None


def _should_reset_reminder(session_end: datetime | None, now: datetime) -> bool:
    if not session_end:
        return False
    end_dt = session_end if session_end.tzinfo else session_end.replace(tzinfo=timezone.utc)
    return (end_dt - now).total_seconds() > 300


def _reserve_available_skates(db: Session, requested_sizes: list[str]) -> None:
    counts = Counter(requested_sizes)
    rows = db.query(InventoryItem).all()
    by_size = {row.size: row for row in rows}

    active_items = (
        db.query(QueueItem)
        .filter(QueueItem.status.in_([QueueStatus.WAITING, QueueStatus.CALLING, QueueStatus.SERVED]))
        .all()
    )
    allocated = Counter()
    for active in active_items:
        for sz in active.shoe_sizes or []:
            allocated[str(sz)] += 1

    for size, needed in counts.items():
        inv = by_size.get(size)
        if inv is None:
            raise HTTPException(status_code=409, detail=f"Розмір {size} відсутній на складі")
        maint = getattr(inv, "maintenance_count", 0) or 0
        usable_total = max(0, (inv.total_stock or 0) - maint)
        available = max(0, usable_total - allocated[size])
        if available < needed:
            raise HTTPException(
                status_code=409,
                detail=f"Недостатньо доступних ковзанів розміру {size} (доступно {available}, потрібно {needed})",
            )


@router.websocket("/ws/queue")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)


@router.get("/queue", response_model=List[QueueItemResponse])
def get_full_queue(db: DBSession):
    active_items = (
        db.query(QueueItem)
        .filter(QueueItem.status.in_([QueueStatus.WAITING, QueueStatus.CALLING, QueueStatus.SERVED]))
        .order_by(QueueItem.created_at.asc(), QueueItem.id.asc())
        .all()
    )

    unpaid_pending_ticket_ids = {
        row[0] for row in db.query(Payment.ticket_id).filter(Payment.status == PaymentStatus.PENDING).distinct().all()
    }
    if unpaid_pending_ticket_ids:
        active_items = [item for item in active_items if item.id not in unpaid_pending_ticket_ids]

    recent_closed = (
        db.query(QueueItem)
        .filter(QueueItem.status.in_([QueueStatus.RETURNED, QueueStatus.CANCELLED]))
        .order_by(QueueItem.id.desc())
        .limit(10)
        .all()
    )

    return active_items + recent_closed


@router.post("/public/reserve", response_model=PublicReserveResponse, status_code=201)
@limiter.limit("10/minute")
async def create_public_reservation(
    request: Request,
    req: PublicReserveRequest,
    db: DBSession,
    payment_service: PaymentService = Depends(payments.get_payment_service),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    admin_session: str | None = Cookie(None),
    kasa1_session: str | None = Cookie(None),
    kasa2_session: str | None = Cookie(None),
):
    if not has_any_role({"admin", "kasa1", "kasa2"}, admin_session, kasa1_session, kasa2_session):
        raise HTTPException(status_code=403, detail="Доступ заборонено")

    cleaned_sizes = [s.strip() for s in req.shoe_sizes if s and s.strip()]
    if not cleaned_sizes:
        raise HTTPException(status_code=422, detail="Вкажіть розміри ковзанів")

    idem_key = (idempotency_key or req.idempotency_key or "").strip() or None
    if idem_key:
        existing_payment = db.query(Payment).filter(Payment.idempotency_key == f"reserve:{idem_key}").first()
        if existing_payment is not None:
            existing_item = db.get(QueueItem, existing_payment.ticket_id)
            if existing_item is not None:
                return PublicReserveResponse(
                    ticket_id=existing_item.id,
                    ticket_number=existing_item.ticket_number,
                    tracking_token=existing_item.tracking_token,
                    payment_id=existing_payment.id,
                    checkout_url=existing_payment.checkout_url,
                )

    _reserve_available_skates(db, cleaned_sizes)

    existing_chat_id = _lookup_telegram_chat_id(db, req.phone)
    now_utc = datetime.now(timezone.utc)
    ticket_day = _local_day_str(now_utc)
    next_number = _allocate_daily_ticket_number(db, ticket_day)

    item = QueueItem(
        ticket_day=ticket_day,
        ticket_number=next_number,
        phone=req.phone.strip(),
        people_count=len(cleaned_sizes),
        shoe_sizes=cleaned_sizes,
        duration_minutes=req.duration_minutes,
        comment=(req.comment or "").strip() or None,
        created_at=now_utc.replace(tzinfo=None),
        telegram_chat_id=existing_chat_id,
    )
    db.add(item)
    db.flush()

    sep = "&" if "?" in req.return_url else "?"
    return_url = f"{req.return_url}{sep}token={item.tracking_token}"

    try:
        payment = payment_service.create_checkout_for_ticket(
            db,
            ticket_id=item.id,
            provider=PaymentProvider.MONOBANK,
            return_url=return_url,
            cancel_url=req.cancel_url,
            description=f"Ice rink ticket #{item.ticket_number}",
        )
        if idem_key:
            payment.idempotency_key = f"reserve:{idem_key}"
            db.commit()
            db.refresh(payment)
    except PaymentError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await manager.broadcast("QUEUE_UPDATED")
    return PublicReserveResponse(
        ticket_id=item.id,
        ticket_number=item.ticket_number,
        tracking_token=item.tracking_token,
        payment_id=payment.id,
        checkout_url=payment.checkout_url,
    )


@router.patch("/queue/{item_id}", response_model=QueueItemResponse, dependencies=[Depends(verify_kasa2)])
async def update_ticket_details(item_id: int, payload: UpdateTicketRequest, db: Session = Depends(get_db)):
    if not (item := db.query(QueueItem).filter(QueueItem.id == item_id).first()):
        raise HTTPException(status_code=404, detail="Запис не знайдено")

    if payload.duration_minutes is not None:
        old_duration = int(str(item.duration_minutes)) if item.duration_minutes is not None else DEFAULT_TIME
        item.duration_minutes = payload.duration_minutes
        if item.session_end:
            # Preserve any remaining lacing buffer by shifting session_end by the duration delta
            diff = payload.duration_minutes - old_duration
            item.session_end = item.session_end + timedelta(minutes=diff)

    if payload.shoe_sizes is not None:
        item.shoe_sizes = payload.shoe_sizes
        item.people_count = len(payload.shoe_sizes)

    if payload.comment is not None:
        item.comment = payload.comment.strip() or None

    # model_fields_set відрізняє "поле не передали" від явного null (= зняти позначку)
    if "issue_status" in payload.model_fields_set:
        new_status = (payload.issue_status or "").strip() or None
        if new_status is not None and new_status not in ALLOWED_ISSUE_STATUSES:
            raise HTTPException(status_code=422, detail="Невірний статус проблеми")
        item.issue_status = new_status

    if "issue_note" in payload.model_fields_set:
        item.issue_note = (payload.issue_note or "").strip() or None

    if not item.issue_status:
        item.issue_note = None  # Якщо позначку знято — прибираємо і нотатку

    db.commit()
    db.refresh(item)
    await manager.broadcast("QUEUE_UPDATED")
    return item


@router.post("/queue", response_model=QueueItemResponse, dependencies=[Depends(verify_kasa1)])
async def create_queue_entry(req: CreateQueueRequest, db: DBSession):
    existing_chat_id = _lookup_telegram_chat_id(db, req.phone)

    # 2. Атомарно резервуємо наступний номер у межах поточного дня (від локальної півночі, старт з 101)
    now_utc = datetime.now(timezone.utc)
    created_at_naive = now_utc.replace(tzinfo=None)
    ticket_day = _local_day_str(now_utc)
    next_number = _allocate_daily_ticket_number(db, ticket_day)

    item = QueueItem(
        ticket_day=ticket_day,
        ticket_number=next_number,
        phone=req.phone,
        people_count=len(req.shoe_sizes),
        shoe_sizes=req.shoe_sizes,
        duration_minutes=req.duration_minutes,
        comment=req.comment,
        created_at=created_at_naive,
        telegram_chat_id=existing_chat_id,
    )
    db.add(item)

    try:
        db.commit()
        db.refresh(item)
        await manager.broadcast("QUEUE_UPDATED")
        return item
    except IntegrityError:
        db.rollback()
        db.expire_all()
        retry_now = datetime.now(timezone.utc)
        retry_day = _local_day_str(retry_now)
        retry_number = _allocate_daily_ticket_number(db, retry_day)
        retry_item = QueueItem(
            ticket_day=retry_day,
            ticket_number=retry_number,
            phone=req.phone,
            people_count=len(req.shoe_sizes),
            shoe_sizes=req.shoe_sizes,
            duration_minutes=req.duration_minutes,
            comment=req.comment,
            created_at=retry_now.replace(tzinfo=None),
            telegram_chat_id=existing_chat_id,
        )
        db.add(retry_item)
        db.commit()
        db.refresh(retry_item)
        await manager.broadcast("QUEUE_UPDATED")
        return retry_item


@router.post("/queue/{item_id}/cancel", response_model=QueueItemResponse, dependencies=[Depends(verify_kasa2)])
async def cancel_ticket_with_reason(item_id: int, payload: CancelTicketRequest, db: Session = Depends(get_db)):
    if not (item := db.query(QueueItem).filter(QueueItem.id == item_id).first()):
        raise HTTPException(status_code=404, detail="Запис не знайдено")

    if not payload.reason or len(payload.reason.strip()) < 3:
        raise HTTPException(status_code=422, detail="Вкажіть причину скасування (мінімум 3 символи)")

    item.status = QueueStatus.CANCELLED
    item.returned_at = None

    # Очищаємо попередні мітки [СКАСОВАНО], щоб залишалася лише актуальна причина та оригінальний коментар
    base_comment = item.comment or ""
    if base_comment:
        base_comment = re.sub(r"\[СКАСОВАНО][^|]*(\|\s*)?", "", base_comment).strip(" |")

    new_cancellation = f"[СКАСОВАНО] {payload.reason.strip()}"
    item.comment = f"{new_cancellation} | {base_comment}" if base_comment else new_cancellation

    db.commit()
    db.refresh(item)
    await manager.broadcast("QUEUE_UPDATED")
    return item


@router.patch("/queue/{item_id}/extend", response_model=QueueItemResponse, dependencies=[Depends(verify_kasa2)])
async def extend_session(item_id: int, payload: ExtendSessionRequest, db: Session = Depends(get_db)):
    if not (item := db.query(QueueItem).filter(QueueItem.id == item_id).first()):
        raise HTTPException(status_code=404, detail="Запис не знайдено")

    if item.status not in [QueueStatus.SERVED, "SERVED", "ОБСЛУГОВУЄТЬСЯ"]:
        raise HTTPException(status_code=400, detail="Можна продовжувати лише активні сесії")

    now = datetime.now(timezone.utc)
    item.duration_minutes += payload.minutes
    if item.session_end:
        item.session_end += timedelta(minutes=payload.minutes)

    item.overtime_stopped_at = None
    if _should_reset_reminder(item.session_end, now):
        item.reminder_sent = False

    db.commit()
    db.refresh(item)

    await manager.broadcast("QUEUE_UPDATED")
    return item


@router.patch("/queue/{item_id}/issue", response_model=QueueItemResponse, dependencies=[Depends(verify_kasa2)])
async def update_ticket_issue_status(item_id: int, payload: IssueStatusRequest, db: Session = Depends(get_db)):
    if not (item := db.query(QueueItem).filter(QueueItem.id == item_id).first()):
        raise HTTPException(status_code=404, detail="Запис не знайдено")

    if payload.issue_status is not None and payload.issue_status not in ALLOWED_ISSUE_STATUSES:
        raise HTTPException(status_code=422, detail="Невірний статус проблеми")

    item.issue_status = payload.issue_status
    if not item.issue_status:
        item.issue_note = None  # Позначку знято — нотатка більше не потрібна
    elif "issue_note" in payload.model_fields_set:
        item.issue_note = (payload.issue_note or "").strip() or None

    db.commit()
    db.refresh(item)
    await manager.broadcast("QUEUE_UPDATED")
    return item


@router.post("/queue/{item_id}/remind", dependencies=[Depends(verify_kasa2)])
async def trigger_session_reminder(item_id: int, db: Session = Depends(get_db)):
    if not (item := db.query(QueueItem).filter(QueueItem.id == item_id).first()):
        raise HTTPException(status_code=404, detail="Запис не знайдено")

    sent = await try_send_session_reminder(db, item)
    if sent:
        await manager.broadcast("QUEUE_UPDATED")
    return {"sent": sent, "reminder_sent": bool(item.reminder_sent)}


@router.post("/queue/{item_id}/revert", dependencies=[Depends(verify_kasa2)])
async def revert_ticket_status(item_id: int, db: Session = Depends(get_db)):
    if not (ticket := db.query(QueueItem).filter(QueueItem.id == item_id).first()):
        raise HTTPException(status_code=404, detail="Ticket not found")

    # Step backward through the workflow states
    if ticket.status == QueueStatus.RETURNED:
        ticket.status = QueueStatus.SERVED
        ticket.returned_at = None
    elif ticket.status == QueueStatus.SERVED:
        ticket.status = QueueStatus.CALLING
        ticket.called_at = datetime.now(timezone.utc)
        ticket.session_start = None
        ticket.session_end = None
        ticket.overtime_stopped_at = None
    elif ticket.status == QueueStatus.CALLING:
        ticket.status = QueueStatus.WAITING
        ticket.called_at = None
        ticket.session_start = None
        ticket.session_end = None
        ticket.overtime_stopped_at = None
    elif ticket.status == QueueStatus.CANCELLED:
        ticket.status = QueueStatus.WAITING
        ticket.called_at = None
        ticket.session_start = None
        ticket.session_end = None
        ticket.overtime_stopped_at = None
    else:
        raise HTTPException(status_code=400, detail="Цей статус не можна відкотити")

    db.commit()
    db.refresh(ticket)
    await manager.broadcast("QUEUE_UPDATED")
    return ticket


@router.patch("/queue/{item_id}/status", response_model=QueueItemResponse, dependencies=[Depends(verify_kasa2)])
async def update_status(item_id: int, status: QueueStatus, db: DBSession):
    if not (item := db.get(QueueItem, item_id)):
        raise HTTPException(status_code=404, detail="Запис не знайдено")

    old_status = item.status
    item.status = status
    now = datetime.now(timezone.utc)

    is_calling = str(status) in [str(QueueStatus.CALLING), "CALLING", "ВИКЛИКАЄТЬСЯ"]
    was_not_calling = str(old_status) not in [str(QueueStatus.CALLING), "CALLING", "ВИКЛИКАЄТЬСЯ"]

    was_not_served = str(old_status) not in [str(QueueStatus.SERVED), "SERVED", "ОБСЛУГОВУЄТЬСЯ"]
    is_now_served = str(status) in [str(QueueStatus.SERVED), "SERVED", "ОБСЛУГОВУЄТЬСЯ"]
    is_now_returned = str(status) in [str(QueueStatus.RETURNED), "RETURNED", "ПОВЕРНЕНО"]

    if is_calling and not item.called_at:
        item.called_at = now

    if is_now_served and was_not_served:
        duration = item.duration_minutes or DEFAULT_TIME
        item.session_start = now
        item.overtime_stopped_at = None
        # 5m entry lacing + skating duration + 5m exit unlacing buffer
        item.session_end = now + timedelta(minutes=LACING_TIME + duration + LACING_TIME)

    if is_now_returned and not item.returned_at:
        item.returned_at = now

    db.commit()

    if is_now_served:
        revert_unfulfillable_calling_tickets(db)

    db.refresh(item)

    if is_calling and was_not_calling and item.telegram_chat_id:
        try:
            await send_telegram_notification(
                str(item.telegram_chat_id),
                f"🎟️ Шановний гість! Ваш талон **#{item.ticket_number}** викликається на видачу ковзанів."
                f" Будь ласка, підійдіть до стійки видачі протягом 5 хвилин!",
            )
        except Exception as e:
            print(f"[ERROR] Failed to send Telegram notification: {e}")

    await manager.broadcast("QUEUE_UPDATED")
    await manager.broadcast("INVENTORY_UPDATED")
    return item


@router.post("/queue/{item_id}/skip-lacing", response_model=QueueItemResponse, dependencies=[Depends(verify_kasa2)])
async def skip_lacing_window(item_id: int, db: Session = Depends(get_db)):
    """Immediately ends the 5-minute entry lacing window and starts the main ice timer."""
    if not (item := db.query(QueueItem).filter(QueueItem.id == item_id).first()):
        raise HTTPException(status_code=404, detail="Запис не знайдено")

    if item.status not in [QueueStatus.SERVED, "SERVED", "ОБСЛУГОВУЄТЬСЯ"]:
        raise HTTPException(status_code=400, detail="Можна запустити лише для активного сеансу")

    if not item.session_start or not item.session_end:
        raise HTTPException(status_code=400, detail="Час сеансу ще не ініціалізовано")

    session_end_dt = item.session_end
    if session_end_dt.tzinfo is None:
        session_end_dt = session_end_dt.replace(tzinfo=timezone.utc)

    now = datetime.now(timezone.utc)
    duration = int(str(item.duration_minutes)) if item.duration_minutes is not None else DEFAULT_TIME
    entry_lacing_end = session_end_dt - timedelta(minutes=duration + LACING_TIME)

    if now >= entry_lacing_end:
        raise HTTPException(status_code=409, detail="Час вхідного перевзування вже завершився")

    item.session_end = now + timedelta(minutes=duration + LACING_TIME)
    item.overtime_stopped_at = None
    if _should_reset_reminder(item.session_end, now):
        item.reminder_sent = False

    db.commit()
    db.refresh(item)
    await manager.broadcast("QUEUE_UPDATED")
    return item


@router.post("/queue/{item_id}/stop-timer", response_model=QueueItemResponse, dependencies=[Depends(verify_kasa2)])
async def toggle_stop_timer(item_id: int, db: Session = Depends(get_db)):
    """Зупиняє або відновлює нарахування часу / overtime до остаточного закриття квитка."""
    if not (item := db.query(QueueItem).filter(QueueItem.id == item_id).first()):
        raise HTTPException(status_code=404, detail="Запис не знайдено")

    if item.status not in [QueueStatus.SERVED, "SERVED", "ОБСЛУГОВУЄТЬСЯ"]:
        raise HTTPException(status_code=400, detail="Зупинити таймер можна лише для активного сеансу")

    now = datetime.now(timezone.utc)
    if item.overtime_stopped_at is None:
        item.overtime_stopped_at = now
    else:
        # Якщо відновлюємо таймер після паузи — зсуваємо session_end на тривалість паузи
        stopped_at = item.overtime_stopped_at
        if stopped_at.tzinfo is None:
            stopped_at = stopped_at.replace(tzinfo=timezone.utc)
        paused_delta = now - stopped_at
        if item.session_end:
            item.session_end += paused_delta
        item.overtime_stopped_at = None
        if _should_reset_reminder(item.session_end, now):
            item.reminder_sent = False

    db.commit()
    db.refresh(item)
    await manager.broadcast("QUEUE_UPDATED")
    return item


@router.post("/queue/mass-extend", dependencies=[Depends(verify_kasa2)])
async def mass_extend_sessions(payload: MassExtendRequest, db: Session = Depends(get_db)):
    clean_name = payload.username.strip()
    admin = db.query(User).filter(User.username == clean_name, User.role == "admin").first()
    if not clean_name or not payload.password:
        raise HTTPException(status_code=403, detail="Введіть логін та пароль адміністратора")
    if not admin or not verify_password(payload.password, admin.password):
        raise HTTPException(status_code=403, detail="Невірний логін або пароль адміністратора")

    minutes_to_add = payload.minutes if payload.minutes > 0 else 10
    now = datetime.now(timezone.utc)
    updated_count = 0

    active_items = (
        db.query(QueueItem)
        .filter(
            QueueItem.status.in_(
                [QueueStatus.CALLING, "CALLING", "ВИКЛИКАЄТЬСЯ", QueueStatus.SERVED, "SERVED", "ОБСЛУГОВУЄТЬСЯ"]
            )
        )
        .all()
    )
    for item in active_items:
        if str(item.status) in [str(QueueStatus.CALLING), "CALLING", "ВИКЛИКАЄТЬСЯ"]:
            item.called_at = (item.called_at + timedelta(minutes=minutes_to_add)) if item.called_at else now
        else:
            duration = item.duration_minutes or DEFAULT_TIME
            item.duration_minutes = duration + minutes_to_add
            if item.session_end:
                item.session_end += timedelta(minutes=minutes_to_add)
            else:
                item.session_start = item.session_start or now
                duration = int(str(item.duration_minutes)) if item.duration_minutes is not None else DEFAULT_TIME
                item.session_end = now + timedelta(minutes=LACING_TIME + duration + LACING_TIME)

            item.overtime_stopped_at = None
            if _should_reset_reminder(item.session_end, now):
                item.reminder_sent = False
        updated_count += 1

    db.commit()
    await manager.broadcast("QUEUE_UPDATED")
    return {"status": "success", "updated_count": updated_count}
