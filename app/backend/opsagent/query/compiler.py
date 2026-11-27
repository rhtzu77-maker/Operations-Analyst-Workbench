"""Deterministic QuerySpec -> DuckDB SQL compiler & QueryService.

Enforces ALL semantic, grain, calendar, currency, orphan, and policy invariants:
- T01: Orphan/Unknown keys preserved via LEFT JOIN + explicit '其他' bucket for Top-N so totals align.
- T02: Ratio-of-sums for gross_margin & rates; zero denominator returns NULL; never average ratios.
- T03: Multi-fact sales vs target pre-aggregates BOTH facts to common grain before joining (zero fan-out).
- T04: Preserves unmatched dimension keys as '未归属' with explicit coverage warning.
- T05: Detects partial-month overlap in [start, end_exclusive) and warns/blocks unaligned period comparison.
- T06: Enforces single_currency unless fx_validated=True; blocks silent multi-currency summation.
- T07: Inventory point-in-time / snapshot-average semantics; NEVER sums daily OnHandQuantity across dates.
- T08: Rejects unsupported dimensions (e.g. customer on full-channel sales) and suggests online_sales.
- T09: Online orders deduplicated via verified composite key; AOV uses matching numerator/denominator.
- T17: Draft/unverified metrics or unverified policies return blocked/missing_inputs (never fake 0/fixture).
- T20: Cache key includes snapshot_id, content_hash, metric_versions, and execution_version.
"""
from __future__ import annotations

import calendar
import os
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Optional

from opsagent import EXECUTION_VERSION
from opsagent.artifacts import ArtifactStore, VersionedCache
from opsagent.catalog import BusinessPack, CatalogRegistry
from opsagent.catalog.normalization import quantize_money, safe_divide, to_decimal
from opsagent.contracts import (
    AggregationType,
    AnalysisResult,
    ComparisonKind,
    DatasetSnapshot,
    FilterCondition,
    MetricSpec,
    MetricStatus,
    PeriodWindow,
    QuerySpec,
    TimeSemantics,
    ValidationItem,
    ValidationReport,
    ValidationStatus,
)
from opsagent.query.executor import IsolatedQueryExecutor


def shift_date_years(d: date, years: int) -> date:
    """Calendar-safe year shift handling Feb 29 -> Feb 28."""
    target_year = d.year + years
    last_day = calendar.monthrange(target_year, d.month)[1]
    return date(target_year, d.month, min(d.day, last_day))


def compute_comparison_window(period: PeriodWindow, kind: ComparisonKind) -> Optional[PeriodWindow]:
    if kind == ComparisonKind.NONE or kind == ComparisonKind.TARGET:
        return None
    if kind == ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD:
        return PeriodWindow(
            start=shift_date_years(period.start, -1),
            end_exclusive=shift_date_years(period.end_exclusive, -1),
            date_policy="previous_year_aligned",
        )
    # Previous period of equal calendar span
    span_days = (period.end_exclusive - period.start).days
    # If full calendar months (both start and end_exclusive on day 1), shift by exact months
    if period.start.day == 1 and period.end_exclusive.day == 1:
        months = (period.end_exclusive.year - period.start.year) * 12 + (period.end_exclusive.month - period.start.month)
        total_start = period.start.year * 12 + (period.start.month - 1) - months
        prev_y, prev_m0 = divmod(total_start, 12)
        return PeriodWindow(
            start=date(prev_y, prev_m0 + 1, 1),
            end_exclusive=period.start,
            date_policy="previous_period_calendar_months",
        )
    return PeriodWindow(
        start=period.start - timedelta(days=span_days),
        end_exclusive=period.start,
        date_policy="previous_period_equal_days",
    )


def _months_touched(start: date, end_exclusive: date) -> list[str]:
    out = []
    cur = date(start.year, start.month, 1)
    last_inc = end_exclusive - timedelta(days=1)
    while cur <= last_inc:
        out.append(f"{cur.year:04d}-{cur.month:02d}")
        cur = date(cur.year + 1, 1, 1) if cur.month == 12 else date(cur.year, cur.month + 1, 1)
    return out


@dataclass
class CompiledSQL:
    sql: str
    params: list[Any] = field(default_factory=list)
    metric_specs: list[MetricSpec] = field(default_factory=list)
    coverage_warnings: list[str] = field(default_factory=list)
    blocked_reason: Optional[str] = None
    missing_inputs: list[str] = field(default_factory=list)
    suggested_alternatives: list[str] = field(default_factory=list)
    partial_period_blocked: bool = False


class QueryCompiler:
    """Compiles QuerySpec deterministically from BusinessPack + DatasetSnapshot."""

    def compile(
        self,
        query: QuerySpec,
        snap: DatasetSnapshot,
        pack: BusinessPack,
    ) -> CompiledSQL:
        specs: list[MetricSpec] = []
        missing_inputs: list[str] = []
        suggestions: list[str] = []
        warnings: list[str] = []

        # 1. Validate metrics & policy requirements (T17)
        for mid in query.metrics:
            spec = pack.get_metric(mid)
            if spec is None:
                return CompiledSQL(
                    sql="",
                    blocked_reason=f"指标 '{mid}' 未在业务包 '{pack.id}' 中注册。",
                    missing_inputs=[f"metric:{mid}"],
                )
            if spec.status not in (MetricStatus.PUBLISHED, MetricStatus.VALIDATED):
                return CompiledSQL(
                    sql="",
                    blocked_reason=f"指标 '{spec.display_name} ({mid})' 当前状态为 {spec.status.value}（未核验），禁止作为正式指标执行。",
                    missing_inputs=[f"metric_certification:{mid}"],
                    suggested_alternatives=["先查看已核验指标（如 source_sales_amount / recognized_revenue）"],
                )
            for req in spec.requires:
                if not self._policy_satisfied(req, snap):
                    missing_inputs.append(req)
            specs.append(spec)

        if missing_inputs:
            dedup_missing = list(dict.fromkeys(missing_inputs))
            if "gross_margin_quota_is_amount" in dedup_missing or "quota_policy_verified" in dedup_missing:
                suggestions.append("毛利目标口径待核验，可先查看已核验的销售变化分析（recognized_revenue）")
            if "revenue_policy_verified" in dedup_missing or "cogs_policy_verified" in dedup_missing:
                suggestions.append("收入或成本口径未核验，可先查看原始字段指标 source_sales_amount")
            return CompiledSQL(
                sql="",
                blocked_reason=f"指标前置口径校验未满足：{', '.join(dedup_missing)}。已阻断执行，不补造默认值或测试夹具。",
                missing_inputs=dedup_missing,
                suggested_alternatives=suggestions,
            )

        # 2. Check fact compatibility & dimension support (T08)
        facts = {s.fact for s in specs}
        is_sales_vs_target = (
            "sales_vs_target" in facts
            or ("sales" in facts and "sales_target" in facts)
        )
        if not is_sales_vs_target and len(facts) > 1:
            return CompiledSQL(
                sql="",
                blocked_reason=f"同一查询不可直接混用不兼容事实表：{sorted(facts)}（例如 FactSales 与 FactOnlineSales 不可合并）。",
                suggested_alternatives=["请按单一事实范围分别查询，或使用 sales_vs_target 共同粒度目标对比指标。"],
            )

        primary_fact = "sales_vs_target" if is_sales_vs_target else next(iter(facts))

        all_dims = list(query.group_by) + [f.dimension for f in query.filters]
        for dim_id in all_dims:
            ddef = pack.get_dimension(dim_id)
            if ddef is None:
                return CompiledSQL(
                    sql="",
                    blocked_reason=f"维度 '{dim_id}' 未在业务包 '{pack.id}' 中注册。",
                )
            for spec in specs:
                if dim_id in spec.unsupported_dimensions or (
                    spec.allowed_dimensions and dim_id not in spec.allowed_dimensions
                ):
                    alt = []
                    if dim_id.startswith("customer") and spec.fact == "sales":
                        alt.append("请切换至在线销售范围（指标：online_revenue / online_orders / online_aov / online_buyers）再按客户维度切分。")
                    elif dim_id == "promotion" and "target" in spec.fact:
                        alt.append("目标表不含促销维度，不能伪造促销目标；请改按地区、渠道、门店或品类分析目标差异。")
                    return CompiledSQL(
                        sql="",
                        blocked_reason=f"指标 '{spec.display_name} ({spec.id})' 不支持维度 '{dim_id}'。",
                        suggested_alternatives=alt,
                    )

        # 3. Currency policy guard (T06)
        needs_currency = any(s.currency_policy != "currency_agnostic" for s in specs)
        effective_currency_code: Optional[str] = query.currency_policy.currency_code
        if needs_currency:
            if query.currency_policy.mode == "fx_convert" and not snap.coverage.fx_validated:
                return CompiledSQL(
                    sql="",
                    blocked_reason="多币种汇率换算政策尚未核验（fx_validated=false），禁止直接跨币种汇总。",
                    missing_inputs=["fx_policy_verified"],
                    suggested_alternatives=[f"请限定单币种查询（例如 currency_policy={{mode: 'single_currency', currency_code: '{pack.default_currency}'}}）。"],
                )
            if query.currency_policy.mode == "single_currency":
                if not effective_currency_code:
                    if len(snap.coverage.currencies) > 1 and not snap.coverage.fx_validated:
                        return CompiledSQL(
                            sql="",
                            blocked_reason=(
                                f"快照包含多币种 {snap.coverage.currencies} 且未核验汇率政策，"
                                "查询未指定单一币种，已阻断以避免静默跨币种相加。"
                            ),
                            missing_inputs=["currency_code"],
                            suggested_alternatives=[f"请显式指定 currency_code='{pack.default_currency}'。"],
                        )
                    effective_currency_code = snap.coverage.currencies[0] if snap.coverage.currencies else pack.default_currency

        # 4. Partial-period completeness guard (T05)
        touched_months = _months_touched(query.period.start, query.period.end_exclusive)
        partial_overlap = [m for m in touched_months if m in snap.coverage.partial_months]
        if partial_overlap:
            msg = (
                f"所选期间包含不完整月份 {partial_overlap}（数据最新截止 {snap.coverage.max_date}）。"
                "不可将其与完整历史月份直接宣称增长/下降。"
            )
            warnings.append(msg)
            if query.comparison.kind != ComparisonKind.NONE and query.comparison.alignment == "complete_common_period":
                return CompiledSQL(
                    sql="",
                    blocked_reason=msg + f" 建议切换至最近完整月 [{snap.coverage.latest_complete_month_start}, {snap.coverage.latest_complete_month_end_exclusive}) 或完整季 [{snap.coverage.latest_complete_quarter_start}, {snap.coverage.latest_complete_quarter_end_exclusive})。",
                    coverage_warnings=warnings,
                    partial_period_blocked=True,
                    suggested_alternatives=[
                        f"改用最近完整月: {snap.coverage.latest_complete_month_start} ~ {snap.coverage.latest_complete_month_end_exclusive}",
                        f"改用最近完整季: {snap.coverage.latest_complete_quarter_start} ~ {snap.coverage.latest_complete_quarter_end_exclusive}",
                    ],
                )

        # 4b. Monthly target grain alignment guard (forbid arbitrary non-whole-month target comparison!)
        uses_monthly_target = primary_fact in ("sales_target", "sales_vs_target") or any(
            s.grain == "monthly" for s in specs
        )
        if uses_monthly_target and (query.period.start.day != 1 or query.period.end_exclusive.day != 1):
            # Compute enclosing whole-month suggestion
            s_aligned = date(query.period.start.year, query.period.start.month, 1)
            e_ref = query.period.end_exclusive
            if e_ref.day == 1:
                e_aligned = e_ref
            else:
                e_aligned = date(e_ref.year + 1, 1, 1) if e_ref.month == 12 else date(e_ref.year, e_ref.month + 1, 1)
            return CompiledSQL(
                sql="",
                blocked_reason=(
                    f"月度目标表（fact_sales_quota）为整月粒度（每月 1 日），当前查询区间 "
                    f"[{query.period.start}, {query.period.end_exclusive}) 非整月且未配置经核验的日级目标分摊规则，"
                    "直接比对会导致实绩与月目标严重错位。已阻断执行。"
                ),
                coverage_warnings=warnings,
                suggested_alternatives=[
                    f"改用整月边界窗口：[{s_aligned}, {e_aligned})",
                    "若只需观察非整月实绩趋势，请查询日粒度实绩指标（recognized_revenue / gross_profit / gross_margin）而不混用月目标。",
                ],
            )

        # 4c. Comparison compatibility guard (NEVER silently ignore comparison requests!)
        if query.comparison.kind == ComparisonKind.TARGET and primary_fact not in ("sales_vs_target", "sales_target"):
            return CompiledSQL(
                sql="",
                blocked_reason=(
                    f"当前查询事实范围 '{primary_fact}' 不含已核验的目标表，不支持 comparison.kind='target'。"
                    "请改用同比（previous_year_same_period）或环比（previous_period），或改查目标对比指标。"
                ),
                coverage_warnings=warnings,
                suggested_alternatives=[
                    "改用 comparison.kind='previous_year_same_period'（可比去年同期）",
                    "改用 comparison.kind='previous_period'（上一完整期间）",
                ],
            )

        # 5. Compile SQL by fact category (ALL fact categories honor comp_window when requested!)
        comp_window = compute_comparison_window(query.period, query.comparison.kind)
        if comp_window is not None and comp_window.end_exclusive.isoformat() <= snap.coverage.min_date:
            warnings.append(
                f"对比基期 [{comp_window.start}, {comp_window.end_exclusive}) 早于快照最早数据日期 ({snap.coverage.min_date})，基期与增幅可能为空。"
            )

        if primary_fact == "sales_vs_target":
            sql, params = self._compile_sales_vs_target(query, specs, pack, effective_currency_code, comp_window)
        elif primary_fact == "inventory_snapshot":
            sql, params = self._compile_inventory(query, specs, pack, effective_currency_code, comp_window)
        elif any(s.id == "repeat_buyer_rate" for s in specs):
            sql, params = self._compile_repeat_buyer(query, specs, pack, effective_currency_code, comp_window)
        elif comp_window is not None:
            sql, params = self._compile_single_fact_with_comparison(
                query, specs, pack, primary_fact, effective_currency_code, comp_window
            )
        else:
            sql, params = self._compile_single_fact(
                query, specs, pack, primary_fact, effective_currency_code, query.period
            )

        return CompiledSQL(
            sql=sql,
            params=params,
            metric_specs=specs,
            coverage_warnings=warnings,
        )

    @staticmethod
    def _policy_satisfied(req: str, snap: DatasetSnapshot) -> bool:
        cov = snap.coverage
        if req == "revenue_policy_verified":
            return cov.revenue_policy_verified
        if req == "cogs_policy_verified":
            return cov.cogs_policy_verified
        if req == "quota_policy_verified":
            return cov.quota_policy_verified
        if req == "gross_margin_quota_is_amount":
            return cov.gross_margin_quota_meaning == "amount"
        return False

    def _build_joins_and_exprs(
        self,
        fact_name: str,
        needed_dims: list[str],
        pack: BusinessPack,
    ) -> tuple[str, dict[str, str]]:
        """Build safe LEFT JOIN chain from fact table `f` to all needed dimensions."""
        fcfg = pack.facts[fact_name]
        joins_cfg = fcfg.get("joins", {})
        table_to_join_key = {j["table"]: k for k, j in joins_cfg.items()}
        alias_map: dict[str, str] = {}
        join_clauses: list[str] = []
        added_tables: set[str] = set()

        def ensure_table(table_name: str) -> str:
            if table_name in added_tables:
                return alias_map[table_name]
            jkey = table_to_join_key.get(table_name)
            if jkey is None:
                raise ValueError(f"Table '{table_name}' has no registered join path from fact '{fact_name}'")
            jcfg = joins_cfg[jkey]
            parent_alias = "f"
            if jcfg.get("via"):
                parent_alias = ensure_table(jcfg["via"])
            alias = f"d_{jkey}"
            alias_map[table_name] = alias
            added_tables.add(table_name)
            join_clauses.append(
                f"LEFT JOIN {table_name} AS {alias} ON {parent_alias}.{jcfg['left_key']} = {alias}.{jcfg['right_key']}"
            )
            return alias

        dim_exprs: dict[str, str] = {}
        for dim_id in needed_dims:
            ddef = pack.dimensions[dim_id]
            alias = ensure_table(ddef.table)
            unk = ddef.unknown_label.replace("'", "''")
            dim_exprs[dim_id] = f"COALESCE(CAST({alias}.{ddef.column} AS VARCHAR), '{unk}')"

        return "\n".join(join_clauses), dim_exprs

    @staticmethod
    def _build_filter_where(
        filters: list[FilterCondition],
        dim_exprs: dict[str, str],
        params: list[Any],
    ) -> list[str]:
        clauses: list[str] = []
        for flt in filters:
            expr = dim_exprs[flt.dimension]
            if flt.op == "eq":
                clauses.append(f"{expr} = ?")
                params.append(str(flt.value))
            elif flt.op == "neq":
                clauses.append(f"{expr} <> ?")
                params.append(str(flt.value))
            elif flt.op in ("in", "not_in"):
                vals = flt.value if isinstance(flt.value, list) else [flt.value]
                if not vals:
                    continue
                placeholders = ", ".join(["?"] * len(vals))
                kw = "IN" if flt.op == "in" else "NOT IN"
                clauses.append(f"{expr} {kw} ({placeholders})")
                params.extend(str(v) for v in vals)
        return clauses

    def _compile_single_fact(
        self,
        query: QuerySpec,
        specs: list[MetricSpec],
        pack: BusinessPack,
        fact_name: str,
        currency_code: Optional[str],
        period: PeriodWindow,
    ) -> tuple[str, list[Any]]:
        fcfg = pack.facts[fact_name]
        fact_table = fcfg["table"]
        date_col = fcfg["date_col"]
        curr_col = fcfg.get("currency_col")

        needed_dims = list(dict.fromkeys(list(query.group_by) + [f.dimension for f in query.filters]))
        joins_sql, dim_exprs = self._build_joins_and_exprs(fact_name, needed_dims, pack)

        params: list[Any] = [period.start.isoformat(), period.end_exclusive.isoformat()]
        where_parts = [f"f.{date_col} >= CAST(? AS DATE)", f"f.{date_col} < CAST(? AS DATE)"]

        if currency_code and curr_col and any(s.currency_policy != "currency_agnostic" for s in specs):
            where_parts.append(f"f.{curr_col} = ?")
            params.append(currency_code)

        if fact_name == "sales_target" and not any(f.dimension == "scenario" for f in query.filters):
            # Default target scenario to Budget (scenario_key=2) unless explicitly filtered
            where_parts.append("f.scenario_key = 2")

        where_parts.extend(self._build_filter_where(query.filters, dim_exprs, params))

        select_parts: list[str] = []
        group_parts: list[str] = []
        for idx, dim_id in enumerate(query.group_by, start=1):
            col_alias = dim_id.replace(".", "_")
            select_parts.append(f'{dim_exprs[dim_id]} AS "{col_alias}"')
            group_parts.append(str(idx))

        for spec in specs:
            select_parts.append(f'CAST({spec.expression} AS DOUBLE) AS "{spec.id}"')
            if spec.aggregation == AggregationType.RATIO_OF_SUMS and spec.numerator_expr and spec.denominator_expr:
                select_parts.append(f'CAST({spec.numerator_expr} AS DOUBLE) AS "__num_{spec.id}"')
                select_parts.append(f'CAST({spec.denominator_expr} AS DOUBLE) AS "__den_{spec.id}"')

        sql = f"SELECT {', '.join(select_parts)}\nFROM {fact_table} AS f\n"
        if joins_sql:
            sql += joins_sql + "\n"
        sql += "WHERE " + " AND ".join(where_parts) + "\n"
        if group_parts:
            sql += "GROUP BY " + ", ".join(group_parts) + "\n"

        # Deterministic sort
        if query.sort:
            sf = query.sort.field.replace(".", "_")
            sd = "ASC" if query.sort.direction == "asc" else "DESC"
            sql += f'ORDER BY "{sf}" {sd} NULLS LAST\n'
        elif query.group_by:
            first_dim = query.group_by[0]
            if first_dim.startswith("date."):
                sql += f'ORDER BY "{first_dim.replace(".", "_")}" ASC\n'
            else:
                sql += f'ORDER BY "{specs[0].id}" DESC NULLS LAST\n'

        sql += f"LIMIT {int(query.limit) + 1}"
        return sql, params

    def _aligned_baseline_date_expr(
        self,
        dim_id: str,
        date_col: str,
        query: QuerySpec,
    ) -> Optional[str]:
        """Shift baseline date forward into current-period bucket so monthly/quarterly/yearly YoY/QoQ pairs cleanly."""
        if dim_id not in ("date.month", "date.quarter", "date.year"):
            return None
        if query.comparison.kind == ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD:
            shifted = f"(CAST(f.{date_col} AS DATE) + INTERVAL 1 YEAR)"
        elif query.comparison.kind == ComparisonKind.PREVIOUS_PERIOD:
            if query.period.start.day == 1 and query.period.end_exclusive.day == 1:
                months = (query.period.end_exclusive.year - query.period.start.year) * 12 + (
                    query.period.end_exclusive.month - query.period.start.month
                )
                shifted = f"(CAST(f.{date_col} AS DATE) + INTERVAL {months} MONTH)"
            else:
                days = (query.period.end_exclusive - query.period.start).days
                shifted = f"(CAST(f.{date_col} AS DATE) + INTERVAL {days} DAY)"
        else:
            return None

        if dim_id == "date.month":
            return f"strftime({shifted}, '%Y-%m')"
        if dim_id == "date.quarter":
            return f"(CAST(YEAR({shifted}) AS VARCHAR) || '-Q' || CAST(QUARTER({shifted}) AS VARCHAR))"
        if dim_id == "date.year":
            return f"CAST(YEAR({shifted}) AS VARCHAR)"
        return None

    def _compile_single_fact_with_comparison(
        self,
        query: QuerySpec,
        specs: list[MetricSpec],
        pack: BusinessPack,
        fact_name: str,
        currency_code: Optional[str],
        comp_window: PeriodWindow,
    ) -> tuple[str, list[Any]]:
        """Compile current + baseline period CTEs with aligned date-bucket pairing and FULL OUTER JOIN."""
        fcfg = pack.facts[fact_name]
        fact_table = fcfg["table"]
        date_col = fcfg["date_col"]
        curr_col = fcfg.get("currency_col")

        needed_dims = list(dict.fromkeys(list(query.group_by) + [f.dimension for f in query.filters]))
        joins_sql, dim_exprs = self._build_joins_and_exprs(fact_name, needed_dims, pack)

        def build_cte(alias_name: str, win: PeriodWindow, params_acc: list[Any], *, is_baseline: bool = False) -> str:
            params_acc.extend([win.start.isoformat(), win.end_exclusive.isoformat()])
            wparts = [f"f.{date_col} >= CAST(? AS DATE)", f"f.{date_col} < CAST(? AS DATE)"]
            if currency_code and curr_col and any(s.currency_policy != "currency_agnostic" for s in specs):
                wparts.append(f"f.{curr_col} = ?")
                params_acc.append(currency_code)
            wparts.extend(self._build_filter_where(query.filters, dim_exprs, params_acc))

            sels = []
            grps = []
            for idx, dim_id in enumerate(query.group_by, start=1):
                calias = dim_id.replace(".", "_")
                expr = self._aligned_baseline_date_expr(dim_id, date_col, query) if is_baseline else None
                sels.append(f'{expr or dim_exprs[dim_id]} AS "{calias}"')
                grps.append(str(idx))
            for spec in specs:
                sels.append(f'CAST({spec.expression} AS DOUBLE) AS "{spec.id}"')
                if spec.aggregation == AggregationType.RATIO_OF_SUMS and spec.numerator_expr and spec.denominator_expr:
                    sels.append(f'CAST({spec.numerator_expr} AS DOUBLE) AS "__num_{spec.id}"')
                    sels.append(f'CAST({spec.denominator_expr} AS DOUBLE) AS "__den_{spec.id}"')
            body = f"{alias_name} AS (\nSELECT {', '.join(sels)}\nFROM {fact_table} AS f\n"
            if joins_sql:
                body += joins_sql + "\n"
            body += "WHERE " + " AND ".join(wparts) + "\n"
            if grps:
                body += "GROUP BY " + ", ".join(grps) + "\n"
            body += ")"
            return body

        params: list[Any] = []
        cte_cur = build_cte("cur_cte", query.period, params, is_baseline=False)
        cte_base = build_cte("base_cte", comp_window, params, is_baseline=True)

        out_cols: list[str] = []
        join_on: list[str] = []
        for dim_id in query.group_by:
            ca = dim_id.replace(".", "_")
            out_cols.append(f'COALESCE(c."{ca}", b."{ca}") AS "{ca}"')
            join_on.append(f'c."{ca}" = b."{ca}"')

        for spec in specs:
            mid = spec.id
            out_cols.append(f'c."{mid}" AS "{mid}"')
            out_cols.append(f'b."{mid}" AS "baseline_{mid}"')
            out_cols.append(f'(COALESCE(c."{mid}", 0) - COALESCE(b."{mid}", 0)) AS "delta_{mid}"')
            out_cols.append(
                f'CASE WHEN b."{mid}" IS NULL OR b."{mid}" = 0 THEN NULL '
                f'ELSE (c."{mid}" - b."{mid}") / ABS(b."{mid}") END AS "pct_change_{mid}"'
            )
            if spec.aggregation == AggregationType.RATIO_OF_SUMS and spec.numerator_expr and spec.denominator_expr:
                out_cols.append(f'c."__num_{mid}" AS "__num_{mid}"')
                out_cols.append(f'c."__den_{mid}" AS "__den_{mid}"')
                out_cols.append(f'b."__num_{mid}" AS "__base_num_{mid}"')
                out_cols.append(f'b."__den_{mid}" AS "__base_den_{mid}"')

        if join_on:
            join_stmt = "FULL OUTER JOIN base_cte AS b ON " + " AND ".join(join_on)
        else:
            join_stmt = "CROSS JOIN base_cte AS b"

        sql = f"WITH {cte_cur},\n{cte_base}\nSELECT {', '.join(out_cols)}\nFROM cur_cte AS c\n{join_stmt}\n"
        if query.sort:
            sf = query.sort.field.replace(".", "_")
            sd = "ASC" if query.sort.direction == "asc" else "DESC"
            sql += f'ORDER BY "{sf}" {sd} NULLS LAST\n'
        elif query.group_by:
            first_dim = query.group_by[0]
            if first_dim.startswith("date."):
                sql += f'ORDER BY "{first_dim.replace(".", "_")}" ASC\n'
            else:
                sql += f'ORDER BY "delta_{specs[0].id}" ASC NULLS LAST\n'
        sql += f"LIMIT {int(query.limit) + 1}"
        return sql, params

    def _finalize_comparison_from_ctes(
        self,
        cur_ctes: list[str],
        base_ctes: list[str],
        query: QuerySpec,
        specs: list[MetricSpec],
        *,
        include_ratio_helpers: bool = False,
    ) -> str:
        """Join `cur_cte` and `base_cte` produced by any fact compiler into a uniform comparison result."""
        out_cols: list[str] = []
        join_on: list[str] = []
        for dim_id in query.group_by:
            ca = dim_id.replace(".", "_")
            out_cols.append(f'COALESCE(c."{ca}", b."{ca}") AS "{ca}"')
            join_on.append(f'c."{ca}" = b."{ca}"')

        for spec in specs:
            mid = spec.id
            out_cols.append(f'c."{mid}" AS "{mid}"')
            out_cols.append(f'b."{mid}" AS "baseline_{mid}"')
            out_cols.append(f'(COALESCE(c."{mid}", 0) - COALESCE(b."{mid}", 0)) AS "delta_{mid}"')
            out_cols.append(
                f'CASE WHEN b."{mid}" IS NULL OR b."{mid}" = 0 THEN NULL '
                f'ELSE (c."{mid}" - b."{mid}") / ABS(b."{mid}") END AS "pct_change_{mid}"'
            )
            if include_ratio_helpers and spec.aggregation == AggregationType.RATIO_OF_SUMS:
                out_cols.append(f'c."__num_{mid}" AS "__num_{mid}"')
                out_cols.append(f'c."__den_{mid}" AS "__den_{mid}"')
                out_cols.append(f'b."__num_{mid}" AS "__base_num_{mid}"')
                out_cols.append(f'b."__den_{mid}" AS "__base_den_{mid}"')

        join_stmt = (
            "FULL OUTER JOIN base_cte AS b ON " + " AND ".join(join_on)
            if join_on
            else "CROSS JOIN base_cte AS b"
        )
        all_ctes = ",\n".join(cur_ctes + base_ctes)
        sql = f"WITH {all_ctes}\nSELECT {', '.join(out_cols)}\nFROM cur_cte AS c\n{join_stmt}\n"
        if query.sort:
            sf = query.sort.field.replace(".", "_")
            sd = "ASC" if query.sort.direction == "asc" else "DESC"
            sql += f'ORDER BY "{sf}" {sd} NULLS LAST\n'
        elif query.group_by:
            first_dim = query.group_by[0]
            if first_dim.startswith("date."):
                sql += f'ORDER BY "{first_dim.replace(".", "_")}" ASC\n'
            else:
                sql += f'ORDER BY "delta_{specs[0].id}" ASC NULLS LAST\n'
        sql += f"LIMIT {int(query.limit) + 1}"
        return sql

    def _build_sales_vs_target_ctes(
        self,
        prefix: str,
        query: QuerySpec,
        specs: list[MetricSpec],
        pack: BusinessPack,
        currency_code: Optional[str],
        period: PeriodWindow,
        params: list[Any],
        *,
        is_baseline: bool = False,
    ) -> list[str]:
        needed_dims = list(dict.fromkeys(list(query.group_by) + [f.dimension for f in query.filters]))
        s_joins, s_dim_exprs = self._build_joins_and_exprs("sales", needed_dims, pack)
        t_joins, t_dim_exprs = self._build_joins_and_exprs("sales_target", needed_dims, pack)

        # Actual sales CTE
        params.extend([period.start.isoformat(), period.end_exclusive.isoformat()])
        s_where = ["f.date_key >= CAST(? AS DATE)", "f.date_key < CAST(? AS DATE)"]
        if currency_code:
            s_where.append("f.currency_code = ?")
            params.append(currency_code)
        s_where.extend(self._build_filter_where(query.filters, s_dim_exprs, params))

        s_sels = []
        for d in query.group_by:
            expr = self._aligned_baseline_date_expr(d, "date_key", query) if is_baseline else None
            s_sels.append(f'{expr or s_dim_exprs[d]} AS "{d.replace(".", "_")}"')
        s_sels.extend(
            [
                'CAST(SUM(f.sales_amount) AS DOUBLE) AS "recognized_revenue"',
                'CAST(SUM(f.total_cost) AS DOUBLE) AS "recognized_cogs"',
                'CAST(SUM(f.sales_amount - f.total_cost) AS DOUBLE) AS "gross_profit"',
                'CAST(SUM(f.sales_amount - f.total_cost) / NULLIF(SUM(f.sales_amount), 0) AS DOUBLE) AS "gross_margin"',
            ]
        )
        s_grp = f"GROUP BY {', '.join(str(i) for i in range(1, len(query.group_by) + 1))}" if query.group_by else ""

        # Target CTE (monthly grain aligned to [start, end_exclusive))
        params.extend([period.start.isoformat(), period.end_exclusive.isoformat()])
        t_where = ["f.date_key >= CAST(? AS DATE)", "f.date_key < CAST(? AS DATE)", "f.scenario_key = 2"]
        if currency_code:
            t_where.append("f.currency_code = ?")
            params.append(currency_code)
        t_where.extend(self._build_filter_where(query.filters, t_dim_exprs, params))

        t_sels = []
        for d in query.group_by:
            expr = self._aligned_baseline_date_expr(d, "date_key", query) if is_baseline else None
            t_sels.append(f'{expr or t_dim_exprs[d]} AS "{d.replace(".", "_")}"')
        t_sels.extend(
            [
                'CAST(SUM(f.sales_amount_quota) AS DOUBLE) AS "sales_target_amount"',
                'CAST(SUM(f.gross_margin_quota) AS DOUBLE) AS "gross_profit_target"',
            ]
        )
        t_grp = f"GROUP BY {', '.join(str(i) for i in range(1, len(query.group_by) + 1))}" if query.group_by else ""

        outer_cols = [f'COALESCE(a."{d.replace(".", "_")}", t."{d.replace(".", "_")}") AS "{d.replace(".", "_")}"' for d in query.group_by]
        metric_map = {
            "recognized_revenue": 'COALESCE(a."recognized_revenue", 0) AS "recognized_revenue"',
            "recognized_cogs": 'COALESCE(a."recognized_cogs", 0) AS "recognized_cogs"',
            "gross_profit": 'COALESCE(a."gross_profit", 0) AS "gross_profit"',
            "gross_margin": 'a."gross_margin" AS "gross_margin"',
            "sales_target_amount": 'COALESCE(t."sales_target_amount", 0) AS "sales_target_amount"',
            "gross_profit_target": 'COALESCE(t."gross_profit_target", 0) AS "gross_profit_target"',
            "gross_profit_target_gap": '(COALESCE(a."gross_profit", 0) - COALESCE(t."gross_profit_target", 0)) AS "gross_profit_target_gap"',
            "gross_profit_target_attainment": 'CASE WHEN COALESCE(t."gross_profit_target", 0) > 0 THEN COALESCE(a."gross_profit", 0) / t."gross_profit_target" ELSE NULL END AS "gross_profit_target_attainment"',
        }
        for spec in specs:
            if spec.id in metric_map:
                outer_cols.append(metric_map[spec.id])
            else:
                outer_cols.append(f'a."{spec.id}" AS "{spec.id}"')
            if spec.id == "gross_profit_target_attainment":
                outer_cols.append('COALESCE(a."gross_profit", 0) AS "__num_gross_profit_target_attainment"')
                outer_cols.append('COALESCE(t."gross_profit_target", 0) AS "__den_gross_profit_target_attainment"')
            elif spec.id == "gross_margin":
                outer_cols.append('COALESCE(a."gross_profit", 0) AS "__num_gross_margin"')
                outer_cols.append('COALESCE(a."recognized_revenue", 0) AS "__den_gross_margin"')

        a_cte = f"{prefix}_actual_agg"
        t_cte = f"{prefix}_target_agg"
        join_stmt = (
            f"FULL OUTER JOIN {t_cte} AS t ON "
            + " AND ".join(f'a."{d.replace(".", "_")}" = t."{d.replace(".", "_")}"' for d in query.group_by)
            if query.group_by
            else f"CROSS JOIN {t_cte} AS t"
        )
        return [
            (
                f"{a_cte} AS (\n"
                f"  SELECT {', '.join(s_sels)}\n"
                f"  FROM {pack.facts['sales']['table']} AS f\n"
                f"  {s_joins}\n"
                f"  WHERE {' AND '.join(s_where)}\n"
                f"  {s_grp}\n"
                f")"
            ),
            (
                f"{t_cte} AS (\n"
                f"  SELECT {', '.join(t_sels)}\n"
                f"  FROM {pack.facts['sales_target']['table']} AS f\n"
                f"  {t_joins}\n"
                f"  WHERE {' AND '.join(t_where)}\n"
                f"  {t_grp}\n"
                f")"
            ),
            (
                f"{prefix}_cte AS (\n"
                f"  SELECT {', '.join(outer_cols)}\n"
                f"  FROM {a_cte} AS a\n"
                f"  {join_stmt}\n"
                f")"
            ),
        ]

    def _compile_sales_vs_target(
        self,
        query: QuerySpec,
        specs: list[MetricSpec],
        pack: BusinessPack,
        currency_code: Optional[str],
        comp_window: Optional[PeriodWindow] = None,
    ) -> tuple[str, list[Any]]:
        """Pre-aggregate actual sales AND monthly target separately to common grain BEFORE joining (T03!), with optional YoY/QoQ."""
        params: list[Any] = []
        cur_ctes = self._build_sales_vs_target_ctes("cur", query, specs, pack, currency_code, query.period, params, is_baseline=False)
        if comp_window is not None:
            base_ctes = self._build_sales_vs_target_ctes("base", query, specs, pack, currency_code, comp_window, params, is_baseline=True)
            sql = self._finalize_comparison_from_ctes(cur_ctes, base_ctes, query, specs, include_ratio_helpers=True)
            return sql, params

        sql = f"WITH {', '.join(cur_ctes)}\nSELECT * FROM cur_cte\n"
        if query.sort:
            sf = query.sort.field.replace(".", "_")
            sd = "ASC" if query.sort.direction == "asc" else "DESC"
            sql += f'ORDER BY "{sf}" {sd} NULLS LAST\n'
        elif query.group_by:
            first_dim = query.group_by[0]
            if first_dim.startswith("date."):
                sql += f'ORDER BY "{first_dim.replace(".", "_")}" ASC\n'
            else:
                first_m = specs[0].id
                order_dir = "ASC" if "gap" in first_m else "DESC"
                sql += f'ORDER BY "{first_m}" {order_dir} NULLS LAST\n'
        sql += f"LIMIT {int(query.limit) + 1}"
        return sql, params

    def _build_inventory_ctes(
        self,
        prefix: str,
        query: QuerySpec,
        specs: list[MetricSpec],
        pack: BusinessPack,
        currency_code: Optional[str],
        period: PeriodWindow,
        params: list[Any],
        *,
        is_baseline: bool = False,
    ) -> list[str]:
        fcfg = pack.facts["inventory_snapshot"]
        fact_table = fcfg["table"]
        needed_dims = list(dict.fromkeys(list(query.group_by) + [f.dimension for f in query.filters]))
        joins_sql, dim_exprs = self._build_joins_and_exprs("inventory_snapshot", needed_dims, pack)

        params.extend([period.start.isoformat(), period.end_exclusive.isoformat()])
        base_where = ["f.date_key >= CAST(? AS DATE)", "f.date_key < CAST(? AS DATE)"]
        if currency_code and any(s.currency_policy != "currency_agnostic" for s in specs):
            base_where.append("f.currency_code = ?")
            params.append(currency_code)
        base_where.extend(self._build_filter_where(query.filters, dim_exprs, params))

        dim_sels = []
        for d in query.group_by:
            expr = self._aligned_baseline_date_expr(d, "date_key", query) if is_baseline else None
            dim_sels.append(f'{expr or dim_exprs[d]} AS "{d.replace(".", "_")}"')
        snap_sels = ["f.date_key AS snap_date"] + dim_sels + [f'CAST({s.expression} AS DOUBLE) AS "{s.id}"' for s in specs]
        snap_grps = ", ".join(str(i) for i in range(1, len(query.group_by) + 2))
        ps_cte = f"{prefix}_per_snapshot"

        if query.inventory_aggregation == "period_average":
            outer_sels = [f'"{d.replace(".", "_")}"' for d in query.group_by] + [
                f'CAST(AVG("{s.id}") AS DOUBLE) AS "{s.id}"' for s in specs
            ]
            outer_grp = f"GROUP BY {', '.join(str(i) for i in range(1, len(query.group_by) + 1))}" if query.group_by else ""
            return [
                (
                    f"{ps_cte} AS (\n"
                    f"  SELECT {', '.join(snap_sels)}\n"
                    f"  FROM {fact_table} AS f\n"
                    f"  {joins_sql}\n"
                    f"  WHERE {' AND '.join(base_where)}\n"
                    f"  GROUP BY {snap_grps}\n"
                    f")"
                ),
                (
                    f"{prefix}_cte AS (\n"
                    f"  SELECT {', '.join(outer_sels)}\n"
                    f"  FROM {ps_cte}\n"
                    f"  {outer_grp}\n"
                    f")"
                ),
            ]

        # Period-end snapshot: latest snapshot date per time bucket if grouped by date.*, else globally in period
        time_part_cols = [f'"{d.replace(".", "_")}"' for d in query.group_by if d.startswith("date.")]
        partition_expr = f"PARTITION BY {', '.join(time_part_cols)}" if time_part_cols else ""
        outer_sels = [f'"{d.replace(".", "_")}"' for d in query.group_by] + [f'"{s.id}"' for s in specs]
        rk_cte = f"{prefix}_ranked"
        return [
            (
                f"{ps_cte} AS (\n"
                f"  SELECT {', '.join(snap_sels)}\n"
                f"  FROM {fact_table} AS f\n"
                f"  {joins_sql}\n"
                f"  WHERE {' AND '.join(base_where)}\n"
                f"  GROUP BY {snap_grps}\n"
                f")"
            ),
            (
                f"{rk_cte} AS (\n"
                f"  SELECT *, MAX(snap_date) OVER ({partition_expr}) AS max_snap_date\n"
                f"  FROM {ps_cte}\n"
                f")"
            ),
            (
                f"{prefix}_cte AS (\n"
                f"  SELECT {', '.join(outer_sels)}\n"
                f"  FROM {rk_cte}\n"
                f"  WHERE snap_date = max_snap_date\n"
                f")"
            ),
        ]

    def _compile_inventory(
        self,
        query: QuerySpec,
        specs: list[MetricSpec],
        pack: BusinessPack,
        currency_code: Optional[str],
        comp_window: Optional[PeriodWindow] = None,
    ) -> tuple[str, list[Any]]:
        """Point-in-time or average snapshot aggregation for inventory — NEVER sums across dates (T07!), with optional YoY/QoQ."""
        params: list[Any] = []
        cur_ctes = self._build_inventory_ctes("cur", query, specs, pack, currency_code, query.period, params, is_baseline=False)
        if comp_window is not None:
            base_ctes = self._build_inventory_ctes("base", query, specs, pack, currency_code, comp_window, params, is_baseline=True)
            sql = self._finalize_comparison_from_ctes(cur_ctes, base_ctes, query, specs, include_ratio_helpers=False)
            return sql, params

        sql = f"WITH {', '.join(cur_ctes)}\nSELECT * FROM cur_cte\n"
        if query.sort:
            sf = query.sort.field.replace(".", "_")
            sd = "ASC" if query.sort.direction == "asc" else "DESC"
            sql += f'ORDER BY "{sf}" {sd} NULLS LAST\n'
        elif query.group_by:
            first_dim = query.group_by[0]
            if first_dim.startswith("date."):
                sql += f'ORDER BY "{first_dim.replace(".", "_")}" ASC\n'
            else:
                sql += f'ORDER BY "{specs[0].id}" DESC NULLS LAST\n'
        sql += f"LIMIT {int(query.limit) + 1}"
        return sql, params

    def _build_repeat_buyer_ctes(
        self,
        prefix: str,
        query: QuerySpec,
        specs: list[MetricSpec],
        pack: BusinessPack,
        currency_code: Optional[str],
        period: PeriodWindow,
        params: list[Any],
        *,
        is_baseline: bool = False,
    ) -> list[str]:
        fcfg = pack.facts["online_sales"]
        fact_table = fcfg["table"]
        needed_dims = list(dict.fromkeys(list(query.group_by) + [f.dimension for f in query.filters]))
        joins_sql, dim_exprs = self._build_joins_and_exprs("online_sales", needed_dims, pack)

        params.extend([period.start.isoformat(), period.end_exclusive.isoformat()])
        where_parts = ["f.date_key >= CAST(? AS DATE)", "f.date_key < CAST(? AS DATE)"]
        if currency_code:
            where_parts.append("f.currency_code = ?")
            params.append(currency_code)
        where_parts.extend(self._build_filter_where(query.filters, dim_exprs, params))

        dim_sels = []
        for d in query.group_by:
            expr = self._aligned_baseline_date_expr(d, "date_key", query) if is_baseline else None
            dim_sels.append(f'{expr or dim_exprs[d]} AS "{d.replace(".", "_")}"')
        cust_sels = dim_sels + [
            "f.customer_key",
            "COUNT(DISTINCT (CAST(f.store_key AS VARCHAR) || ':' || f.sales_order_number)) AS cust_orders",
            "SUM(f.sales_amount) AS cust_rev",
        ]
        cust_grps = ", ".join(str(i) for i in range(1, len(query.group_by) + 2))

        outer_sels = [f'"{d.replace(".", "_")}"' for d in query.group_by]
        for s in specs:
            if s.id == "repeat_buyer_rate":
                outer_sels.append(
                    'CAST(SUM(CASE WHEN cust_orders >= 2 THEN 1 ELSE 0 END) AS DOUBLE) / NULLIF(COUNT(*), 0) AS "repeat_buyer_rate"'
                )
            elif s.id == "online_buyers":
                outer_sels.append('CAST(COUNT(*) AS DOUBLE) AS "online_buyers"')
            elif s.id == "online_orders":
                outer_sels.append('CAST(SUM(cust_orders) AS DOUBLE) AS "online_orders"')
            elif s.id == "online_revenue":
                outer_sels.append('CAST(SUM(cust_rev) AS DOUBLE) AS "online_revenue"')
            elif s.id == "online_aov":
                outer_sels.append('CAST(SUM(cust_rev) AS DOUBLE) / NULLIF(SUM(cust_orders), 0) AS "online_aov"')
            else:
                outer_sels.append(f'NULL AS "{s.id}"')

        outer_grp = f"GROUP BY {', '.join(str(i) for i in range(1, len(query.group_by) + 1))}" if query.group_by else ""
        co_cte = f"{prefix}_cust_orders"
        return [
            (
                f"{co_cte} AS (\n"
                f"  SELECT {', '.join(cust_sels)}\n"
                f"  FROM {fact_table} AS f\n"
                f"  {joins_sql}\n"
                f"  WHERE {' AND '.join(where_parts)}\n"
                f"  GROUP BY {cust_grps}\n"
                f")"
            ),
            (
                f"{prefix}_cte AS (\n"
                f"  SELECT {', '.join(outer_sels)}\n"
                f"  FROM {co_cte}\n"
                f"  {outer_grp}\n"
                f")"
            ),
        ]

    def _compile_repeat_buyer(
        self,
        query: QuerySpec,
        specs: list[MetricSpec],
        pack: BusinessPack,
        currency_code: Optional[str],
        comp_window: Optional[PeriodWindow] = None,
    ) -> tuple[str, list[Any]]:
        """Compile repeat_buyer_rate via customer-level distinct order counts, with optional YoY/QoQ."""
        params: list[Any] = []
        cur_ctes = self._build_repeat_buyer_ctes("cur", query, specs, pack, currency_code, query.period, params, is_baseline=False)
        if comp_window is not None:
            base_ctes = self._build_repeat_buyer_ctes("base", query, specs, pack, currency_code, comp_window, params, is_baseline=True)
            sql = self._finalize_comparison_from_ctes(cur_ctes, base_ctes, query, specs, include_ratio_helpers=False)
            return sql, params

        sql = f"WITH {', '.join(cur_ctes)}\nSELECT * FROM cur_cte\n"
        if query.sort:
            sf = query.sort.field.replace(".", "_")
            sd = "ASC" if query.sort.direction == "asc" else "DESC"
            sql += f'ORDER BY "{sf}" {sd} NULLS LAST\n'
        elif query.group_by and query.group_by[0].startswith("date."):
            sql += f'ORDER BY "{query.group_by[0].replace(".", "_")}" ASC\n'
        sql += f"LIMIT {int(query.limit) + 1}"
        return sql, params


class QueryService:
    """Executes formal QuerySpec queries and strictly gated exploratory SQL."""

    def __init__(
        self,
        registry: CatalogRegistry,
        executor: IsolatedQueryExecutor,
        store: ArtifactStore,
        cache: VersionedCache,
        *,
        exploratory_sql_enabled: Optional[bool] = None,
    ):
        self.registry = registry
        self.executor = executor
        self.store = store
        self.cache = cache
        self.compiler = QueryCompiler()
        if exploratory_sql_enabled is None:
            self.exploratory_sql_enabled = os.environ.get("OPSAGENT_ENABLE_EXPLORATORY_SQL", "0").strip().lower() in {
                "1",
                "true",
                "yes",
            }
        else:
            self.exploratory_sql_enabled = exploratory_sql_enabled

    def run_query(
        self,
        query: QuerySpec,
        *,
        run_id: Optional[str] = None,
        bypass_cache: bool = False,
    ) -> AnalysisResult:
        snap, pack = self.registry.get_pack_for_snapshot(query.snapshot_id)
        # Fill explicit metric_versions from business pack
        resolved_versions = {
            mid: (pack.get_metric(mid).version if pack.get_metric(mid) else "unknown")
            for mid in query.metrics
        }
        q_with_ver = query.model_copy(update={"metric_versions": resolved_versions})
        query_hash = q_with_ver.compute_hash(EXECUTION_VERSION)

        cache_key = self.cache.build_key(
            namespace="result",
            snapshot_id=snap.id,
            snapshot_content_hash=snap.content_hash,
            metric_versions=resolved_versions,
            payload=q_with_ver.normalized_dict(),
            execution_version=EXECUTION_VERSION,
        )
        if not bypass_cache:
            cached = self.cache.get(cache_key)
            if cached:
                res = AnalysisResult(**cached)
                res.cache_hit = True
                return res

        compiled = self.compiler.compile(q_with_ver, snap, pack)
        result_id = f"res_{uuid.uuid4().hex[:12]}"

        if compiled.blocked_reason:
            val_report = ValidationReport(
                items=[
                    ValidationItem(
                        check_name="semantic_policy_gate",
                        category="data_integrity",
                        status=ValidationStatus.FAIL,
                        blocking=True,
                        message=compiled.blocked_reason,
                    )
                ],
                data_integrity=ValidationStatus.FAIL,
                blocking_failures=[compiled.blocked_reason],
            )
            res = AnalysisResult(
                result_id=result_id,
                status="missing_inputs" if compiled.missing_inputs else "blocked",
                snapshot_id=snap.id,
                dataset_mode=snap.dataset_mode,
                query_hash=query_hash,
                metric_versions=resolved_versions,
                coverage_warnings=compiled.coverage_warnings,
                missing_inputs=compiled.missing_inputs,
                blocked_reason=compiled.blocked_reason,
                suggested_alternatives=compiled.suggested_alternatives,
                validation=val_report,
                execution_version=EXECUTION_VERSION,
            )
            return res

        raw = self.executor.execute(
            db_path=snap.duckdb_path,
            sql=compiled.sql,
            allowed_tables=pack.allowed_tables(),
            params=compiled.params,
            max_rows=q_with_ver.limit + 1,
            run_id=run_id,
            forbid_raw_sales_quota_join=True,
        )

        if not raw.ok:
            val_report = ValidationReport(
                items=[
                    ValidationItem(
                        check_name="duckdb_execution",
                        category="security_guard" if raw.blocked_reasons else "data_integrity",
                        status=ValidationStatus.FAIL,
                        blocking=True,
                        message=raw.error or "Query failed",
                        details={"blocked_reasons": raw.blocked_reasons},
                    )
                ],
                data_integrity=ValidationStatus.FAIL,
                blocking_failures=[raw.error or "Query failed"],
            )
            return AnalysisResult(
                result_id=result_id,
                status="blocked" if raw.blocked_reasons else "failed",
                snapshot_id=snap.id,
                dataset_mode=snap.dataset_mode,
                query_hash=query_hash,
                metric_versions=resolved_versions,
                compiled_sql=compiled.sql,
                blocked_reason=raw.error,
                validation=val_report,
                duration_ms=raw.duration_ms,
                execution_version=EXECUTION_VERSION,
            )

        rows = raw.rows
        truncated = raw.truncated or (len(rows) > q_with_ver.limit)
        if len(rows) > q_with_ver.limit:
            rows = rows[: q_with_ver.limit]
        coverage_warnings = list(compiled.coverage_warnings)
        if truncated:
            coverage_warnings.append(
                f"查询结果超过行上限 ({q_with_ver.limit} 行) 已被截断，当前仅返回前 {len(rows)} 行，聚合汇总不代表完整业务全集。"
            )

        # Check for orphan '未归属' presence in grouped rows (T04)
        for dim_id in q_with_ver.group_by:
            col = dim_id.replace(".", "_")
            unk_label = pack.dimensions[dim_id].unknown_label
            if any(r.get(col) == unk_label for r in rows):
                coverage_warnings.append(
                    f"维度 '{dim_id}' 存在未匹配主数据记录，已保留为 '{unk_label}' 桶，未静默丢弃。"
                )

        # Optional Top-N + '其他' bucket rollup while keeping total aligned (T01)
        if q_with_ver.top_n and q_with_ver.include_other_bucket and len(q_with_ver.group_by) == 1 and len(rows) > q_with_ver.top_n:
            rows = self._apply_top_n_other(rows, q_with_ver.group_by[0].replace(".", "_"), compiled.metric_specs, q_with_ver.top_n)

        # Compute exact Decimal totals over additive metrics + auto-expanded ratio-of-sums numerators/denominators
        totals = self._compute_totals(rows, compiled.metric_specs, is_grouped=bool(q_with_ver.group_by))

        # For semi-additive / non-additive metrics (inventory snapshots, COUNT DISTINCT buyers/orders,
        # repeat_buyer_rate, online_aov) under GROUP BY, NEVER sum grouped rows — execute an exact ungrouped
        # grand-total query in DuckDB so totals are strictly invariant to display dimensions!
        if q_with_ver.group_by and any(self._is_non_additive_metric(s) for s in compiled.metric_specs):
            q_total = q_with_ver.model_copy(
                update={
                    "group_by": [],
                    "sort": None,
                    "top_n": None,
                    "include_other_bucket": False,
                    "limit": 5,
                }
            )
            compiled_tot = self.compiler.compile(q_total, snap, pack)
            if not compiled_tot.blocked_reason:
                raw_tot = self.executor.execute(
                    db_path=snap.duckdb_path,
                    sql=compiled_tot.sql,
                    allowed_tables=pack.allowed_tables(),
                    params=compiled_tot.params,
                    max_rows=5,
                    run_id=run_id,
                    forbid_raw_sales_quota_join=True,
                )
                if raw_tot.ok and raw_tot.rows:
                    exact_tot = self._compute_totals(raw_tot.rows, compiled.metric_specs, is_grouped=False)
                    for spec in compiled.metric_specs:
                        if self._is_non_additive_metric(spec):
                            for k_tot in (
                                spec.id,
                                f"baseline_{spec.id}",
                                f"delta_{spec.id}",
                                f"pct_change_{spec.id}",
                            ):
                                if k_tot in exact_tot:
                                    totals[k_tot] = exact_tot[k_tot]

        # Strip internal __num_*/__den_* helper columns from public output rows and columns
        public_columns = [c for c in raw.columns if not c.startswith("__")]
        clean_rows = [{k: v for k, v in r.items() if not k.startswith("__")} for r in rows]
        column_units = {s.id: s.unit for s in compiled.metric_specs}

        val_items = [
            ValidationItem(
                check_name="query_compiled_and_executed",
                category="numeric",
                status=ValidationStatus.PASS,
                message=f"Returned {len(clean_rows)} rows from immutable snapshot {snap.id}.",
            ),
            ValidationItem(
                check_name="orphan_preservation",
                category="data_integrity",
                status=ValidationStatus.PASS,
                message="LEFT JOIN preserves unknown keys." + (f" Warnings: {len(coverage_warnings)}" if coverage_warnings else ""),
            ),
        ]
        val_report = ValidationReport(
            items=val_items,
            numeric=ValidationStatus.PASS,
            data_integrity=ValidationStatus.PASS,
        )

        res = AnalysisResult(
            result_id=result_id,
            status="ok",
            snapshot_id=snap.id,
            dataset_mode=snap.dataset_mode,
            query_hash=query_hash,
            metric_versions=resolved_versions,
            compiled_sql=compiled.sql,
            columns=public_columns,
            column_units=column_units,
            row_count=len(clean_rows),
            truncated=truncated,
            rows_preview=clean_rows[:200],
            totals=totals,
            exploratory=False,
            cache_hit=False,
            coverage_warnings=coverage_warnings,
            validation=val_report,
            duration_ms=round(raw.duration_ms, 2),
            execution_version=EXECUTION_VERSION,
        )
        uri = self.store.save_result(res, clean_rows, query_dict=q_with_ver.normalized_dict())
        res.artifact_uri = uri
        self.cache.set(cache_key, res.model_dump(mode="json"))
        return res

    def load_full_rows(self, result: AnalysisResult) -> tuple[list[dict[str, Any]], bool]:
        """Load the complete persisted result rows from ArtifactStore (never silently truncated to rows_preview)."""
        loaded = self.store.load_result(result.result_id)
        if loaded and isinstance(loaded.get("rows"), list):
            return loaded["rows"], bool(result.truncated)
        return list(result.rows_preview), bool(result.truncated or result.row_count > len(result.rows_preview))

    def run_exploratory_sql(
        self,
        *,
        snapshot_id: str,
        sql: str,
        run_id: Optional[str] = None,
        allow_when_flag_enabled: Optional[bool] = None,
    ) -> AnalysisResult:
        """Strictly gated exploratory SQL entry point (T25, T26).

        Per 02_技术架构与接口.md §5 & §6:
        - Disabled by default unless isolated execution is explicitly enabled.
        - Passes full-tree SQLGlot AST guard + EXPLAIN bind check + locked read-only subprocess.
        - Always marks `exploratory=True` so it never replaces certified KPI results.
        """
        snap, pack = self.registry.get_pack_for_snapshot(snapshot_id)
        result_id = f"exp_{uuid.uuid4().hex[:12]}"
        enabled = self.exploratory_sql_enabled if allow_when_flag_enabled is None else allow_when_flag_enabled

        if not enabled:
            reason = (
                "探索性自由 SQL 在当前环境默认关闭（遵循 Windows 隔离边界策略）；"
                "请使用受约束的 QuerySpec 正式指标路径，或在具备隔离条件时显式开启 OPSAGENT_ENABLE_EXPLORATORY_SQL=1。"
            )
            return AnalysisResult(
                result_id=result_id,
                status="blocked",
                snapshot_id=snap.id,
                dataset_mode=snap.dataset_mode,
                query_hash=f"exp_blocked_{result_id}",
                compiled_sql=sql,
                exploratory=True,
                blocked_reason=reason,
                validation=ValidationReport(
                    items=[
                        ValidationItem(
                            check_name="exploratory_isolation_policy",
                            category="security_guard",
                            status=ValidationStatus.FAIL,
                            blocking=True,
                            message=reason,
                        )
                    ],
                    data_integrity=ValidationStatus.FAIL,
                    blocking_failures=[reason],
                ),
            )

        raw = self.executor.execute(
            db_path=snap.duckdb_path,
            sql=sql,
            allowed_tables=pack.allowed_tables(),
            max_rows=500,
            run_id=run_id,
            explain_first=True,
            forbid_raw_sales_quota_join=True,
        )
        if not raw.ok:
            reason = "; ".join(raw.blocked_reasons) if raw.blocked_reasons else (raw.error or "Exploratory SQL rejected")
            return AnalysisResult(
                result_id=result_id,
                status="blocked",
                snapshot_id=snap.id,
                dataset_mode=snap.dataset_mode,
                query_hash=f"exp_rejected_{result_id}",
                compiled_sql=sql,
                exploratory=True,
                blocked_reason=reason,
                validation=ValidationReport(
                    items=[
                        ValidationItem(
                            check_name="ast_and_sandbox_guard",
                            category="security_guard",
                            status=ValidationStatus.FAIL,
                            blocking=True,
                            message=reason,
                        )
                    ],
                    data_integrity=ValidationStatus.FAIL,
                    blocking_failures=[reason],
                ),
                duration_ms=round(raw.duration_ms, 2),
            )

        res = AnalysisResult(
            result_id=result_id,
            status="ok",
            snapshot_id=snap.id,
            dataset_mode=snap.dataset_mode,
            query_hash=f"exp_{uuid.uuid4().hex[:16]}",
            compiled_sql=sql,
            columns=raw.columns,
            row_count=raw.row_count,
            rows_preview=raw.rows[:200],
            exploratory=True,
            coverage_warnings=["此结果为探索性 SQL 查询（exploratory），不能自动替代已发布正式 KPI。"],
            validation=ValidationReport(
                items=[
                    ValidationItem(
                        check_name="ast_and_sandbox_guard",
                        category="security_guard",
                        status=ValidationStatus.PASS,
                        message="Passed full-tree AST guard, EXPLAIN check, and read-only isolated DuckDB worker.",
                    )
                ],
                numeric=ValidationStatus.PASS,
                data_integrity=ValidationStatus.PASS,
            ),
            duration_ms=round(raw.duration_ms, 2),
            execution_version=EXECUTION_VERSION,
        )
        res.artifact_uri = self.store.save_result(res, raw.rows)
        return res

    @staticmethod
    def _is_non_additive_metric(spec: MetricSpec) -> bool:
        """Identify semi-additive / non-additive metrics whose grand total CANNOT be computed by summing grouped rows."""
        return (
            spec.time_semantics == TimeSemantics.INVENTORY_SNAPSHOT
            or spec.aggregation == AggregationType.COUNT_DISTINCT
            or spec.id in ("repeat_buyer_rate", "online_aov")
            or bool(spec.denominator_expr and "DISTINCT" in spec.denominator_expr.upper())
        )

    @classmethod
    def _apply_top_n_other(
        cls,
        rows: list[dict[str, Any]],
        dim_col: str,
        specs: list[MetricSpec],
        top_n: int,
    ) -> list[dict[str, Any]]:
        kept = list(rows[:top_n])
        rest = rows[top_n:]
        if not rest:
            return kept
        other_row: dict[str, Any] = {dim_col: "其他"}
        is_time_dim = dim_col.startswith("date_")
        for spec in specs:
            if spec.aggregation.value in ("sum", "derived") or (
                spec.aggregation.value == "point_in_time_sum" and not is_time_dim
            ):
                acc = sum((to_decimal(r.get(spec.id), Decimal("0")) or Decimal("0")) for r in rest)
                other_row[spec.id] = float(quantize_money(acc, 4))
                if f"baseline_{spec.id}" in rest[0]:
                    b_acc = sum((to_decimal(r.get(f"baseline_{spec.id}"), Decimal("0")) or Decimal("0")) for r in rest)
                    other_row[f"baseline_{spec.id}"] = float(quantize_money(b_acc, 4))
                    other_row[f"delta_{spec.id}"] = float(quantize_money(acc - b_acc, 4))
                    other_row[f"pct_change_{spec.id}"] = (
                        float(safe_divide(acc - b_acc, abs(b_acc))) if b_acc != 0 else None
                    )
            elif (
                spec.aggregation == AggregationType.RATIO_OF_SUMS
                and not cls._is_non_additive_metric(spec)
                and f"__num_{spec.id}" in rest[0]
                and f"__den_{spec.id}" in rest[0]
            ):
                n_acc = sum((to_decimal(r.get(f"__num_{spec.id}"), Decimal("0")) or Decimal("0")) for r in rest)
                d_acc = sum((to_decimal(r.get(f"__den_{spec.id}"), Decimal("0")) or Decimal("0")) for r in rest)
                other_row[f"__num_{spec.id}"] = float(n_acc)
                other_row[f"__den_{spec.id}"] = float(d_acc)
                ratio_v = safe_divide(n_acc, d_acc, scale=6)
                other_row[spec.id] = float(ratio_v) if ratio_v is not None else None
                if f"__base_num_{spec.id}" in rest[0] and f"__base_den_{spec.id}" in rest[0]:
                    bn_acc = sum((to_decimal(r.get(f"__base_num_{spec.id}"), Decimal("0")) or Decimal("0")) for r in rest)
                    bd_acc = sum((to_decimal(r.get(f"__base_den_{spec.id}"), Decimal("0")) or Decimal("0")) for r in rest)
                    other_row[f"__base_num_{spec.id}"] = float(bn_acc)
                    other_row[f"__base_den_{spec.id}"] = float(bd_acc)
                    br_v = safe_divide(bn_acc, bd_acc, scale=6)
                    other_row[f"baseline_{spec.id}"] = float(br_v) if br_v is not None else None
                    if ratio_v is not None and br_v is not None:
                        other_row[f"delta_{spec.id}"] = float(ratio_v - br_v)
                        other_row[f"pct_change_{spec.id}"] = float(safe_divide(ratio_v - br_v, abs(br_v))) if br_v != 0 else None
                    else:
                        other_row[f"delta_{spec.id}"] = None
                        other_row[f"pct_change_{spec.id}"] = None
            else:
                # Non-additive ratio/distinct/cross-date snapshot cannot be naively summed
                other_row[spec.id] = None
        kept.append(other_row)
        return kept

    @classmethod
    def _compute_totals(
        cls,
        rows: list[dict[str, Any]],
        specs: list[MetricSpec],
        *,
        is_grouped: bool = False,
    ) -> dict[str, Any]:
        totals: dict[str, Any] = {}
        if not rows:
            return totals
        for spec in specs:
            scale = 6 if spec.unit == "ratio" else 2
            # For an ungrouped grand-total single row, read exact DB-computed values directly (handles ALL aggregations!)
            if not is_grouped and len(rows) == 1:
                r0 = rows[0]
                v_cur = to_decimal(r0.get(spec.id))
                totals[spec.id] = str(quantize_money(v_cur, scale)) if v_cur is not None else None
                if f"baseline_{spec.id}" in r0:
                    v_base = to_decimal(r0.get(f"baseline_{spec.id}"))
                    v_delta = to_decimal(r0.get(f"delta_{spec.id}"))
                    v_pct = to_decimal(r0.get(f"pct_change_{spec.id}"))
                    totals[f"baseline_{spec.id}"] = str(quantize_money(v_base, scale)) if v_base is not None else None
                    totals[f"delta_{spec.id}"] = str(quantize_money(v_delta, scale)) if v_delta is not None else None
                    totals[f"pct_change_{spec.id}"] = str(quantize_money(v_pct, 6)) if v_pct is not None else None
                continue

            if spec.aggregation.value in ("sum", "derived"):
                acc = sum((to_decimal(r.get(spec.id), Decimal("0")) or Decimal("0")) for r in rows)
                totals[spec.id] = str(quantize_money(acc, 2))
                if f"baseline_{spec.id}" in rows[0]:
                    b_acc = sum((to_decimal(r.get(f"baseline_{spec.id}"), Decimal("0")) or Decimal("0")) for r in rows)
                    totals[f"baseline_{spec.id}"] = str(quantize_money(b_acc, 2))
                    totals[f"delta_{spec.id}"] = str(quantize_money(acc - b_acc, 2))
                    pct = safe_divide(acc - b_acc, abs(b_acc), scale=6)
                    totals[f"pct_change_{spec.id}"] = str(pct) if pct is not None else None
            elif spec.aggregation == AggregationType.RATIO_OF_SUMS and not cls._is_non_additive_metric(spec):
                num_col = f"__num_{spec.id}"
                den_col = f"__den_{spec.id}"
                if num_col in rows[0] and den_col in rows[0]:
                    sum_n = sum((to_decimal(r.get(num_col), Decimal("0")) or Decimal("0")) for r in rows)
                    sum_d = sum((to_decimal(r.get(den_col), Decimal("0")) or Decimal("0")) for r in rows)
                    cur_ratio = safe_divide(sum_n, sum_d, scale=scale) if sum_d > 0 or (sum_d != 0 and spec.id != "gross_profit_target_attainment") else None
                    totals[spec.id] = str(cur_ratio) if cur_ratio is not None else None
                    b_num_col = f"__base_num_{spec.id}"
                    b_den_col = f"__base_den_{spec.id}"
                    if b_num_col in rows[0] and b_den_col in rows[0]:
                        sum_bn = sum((to_decimal(r.get(b_num_col), Decimal("0")) or Decimal("0")) for r in rows)
                        sum_bd = sum((to_decimal(r.get(b_den_col), Decimal("0")) or Decimal("0")) for r in rows)
                        base_ratio = safe_divide(sum_bn, sum_bd, scale=scale) if sum_bd != 0 else None
                        totals[f"baseline_{spec.id}"] = str(base_ratio) if base_ratio is not None else None
                        if cur_ratio is not None and base_ratio is not None:
                            delta_r = cur_ratio - base_ratio
                            totals[f"delta_{spec.id}"] = str(delta_r)
                            pct_r = safe_divide(delta_r, abs(base_ratio), scale=6) if base_ratio != 0 else None
                            totals[f"pct_change_{spec.id}"] = str(pct_r) if pct_r is not None else None
        # Exact ratio-of-sums cross-consistency when numerator & denominator metrics are explicitly queried together
        if "gross_profit" in totals and "recognized_revenue" in totals and "gross_margin" not in totals:
            gm = safe_divide(Decimal(totals["gross_profit"]), Decimal(totals["recognized_revenue"]), scale=6)
            totals["gross_margin"] = str(gm) if gm is not None else None
        if "gross_profit" in totals and "gross_profit_target" in totals:
            tgt = Decimal(totals["gross_profit_target"])
            if "gross_profit_target_attainment" not in totals:
                att = safe_divide(Decimal(totals["gross_profit"]), tgt, scale=6) if tgt > 0 else None
                totals["gross_profit_target_attainment"] = str(att) if att is not None else None
            if "gross_profit_target_gap" not in totals:
                totals["gross_profit_target_gap"] = str(quantize_money(Decimal(totals["gross_profit"]) - tgt, 2))
        return totals
