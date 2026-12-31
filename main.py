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


def ensure_columns():
    inspector = inspect(engine)
    dialect = engine.dialect.name

    if not inspector.has_table("payments"):
        return

    with engine.begin() as conn:
        if dialect == "mysql":
            payment_cols = {col["name"]: col for col in inspector.get_columns("payments")}
            provider_col = payment_cols.get("provider")
            col_type_str = str(provider_col.get("type", "")).lower() if provider_col else ""
            if "enum" in col_type_str and "portmone" not in col_type_str:
                conn.execute(
                    text(
                        "ALTER TABLE payments MODIFY COLUMN provider "
                        "ENUM('stripe', 'liqpay', 'monobank', 'portmone', 'cash', 'pos_terminal') NOT NULL;"
                    )
                )
                print("[DB MIGRATION] Додано 'portmone' до enum payments.provider (MySQL).")
        elif dialect == "postgresql":
            conn.execute(text("ALTER TYPE payment_provider ADD VALUE IF NOT EXISTS 'portmone';"))
            print("[DB MIGRATION] Додано 'portmone' до enum payment_provider (PostgreSQL).")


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
