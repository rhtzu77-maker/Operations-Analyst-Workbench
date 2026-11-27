"""Contoso & generic Parquet -> immutable DuckDB snapshot builder with full table audit."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

import duckdb

from opsagent.contracts import (
    ColumnSchema,
    CoverageInfo,
    DatasetMode,
    DatasetSnapshot,
    TableAudit,
    canonical_hash,
    utc_now_iso,
)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_snapshot_from_parquet(
    *,
    snapshot_id: str,
    pack_id: str,
    source: str,
    dataset_mode: DatasetMode,
    display_label: str,
    disclaimer: str,
    parquet_dir: Path,
    snapshots_root: Path,
    table_specs: dict[str, dict[str, Any]],
    policy_flags: dict[str, Any],
    perturbation_spec: Optional[dict[str, Any]] = None,
    source_mapping: Optional[dict[str, Any]] = None,
) -> DatasetSnapshot:
    """Materialize Parquet tables into an immutable DuckDB file and compute audit manifest.

    Note: Running queries open this DuckDB file read-only with external access disabled,
    so every allowed table is materialized directly inside DuckDB (never queried via SQL read_parquet).
    """
    parquet_dir = Path(parquet_dir).resolve()
    snap_dir = (Path(snapshots_root).resolve() / snapshot_id)
    snap_dir.mkdir(parents=True, exist_ok=True)
    db_path = snap_dir / f"{snapshot_id}.duckdb"
    if db_path.exists():
        db_path.unlink()

    con = duckdb.connect(str(db_path))
    row_counts: dict[str, int] = {}
    table_audits: dict[str, TableAudit] = {}
    schema_fingerprint: dict[str, list[tuple[str, str]]] = {}
    content_hashes: dict[str, str] = {}

    try:
        for table_name, spec in sorted(table_specs.items()):
            pq_file = parquet_dir / f"{table_name}.parquet"
            if not pq_file.exists():
                continue
            content_hashes[table_name] = _file_sha256(pq_file)
            pq_posix = pq_file.as_posix().replace("'", "''")
            con.execute(f"CREATE TABLE {table_name} AS SELECT * FROM read_parquet('{pq_posix}')")

            # Inspect actual schema & row count
            cols_info = con.execute(f"DESCRIBE {table_name}").fetchall()
            columns = [
                ColumnSchema(name=c[0], dtype=c[1], nullable=(c[2] != "NO"))
                for c in cols_info
            ]
            schema_fingerprint[table_name] = [(c.name, c.dtype) for c in columns]

            cnt = int(con.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0])
            row_counts[table_name] = cnt

            pk_cols: list[str] = spec.get("pk", [])
            pk_unique = True
            if pk_cols and cnt > 0:
                cols_expr = ", ".join(pk_cols)
                distinct_cnt = int(
                    con.execute(f"SELECT COUNT(*) FROM (SELECT DISTINCT {cols_expr} FROM {table_name})").fetchone()[0]
                )
                pk_unique = distinct_cnt == cnt

            null_key_counts: dict[str, int] = {}
            for kcol in spec.get("check_null_keys", []):
                if any(c.name == kcol for c in columns):
                    n_null = int(
                        con.execute(f"SELECT COUNT(*) FROM {table_name} WHERE {kcol} IS NULL").fetchone()[0]
                    )
                    null_key_counts[kcol] = n_null

            min_d = max_d = None
            date_col = spec.get("date_col")
            if date_col and any(c.name == date_col for c in columns) and cnt > 0:
                row_mm = con.execute(
                    f"SELECT CAST(MIN({date_col}) AS VARCHAR), CAST(MAX({date_col}) AS VARCHAR) FROM {table_name}"
                ).fetchone()
                min_d, max_d = row_mm[0], row_mm[1]

            currencies: list[str] = []
            curr_col = spec.get("currency_col")
            if curr_col and any(c.name == curr_col for c in columns) and cnt > 0:
                currencies = [
                    str(r[0])
                    for r in con.execute(
                        f"SELECT DISTINCT {curr_col} FROM {table_name} WHERE {curr_col} IS NOT NULL ORDER BY 1"
                    ).fetchall()
                ]

            numeric_totals: dict[str, str] = {}
            for ncol in spec.get("sum_cols", []):
                if any(c.name == ncol for c in columns) and cnt > 0:
                    val = con.execute(f"SELECT SUM(CAST({ncol} AS DECIMAL(24,4))) FROM {table_name}").fetchone()[0]
                    numeric_totals[ncol] = str(Decimal(str(val)) if val is not None else Decimal("0"))

            table_audits[table_name] = TableAudit(
                table_name=table_name,
                logical_name=spec.get("logical_name", table_name),
                row_count=cnt,
                pk_columns=pk_cols,
                pk_unique=pk_unique,
                null_key_counts=null_key_counts,
                min_date=min_d,
                max_date=max_d,
                currencies=currencies,
                numeric_totals=numeric_totals,
                columns=columns,
            )

        # Orphan FK checks after all tables are materialized
        for table_name, spec in sorted(table_specs.items()):
            if table_name not in table_audits:
                continue
            orphans: dict[str, int] = {}
            for fk_col, ref_target in spec.get("fk_checks", {}).items():
                ref_table, ref_col = ref_target.split(".")
                if ref_table in table_audits:
                    cnt_orphan = int(
                        con.execute(
                            f"""
                            SELECT COUNT(*) FROM {table_name} f
                            LEFT JOIN {ref_table} d ON f.{fk_col} = d.{ref_col}
                            WHERE f.{fk_col} IS NOT NULL AND d.{ref_col} IS NULL
                            """
                        ).fetchone()[0]
                    )
                    orphans[f"{fk_col}->{ref_target}"] = cnt_orphan
            table_audits[table_name].orphan_fk_counts = orphans

        # Compute coverage from primary sales fact table
        primary_fact = policy_flags.get("primary_sales_table", "fact_sales")
        date_col = table_specs[primary_fact]["date_col"]
        monthly_rows = con.execute(
            f"""
            SELECT
                strftime({date_col}, '%Y-%m') AS ym,
                MIN({date_col}) AS min_d,
                MAX({date_col}) AS max_d,
                COUNT(DISTINCT {date_col}) AS active_days
            FROM {primary_fact}
            GROUP BY 1
            ORDER BY 1
            """
        ).fetchall()

        complete_months: list[str] = []
        partial_months: list[str] = []
        active_day_counts = sorted(int(r[3]) for r in monthly_rows) if monthly_rows else [1]
        median_active = active_day_counts[len(active_day_counts) // 2]
        for idx_m, (ym, min_d, max_d, active_days) in enumerate(monthly_rows):
            y, m = int(ym[:4]), int(ym[5:7])
            next_m_start = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
            days_in_month = (next_m_start - date(y, m, 1)).days
            max_day = max_d.day if hasattr(max_d, "day") else int(str(max_d)[8:10])
            is_trailing = idx_m == len(monthly_rows) - 1
            reached_month_end = max_day >= days_in_month - 6
            enough_days = int(active_days) >= max(1, int(median_active * 0.6))
            if reached_month_end and enough_days:
                complete_months.append(ym)
            elif not is_trailing and enough_days and max_day >= 20:
                complete_months.append(ym)
            else:
                partial_months.append(ym)

        if complete_months:
            latest_ym = complete_months[-1]
            ly, lm = int(latest_ym[:4]), int(latest_ym[5:7])
            latest_m_start = date(ly, lm, 1)
            latest_m_end = date(ly + 1, 1, 1) if lm == 12 else date(ly, lm + 1, 1)
            # Find latest complete calendar quarter
            q_start_m = ((lm - 1) // 3) * 3 + 1
            q_months = [f"{ly:04d}-{m:02d}" for m in range(q_start_m, q_start_m + 3)]
            if all(qm in complete_months for qm in q_months):
                q_start = date(ly, q_start_m, 1)
                q_end = date(ly + 1, 1, 1) if q_start_m == 10 else date(ly, q_start_m + 3, 1)
            else:
                prev_q_end_m = q_start_m
                if prev_q_end_m == 1:
                    q_start = date(ly - 1, 10, 1)
                    q_end = date(ly, 1, 1)
                else:
                    q_start = date(ly, prev_q_end_m - 3, 1)
                    q_end = date(ly, prev_q_end_m, 1)
        else:
            latest_m_start = date(2009, 12, 1)
            latest_m_end = date(2010, 1, 1)
            q_start = date(2009, 10, 1)
            q_end = date(2010, 1, 1)

        inv_dates: list[str] = []
        if "fact_inventory" in table_audits:
            inv_dates = [
                str(r[0])[:10]
                for r in con.execute("SELECT DISTINCT date_key FROM fact_inventory ORDER BY 1").fetchall()
            ]

        all_currencies = sorted(
            set(c for ta in table_audits.values() for c in ta.currencies)
        )
        primary_audit = table_audits[primary_fact]
        coverage = CoverageInfo(
            min_date=(primary_audit.min_date or "")[:10],
            max_date=(primary_audit.max_date or "")[:10],
            latest_complete_month_start=latest_m_start.isoformat(),
            latest_complete_month_end_exclusive=latest_m_end.isoformat(),
            latest_complete_quarter_start=q_start.isoformat(),
            latest_complete_quarter_end_exclusive=q_end.isoformat(),
            complete_months=complete_months,
            partial_months=partial_months,
            currencies=all_currencies,
            fx_validated=bool(policy_flags.get("fx_validated", False)),
            revenue_policy_verified=bool(policy_flags.get("revenue_policy_verified", False)),
            cogs_policy_verified=bool(policy_flags.get("cogs_policy_verified", False)),
            quota_policy_verified=bool(policy_flags.get("quota_policy_verified", False)),
            gross_margin_quota_meaning=str(policy_flags.get("gross_margin_quota_meaning", "unverified")),
            inventory_snapshot_dates=inv_dates,
        )
    finally:
        con.close()

    snapshot = DatasetSnapshot(
        id=snapshot_id,
        pack_id=pack_id,
        source=source,
        dataset_mode=dataset_mode,
        display_label=display_label,
        disclaimer=disclaimer,
        created_at=utc_now_iso(),
        schema_hash=canonical_hash(schema_fingerprint),
        content_hash=canonical_hash(content_hashes),
        duckdb_path=str(db_path),
        parquet_dir=str(parquet_dir),
        row_counts=row_counts,
        coverage=coverage,
        table_audits=table_audits,
        perturbation_spec=perturbation_spec,
        manifest={
            "parquet_file_sha256": content_hashes,
            "source_mapping": source_mapping or {},
            "policy_flags": policy_flags,
        },
    )

    manifest_path = snap_dir / "snapshot_manifest.json"
    manifest_path.write_text(
        json.dumps(snapshot.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return snapshot
