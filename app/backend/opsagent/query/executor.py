"""Subprocess-isolated DuckDB query executor with timeout, cancellation, and AST guard."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from opsagent.query.ast_guard import validate_sql_ast


@dataclass
class ExecutionBudget:
    preview_rows: int = 200
    max_interactive_rows: int = 10_000
    timeout_seconds: float = 20.0
    max_concurrent_workers: int = 2
    memory_limit: str = "512MB"


@dataclass
class RawQueryOutput:
    ok: bool
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    duration_ms: float = 0.0
    error: Optional[str] = None
    blocked_reasons: list[str] = field(default_factory=list)
    cancelled: bool = False


class IsolatedQueryExecutor:
    """Executes validated SQL inside a locked-down read-only DuckDB subprocess."""

    def __init__(self, budget: Optional[ExecutionBudget] = None):
        self.budget = budget or ExecutionBudget()
        self._sem = threading.Semaphore(self.budget.max_concurrent_workers)
        self._active_procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    def cancel(self, run_id: str) -> bool:
        """Force-terminate any active query subprocess associated with run_id (T24)."""
        with self._lock:
            proc = self._active_procs.get(run_id)
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                return True
            except Exception:
                return False
        return False

    def execute(
        self,
        *,
        db_path: Path | str,
        sql: str,
        allowed_tables: Iterable[str],
        params: Optional[list[Any]] = None,
        max_rows: Optional[int] = None,
        timeout_seconds: Optional[float] = None,
        run_id: Optional[str] = None,
        explain_first: bool = False,
        forbid_raw_sales_quota_join: bool = True,
    ) -> RawQueryOutput:
        t0 = time.perf_counter()

        guard = validate_sql_ast(
            sql,
            allowed_tables,
            forbid_raw_sales_quota_join=forbid_raw_sales_quota_join,
        )
        if not guard.allowed:
            return RawQueryOutput(
                ok=False,
                error="Query blocked by SQL AST security guard.",
                blocked_reasons=guard.reasons,
                duration_ms=(time.perf_counter() - t0) * 1000,
            )

        timeout = timeout_seconds if timeout_seconds is not None else self.budget.timeout_seconds
        limit = min(max_rows or self.budget.max_interactive_rows, self.budget.max_interactive_rows)

        with self._sem:
            if explain_first:
                exp_out = self._run_worker(
                    db_path=str(db_path),
                    sql=sql,
                    params=params or [],
                    max_rows=10,
                    timeout=min(timeout, 5.0),
                    run_id=run_id,
                    explain_only=True,
                )
                if not exp_out.ok:
                    exp_out.duration_ms = (time.perf_counter() - t0) * 1000
                    return exp_out

            out = self._run_worker(
                db_path=str(db_path),
                sql=sql,
                params=params or [],
                max_rows=limit,
                timeout=timeout,
                run_id=run_id,
                explain_only=False,
            )
            out.duration_ms = (time.perf_counter() - t0) * 1000
            return out

    def _run_worker(
        self,
        *,
        db_path: str,
        sql: str,
        params: list[Any],
        max_rows: int,
        timeout: float,
        run_id: Optional[str],
        explain_only: bool,
    ) -> RawQueryOutput:
        payload = json.dumps(
            {
                "db_path": db_path,
                "sql": sql,
                "params": params,
                "max_rows": max_rows,
                "explain_only": explain_only,
                "memory_limit": self.budget.memory_limit,
            },
            ensure_ascii=False,
            default=str,
        )
        env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "TEMP": os.environ.get("TEMP", ""),
            "TMP": os.environ.get("TMP", ""),
            "PYTHONUTF8": "1",
        }
        if os.environ.get("PYTHONPATH"):
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]

        proc = subprocess.Popen(
            [sys.executable, "-m", "opsagent.query.worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        if run_id:
            with self._lock:
                self._active_procs[run_id] = proc
        try:
            stdout, stderr = proc.communicate(input=payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return RawQueryOutput(
                ok=False,
                error=f"Query timed out after {timeout:.1f}s and worker subprocess was terminated.",
            )
        finally:
            if run_id:
                with self._lock:
                    self._active_procs.pop(run_id, None)

        if proc.returncode != 0 and not stdout.strip():
            return RawQueryOutput(
                ok=False,
                cancelled=(proc.returncode < 0 or proc.returncode == 1),
                error=f"Query worker terminated (exit={proc.returncode}): {stderr.strip()}",
            )
        try:
            data = json.loads(stdout.strip().splitlines()[-1])
        except Exception as exc:
            return RawQueryOutput(
                ok=False,
                error=f"Failed to decode worker response: {exc}; stderr={stderr.strip()[:200]}",
            )
        if not data.get("ok"):
            return RawQueryOutput(ok=False, error=str(data.get("error", "Unknown DuckDB error")))

        return RawQueryOutput(
            ok=True,
            columns=data.get("columns", []),
            rows=data.get("rows", []),
            row_count=int(data.get("row_count", 0)),
            truncated=bool(data.get("truncated", False)),
        )
