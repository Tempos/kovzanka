import asyncio
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from sqlalchemy import inspect, text

from app.api import auth, db_admin, inventory, pages, queue, status
from app.api.auth import get_password_hash
from app.bot import init_telegram_bot, stop_telegram_bot
from app.inventory import init_inventory_db
from app.models import User

load_dotenv()
import os

from fastapi import Cookie, FastAPI, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.api.db_admin import set_event_loop
from app.db import SessionLocal, engine
from app.limiter import limiter
from app.models import Base


def _drop_mysql_ticket_number_unique_indexes(conn) -> None:
    if not (db_name:= conn.execute(text("SELECT DATABASE()")).scalar()):
        return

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

    for (idx_name,) in rows:
        safe_idx = idx_name.replace("`", "``")
        conn.execute(text(f"ALTER TABLE `queue` DROP INDEX `{safe_idx}`;"))
        print(f"[DB MIGRATION] Видалено унікальний індекс queue.{safe_idx} для щоденного скидання номерів.")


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

            if is_mysql and (phone_col := queue_cols.get("phone")):
                is_nullable = (
                    phone_col["nullable"] if isinstance(phone_col, dict) else getattr(phone_col, "nullable", True)
                )
                if not is_nullable:
                    conn.execute(text("ALTER TABLE queue MODIFY COLUMN phone TEXT NULL;"))
                    print("[DB MIGRATION] Знято NOT NULL з колонки queue.phone (MySQL).")

            if is_mysql:
                _drop_mysql_ticket_number_unique_indexes(conn)
            else:
                unique_ticket_indexes = [
                    idx["name"]
                    for idx in inspector.get_indexes("queue")
                    if idx.get("unique") and idx.get("column_names") == ["ticket_number"]
                ]
                if unique_ticket_indexes:
                    print(
                        "[DB WARNING] SQLite таблиця queue містить унікальний індекс на ticket_number "
                        f"({', '.join(filter(None, unique_ticket_indexes))}). "
                        "Для існуючої SQLite БД пересоздайте таблицю queue без UNIQUE на ticket_number."
                    )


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

for item in [auth, db_admin, inventory, pages, queue, status]:
    app.include_router(item.router)
