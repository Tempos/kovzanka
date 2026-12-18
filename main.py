# ruff: noqa: E402
import asyncio
import os
from contextlib import asynccontextmanager
from decimal import ROUND_HALF_UP, Decimal

from dotenv import load_dotenv

load_dotenv(override=True)
from fastapi import Cookie, FastAPI, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import inspect, text
from sqlalchemy.exc import OperationalError

from app.api import auth, db_admin, inventory, pages, payments, queue, status
from app.api.auth import get_password_hash
from app.api.db_admin import set_event_loop
from app.bot import init_telegram_bot, stop_telegram_bot
from app.db import SessionLocal, engine
from app.i18n import (
    DEFAULT_LOCALE,
    LOCALE_COOKIE_NAME,
    SUPPORTED_LOCALES,
    load_catalog,
    normalize_locale,
    resolve_locale,
)
from app.inventory import init_inventory_db
from app.limiter import limiter
from app.models import Base, QueueItem, User
from app.payments.payments import PaymentService

TICKET_PRICE_UAH = Decimal(os.getenv("TICKET_PRICE_UAH", "150.00"))


def _resolve_ticket_amount(item: QueueItem) -> Decimal:
    for attr in ("total_amount", "price", "amount"):
        val = getattr(item, attr, None)
        if val is not None:
            return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    people = Decimal(max(int(item.people_count or 1), 1))
    return (TICKET_PRICE_UAH * people).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _build_payment_service() -> PaymentService:
    def _on_state_change(event: str, payload: dict):
        # Hook ws_manager.broadcast / bot notification here if needed
        return None

    return PaymentService(
        on_state_change=_on_state_change,
        amount_resolver=_resolve_ticket_amount,
    )


def _is_missing_mysql_index_error(exc: OperationalError) -> bool:
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", None) or getattr(exc, "args", ())
    if args and args[0] == 1091:
        return True
    msg = str(exc).lower()
    return "1091" in msg or ("check that column/key exists" in msg and "drop" in msg)


def _drop_mysql_ticket_number_unique_indexes(conn) -> bool:
    if not (db_name := conn.execute(text("SELECT DATABASE()")).scalar()):
        return False

    rows = conn.execute(
        text(
            """
            SELECT DISTINCT s.INDEX_NAME
            FROM information_schema.STATISTICS s
            LEFT JOIN information_schema.TABLE_CONSTRAINTS tc
                ON tc.TABLE_SCHEMA = s.TABLE_SCHEMA
                AND tc.TABLE_NAME = s.TABLE_NAME
                AND tc.CONSTRAINT_NAME = s.INDEX_NAME
                AND tc.CONSTRAINT_TYPE = 'UNIQUE'
            WHERE s.TABLE_SCHEMA = :db_name
              AND s.TABLE_NAME = 'queue'
              AND s.COLUMN_NAME = 'ticket_number'
              AND s.NON_UNIQUE = 0
              AND s.INDEX_NAME != 'PRIMARY'
            """
        ),
        {"db_name": db_name},
    ).fetchall()

    dropped = False
    for (idx_name,) in rows:
        safe_idx = idx_name.replace("`", "``")
        try:
            conn.execute(text(f"ALTER TABLE `queue` DROP INDEX `{safe_idx}`;"))
            print(f"[DB MIGRATION] Видалено унікальний індекс queue.{safe_idx} для щоденного скидання номерів.")
            dropped = True
        except OperationalError as exc:
            if _is_missing_mysql_index_error(exc):
                print(f"[DB MIGRATION] Унікальний індекс queue.{safe_idx} вже видалено іншим процесом.")
            else:
                raise
    return dropped


def _sqlite_queue_has_unique_ticket_number(conn, inspector) -> bool:
    unique_ticket_indexes = [
        idx["name"]
        for idx in inspector.get_indexes("queue")
        if idx.get("unique") and idx.get("column_names") == ["ticket_number"]
    ]
    if unique_ticket_indexes:
        return True

    table_sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'queue';")).scalar()
    if not table_sql:
        return False

    normalized_sql = " ".join(str(table_sql).lower().split())
    return "ticket_number" in normalized_sql and (
        "ticket_number integer not null unique" in normalized_sql
        or "ticket_number integer unique" in normalized_sql
        or "unique (ticket_number" in normalized_sql
        or "unique(ticket_number" in normalized_sql
    )


def _rebuild_sqlite_queue_without_ticket_unique(conn) -> None:
    cols = [row[1] for row in conn.execute(text("PRAGMA table_info('queue');")).fetchall()]
    if not cols:
        return

    quoted_cols = ", ".join(f'"{c.replace(chr(34), chr(34) * 2)}"' for c in cols)
    create_sql = """
    CREATE TABLE "queue_new" (
        id INTEGER NOT NULL PRIMARY KEY,
        ticket_day VARCHAR(10),
        ticket_number INTEGER NOT NULL,
        tracking_token VARCHAR(64) NOT NULL UNIQUE,
        phone TEXT,
        people_count INTEGER NOT NULL,
        shoe_sizes JSON NOT NULL,
        comment TEXT,
        status VARCHAR(15) NOT NULL,
        issue_status VARCHAR(64),
        issue_note TEXT,
        called_at DATETIME,
        created_at DATETIME NOT NULL,
        returned_at DATETIME,
        duration_minutes INTEGER NOT NULL,
        overtime_stopped_at DATETIME,
        session_start DATETIME,
        session_end DATETIME,
        telegram_chat_id VARCHAR(64),
        reminder_sent BOOLEAN NOT NULL,
        locale VARCHAR(8) DEFAULT 'uk'
    );
    """

    conn.execute(text("PRAGMA foreign_keys = OFF;"))
    try:
        conn.execute(text('DROP TABLE IF EXISTS "queue_new";'))
        conn.execute(text(create_sql))
        conn.execute(text(f'INSERT INTO "queue_new" ({quoted_cols}) SELECT {quoted_cols} FROM "queue";'))
        conn.execute(text('DROP TABLE "queue";'))
        conn.execute(text('ALTER TABLE "queue_new" RENAME TO "queue";'))
    finally:
        conn.execute(text("PRAGMA foreign_keys = ON;"))

    print("[DB MIGRATION] Пересоздано таблицю SQLite queue без UNIQUE на ticket_number.")


def _ensure_queue_ticket_indexes(conn, inspector, is_mysql: bool) -> None:
    existing_indexes = {idx.get("name"): idx for idx in inspector.get_indexes("queue")}

    if "ix_queue_ticket_number" not in existing_indexes:
        if is_mysql:
            conn.execute(text("CREATE INDEX `ix_queue_ticket_number` ON `queue` (`ticket_number`);"))
        else:
            conn.execute(text('CREATE INDEX "ix_queue_ticket_number" ON "queue" ("ticket_number");'))
        print("[DB MIGRATION] Додано індекс ix_queue_ticket_number до таблиці queue.")

    if "ix_queue_created_at_ticket_number" not in existing_indexes:
        if is_mysql:
            conn.execute(
                text("CREATE INDEX `ix_queue_created_at_ticket_number` ON `queue` (`created_at`, `ticket_number`);")
            )
        else:
            conn.execute(
                text('CREATE INDEX "ix_queue_created_at_ticket_number" ON "queue" ("created_at", "ticket_number");')
            )
        print("[DB MIGRATION] Додано індекс ix_queue_created_at_ticket_number до таблиці queue.")

    if "ticket_day" in {c["name"] for c in inspector.get_columns("queue")}:
        if "ix_queue_ticket_day_number" not in existing_indexes:
            if is_mysql:
                conn.execute(
                    text("CREATE INDEX `ix_queue_ticket_day_number` ON `queue` (`ticket_day`, `ticket_number`);")
                )
            else:
                conn.execute(
                    text('CREATE INDEX "ix_queue_ticket_day_number" ON "queue" ("ticket_day", "ticket_number");')
                )
            print("[DB MIGRATION] Додано індекс ix_queue_ticket_day_number до таблиці queue.")


def ensure_columns():
    inspector = inspect(engine)
    is_mysql = engine.dialect.name == "mysql"

    if inspector.has_table("users"):
        user_cols = {col["name"]: col for col in inspector.get_columns("users")}
        with engine.begin() as conn:
            if "password_hash" in user_cols and "password" not in user_cols:
                if is_mysql:
                    conn.execute(text("ALTER TABLE users CHANGE COLUMN password_hash password VARCHAR(255) NOT NULL;"))
                else:
                    conn.execute(text("ALTER TABLE users RENAME COLUMN password_hash TO password;"))
                print("[DB MIGRATION] Перейменовано колонку users.password_hash на users.password.")
            elif is_mysql and (pwd_col := user_cols.get("password")):
                col_len = getattr(pwd_col.get("type"), "length", None)
                if col_len is not None and col_len < 255:
                    conn.execute(text("ALTER TABLE users MODIFY COLUMN password VARCHAR(255) NOT NULL;"))
                    print("[DB MIGRATION] Розширено колонку users.password до VARCHAR(255) (MySQL).")

    if inspector.has_table("queue"):
        queue_cols = {col["name"]: col for col in inspector.get_columns("queue")}
        with engine.begin() as conn:
            if "ticket_day" not in queue_cols:
                conn.execute(text("ALTER TABLE queue ADD COLUMN ticket_day VARCHAR(10) DEFAULT NULL;"))
                print("[DB MIGRATION] Додано колонку ticket_day до таблиці queue.")

            if "issue_status" not in queue_cols:
                conn.execute(text("ALTER TABLE queue ADD COLUMN issue_status VARCHAR(64) DEFAULT NULL;"))
                print("[DB MIGRATION] Додано колонку issue_status до таблиці queue.")

            if "issue_note" not in queue_cols:
                conn.execute(text("ALTER TABLE queue ADD COLUMN issue_note TEXT DEFAULT NULL;"))
                print("[DB MIGRATION] Додано колонку issue_note до таблиці queue.")

            if "reminder_sent" not in queue_cols:
                default_sql = "BOOLEAN NOT NULL DEFAULT 0" if not is_mysql else "TINYINT(1) NOT NULL DEFAULT 0"
                conn.execute(text(f"ALTER TABLE queue ADD COLUMN reminder_sent {default_sql};"))
                print("[DB MIGRATION] Додано колонку reminder_sent до таблиці queue.")

            if "returned_at" not in queue_cols:
                dt_sql = "DATETIME" if not is_mysql else "DATETIME(6)"
                conn.execute(text(f"ALTER TABLE queue ADD COLUMN returned_at {dt_sql} DEFAULT NULL;"))
                print("[DB MIGRATION] Додано колонку returned_at до таблиці queue.")

            if "locale" not in queue_cols:
                conn.execute(text("ALTER TABLE queue ADD COLUMN locale VARCHAR(8) DEFAULT 'uk';"))
                print("[DB MIGRATION] Додано колонку locale до таблиці queue.")

            if is_mysql and (phone_col := queue_cols.get("phone")):
                is_nullable = (
                    phone_col["nullable"] if isinstance(phone_col, dict) else getattr(phone_col, "nullable", True)
                )
                if not is_nullable:
                    conn.execute(text("ALTER TABLE queue MODIFY COLUMN phone TEXT NULL;"))
                    print("[DB MIGRATION] Знято NOT NULL з колонки queue.phone (MySQL).")

            if is_mysql:
                _drop_mysql_ticket_number_unique_indexes(conn)
            elif _sqlite_queue_has_unique_ticket_number(conn, inspector):
                _rebuild_sqlite_queue_without_ticket_unique(conn)

            conn.execute(
                text(
                    """
                    UPDATE queue
                    SET ticket_day = COALESCE(NULLIF(ticket_day, ''), DATE(created_at))
                    WHERE ticket_day IS NULL OR ticket_day = '';
                    """
                )
            )

        refreshed_inspector = inspect(engine)
        with engine.begin() as conn:
            _ensure_queue_ticket_indexes(conn, refreshed_inspector, is_mysql)


def init_default_users(db: SessionLocal):
    default_users = [
        {"username": "admin", "role": "admin", "password": os.getenv("ADMIN_PIN", "0000")},
        {"username": "kasa1", "role": "kasa1", "password": os.getenv("KASA1_PIN", "1111")},
        {"username": "kasa2", "role": "kasa2", "password": os.getenv("KASA2_PIN", "2222")},
    ]
    for user_data in default_users:
        existing = db.query(User).filter(User.username == user_data["username"]).first()
        if not existing:
            hashed_password = get_password_hash(user_data["password"])
            new_user = User(username=user_data["username"], password=hashed_password, role=user_data["role"])
            db.add(new_user)
    db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    ensure_columns()
    set_event_loop(asyncio.get_running_loop())

    db = SessionLocal()
    try:
        init_inventory_db(db)
        init_default_users(db)
    finally:
        db.close()
    await init_telegram_bot()
    yield
    await stop_telegram_bot()


app = FastAPI(
    title="Ice Rink Queue System API",
    version="1.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def i18n_middleware(request: Request, call_next):
    locale = resolve_locale(request)
    request.state.locale = locale
    response = await call_next(request)

    query_lang = normalize_locale(request.query_params.get("lang"))
    if query_lang and request.cookies.get(LOCALE_COOKIE_NAME) != query_lang:
        response.set_cookie(
            key=LOCALE_COOKIE_NAME,
            value=query_lang,
            max_age=60 * 60 * 24 * 365,
            httponly=False,
            samesite="lax",
        )
    return response


@app.get("/api/i18n/{locale}.json", include_in_schema=False)
def get_i18n_catalog(locale: str):
    normalized = normalize_locale(locale) or DEFAULT_LOCALE
    if normalized not in SUPPORTED_LOCALES:
        normalized = DEFAULT_LOCALE
    catalog = load_catalog(normalized)
    return JSONResponse(
        content=catalog,
        headers={"Cache-Control": "public, max-age=300"},
    )


@app.get("/openapi.json", include_in_schema=False)
def get_openapi_endpoint(admin_session: str = Cookie(None)):
    if not auth.is_authenticated_kasa2(admin_session):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return get_openapi(title=app.title, version=app.version, routes=app.routes)


# Custom Protected Swagger UI Docs
@app.get("/docs", include_in_schema=False)
def custom_swagger_ui(request: Request, admin_session: str = Cookie(None)):
    if not auth.is_authenticated_kasa2(admin_session):
        return RedirectResponse(url="/login?next=/docs", status_code=303)
    return get_swagger_ui_html(openapi_url="/openapi.json", title="API Docs - Персонал")


# Attach limiter to app state and exception handler
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.dependency_overrides[payments.get_payment_service] = _build_payment_service


for item in [auth, db_admin, inventory, pages, payments, queue, status]:
    app.include_router(item.router)
