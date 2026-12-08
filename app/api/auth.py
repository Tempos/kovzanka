import hashlib
import os
import secrets
import time
from urllib.parse import urlparse

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.limiter import limiter
from app.models import User
from app.schemas import LoginRequest

router = APIRouter(tags=["API Endpoints"])

SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "36000"))

# Session stores {session_token: expires_at_monotonic} for each station
KASA1_SESSIONS: dict[str, float] = {}
KASA2_SESSIONS: dict[str, float] = {}
ADMIN_SESSIONS: dict[str, float] = {}


def _issue_session(store: dict[str, float], token: str, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
    store[token] = time.monotonic() + ttl_seconds


def _is_valid_session(store: dict[str, float], token: str | None, now: float) -> bool:
    if not token:
        return False
    expires_at = store.get(token)
    if expires_at is None:
        return False
    if now >= expires_at:
        store.pop(token, None)
        return False
    return True


@router.post("/api/login")
@limiter.limit("5/minute")
def login(
    data: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    clean_username = data.username.strip()
    if not clean_username or not data.password:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Введіть логін та пароль"
        )

    user = db.query(User).filter(User.username == clean_username).first()
    if not user or not verify_password(data.password, user.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Невірний логін або пароль"
        )

    assigned_role = (user.role or "").strip().lower()
    session_token = secrets.token_hex(32)

    if assigned_role == "admin":
        _issue_session(ADMIN_SESSIONS, session_token)
        _issue_session(KASA1_SESSIONS, session_token)
        _issue_session(KASA2_SESSIONS, session_token)
        cookie_name = "admin_session"
    elif assigned_role in ("kasa1", "cashier1"):
        _issue_session(KASA1_SESSIONS, session_token)
        cookie_name = "kasa1_session"
    elif assigned_role in ("kasa2", "cashier2", "cashier"):
        _issue_session(KASA2_SESSIONS, session_token)
        cookie_name = "kasa2_session"
    else:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Неприпустима роль користувача",
        )

    response.set_cookie(
        key=cookie_name,
        value=session_token,
        httponly=True,
        samesite="lax",
        secure=os.getenv("COOKIE_SECURE", "true").lower() == "true",
        max_age=SESSION_TTL_SECONDS,
    )
    return {"status": "success", "username": user.username, "role": assigned_role}


@router.get("/logout")
def logout_endpoint(
    request: Request,
    response: Response,
    kasa1_session: str | None = Cookie(None),
    kasa2_session: str | None = Cookie(None),
    admin_session: str | None = Cookie(None),
):
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    host = request.url.netloc

    is_same_origin = bool(
        origin
        and urlparse(origin).netloc == host
        or not origin
        and referer
        and urlparse(referer).netloc == host
    )
    if not is_same_origin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-site logout requests are not allowed",
        )

    if kasa1_session:
        KASA1_SESSIONS.pop(kasa1_session, None)
    if kasa2_session:
        KASA2_SESSIONS.pop(kasa2_session, None)
    if admin_session:
        ADMIN_SESSIONS.pop(admin_session, None)

    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie("kasa1_session")
    response.delete_cookie("kasa2_session")
    response.delete_cookie("admin_session")
    return response


def get_authenticated_roles(
    admin_session: str | None = None,
    kasa1_session: str | None = None,
    kasa2_session: str | None = None,
) -> set[str]:
    now = time.monotonic()
    roles: set[str] = set()
    if _is_valid_session(ADMIN_SESSIONS, admin_session, now):
        roles.update({"admin", "kasa1", "kasa2"})
    if _is_valid_session(KASA1_SESSIONS, kasa1_session, now):
        roles.add("kasa1")
    if _is_valid_session(KASA2_SESSIONS, kasa2_session, now):
        roles.add("kasa2")
    return roles


def has_any_role(
    allowed_roles: set[str],
    admin_session: str | None = None,
    kasa1_session: str | None = None,
    kasa2_session: str | None = None,
) -> bool:
    return bool(
        get_authenticated_roles(admin_session, kasa1_session, kasa2_session)
        & allowed_roles
    )


def build_role_context(
    admin_session: str | None = None,
    kasa1_session: str | None = None,
    kasa2_session: str | None = None,
) -> dict:
    roles = get_authenticated_roles(admin_session, kasa1_session, kasa2_session)
    is_admin = "admin" in roles
    is_kasa2 = "kasa2" in roles and not is_admin
    is_kasa1 = "kasa1" in roles and not is_admin and not is_kasa2
    role = (
        "admin" if is_admin else "kasa2" if is_kasa2 else "kasa1" if is_kasa1 else None
    )

    return {
        "is_admin": is_admin,
        "is_kasa1": is_kasa1,
        "is_kasa2": is_kasa2,
        "role": role,
        "roles": roles,
    }


def is_authenticated_kasa1(
    kasa1_session: str | None = None, admin_session: str | None = None
) -> bool:
    return "kasa1" in get_authenticated_roles(
        admin_session=admin_session, kasa1_session=kasa1_session
    )


def is_authenticated_kasa2(
    kasa2_session: str | None = None, admin_session: str | None = None
) -> bool:
    return "kasa2" in get_authenticated_roles(
        admin_session=admin_session, kasa2_session=kasa2_session
    )


def is_authenticated_admin(admin_session: str | None = None) -> bool:
    return "admin" in get_authenticated_roles(admin_session=admin_session)


# FastAPI dependencies
def verify_kasa1(
    kasa1_session: str | None = Cookie(None),
    admin_session: str | None = Cookie(None),
):
    if not is_authenticated_kasa1(kasa1_session, admin_session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Необхідна авторизація Каси 1",
        )


def verify_kasa2(
    kasa2_session: str | None = Cookie(None),
    admin_session: str | None = Cookie(None),
):
    if not is_authenticated_kasa2(kasa2_session, admin_session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Необхідна авторизація Каси 2",
        )


def verify_admin(admin_session: str | None = Cookie(None)):
    if not is_authenticated_admin(admin_session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Необхідні права адміністратора",
        )


def verify_password(plain_password: str, stored_hash: str) -> bool:
    """Перевірка пароля через вбудований hashlib з унікальною сіллю"""
    try:
        if not stored_hash or "$" not in stored_hash:
            return False
        salt, pwd_hash = stored_hash.split("$", 1)
        check_hash = hashlib.sha256((salt + plain_password).encode("utf-8")).hexdigest()
        return check_hash == pwd_hash
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    """Генерація безпечного хешу з сіллю через hashlib"""
    salt = secrets.token_hex(16)
    pwd_hash = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return f"{salt}${pwd_hash}"
