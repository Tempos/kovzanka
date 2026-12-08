import enum
import json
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
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.auth import verify_admin
from app.db import get_db
from app.models import Base
from app.schemas import SqlQueryRequest
from app.ws_manager import manager

router = APIRouter(
    prefix="/api/db",
    tags=["DB Admin"],
    dependencies=[Depends(verify_admin)],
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

    # SQLAlchemy Enum (e.g., QueueStatus)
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

    # JSON column (e.g., queue.shoe_sizes)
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


async def _notify_if_needed(table_name: str):
    if table_name == "queue":
        await manager.broadcast("QUEUE_UPDATED")


@router.get("/tables")
def list_tables(db: Session = Depends(get_db)):
    result = []
    for name, table in sorted(Base.metadata.tables.items()):
        count = db.execute(select(func.count()).select_from(table)).scalar() or 0
        pk_cols = {c.name for c in table.primary_key.columns}
        columns = []
        for col in table.columns:
            enum_values = None
            if isinstance(col.type, SAEnum) and col.type.enum_class is not None:
                enum_values = [m.value for m in col.type.enum_class]
            columns.append(
                {
                    "name": col.name,
                    "type": str(col.type),
                    "primary_key": col.name in pk_cols,
                    "nullable": col.nullable,
                    "enum_values": enum_values,
                    "is_json": isinstance(col.type, JSON),
                    "is_bool": isinstance(col.type, Boolean),
                }
            )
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
                # Match against enum member values (e.g. "ЧЕКАЄ") and names (e.g. "WAITING")
                matching_members = [
                    m
                    for m in col.type.enum_class
                    if term.lower() in str(m.value).lower() or term.lower() in str(m.name).lower()
                ]
                if matching_members:
                    filters.append(col.in_(matching_members))
                else:
                    filters.append(cast(col, String).ilike(pattern))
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
async def update_row(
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

    if not updates:
        return {"status": "no_changes"}

    res = db.execute(update(table).where(pk_col == pk_val).values(**updates))
    if res.rowcount == 0:
        raise HTTPException(status_code=404, detail="Рядок не знайдено")
    db.commit()
    await _notify_if_needed(table_name)
    return {"status": "updated"}


@router.delete("/tables/{table_name}/rows/{row_id}")
async def delete_row(
    table_name: str,
    row_id: str,
    db: Session = Depends(get_db),
):
    table = _get_table(table_name)
    pk_col = _get_pk_column(table)
    pk_val = _coerce_value(pk_col, row_id)

    try:
        res = db.execute(delete(table).where(pk_col == pk_val))
        if res.rowcount == 0:
            raise HTTPException(status_code=404, detail="Рядок не знайдено")
        db.commit()
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Не вдалося видалити рядок: {exc}")

    await _notify_if_needed(table_name)
    return {"status": "deleted"}


@router.post("/query")
def run_sql_query(payload: SqlQueryRequest, db: Session = Depends(get_db)):
    sql = (payload.sql or "").strip()
    if not sql:
        raise HTTPException(status_code=422, detail="SQL-запит не може бути порожнім")

    leading = sql.lstrip(" (").split(None, 1)[0].upper() if sql.lstrip(" (") else ""
    is_select_like = leading in ("SELECT", "WITH", "SHOW", "DESCRIBE", "EXPLAIN", "PRAGMA")

    if payload.read_only and not is_select_like:
        raise HTTPException(
            status_code=400,
            detail="Увімкнено режим лише читання (дозволено лише SELECT / WITH / SHOW / PRAGMA)",
        )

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
            rows = [_serialize_row(r) for r in result.mappings().all()]
            return {
                "kind": "rows",
                "columns": columns,
                "rows": rows,
                "total": len(rows),
                "page": 1,
                "limit": max(1, len(rows)),
                "pages": 1,
            }

        rowcount = result.rowcount if result.rowcount is not None and result.rowcount >= 0 else 0
        db.commit()
        if "queue" in sql.lower():
            # Best-effort broadcast if queue table was modified via SQL
            import asyncio

            try:
                loop = asyncio.get_running_loop()
                loop.create_task(manager.broadcast("QUEUE_UPDATED"))
            except RuntimeError:
                pass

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
