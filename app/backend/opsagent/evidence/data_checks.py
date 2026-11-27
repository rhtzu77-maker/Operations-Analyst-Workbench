"""Generic data integrity checks for snapshots & query results (adapted from R13)."""
from __future__ import annotations

from opsagent.contracts import DatasetSnapshot, ValidationItem, ValidationStatus


def run_snapshot_data_checks(snapshot: DatasetSnapshot) -> list[ValidationItem]:
    items: list[ValidationItem] = []
    for tname, ta in snapshot.table_audits.items():
        if not ta.pk_unique:
            items.append(
                ValidationItem(
                    check_name=f"pk_unique:{tname}",
                    category="data_integrity",
                    status=ValidationStatus.FAIL,
                    blocking=True,
                    message=f"Table {tname} failed PK uniqueness check on {ta.pk_columns}.",
                )
            )
        else:
            items.append(
                ValidationItem(
                    check_name=f"pk_unique:{tname}",
                    category="data_integrity",
                    status=ValidationStatus.PASS,
                    message=f"Table {tname} PK unique ({ta.row_count} rows).",
                )
            )
        for fk, cnt in ta.orphan_fk_counts.items():
            if cnt > 0:
                items.append(
                    ValidationItem(
                        check_name=f"orphan_fk:{tname}:{fk}",
                        category="data_integrity",
                        status=ValidationStatus.PASS,
                        blocking=False,
                        message=f"{tname} has {cnt} orphan rows on {fk}; preserved via LEFT JOIN as '未归属'.",
                        details={"orphan_count": cnt, "ratio": round(cnt / max(1, ta.row_count), 6)},
                    )
                )
    if snapshot.coverage.partial_months:
        items.append(
            ValidationItem(
                check_name="partial_months_detected",
                category="data_integrity",
                status=ValidationStatus.PASS,
                blocking=False,
                message=f"Partial months flagged: {snapshot.coverage.partial_months}.",
            )
        )
    return items
