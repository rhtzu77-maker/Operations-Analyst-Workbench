"""SQLite metadata store + immutable result/bundle artifact persistence.

Handles:
- Query results persisted to JSON/Parquet with exact row lookup for EvidenceRef resolution.
- Threads & branches (preserving parent branch history cleanly, T24).
- Dashboards with optimistic concurrency revision locking.
- Runs, SSE event logs, cancellation state, and idempotency records (`run_id+step_id+input_hash`).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

from opsagent.contracts import (
    AnalysisContext,
    AnalysisResult,
    DashboardState,
    utc_now_iso,
)


class RevisionConflictError(Exception):
    """Raised when optimistic concurrency revision check fails on dashboard update."""

    def __init__(self, expected: int, actual: int):
        super().__init__(f"Dashboard revision conflict: expected={expected}, actual={actual}")
        self.expected = expected
        self.actual = actual


class ArtifactStore:
    """Local single-writer SQLite state + file-backed artifact storage."""

    def __init__(self, artifacts_root: Path):
        self.root = Path(artifacts_root).resolve()
        self.results_dir = self.root / "results"
        self.derived_dir = self.root / "derived"
        self.exports_dir = self.root / "exports"
        self.bundles_dir = self.root / "bundles"
        self.cache_dir = self.root / "cache"
        for d in (self.root, self.results_dir, self.derived_dir, self.exports_dir, self.bundles_dir, self.cache_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "opsagent_meta.sqlite3"
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=15.0)
        con.row_factory = sqlite3.Row
        return con

    def _init_db(self) -> None:
        with self._lock, self._connect() as con:
            con.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    snapshot_id TEXT,
                    content_hash TEXT,
                    uri TEXT NOT NULL,
                    meta_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dashboards (
                    dashboard_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    state_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS threads (
                    thread_id TEXT NOT NULL,
                    branch_id TEXT NOT NULL,
                    parent_branch_id TEXT,
                    context_revision INTEGER NOT NULL,
                    context_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (thread_id, branch_id)
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    branch_id TEXT NOT NULL,
                    context_revision INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    result_json TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS run_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    context_revision INTEGER NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS idempotency (
                    idem_key TEXT PRIMARY KEY,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    # ── Result & Bundle Artifacts ─────────────────────────────────────────────

    def save_result(
        self,
        result: AnalysisResult,
        full_rows: list[dict[str, Any]],
        *,
        query_dict: Optional[dict[str, Any]] = None,
    ) -> str:
        path = self.results_dir / f"{result.result_id}.json"
        payload: dict[str, Any] = {
            "result": result.model_dump(mode="json"),
            "rows": full_rows,
        }
        if query_dict is not None:
            payload["query"] = query_dict
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        uri = str(path)
        with self._lock, self._connect() as con:
            con.execute(
                """
                INSERT OR REPLACE INTO artifacts (artifact_id, kind, snapshot_id, content_hash, uri, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.result_id,
                    "analysis_result",
                    result.snapshot_id,
                    result.query_hash,
                    uri,
                    json.dumps(
                        {
                            "row_count": result.row_count,
                            "columns": result.columns,
                            "exploratory": result.exploratory,
                            "status": result.status,
                            "dataset_mode": result.dataset_mode.value,
                        },
                        ensure_ascii=False,
                    ),
                    result.created_at,
                ),
            )
        return uri

    def load_result(self, result_id: str) -> Optional[dict[str, Any]]:
        path = self.results_dir / f"{result_id}.json"
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def save_derived(
        self,
        artifact_id: str,
        kind: str,
        data: dict[str, Any],
        *,
        snapshot_id: str = "",
    ) -> str:
        """Persist derived diagnostic or scenario artifacts so EvidenceVerifier can audit them independently."""
        payload = {"kind": kind, "snapshot_id": snapshot_id, "data": data}
        return self.save_json_artifact(
            artifact_id,
            kind,
            payload,
            snapshot_id=snapshot_id,
            subdir="derived",
        )

    def load_derived(self, artifact_id: str) -> Optional[dict[str, Any]]:
        path = self.derived_dir / f"{artifact_id}.json"
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def save_json_artifact(
        self,
        artifact_id: str,
        kind: str,
        data: dict[str, Any],
        *,
        snapshot_id: str = "",
        content_hash: str = "",
        subdir: str = "bundles",
    ) -> str:
        target_dir = self.root / subdir
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / f"{artifact_id}.json"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        uri = str(path)
        with self._lock, self._connect() as con:
            con.execute(
                """
                INSERT OR REPLACE INTO artifacts (artifact_id, kind, snapshot_id, content_hash, uri, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (artifact_id, kind, snapshot_id, content_hash, uri, json.dumps({"kind": kind}), utc_now_iso()),
            )
        return uri

    def get_artifact(
        self,
        artifact_id: str,
        *,
        offset: int = 0,
        limit: int = 200,
    ) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)).fetchone()
        if not row:
            return None
        uri = Path(row["uri"])
        out: dict[str, Any] = {
            "artifact_id": row["artifact_id"],
            "kind": row["kind"],
            "snapshot_id": row["snapshot_id"],
            "content_hash": row["content_hash"],
            "uri": str(uri),
            "meta": json.loads(row["meta_json"]),
            "created_at": row["created_at"],
        }
        if uri.is_file() and uri.suffix == ".json":
            raw = json.loads(uri.read_text(encoding="utf-8"))
            if row["kind"] == "analysis_result" and "rows" in raw:
                rows = raw["rows"]
                out["result"] = raw.get("result")
                out["rows"] = rows[offset : offset + limit]
                out["total_rows"] = len(rows)
                out["offset"] = offset
                out["limit"] = limit
            else:
                out["data"] = raw
        return out

    # ── Dashboards (Optimistic Locking) ───────────────────────────────────────

    def get_dashboard(self, dashboard_id: str) -> Optional[DashboardState]:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT state_json FROM dashboards WHERE dashboard_id = ?", (dashboard_id,)).fetchone()
        if not row:
            return None
        return DashboardState(**json.loads(row["state_json"]))

    def save_dashboard(
        self,
        state: DashboardState,
        expected_revision: Optional[int] = None,
    ) -> DashboardState:
        with self._lock, self._connect() as con:
            row = con.execute(
                "SELECT revision FROM dashboards WHERE dashboard_id = ?",
                (state.dashboard_id,),
            ).fetchone()
            if row is not None and expected_revision is not None and int(row["revision"]) != expected_revision:
                raise RevisionConflictError(expected_revision, int(row["revision"]))
            next_rev = (int(row["revision"]) + 1) if row is not None else state.revision
            updated = state.model_copy(update={"revision": next_rev, "updated_at": utc_now_iso()})
            con.execute(
                """
                INSERT OR REPLACE INTO dashboards (dashboard_id, revision, state_json, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (updated.dashboard_id, updated.revision, updated.model_dump_json(), updated.updated_at),
            )
            return updated

    # ── Threads & Branches ────────────────────────────────────────────────────

    def save_context(self, ctx: AnalysisContext) -> AnalysisContext:
        updated = ctx.model_copy(update={"updated_at": utc_now_iso()})
        with self._lock, self._connect() as con:
            con.execute(
                """
                INSERT OR REPLACE INTO threads (thread_id, branch_id, parent_branch_id, context_revision, context_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    updated.thread_id,
                    updated.branch_id,
                    updated.parent_branch_id,
                    updated.context_revision,
                    updated.model_dump_json(),
                    updated.updated_at,
                ),
            )
        return updated

    def get_context(self, thread_id: str, branch_id: str = "main") -> Optional[AnalysisContext]:
        with self._lock, self._connect() as con:
            row = con.execute(
                "SELECT context_json FROM threads WHERE thread_id = ? AND branch_id = ?",
                (thread_id, branch_id),
            ).fetchone()
        if not row:
            return None
        return AnalysisContext(**json.loads(row["context_json"]))

    def list_branches(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as con:
            rows = con.execute(
                "SELECT branch_id, parent_branch_id, context_revision, updated_at FROM threads WHERE thread_id = ? ORDER BY updated_at",
                (thread_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def create_branch(self, thread_id: str, source_branch_id: str = "main", new_branch_id: Optional[str] = None) -> AnalysisContext:
        base = self.get_context(thread_id, source_branch_id)
        if base is None:
            raise KeyError(f"Thread branch not found: {thread_id}/{source_branch_id}")
        bid = new_branch_id or f"branch_{uuid.uuid4().hex[:8]}"
        branched = base.model_copy(
            deep=True,
            update={
                "branch_id": bid,
                "parent_branch_id": source_branch_id,
                "context_revision": 1,
                "updated_at": utc_now_iso(),
            },
        )
        return self.save_context(branched)

    # ── Runs, Events, Cancellation & Idempotency ──────────────────────────────

    def create_run(
        self,
        *,
        run_id: str,
        thread_id: str,
        branch_id: str,
        context_revision: int,
        status: str,
        payload: dict[str, Any],
    ) -> None:
        with self._lock, self._connect() as con:
            existing = con.execute("SELECT cancel_requested FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            cancel_flag = int(existing["cancel_requested"]) if existing else 0
            con.execute(
                """
                INSERT OR REPLACE INTO runs (run_id, thread_id, branch_id, context_revision, status, cancel_requested, payload_json, result_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (run_id, thread_id, branch_id, context_revision, status, cancel_flag, json.dumps(payload, ensure_ascii=False, default=str), utc_now_iso()),
            )

    def update_run(self, run_id: str, status: str, result: Optional[dict[str, Any]] = None) -> None:
        with self._lock, self._connect() as con:
            con.execute(
                "UPDATE runs SET status = ?, result_json = COALESCE(?, result_json), updated_at = ? WHERE run_id = ?",
                (
                    status,
                    json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
                    utc_now_iso(),
                    run_id,
                ),
            )

    def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            return None
        return {
            "run_id": row["run_id"],
            "thread_id": row["thread_id"],
            "branch_id": row["branch_id"],
            "context_revision": int(row["context_revision"]),
            "status": row["status"],
            "cancel_requested": bool(row["cancel_requested"]),
            "payload": json.loads(row["payload_json"]),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "updated_at": row["updated_at"],
        }

    def request_cancel(self, run_id: str) -> bool:
        with self._lock, self._connect() as con:
            cur = con.execute(
                "UPDATE runs SET cancel_requested = 1, updated_at = ? WHERE run_id = ?",
                (utc_now_iso(), run_id),
            )
            return cur.rowcount > 0

    def is_cancel_requested(self, run_id: str) -> bool:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT cancel_requested FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return bool(row and row["cancel_requested"])

    def append_event(self, run_id: str, event_type: str, context_revision: int, data: dict[str, Any]) -> None:
        with self._lock, self._connect() as con:
            con.execute(
                """
                INSERT INTO run_events (run_id, event_type, context_revision, data_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, event_type, context_revision, json.dumps(data, ensure_ascii=False, default=str), utc_now_iso()),
            )

    def list_events(self, run_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._lock, self._connect() as con:
            rows = con.execute(
                "SELECT * FROM run_events WHERE run_id = ? AND seq > ? ORDER BY seq ASC",
                (run_id, after_seq),
            ).fetchall()
        return [
            {
                "seq": int(r["seq"]),
                "run_id": r["run_id"],
                "event_type": r["event_type"],
                "context_revision": int(r["context_revision"]),
                "data": json.loads(r["data_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def check_idempotency(self, idem_key: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT result_json FROM idempotency WHERE idem_key = ?", (idem_key,)).fetchone()
        return json.loads(row["result_json"]) if row else None

    def record_idempotency(self, idem_key: str, result: dict[str, Any]) -> None:
        with self._lock, self._connect() as con:
            con.execute(
                "INSERT OR IGNORE INTO idempotency (idem_key, result_json, created_at) VALUES (?, ?, ?)",
                (idem_key, json.dumps(result, ensure_ascii=False, default=str), utc_now_iso()),
            )
