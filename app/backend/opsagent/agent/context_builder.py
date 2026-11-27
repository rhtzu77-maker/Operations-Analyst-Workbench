"""On-demand Context Builder & Follow-up Context Patching (adapted from D01)."""
from __future__ import annotations

import json
import re
from datetime import date
from typing import Any, Optional

from opsagent.catalog import BusinessPack, CatalogRegistry, SemanticRetriever
from opsagent.contracts import (
    AnalysisContext,
    ComparisonKind,
    ComparisonSpec,
    CurrencyPolicy,
    DatasetSnapshot,
    DrillNode,
    FilterCondition,
    PeriodWindow,
    QuerySpec,
)
from opsagent.query.compiler import compute_comparison_window

CHARS_PER_TOKEN = 2.0


def build_default_context(
    *,
    thread_id: str,
    snapshot: DatasetSnapshot,
    pack: BusinessPack,
    branch_id: str = "main",
) -> AnalysisContext:
    """Create initial AnalysisContext anchored to latest verified complete quarter."""
    cov = snapshot.coverage
    q_start = date.fromisoformat(cov.latest_complete_quarter_start)
    q_end = date.fromisoformat(cov.latest_complete_quarter_end_exclusive)
    default_metrics = [m for m in ("recognized_revenue", "gross_profit", "gross_margin") if m in pack.metrics]
    if not default_metrics:
        default_metrics = list(pack.metrics.keys())[:2]
    query = QuerySpec(
        snapshot_id=snapshot.id,
        metrics=default_metrics,
        period=PeriodWindow(start=q_start, end_exclusive=q_end),
        comparison=ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD),
        group_by=["product.category"] if "product.category" in pack.dimensions else [],
        filters=[],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code=pack.default_currency),
    )
    return AnalysisContext(
        thread_id=thread_id,
        branch_id=branch_id,
        context_revision=1,
        snapshot_id=snapshot.id,
        pack_id=pack.id,
        query=query,
    )


def apply_followup_patch(
    ctx: AnalysisContext,
    question: str,
    pack: BusinessPack,
) -> tuple[AnalysisContext, list[str], list[str]]:
    """Parse follow-up instructions into deterministic structured patches on AnalysisContext (T21).

    Returns (updated_context, applied_patches, clarifications_needed).
    Preserves existing period and metrics unless explicitly changed.
    """
    q = question.strip()
    ql = q.lower()
    patches: list[str] = []
    clarifications: list[str] = []

    new_query = ctx.query.model_copy(deep=True)
    new_filters = list(new_query.filters)
    new_drill = list(ctx.drill_path)

    def upsert_filter(dim: str, val: str) -> None:
        nonlocal new_filters
        new_filters = [f for f in new_filters if f.dimension != dim]
        new_filters.append(FilterCondition(dimension=dim, op="eq", value=val))

    # 1. Channel filters ("再只看线上", "只看门店", etc.)
    if any(k in ql for k in ("只看线上", "线上渠道", "online渠道", "only online")):
        if "channel" in pack.dimensions:
            upsert_filter("channel", "Online")
            new_drill.append(DrillNode(dimension="channel", value="Online", denominator_scope="parent"))
            patches.append("filter: channel = Online")
    elif any(k in ql for k in ("只看门店", "线下门店", "store渠道", "only store")):
        if "channel" in pack.dimensions:
            upsert_filter("channel", "Store")
            new_drill.append(DrillNode(dimension="channel", value="Store", denominator_scope="parent"))
            patches.append("filter: channel = Store")

    # 2. Region filters
    region_aliases = {
        "europe": "Europe",
        "欧洲": "Europe",
        "north america": "North America",
        "北美": "North America",
        "asia": "Asia",
        "亚洲": "Asia",
    }
    for alias, canonical in region_aliases.items():
        if alias in ql and "geography.continent" in pack.dimensions:
            upsert_filter("geography.continent", canonical)
            new_drill.append(DrillNode(dimension="geography.continent", value=canonical, denominator_scope="parent"))
            patches.append(f"filter: geography.continent = {canonical}")
            break

    # 3. Category filters
    cat_aliases = {
        "computers": "Computers",
        "电脑": "Computers",
        "tv and video": "TV and Video",
        "电视": "TV and Video",
        "cameras": "Cameras and camcorders",
        "相机": "Cameras and camcorders",
        "cell phones": "Cell phones",
        "手机": "Cell phones",
        "home appliances": "Home Appliances",
        "家电": "Home Appliances",
    }
    for alias, canonical in cat_aliases.items():
        if alias in ql and "product.category" in pack.dimensions:
            upsert_filter("product.category", canonical)
            new_drill.append(DrillNode(dimension="product.category", value=canonical, denominator_scope="parent"))
            patches.append(f"filter: product.category = {canonical}")
            break

    # 4. Group-by / drill-down dimension ("再按子类", "按门店", "按单品", "按渠道", "按大区")
    dim_aliases = [
        (("按子类", "子类", "subcategory"), "product.subcategory"),
        (("按单品", "按sku", "按商品明细", "by product"), "product"),
        (("按大类", "按品类", "category"), "product.category"),
        (("按门店", "哪些门店", "by store"), "store"),
        (("按地区", "按大区", "按区域", "by continent", "by region"), "geography.continent"),
        (("按国家", "by country"), "geography.country"),
        (("按渠道", "by channel"), "channel"),
        (("按月", "月度", "by month"), "date.month"),
        (("按品牌", "by brand"), "product.brand"),
    ]
    for triggers, dim_id in dim_aliases:
        if any(t in ql for t in triggers) and dim_id in pack.dimensions:
            new_query.group_by = [dim_id]
            patches.append(f"group_by: [{dim_id}]")
            break

    # 4b. Metric switch ("换成看收入", "只看销量", "切换为毛利率", etc.)
    metric_aliases = [
        (("换成收入", "换成看收入", "改看收入", "只看收入", "按收入看", "switch to revenue"), "recognized_revenue"),
        (("换成销量", "改看销量", "只看销量", "按销量看", "switch to units"), "sales_units"),
        (("换成成本", "改看成本", "只看成本", "switch to cogs"), "recognized_cogs"),
        (("换成折扣", "改看折扣", "只看折扣"), "discount_amount"),
        (("换成退货", "改看退货", "只看退货"), "return_amount"),
        (("换成毛利率", "改看毛利率", "只看毛利率", "switch to margin"), "gross_margin"),
        (("换成毛利", "改看毛利", "只看毛利", "switch to gross profit"), "gross_profit"),
    ]
    for triggers, mid in metric_aliases:
        if any(t in ql for t in triggers) and mid in pack.metrics:
            new_query.metrics = [mid]
            patches.append(f"metrics: [{mid}]")
            break

    # 5. Comparison / period switches ("换成去年同期", "换成上一期", "换成环比", "看同比")
    if any(k in ql for k in ("去年同期", "同比", "previous year", "yoy")):
        if any(k in ql for k in ("换成去年同期", "切到去年同期", "看去年同期")):
            prev_win = compute_comparison_window(new_query.period, ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD)
            if prev_win:
                new_query.period = prev_win
                patches.append(f"period: [{prev_win.start}, {prev_win.end_exclusive})")
        else:
            new_query.comparison = ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD)
            patches.append("comparison: previous_year_same_period")
    elif any(k in ql for k in ("换成上一期", "切到上一期", "看上一期", "上一季度", "上季度", "上个月", "上月")):
        prev_win = compute_comparison_window(new_query.period, ComparisonKind.PREVIOUS_PERIOD)
        if prev_win:
            new_query.period = prev_win
            patches.append(f"period: [{prev_win.start}, {prev_win.end_exclusive})")
    elif any(k in ql for k in ("环比", "上一期对比", "previous period", "mom", "qoq")):
        new_query.comparison = ComparisonSpec(kind=ComparisonKind.PREVIOUS_PERIOD)
        patches.append("comparison: previous_period")

    # 6. Clear filters if explicitly requested
    if any(k in ql for k in ("清空筛选", "重置范围", "全部业务")):
        new_filters = []
        new_drill = []
        patches.append("filters: cleared")

    # 7. Explicit quarter/month date parsing e.g. 2009年Q4 or 2009-12
    q_match = re.search(r"(20\d{2})\s*[-年]?\s*q([1-4])", ql)
    if q_match:
        yr, qn = int(q_match.group(1)), int(q_match.group(2))
        sm = (qn - 1) * 3 + 1
        em = sm + 3
        new_query.period = PeriodWindow(
            start=date(yr, sm, 1),
            end_exclusive=date(yr + 1, 1, 1) if em > 12 else date(yr, em, 1),
        )
        patches.append(f"period: {yr}-Q{qn}")
    else:
        m_match = re.search(r"(20\d{2})[-年](\d{1,2})月?", ql)
        if m_match:
            yr, mo = int(m_match.group(1)), int(m_match.group(2))
            if 1 <= mo <= 12:
                new_query.period = PeriodWindow(
                    start=date(yr, mo, 1),
                    end_exclusive=date(yr + 1, 1, 1) if mo == 12 else date(yr, mo + 1, 1),
                )
                patches.append(f"period: {yr}-{mo:02d}")

    new_query.filters = new_filters
    updated = ctx.model_copy(
        deep=True,
        update={
            "context_revision": ctx.context_revision + 1,
            "query": new_query,
            "drill_path": new_drill,
        },
    )
    return updated, patches, clarifications


class ContextBuilder:
    """Assembles bounded context payload for the diagnostic agent (adapted from D01)."""

    def __init__(self, registry: CatalogRegistry, token_budget: int = 4000):
        self.retriever = SemanticRetriever(registry)
        self.token_budget = token_budget

    def build(self, question: str, ctx: AnalysisContext) -> dict[str, Any]:
        retrieved = self.retriever.retrieve(question, snapshot_id=ctx.snapshot_id, max_chars=int(self.token_budget * CHARS_PER_TOKEN))
        payload = {
            "context_revision": ctx.context_revision,
            "snapshot_id": ctx.snapshot_id,
            "dataset_mode": retrieved["dataset_mode"],
            "disclaimer": retrieved["disclaimer"],
            "active_query": ctx.query.model_dump(mode="json"),
            "drill_path": [d.model_dump(mode="json") for d in ctx.drill_path],
            "coverage": retrieved["coverage"],
            "matched_metrics": retrieved["matched_metrics"][:8],
            "ambiguities": retrieved["ambiguities"],
            "schemas": retrieved["schemas"],
            "hierarchies": retrieved["hierarchies"],
            "business_context": retrieved["business_context"],
        }
        # Enforce budget trimming if oversized
        trim_log: list[str] = []
        serialized = json.dumps(payload, ensure_ascii=False, default=str)
        if len(serialized) / CHARS_PER_TOKEN > self.token_budget:
            payload["business_context"] = payload["business_context"][:800]
            trim_log.append("trimmed:business_context")
        payload["trim_log"] = trim_log
        return payload
