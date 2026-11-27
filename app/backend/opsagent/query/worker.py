"""Isolated read-only DuckDB query worker subprocess (per 02_技术架构与接口.md §6).

Protocol:
- Reads a single JSON payload from stdin:
  {"db_path": "...", "sql": "...", "params": [...], "max_rows": 10000, "explain_only": false}
- Opens DuckDB in strict `read_only=True` mode and locks down configuration:
  enable_external_access=false, autoinstall_known_extensions=false,
  autoload_known_extensions=false, memory_limit='512MB', threads=2, lock_configuration=true.
- Writes a single JSON response to stdout.
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import duckdb


def _serialize(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return str(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    raw = sys.stdin.read()
    try:
        req = json.loads(raw)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"Invalid worker request JSON: {exc}"}))
        return 2

    db_path = req["db_path"]
    sql = req["sql"]
    params = req.get("params") or []
    max_rows = int(req.get("max_rows", 10000))
    explain_only = bool(req.get("explain_only", False))
    memory_limit = str(req.get("memory_limit", "512MB"))

    con = None
    try:
        con = duckdb.connect(
            database=db_path,
            read_only=True,
            config={
                "enable_external_access": False,
                "autoinstall_known_extensions": False,
                "autoload_known_extensions": False,
                "threads": 2,
                "memory_limit": memory_limit,
            },
        )
        # Lock configuration so SQL cannot alter security settings even if somehow reached
        con.execute("SET lock_configuration = true")

        if explain_only:
            rel = con.execute(f"EXPLAIN {sql}", params)
            plan = [r[1] if len(r) > 1 else str(r[0]) for r in rel.fetchall()]
            print(json.dumps({"ok": True, "explain": plan}, ensure_ascii=False))
            return 0

        cur = con.execute(sql, params)
        col_names = [d[0] for d in (cur.description or [])]
        fetched = cur.fetchmany(max_rows + 1)
        truncated = len(fetched) > max_rows
        rows_raw = fetched[:max_rows]
        rows = [
            {col: _serialize(val) for col, val in zip(col_names, row)}
            for row in rows_raw
        ]
        print(
            json.dumps(
                {
                    "ok": True,
                    "columns": col_names,
                    "rows": rows,
                    "row_count": len(rows),
                    "truncated": truncated,
                },
                ensure_ascii=False,
            )
        )
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                },
                ensure_ascii=False,
            )
        )
        return 1
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
