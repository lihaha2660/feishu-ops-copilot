"""Read-only SQL with defence in depth.

Layer 1: lexical rejection of writes, comments, multiple statements and SQLite
internals. Layer 2: SQLite's authorizer allows only SELECT/READ/FUNCTION on an
explicit table allowlist. Layer 3: the connection is opened in ``mode=ro`` with
``query_only`` enabled. Layer 4: bounded rows, parameters and a progress timeout.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

DEFAULT_ALLOWED_TABLES = frozenset({"payments", "notifications"})
MAX_SQL_BYTES = 4000
MAX_PARAMS = 32


class SqlGuardError(ValueError):
    """Raised when SQL is rejected or cannot be executed safely."""


@dataclass(slots=True)
class QueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool = False
    scanned_rows: int = 0


_FORBIDDEN_KEYWORDS = re.compile(
    r"""(?ix)\b(
        insert|update|delete|replace|upsert|drop|alter|create|attach|detach|
        pragma|vacuum|reindex|analyze|begin|commit|rollback|savepoint|release|
        trigger|grant|revoke|exec|execute|call|load_extension|writefile|readfile|
        fts3_tokenizer|sqlite_master|sqlite_schema|sqlite_temp_master|
        sqlite_temp_schema|sqlite_sequence|pragma_[a-z0-9_]+
    )\b"""
)
_DENIED_FUNCTIONS = frozenset({"load_extension", "writefile", "readfile", "edit", "fts3_tokenizer"})
_WRITE_ACTIONS = {
    getattr(sqlite3, name)
    for name in (
        "SQLITE_INSERT",
        "SQLITE_UPDATE",
        "SQLITE_DELETE",
        "SQLITE_CREATE_INDEX",
        "SQLITE_CREATE_TABLE",
        "SQLITE_CREATE_TEMP_INDEX",
        "SQLITE_CREATE_TEMP_TABLE",
        "SQLITE_CREATE_TEMP_TRIGGER",
        "SQLITE_CREATE_TEMP_VIEW",
        "SQLITE_CREATE_TRIGGER",
        "SQLITE_CREATE_VIEW",
        "SQLITE_CREATE_VTABLE",
        "SQLITE_DROP_INDEX",
        "SQLITE_DROP_TABLE",
        "SQLITE_DROP_TEMP_INDEX",
        "SQLITE_DROP_TEMP_TABLE",
        "SQLITE_DROP_TEMP_TRIGGER",
        "SQLITE_DROP_TEMP_VIEW",
        "SQLITE_DROP_TRIGGER",
        "SQLITE_DROP_VIEW",
        "SQLITE_DROP_VTABLE",
        "SQLITE_ALTER_TABLE",
        "SQLITE_REINDEX",
        "SQLITE_ANALYZE",
        "SQLITE_ATTACH",
        "SQLITE_DETACH",
        "SQLITE_PRAGMA",
        "SQLITE_TRANSACTION",
        "SQLITE_SAVEPOINT",
    )
    if hasattr(sqlite3, name)
}
_ALLOWED_ACTIONS = {
    getattr(sqlite3, name)
    for name in ("SQLITE_SELECT", "SQLITE_READ", "SQLITE_FUNCTION", "SQLITE_RECURSIVE")
    if hasattr(sqlite3, name)
}


def validate_readonly_sql(sql: str) -> str:
    if not isinstance(sql, str):
        raise SqlGuardError("SQL 必须是字符串。")
    if "\x00" in sql:
        raise SqlGuardError("SQL 中包含非法控制字符。")
    text = sql.strip()
    if not text:
        raise SqlGuardError("SQL 不能为空。")
    if len(text.encode("utf-8")) > MAX_SQL_BYTES:
        raise SqlGuardError("SQL 过长，已拒绝执行。")
    # Allow one optional trailing semicolon, never a second statement.
    if ";" in text.rstrip(";").strip():
        raise SqlGuardError("只允许执行单条查询语句。")
    text = text.rstrip(";").strip()
    if not re.match(r"(?is)^(?:SELECT|WITH)\b", text):
        raise SqlGuardError("只允许 SELECT 或 WITH ... SELECT 只读查询。")
    if "--" in text or "/*" in text or "*/" in text:
        raise SqlGuardError("SQL 注释不被允许。")
    match = _FORBIDDEN_KEYWORDS.search(text)
    if match:
        raise SqlGuardError(f"检测到不允许的 SQL 关键字：{match.group(1).upper()}。")
    return text


def _validate_params(params: Iterable[Any] | None) -> tuple[Any, ...]:
    if params is None:
        return ()
    if not isinstance(params, (list, tuple)):
        raise SqlGuardError("查询参数必须是数组。")
    if len(params) > MAX_PARAMS:
        raise SqlGuardError("查询参数过多。")
    result: list[Any] = []
    for value in params:
        if value is not None and not isinstance(value, (str, int, float)):
            raise SqlGuardError("查询参数只支持字符串、数字或 null。")
        if isinstance(value, str) and len(value) > 256:
            raise SqlGuardError("查询参数过长。")
        result.append(value)
    return tuple(result)


def execute_readonly_query(
    db_path: str | Path,
    sql: str,
    params: Iterable[Any] | None = None,
    *,
    max_rows: int = 50,
    timeout_seconds: float = 1.5,
    allowed_tables: Iterable[str] = DEFAULT_ALLOWED_TABLES,
) -> QueryResult:
    statement = validate_readonly_sql(sql)
    bindings = _validate_params(params)
    allowed = frozenset(allowed_tables)
    max_rows = max(1, min(int(max_rows), 200))
    deadline = time.monotonic() + max(0.05, float(timeout_seconds))
    conn: sqlite3.Connection | None = None
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        # READ events are raised both for real tables and for CTE names. Record
        # the real schema first: a CTE is allowed, any other real table is not.
        physical_names = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
        }

        def authorizer(action: int, arg1: str | None, arg2: str | None, db_name: str | None, source: str | None) -> int:
            if action == sqlite3.SQLITE_READ:
                if arg1 in allowed:
                    return sqlite3.SQLITE_OK
                # Names that are not physical tables can only be CTEs (the
                # statement was already validated and cannot create objects).
                return sqlite3.SQLITE_OK if arg1 not in physical_names else sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_FUNCTION:
                return sqlite3.SQLITE_DENY if (arg2 or "").lower() in _DENIED_FUNCTIONS else sqlite3.SQLITE_OK
            if action in _ALLOWED_ACTIONS and action not in _WRITE_ACTIONS:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_RECURSIVE:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        conn.set_authorizer(authorizer)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
        cursor = conn.execute(statement, bindings)
        if cursor.description is None:
            raise SqlGuardError("查询没有返回结果集。")
        columns = [item[0] for item in cursor.description]
        fetched = cursor.fetchmany(max_rows + 1)
        truncated = len(fetched) > max_rows
        rows = [{key: row[key] for key in columns} for row in fetched[:max_rows]]
        return QueryResult(columns=columns, rows=rows, truncated=truncated, scanned_rows=len(rows))
    except SqlGuardError:
        raise
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "interrupted" in message:
            raise SqlGuardError("查询超过执行时间上限，已中止。") from None
        if "not authorized" in message or "readonly" in message or "read-only" in message:
            raise SqlGuardError("查询访问了未授权对象，或尝试了写操作，已拒绝。") from None
        raise SqlGuardError("SQL 无法执行，请检查表名、字段名与语法。") from None
    except sqlite3.DatabaseError:
        raise SqlGuardError("SQL 被安全策略拒绝，或语句无法解析。") from None
    finally:
        if conn is not None:
            conn.close()
