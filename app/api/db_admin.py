import asyncio
import enum
import json
import re
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    String,
    Table,
    cast,
    delete,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.auth import get_password_hash, verify_admin
from app.db import get_db
from app.models import Base, QueueItem, QueueStatus
from app.schemas import SqlQueryRequest
from app.ws_manager import manager

router = APIRouter(
    prefix="/api/db",
    tags=["DB Admin"],
    dependencies=[Depends(verify_admin)],
)

MAX_SQL_ROWS = 500

_main_loop: asyncio.AbstractEventLoop | None = None

_WRITE_KEYWORD_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|REPLACE|UPSERT|CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|ATTACH|DETACH|VACUUM|REINDEX)\b",
    re.IGNORECASE,
)
_PRAGMA_ASSIGNMENT_RE = re.compile(r"^\s*PRAGMA\s+[A-Za-z0-9_.]+\s*=", re.IGNORECASE)
_SALTED_HASH_RE = re.compile(r"^[0-9a-f]{32}\$[0-9a-f]{64}$", re.IGNORECASE)


def set_event_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    global _main_loop
    _main_loop = loop


def _schedule_broadcast(event: str) -> None:
    try:
        running_loop = asyncio.get_running_loop()
        running_loop.create_task(manager.broadcast(event))
        return
    except RuntimeError:
        pass

    loop = _main_loop
    if loop is not None and not loop.is_closed():
        asyncio.run_coroutine_threadsafe(manager.broadcast(event), loop)


def _broadcast_for_target(target: str) -> None:
    lowered = target.lower()
    if "queue" in lowered:
        _schedule_broadcast("QUEUE_UPDATED")
    if "skate_inventory" in lowered:
        _schedule_broadcast("INVENTORY_UPDATED")


def _strip_sql_comments_and_literals(sql: str) -> str:
    no_block = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    no_line = re.sub(r"--[^\r\n]*", " ", no_block)
    no_single = re.sub(r"'(?:''|\\.|[^'])*'", "''", no_line)
    no_double = re.sub(r'"(?:""|\\.|[^"])*"', '""', no_single)
    return no_double


def _is_read_only_safe(sql: str) -> bool:
    cleaned = _strip_sql_comments_and_literals(sql).strip().rstrip(";").strip()
    if not cleaned or ";" in cleaned or _PRAGMA_ASSIGNMENT_RE.match(cleaned):
        return False

    leading_match = re.match(r"^\(?\s*([A-Za-z]+)", cleaned)
    if not leading_match:
        return False
    if leading_match.group(1).upper() not in ("SELECT", "WITH", "SHOW", "DESCRIBE", "EXPLAIN", "PRAGMA"):
        return False

    return not _WRITE_KEYWORD_RE.search(cleaned)


def _is_write_statement(sql: str) -> bool:
    cleaned = _strip_sql_comments_and_literals(sql).strip()
    if not cleaned:
        return False
    return bool(_PRAGMA_ASSIGNMENT_RE.match(cleaned) or _WRITE_KEYWORD_RE.search(cleaned))


def _enum_values(col) -> list[Any] | None:
    if isinstance(col.type, SAEnum) and col.type.enum_class is not None:
        return [m.value for m in col.type.enum_class]
    return None


def _count_skates_in_use(db: Session, size_label: str | None) -> int:
    if not size_label:
        return 0
    target_size = size_label.strip()
    active_items = (
        db.query(QueueItem)
        .filter(QueueItem.status.in_([QueueStatus.WAITING, QueueStatus.CALLING, QueueStatus.SERVED]))
        .all()
    )
    in_use = 0
    for item in active_items:
        sizes = item.shoe_sizes or []
        if isinstance(sizes, str):
            try:
                sizes = json.loads(sizes)
            except Exception:
                sizes = [sizes]
        in_use += sum(1 for s in sizes if str(s).strip() == target_size)
    return in_use


def _validate_inventory_updates(db: Session, table: Table, pk_col, pk_val: Any, updates: dict[str, Any]) -> None:
    if "total_stock" not in updates and "maintenance_count" not in updates:
        return

    current_row = db.execute(select(table).where(pk_col == pk_val)).mappings().first()
    if current_row is None:
        raise HTTPException(status_code=404, detail="Рядок не знайдено")

    raw_stock = updates.get("total_stock", current_row.get("total_stock", 0))
    raw_maint = updates.get("maintenance_count", current_row.get("maintenance_count", 0))
    if raw_stock is None or raw_maint is None:
        raise HTTPException(status_code=422, detail="total_stock та maintenance_count не можуть бути порожніми")

    total_stock = int(raw_stock)
    maintenance_count = int(raw_maint)

    if total_stock < 0 or maintenance_count < 0:
        raise HTTPException(status_code=422, detail="Кількість ковзанів не може бути від'ємною")
    if maintenance_count > total_stock:
        raise HTTPException(status_code=422, detail="Кількість на обслуговуванні не може перевищувати загальний запас")

    in_use = _count_skates_in_use(db, current_row.get("size"))
    if total_stock < in_use:
        raise HTTPException(
            status_code=422,
            detail=f"Загальний запас ({total_stock}) не може бути меншим за кількість ковзанів у використанні ({in_use})",
        )


def _get_table(table_name: str) -> Table:
    table = Base.metadata.tables.get(table_name)
    if table is None:
        raise HTTPException(status_code=404, detail=f"Таблицю '{table_name}' не знайдено")
    return table


def _get_pk_column(table: Table):
    pks = list(table.primary_key.columns)
    if len(pks) != 1:
        raise HTTPException(
            status_code=400,
            detail="Підтримуються лише таблиці з одним первинним ключем",
        )
    return pks[0]


def _coerce_value(col, val: Any) -> Any:
    if val is None or (val == "" and col.nullable):
        return None

    col_type = col.type
    if isinstance(col_type, SAEnum):
        enum_cls = col_type.enum_class
        if enum_cls is not None:
            if isinstance(val, enum_cls):
                return val
            for member in enum_cls:
                if str(val) == member.value or str(val) == member.name:
                    return member
            raise HTTPException(status_code=422, detail=f"Недопустиме значення enum для '{col.name}': {val}")
        return str(val)

    if isinstance(col_type, JSON):
        if isinstance(val, (list, dict)):
            return val
        if isinstance(val, str):
            trimmed = val.strip()
            if trimmed == "" and col.nullable:
                return None
            try:
                return json.loads(trimmed)
            except json.JSONDecodeError as exc:
                raise HTTPException(status_code=422, detail=f"Невалідний JSON для '{col.name}': {exc}")
        return val

    try:
        py_type = col_type.python_type
    except NotImplementedError:
        return val

    try:
        if py_type is bool or isinstance(col_type, Boolean):
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                lowered = val.strip().lower()
                if lowered in ("true", "1", "yes", "on"):
                    return True
                if lowered in ("false", "0", "no", "off"):
                    return False
            raise ValueError(f"Cannot parse boolean from {val!r}")
        if py_type is int:
            return int(val)
        if py_type is float:
            return float(val)
        if py_type is datetime or isinstance(col_type, DateTime):
            if isinstance(val, datetime):
                return val
            return datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
        if py_type is date:
            if isinstance(val, date) and not isinstance(val, datetime):
                return val
            return date.fromisoformat(str(val).strip()[:10])
        return str(val)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Невірне значення для '{col.name}': {exc}")


def _serialize_cell(val: Any) -> Any:
    if isinstance(val, enum.Enum):
        return val.value
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, list):
        return [_serialize_cell(item) for item in val]
    if isinstance(val, dict):
        return {k: _serialize_cell(v) for k, v in val.items()}
    return val


def _serialize_row(row_mapping) -> dict[str, Any]:
    return {k: _serialize_cell(v) for k, v in row_mapping.items()}


@router.get("/tables")
def list_tables(db: Session = Depends(get_db)):
    result = []
    for name, table in sorted(Base.metadata.tables.items()):
        count = db.execute(select(func.count()).select_from(table)).scalar() or 0
        pk_cols = {c.name for c in table.primary_key.columns}
        columns = [
            {
                "name": col.name,
                "type": str(col.type),
                "primary_key": col.name in pk_cols,
                "nullable": col.nullable,
                "enum_values": _enum_values(col),
                "is_json": isinstance(col.type, JSON),
                "is_bool": isinstance(col.type, Boolean),
            }
            for col in table.columns
        ]
        result.append({"name": name, "row_count": count, "columns": columns})

    return {
        "dialect": db.bind.dialect.name if db.bind is not None else "unknown",
        "tables": result,
    }


@router.get("/tables/{table_name}/rows")
def get_rows(
    table_name: str,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    search: str = Query(""),
    db: Session = Depends(get_db),
):
    table = _get_table(table_name)
    stmt = select(table)
    count_stmt = select(func.count()).select_from(table)

    if search.strip():
        term = search.strip()
        pattern = f"%{term}%"
        filters = []
        for col in table.columns:
            if isinstance(col.type, SAEnum) and col.type.enum_class is not None:
                matching_members = [
                    m
                    for m in col.type.enum_class
                    if term.lower() in str(m.value).lower() or term.lower() in str(m.name).lower()
                ]
                filters.append(col.in_(matching_members) if matching_members else cast(col, String).ilike(pattern))
            else:
                filters.append(cast(col, String).ilike(pattern))

        stmt = stmt.where(or_(*filters))
        count_stmt = count_stmt.where(or_(*filters))

    pks = list(table.primary_key.columns)
    if pks:
        stmt = stmt.order_by(pks[0].desc())

    total = db.execute(count_stmt).scalar() or 0
    rows = db.execute(stmt.offset((page - 1) * limit).limit(limit)).mappings().all()

    return {
        "rows": [_serialize_row(r) for r in rows],
        "total": total,
        "page": page,
        "limit": limit,
        "pages": max(1, (total + limit - 1) // limit),
    }


@router.patch("/tables/{table_name}/rows/{row_id}")
def update_row(
    table_name: str,
    row_id: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
):
    table = _get_table(table_name)
    pk_col = _get_pk_column(table)
    pk_val = _coerce_value(pk_col, row_id)

    updates = {}
    for col_name, raw_val in payload.items():
        if col_name not in table.columns:
            raise HTTPException(status_code=400, detail=f"Невідома колонка '{col_name}'")
        col = table.columns[col_name]
        if col.primary_key:
            continue
        updates[col_name] = _coerce_value(col, raw_val)

    if table_name == "queue" and "shoe_sizes" in updates and "people_count" in table.columns:
        shoe_sizes = updates["shoe_sizes"]
        if isinstance(shoe_sizes, list) and "people_count" not in updates:
            updates["people_count"] = len(shoe_sizes)

    if table_name == "skate_inventory":
        _validate_inventory_updates(db, table, pk_col, pk_val, updates)

    if table_name == "users" and "password" in updates:
        raw_pwd = updates["password"]
        if raw_pwd is None or not str(raw_pwd):
            raise HTTPException(status_code=422, detail="Пароль не може бути порожнім")
        if not _SALTED_HASH_RE.match(str(raw_pwd)):
            updates["password"] = get_password_hash(str(raw_pwd))

    if not updates:
        return {"status": "no_changes"}

    try:
        res = db.execute(update(table).where(pk_col == pk_val).values(**updates))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Рядок не знайдено")
        db.commit()
    except HTTPException:
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Помилка цілісності даних: {exc.orig or exc}")
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Помилка оновлення рядка: {exc.orig or exc}")

    _broadcast_for_target(table_name)
    return {"status": "updated"}


@router.delete("/tables/{table_name}/rows/{row_id}")
def delete_row(
    table_name: str,
    row_id: str,
    db: Session = Depends(get_db),
):
    table = _get_table(table_name)
    pk_col = _get_pk_column(table)
    pk_val = _coerce_value(pk_col, row_id)

    try:
        if table_name == "skate_inventory" and "is_deleted" in table.columns:
            res = db.execute(update(table).where(pk_col == pk_val).values(is_deleted=True))
        else:
            res = db.execute(delete(table).where(pk_col == pk_val))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Рядок не знайдено")
        db.commit()
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Не вдалося видалити рядок: {exc}")

    _broadcast_for_target(table_name)
    return {"status": "deleted"}


@router.post("/query")
def run_sql_query(payload: SqlQueryRequest, db: Session = Depends(get_db)):
    sql = (payload.sql or "").strip()
    if not sql:
        raise HTTPException(status_code=422, detail="SQL-запит не може бути порожнім")

    if payload.read_only and not _is_read_only_safe(sql):
        raise HTTPException(
            status_code=400,
            detail="Увімкнено режим лише читання (дозволено лише безпечні запити читання без змін даних та PRAGMA-присвоювань)",
        )

    is_write = _is_write_statement(sql)

    try:
        result = db.execute(text(sql))
        if result.returns_rows:
            columns = [
                {
                    "name": col_name,
                    "type": "QUERY",
                    "primary_key": False,
                    "nullable": True,
                    "enum_values": None,
                    "is_json": False,
                    "is_bool": False,
                }
                for col_name in result.keys()
            ]
            raw_rows = result.mappings().fetchmany(MAX_SQL_ROWS + 1)
            truncated = len(raw_rows) > MAX_SQL_ROWS
            rows = [_serialize_row(r) for r in raw_rows[:MAX_SQL_ROWS]]
            if is_write:
                db.commit()
                _broadcast_for_target(sql)
            return {
                "kind": "rows",
                "columns": columns,
                "rows": rows,
                "total": len(rows),
                "truncated": truncated,
                "limit": MAX_SQL_ROWS,
                "page": 1,
                "pages": 1,
            }

        rowcount = result.rowcount if result.rowcount is not None and result.rowcount >= 0 else 0
        db.commit()
        _broadcast_for_target(sql)

        return {
            "kind": "affected",
            "rowcount": rowcount,
            "message": f"Виконано. Змінено рядків: {rowcount}",
        }
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=f"Помилка SQL: {exc.orig or exc}")
