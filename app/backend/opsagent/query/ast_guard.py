"""Full-tree SQLGlot AST guard for DuckDB read-only query enforcement (T25, T26).

Per `02_技术架构与接口.md` §5:
- Walks the ENTIRE AST including ALL CTEs, subqueries, and table functions.
- Blocks multi-statement SQL, DDL/DML, ATTACH, COPY, INSTALL/LOAD, SET/PRAGMA,
  unregistered table functions, external file/network readers, and unregistered tables.
- Note: AST checks do NOT substitute for process-level DuckDB isolation; both layers run together.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

import sqlglot
from sqlglot import exp

FORBIDDEN_STATEMENT_TYPES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Create,
    exp.Alter,
    exp.Copy,
    exp.Command,
    exp.Pragma,
    exp.Set,
    exp.Merge,
    exp.Grant,
    exp.Revoke,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
    exp.LoadData,
    exp.Analyze,
    exp.Use,
    exp.Show,
)

FORBIDDEN_KEYWORDS_RE = re.compile(
    r"\b(ATTACH|DETACH|COPY|INSTALL|LOAD|PRAGMA|EXPORT\s+DATABASE|IMPORT\s+DATABASE|CALL\s+duckdb_|FORCE\s+CHECKPOINT|CHECKPOINT)\b",
    re.IGNORECASE,
)

FORBIDDEN_FUNCTIONS = frozenset(
    {
        "read_csv",
        "read_csv_auto",
        "read_parquet",
        "parquet_scan",
        "parquet_metadata",
        "parquet_schema",
        "read_json",
        "read_json_auto",
        "read_ndjson",
        "read_text",
        "read_blob",
        "glob",
        "http_get",
        "http_post",
        "sqlite_scan",
        "sqlite_attach",
        "postgres_scan",
        "postgres_attach",
        "mysql_scan",
        "duckdb_settings",
        "duckdb_extensions",
        "duckdb_databases",
        "duckdb_secrets",
        "duckdb_tables",
        "duckdb_views",
        "pragma_database_list",
        "pragma_storage_info",
        "getenv",
        "current_setting",
        "set_config",
        "iceberg_scan",
        "delta_scan",
        "excel_scan",
    }
)


@dataclass
class GuardResult:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    referenced_tables: list[str] = field(default_factory=list)
    normalized_sql: Optional[str] = None


def validate_sql_ast(
    sql: str,
    allowed_tables: Iterable[str],
    *,
    forbid_raw_sales_quota_join: bool = True,
) -> GuardResult:
    """Validate SQL strictly across the full AST (all CTEs, subqueries, expressions)."""
    if not sql or not sql.strip():
        return GuardResult(allowed=False, reasons=["SQL statement is empty."])

    reasons: list[str] = []
    allowed_set = {t.lower() for t in allowed_tables}

    # Quick pre-check for DuckDB administrative keywords that SQLGlot may parse as Command/Anonymous
    kw_match = FORBIDDEN_KEYWORDS_RE.search(sql)
    if kw_match:
        reasons.append(f"Forbidden SQL keyword detected: {kw_match.group(0).upper()}")

    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except Exception as exc:
        return GuardResult(allowed=False, reasons=[f"SQL parse error: {exc}"])

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        return GuardResult(
            allowed=False,
            reasons=[f"Exactly one SELECT statement is required; found {len(statements)} statements."],
        )

    root = statements[0]
    if not isinstance(root, (exp.Select, exp.Union)):
        reasons.append(f"Root statement must be SELECT/UNION, got {type(root).__name__}.")

    # Collect all CTE alias names so they aren't rejected as unknown physical tables
    cte_names: set[str] = set()
    for cte in root.find_all(exp.CTE):
        alias = cte.alias
        if alias:
            cte_names.add(alias.lower())

    referenced_tables: set[str] = set()

    for node in root.walk():
        # Block any nested DDL/DML/Command/Pragma/Set/Copy inside CTEs or subqueries (T26!)
        if isinstance(node, FORBIDDEN_STATEMENT_TYPES):
            reasons.append(f"Forbidden AST node inside query: {type(node).__name__}")

        # Block DuckDB file-path literals used as tables: FROM 'file.csv' / 'https://...'
        if isinstance(node, exp.Table):
            # In SQLGlot, FROM 'path/to/file.parquet' produces a Table whose `this` is a Literal
            if isinstance(node.this, exp.Literal):
                reasons.append(f"External file/URI table literal is forbidden: {node.this.sql('duckdb')}")
                continue
            tname = (node.name or "").strip().lower()
            if not tname:
                continue
            if node.db or node.catalog:
                reasons.append(f"Cross-database/catalog table reference is forbidden: {node.sql('duckdb')}")
                continue
            if tname not in cte_names:
                referenced_tables.add(tname)
                if tname not in allowed_set:
                    reasons.append(f"Table '{tname}' is not in the registered snapshot whitelist.")

        # Block file/network/metadata table functions anywhere in AST (T25!)
        if isinstance(node, (exp.Anonymous, exp.Func)):
            fname = ""
            if isinstance(node, exp.Anonymous):
                fname = (node.name or "").lower()
            else:
                fname = (node.sql_name() or "").lower()
            if fname in FORBIDDEN_FUNCTIONS or fname.startswith(("read_", "duckdb_", "pragma_", "http_", "sqlite_", "postgres_", "mysql_")):
                reasons.append(f"Forbidden function '{fname}' detected in AST.")

        # Block explicit ReadCSV / ReadParquet SQLGlot typed nodes if produced
        node_cls = type(node).__name__.lower()
        if any(tok in node_cls for tok in ("readcsv", "readparquet", "glob", "copy")):
            reasons.append(f"Forbidden external reader node '{type(node).__name__}' detected.")

    # Semantic grain guard: prevent direct raw join between fact_sales and fact_sales_quota in the same SELECT
    if forbid_raw_sales_quota_join:
        for sel in root.find_all(exp.Select):
            direct_tables: set[str] = set()
            from_clause = sel.args.get("from") or sel.args.get("from_")
            if from_clause and isinstance(from_clause.this, exp.Table) and not isinstance(from_clause.this.this, exp.Literal):
                direct_tables.add(from_clause.this.name.lower())
            for join in sel.args.get("joins") or []:
                if isinstance(join.this, exp.Table) and not isinstance(join.this.this, exp.Literal):
                    direct_tables.add(join.this.name.lower())
            if "fact_sales" in direct_tables and "fact_sales_quota" in direct_tables:
                reasons.append(
                    "Direct join between fact_sales and fact_sales_quota is forbidden (causes quota fan-out); "
                    "pre-aggregate each fact to common grain in separate CTEs before joining."
                )

    if reasons:
        # deduplicate while preserving order
        dedup = list(dict.fromkeys(reasons))
        return GuardResult(allowed=False, reasons=dedup, referenced_tables=sorted(referenced_tables))

    return GuardResult(
        allowed=True,
        reasons=[],
        referenced_tables=sorted(referenced_tables),
        normalized_sql=root.sql(dialect="duckdb"),
    )
