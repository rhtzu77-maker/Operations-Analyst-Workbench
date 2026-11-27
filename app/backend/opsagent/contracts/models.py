"""Core Pydantic contracts for the Operations Analyst Workbench.

Derived in structure from R01 (section_context.py) with all equity/ticker/chapter
coupling removed and replaced by dataset snapshots, metric specs, query specs,
cell-level evidence references, chart specs, scenario specs, and delivery manifests.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from opsagent import EXECUTION_VERSION


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def canonical_hash(payload: Any) -> str:
    """Stable SHA-256 hash over canonical JSON representation."""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class DatasetMode(str, Enum):
    OFFICIAL_CONTOSO = "official_contoso"
    ANNOTATED_DEMO = "annotated_demo"
    SYNTHETIC_TEST = "synthetic_test"
    CUSTOM_DATASET = "custom_dataset"


class MetricStatus(str, Enum):
    DRAFT = "draft"
    VALIDATED = "validated"
    PUBLISHED = "published"
    DEPRECATED = "deprecated"


class AggregationType(str, Enum):
    SUM = "sum"
    RATIO_OF_SUMS = "ratio_of_sums"
    COUNT_DISTINCT = "count_distinct"
    POINT_IN_TIME_SUM = "point_in_time_sum"
    AVERAGE_SNAPSHOT_SUM = "average_snapshot_sum"
    DERIVED = "derived"


class TimeSemantics(str, Enum):
    PERIOD_FLOW = "period_flow"          # Sales, returns, cost over [start, end)
    TARGET_PERIOD = "target_period"      # Quota over period grain (e.g. month)
    INVENTORY_SNAPSHOT = "inventory_snapshot"  # Point-in-time stock on snapshot date


class ValidationStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    NOT_CHECKED = "not_checked"


class RunStatus(str, Enum):
    RECEIVED = "received"
    RESOLVE_CONTEXT = "resolve_context"
    ASSESS_DATA = "assess_data"
    PLAN = "plan"
    EXECUTE = "execute"
    VALIDATE = "validate"
    DECIDE_NEXT = "decide_next"
    COMPOSE = "compose"
    COMPLETED = "completed"
    NEEDS_INPUT = "needs_input"
    PARTIAL = "partial"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ClaimType(str, Enum):
    OBSERVED_CHANGE = "observed_change"
    DESCRIPTIVE_CONTRIBUTION = "descriptive_contribution"
    CANDIDATE_EXPLANATION = "candidate_explanation"
    SCENARIO_ASSUMPTION = "scenario_assumption"


class ChartType(str, Enum):
    LINE = "line"
    BAR = "bar"
    STACKED_BAR = "stacked_bar"
    WATERFALL = "waterfall"
    SCATTER = "scatter"
    HEATMAP = "heatmap"
    TABLE = "table"


class ComparisonKind(str, Enum):
    NONE = "none"
    PREVIOUS_YEAR_SAME_PERIOD = "previous_year_same_period"
    PREVIOUS_PERIOD = "previous_period"
    TARGET = "target"


# ---------------------------------------------------------------------------
# DatasetSnapshot & Catalog Contracts
# ---------------------------------------------------------------------------


class ColumnSchema(BaseModel):
    name: str
    dtype: str
    nullable: bool = True
    description: str = ""


class TableAudit(BaseModel):
    table_name: str
    logical_name: str
    row_count: int
    pk_columns: list[str] = Field(default_factory=list)
    pk_unique: bool = True
    null_key_counts: dict[str, int] = Field(default_factory=dict)
    orphan_fk_counts: dict[str, int] = Field(default_factory=dict)
    min_date: Optional[str] = None
    max_date: Optional[str] = None
    currencies: list[str] = Field(default_factory=list)
    numeric_totals: dict[str, str] = Field(default_factory=dict)
    columns: list[ColumnSchema] = Field(default_factory=list)


class CoverageInfo(BaseModel):
    min_date: str
    max_date: str
    latest_complete_month_start: str
    latest_complete_month_end_exclusive: str
    latest_complete_quarter_start: str
    latest_complete_quarter_end_exclusive: str
    complete_months: list[str] = Field(default_factory=list)
    partial_months: list[str] = Field(default_factory=list)
    currencies: list[str] = Field(default_factory=list)
    fx_validated: bool = False
    revenue_policy_verified: bool = False
    cogs_policy_verified: bool = False
    quota_policy_verified: bool = False
    gross_margin_quota_meaning: str = "unverified"  # "amount" | "ratio" | "unverified"
    inventory_snapshot_dates: list[str] = Field(default_factory=list)


class DatasetSnapshot(BaseModel):
    id: str
    pack_id: str
    source: str
    dataset_mode: DatasetMode
    display_label: str
    disclaimer: str = ""
    created_at: str = Field(default_factory=utc_now_iso)
    schema_hash: str
    content_hash: str
    duckdb_path: str
    parquet_dir: str
    row_counts: dict[str, int] = Field(default_factory=dict)
    coverage: CoverageInfo
    table_audits: dict[str, TableAudit] = Field(default_factory=dict)
    perturbation_spec: Optional[dict[str, Any]] = None
    manifest: dict[str, Any] = Field(default_factory=dict)


class RelationshipSpec(BaseModel):
    id: str
    left_table: str
    left_key: str
    right_table: str
    right_key: str
    cardinality: Literal["many_to_one", "one_to_one", "many_to_many"] = "many_to_one"
    null_key_policy: Literal["preserve_as_unknown", "reject", "separate_bucket"] = "preserve_as_unknown"
    duplicate_policy: Literal["forbid_right_duplicates", "pre_aggregate_both"] = "forbid_right_duplicates"
    verified: bool = False
    notes: str = ""


class DimensionDef(BaseModel):
    id: str
    display_name: str
    table: str
    column: str
    key_column: Optional[str] = None
    hierarchy: Optional[str] = None
    hierarchy_level: Optional[int] = None
    supported_facts: list[str] = Field(default_factory=list)
    unknown_label: str = "未归属"


class DimensionHierarchy(BaseModel):
    id: str
    display_name: str
    levels: list[str]  # ordered from top to bottom, e.g. ["product.category", "product.subcategory", "product"]
    parallel_dimensions: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# MetricSpec
# ---------------------------------------------------------------------------


class MetricCertification(BaseModel):
    status: ValidationStatus = ValidationStatus.NOT_CHECKED
    reference_sql: Optional[str] = None
    reference_result: Optional[str] = None
    verified_at: Optional[str] = None
    notes: str = ""


class MetricSpec(BaseModel):
    id: str
    version: str
    status: MetricStatus = MetricStatus.DRAFT
    display_name: str
    definition: str
    expression: str
    numerator_expr: Optional[str] = None
    denominator_expr: Optional[str] = None
    source_fields: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    unit: str = "currency"  # currency | units | ratio | orders | customers | days
    grain: str = "daily"
    dedup_key: Optional[str] = None
    filters: list[str] = Field(default_factory=list)
    time_semantics: TimeSemantics = TimeSemantics.PERIOD_FLOW
    aggregation: AggregationType = AggregationType.SUM
    fact: str  # logical fact name: sales | online_sales | sales_target | inventory_snapshot | sales_vs_target
    allowed_dimensions: list[str] = Field(default_factory=list)
    unsupported_dimensions: list[str] = Field(default_factory=list)
    currency_policy: Literal[
        "single_currency_until_fx_validated",
        "single_currency_only",
        "fx_converted_usd",
        "currency_agnostic",
    ] = "single_currency_until_fx_validated"
    requires: list[str] = Field(default_factory=list)
    positive_direction: Literal["higher_is_better", "lower_is_better", "neutral"] = "higher_is_better"
    policy_version: str = "v1"
    certification: MetricCertification = Field(default_factory=MetricCertification)


# ---------------------------------------------------------------------------
# QuerySpec & AnalysisContext
# ---------------------------------------------------------------------------


class PeriodWindow(BaseModel):
    """Left-closed, right-open [start, end_exclusive) date window."""
    start: date
    end_exclusive: date
    date_policy: str = "verified_complete_period"

    @model_validator(mode="after")
    def _validate_order(self) -> "PeriodWindow":
        if self.end_exclusive <= self.start:
            raise ValueError("end_exclusive must be strictly greater than start")
        return self


class ComparisonSpec(BaseModel):
    kind: ComparisonKind = ComparisonKind.NONE
    alignment: Literal["complete_common_period", "exact_calendar_shift", "target_common_grain"] = (
        "complete_common_period"
    )
    scenario_key: Optional[str] = None  # e.g. "Budget" / "Forecast" for target comparison


class FilterCondition(BaseModel):
    dimension: str
    op: Literal["eq", "in", "neq", "not_in"] = "eq"
    value: Any


class CurrencyPolicy(BaseModel):
    mode: Literal["single_currency", "fx_convert"] = "single_currency"
    currency_code: Optional[str] = None  # e.g. "USD"
    rate_type: Literal["average", "end_of_day"] = "average"


class SortSpec(BaseModel):
    field: str
    direction: Literal["asc", "desc"] = "desc"


class QuerySpec(BaseModel):
    id: Optional[str] = None
    snapshot_id: str
    metrics: list[str] = Field(..., min_length=1)
    metric_versions: dict[str, str] = Field(default_factory=dict)
    period: PeriodWindow
    comparison: ComparisonSpec = Field(default_factory=ComparisonSpec)
    group_by: list[str] = Field(default_factory=list)
    filters: list[FilterCondition] = Field(default_factory=list)
    currency_policy: CurrencyPolicy = Field(default_factory=CurrencyPolicy)
    sort: Optional[SortSpec] = None
    limit: int = Field(default=200, ge=1, le=10000)
    inventory_aggregation: Literal["period_end", "period_average"] = "period_end"
    include_other_bucket: bool = False
    top_n: Optional[int] = Field(default=None, ge=1, le=500)

    def normalized_dict(self) -> dict[str, Any]:
        d = self.model_dump(mode="json", exclude={"id"})
        d["metrics"] = list(d["metrics"])
        d["group_by"] = list(d["group_by"])
        d["filters"] = sorted(
            d["filters"], key=lambda x: (x["dimension"], x["op"], json.dumps(x["value"], sort_keys=True))
        )
        return d

    def compute_hash(self, execution_version: str = EXECUTION_VERSION) -> str:
        return canonical_hash({"query": self.normalized_dict(), "execution_version": execution_version})


class DrillNode(BaseModel):
    dimension: str
    value: str
    parent_total: Optional[str] = None
    denominator_scope: Literal["global", "parent"] = "parent"


class SelectionScope(BaseModel):
    dimension: str
    values: list[str]
    source_chart_id: Optional[str] = None


class AnalysisContext(BaseModel):
    project_id: str = "contoso_ops"
    thread_id: str
    branch_id: str = "main"
    parent_branch_id: Optional[str] = None
    context_revision: int = 1
    snapshot_id: str
    pack_id: str = "contoso"
    query: QuerySpec
    selection: Optional[SelectionScope] = None
    drill_path: list[DrillNode] = Field(default_factory=list)
    result_refs: list[str] = Field(default_factory=list)
    hypotheses: list[str] = Field(default_factory=list)
    updated_at: str = Field(default_factory=utc_now_iso)


# ---------------------------------------------------------------------------
# Validation, EvidenceRef, Claim, AnalysisResult
# ---------------------------------------------------------------------------


class ValidationItem(BaseModel):
    check_name: str
    category: Literal[
        "numeric",
        "reference_exists",
        "semantic_support",
        "data_integrity",
        "task_completeness",
        "delivery_quality",
        "security_guard",
    ]
    status: ValidationStatus = ValidationStatus.NOT_CHECKED
    blocking: bool = False
    message: str = ""
    details: dict[str, Any] = Field(default_factory=dict)


class ValidationReport(BaseModel):
    items: list[ValidationItem] = Field(default_factory=list)
    numeric: ValidationStatus = ValidationStatus.NOT_CHECKED
    reference_exists: ValidationStatus = ValidationStatus.NOT_CHECKED
    semantic_support: ValidationStatus = ValidationStatus.NOT_CHECKED
    data_integrity: ValidationStatus = ValidationStatus.NOT_CHECKED
    task_completeness: ValidationStatus = ValidationStatus.NOT_CHECKED
    delivery_quality: ValidationStatus = ValidationStatus.NOT_CHECKED
    blocking_failures: list[str] = Field(default_factory=list)
    content_hash: Optional[str] = None
    validated_at: str = Field(default_factory=utc_now_iso)

    @property
    def export_allowed(self) -> bool:
        if self.blocking_failures:
            return False
        if (
            self.numeric == ValidationStatus.FAIL
            or self.reference_exists == ValidationStatus.FAIL
            or self.data_integrity == ValidationStatus.FAIL
            or self.semantic_support == ValidationStatus.FAIL
            or self.delivery_quality == ValidationStatus.FAIL
        ):
            return False
        return True


class AnalysisResult(BaseModel):
    result_id: str
    status: Literal["ok", "blocked", "missing_inputs", "partial", "failed"] = "ok"
    snapshot_id: str
    dataset_mode: DatasetMode
    query_hash: str
    metric_versions: dict[str, str] = Field(default_factory=dict)
    compiled_sql: Optional[str] = None
    columns: list[str] = Field(default_factory=list)
    column_units: dict[str, str] = Field(default_factory=dict)
    row_count: int = 0
    truncated: bool = False
    rows_preview: list[dict[str, Any]] = Field(default_factory=list)
    totals: dict[str, Any] = Field(default_factory=dict)
    artifact_uri: Optional[str] = None
    exploratory: bool = False
    cache_hit: bool = False
    coverage_warnings: list[str] = Field(default_factory=list)
    missing_inputs: list[str] = Field(default_factory=list)
    blocked_reason: Optional[str] = None
    suggested_alternatives: list[str] = Field(default_factory=list)
    validation: ValidationReport = Field(default_factory=ValidationReport)
    execution_version: str = EXECUTION_VERSION
    duration_ms: float = 0.0
    created_at: str = Field(default_factory=utc_now_iso)


class EvidenceRef(BaseModel):
    evidence_id: str
    snapshot_id: str
    result_id: str
    row_key: dict[str, Any] = Field(default_factory=dict)
    column: str
    value: Optional[str] = None  # Decimal string for exact comparison
    unit: str = ""
    operation: Literal["cell", "difference", "ratio"] = "cell"
    operand_columns: list[str] = Field(default_factory=list)
    calculation_rule: str = ""
    filters: list[dict[str, Any]] = Field(default_factory=list)
    period: Optional[dict[str, Any]] = None
    comparison: Optional[dict[str, Any]] = None


class Claim(BaseModel):
    claim_id: str
    claim_type: ClaimType
    text: str
    numeric_value: Optional[str] = None
    unit: Optional[str] = None
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    support_status: ValidationStatus = ValidationStatus.NOT_CHECKED
    validation: dict[str, ValidationStatus] = Field(
        default_factory=lambda: {
            "numeric": ValidationStatus.NOT_CHECKED,
            "reference_exists": ValidationStatus.NOT_CHECKED,
            "semantic_support": ValidationStatus.NOT_CHECKED,
        }
    )
    author: Literal["agent", "user"] = "agent"
    needs_review: bool = False
    stale: bool = False


# ---------------------------------------------------------------------------
# ChartSpec & Dashboard
# ---------------------------------------------------------------------------


class ChartEncoding(BaseModel):
    x: Optional[str] = None
    y: Optional[str] = None
    y_secondary: Optional[str] = None
    series: Optional[str] = None
    color: Optional[str] = None
    size: Optional[str] = None


class ChartStyle(BaseModel):
    title: str
    subtitle: str = ""
    number_format: Literal["currency_0dp", "currency_2dp", "percent_1dp", "integer", "decimal_2dp"] = "currency_0dp"
    legend: bool = True
    colors: list[str] = Field(
        default_factory=lambda: ["#087e8b", "#162c40", "#e07a5f", "#3d5a80", "#81b29a", "#f2cc8f"]
    )
    show_data_labels: bool = False
    hidden_series: list[str] = Field(default_factory=list)  # visual only; NEVER alters data filter!


class ChartEditorPolicy(BaseModel):
    allowed_fields: list[str] = Field(
        default_factory=lambda: [
            "title",
            "type",
            "group_by",
            "metrics",
            "sort",
            "top_n",
            "colors",
            "number_format",
            "legend",
            "show_data_labels",
        ]
    )
    data_values_editable: bool = False


class ChartSpec(BaseModel):
    chart_id: str
    revision: int = 1
    type: ChartType = ChartType.BAR
    query: QuerySpec
    result_id: Optional[str] = None
    context_revision: int = 1
    encoding: ChartEncoding
    style: ChartStyle
    selection: Optional[SelectionScope] = None
    editor: ChartEditorPolicy = Field(default_factory=ChartEditorPolicy)
    status: Literal["ready", "stale", "waiting_for_data", "blocked"] = "waiting_for_data"
    annotations: list[dict[str, Any]] = Field(default_factory=list)


class DashboardCard(BaseModel):
    card_id: str
    tab: Literal["overview", "target", "product", "inventory", "customer", "scenario"] = "overview"
    col_span: int = Field(default=1, ge=1, le=2)
    chart: ChartSpec


class DashboardState(BaseModel):
    dashboard_id: str
    project_id: str = "contoso_ops"
    revision: int = 1
    snapshot_id: str
    context_revision: int = 1
    cards: list[DashboardCard] = Field(default_factory=list)
    updated_at: str = Field(default_factory=utc_now_iso)


# ---------------------------------------------------------------------------
# Diagnostics Contracts
# ---------------------------------------------------------------------------


class ContributionRow(BaseModel):
    dimension_value: str
    baseline: str
    current: str
    delta: str
    contribution_pct: Optional[str] = None  # None when |total_delta| near 0
    share_of_current: Optional[str] = None
    is_other: bool = False
    is_unknown: bool = False
    row_count: int = 0


class PriceVolumeCostItem(BaseModel):
    item_key: dict[str, Any]
    status: Literal["comparable", "entry", "exit", "zero_volume"]
    q0: str
    q1: str
    p0: Optional[str] = None
    p1: Optional[str] = None
    c0: Optional[str] = None
    c1: Optional[str] = None
    rev_delta: str
    gp_delta: Optional[str] = None
    volume_contribution: str
    price_contribution: str
    cost_contribution: Optional[str] = None
    entry_exit_contribution: str


class DiagnosticResult(BaseModel):
    diagnostic_id: str
    method: Literal[
        "dimension_variance",
        "symmetric_price_volume_cost",
        "shapley_volume_price_mix",
        "target_gap_waterfall",
        "inventory_risk_clues",
        "same_store_split",
    ]
    method_version: str = "1.0"
    status: Literal["ok", "partial", "blocked", "missing_inputs"] = "ok"
    snapshot_id: str
    source_result_ids: list[str] = Field(default_factory=list)
    scope_description: str = ""
    denominator_scope: Literal["global", "parent"] = "global"
    summary: dict[str, Any] = Field(default_factory=dict)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    residual: str = "0"
    residual_within_tolerance: bool = True
    causal_claim_allowed: bool = False
    warnings: list[str] = Field(default_factory=list)
    blocked_reason: Optional[str] = None
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Scenario Contracts
# ---------------------------------------------------------------------------


class ScenarioAssumption(BaseModel):
    variable: str
    value: Optional[Any] = None
    unit: str = ""
    source: Literal["user_input", "explicit_scenario_assumption", "baseline_frozen"] = "user_input"
    bounds: Optional[tuple[float, float]] = None
    note: str = ""


class ScenarioSpec(BaseModel):
    scenario_id: str
    name: str = "替代情景"
    baseline_result_id: str
    snapshot_id: str
    formula_version: str = "unit_economics_v1"
    baseline_units: Optional[str] = None
    baseline_revenue: Optional[str] = None
    baseline_cogs: Optional[str] = None
    baseline_gross_profit_target: Optional[str] = None
    fixed_cost: Optional[str] = None
    extra_campaign_cost: Optional[str] = None
    unit_cost_change_pct: float = Field(default=0.0, ge=-0.9, le=5.0)
    price_change_pct: float = Field(default=0.0, ge=-0.9, le=5.0)
    volume_change_pct: Optional[float] = Field(default=None, ge=-1.0, le=10.0)
    volume_response_mode: Literal["constant_volume", "explicit_volume_change", "constant_elasticity"] = (
        "constant_volume"
    )
    price_elasticity: Optional[float] = Field(default=None, ge=-10.0, le=0.0)
    elasticity_source: Optional[str] = None
    assumptions: list[ScenarioAssumption] = Field(default_factory=list)
    output_kind: Literal["conditional_scenario_not_forecast"] = "conditional_scenario_not_forecast"
    actuals_mutable: Literal[False] = False


class BreakevenResult(BaseModel):
    feasible: bool
    unit_contribution_margin: str
    fixed_cost: Optional[str] = None
    breakeven_units: Optional[str] = None
    breakeven_revenue: Optional[str] = None
    reason: str = ""


class ScenarioResult(BaseModel):
    scenario_id: str
    status: Literal["ok", "missing_inputs", "invalid_bounds"] = "ok"
    formula_version: str
    output_kind: Literal["conditional_scenario_not_forecast"] = "conditional_scenario_not_forecast"
    actuals_mutable: Literal[False] = False
    baseline_result_id: str
    snapshot_id: str
    baseline_metrics: dict[str, str] = Field(default_factory=dict)
    scenario_metrics: dict[str, str] = Field(default_factory=dict)
    deltas: dict[str, str] = Field(default_factory=dict)
    target_gap_impact: dict[str, Any] = Field(default_factory=dict)
    assumptions_used: list[ScenarioAssumption] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    missing_inputs: list[str] = Field(default_factory=list)
    breakeven: Optional[BreakevenResult] = None
    sensitivity_grid: list[dict[str, Any]] = Field(default_factory=list)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# AnalysisBundle & DeliveryManifest
# ---------------------------------------------------------------------------


class EditabilityDeclaration(BaseModel):
    chart_id: str
    chart_type: str
    pptx_mode: Literal["native_editable", "image_or_table_fallback"]
    note: str = ""


class AnalysisBundle(BaseModel):
    bundle_id: str
    title: str
    project_id: str = "contoso_ops"
    snapshot_id: str
    dataset_mode: DatasetMode
    dataset_disclaimer: str
    context: AnalysisContext
    kpis: list[dict[str, Any]] = Field(default_factory=list)
    results: list[AnalysisResult] = Field(default_factory=list)
    diagnostics: list[DiagnosticResult] = Field(default_factory=list)
    scenarios: list[ScenarioResult] = Field(default_factory=list)
    charts: list[ChartSpec] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    metric_definitions: list[dict[str, Any]] = Field(default_factory=list)
    llm_narrative_audit: Optional[dict[str, Any]] = None
    created_at: str = Field(default_factory=utc_now_iso)

    def compute_content_hash(self) -> str:
        return canonical_hash(self.model_dump(mode="json", exclude={"created_at", "llm_narrative_audit"}))


class DeliveryManifest(BaseModel):
    bundle_id: str
    export_id: str
    formats: list[str] = Field(default_factory=list)
    files: dict[str, str] = Field(default_factory=dict)
    snapshot_ids: list[str] = Field(default_factory=list)
    dataset_mode: DatasetMode
    metric_versions: dict[str, str] = Field(default_factory=dict)
    result_hashes: list[str] = Field(default_factory=list)
    content_hash: str
    exporter_version: str = "opsagent-exporter-0.1.0"
    validation: ValidationReport
    export_allowed: bool
    blocked_reason: Optional[str] = None
    editability: list[EditabilityDeclaration] = Field(default_factory=list)
    html_policy: dict[str, Any] = Field(
        default_factory=lambda: {
            "offline": True,
            "external_requests": False,
            "scope": "embedded_result_snapshot_only",
            "claims_on_filter_change": "invalidate_unless_precomputed_for_same_scope",
        }
    )
    created_at: str = Field(default_factory=utc_now_iso)


def export_json_schemas() -> dict[str, dict[str, Any]]:
    """Generate full JSON Schemas for all core contracts (per 02_技术架构与接口.md §4)."""
    models = {
        "DatasetSnapshot": DatasetSnapshot,
        "MetricSpec": MetricSpec,
        "RelationshipSpec": RelationshipSpec,
        "QuerySpec": QuerySpec,
        "AnalysisContext": AnalysisContext,
        "AnalysisResult": AnalysisResult,
        "EvidenceRef": EvidenceRef,
        "Claim": Claim,
        "ChartSpec": ChartSpec,
        "ScenarioSpec": ScenarioSpec,
        "ScenarioResult": ScenarioResult,
        "DiagnosticResult": DiagnosticResult,
        "AnalysisBundle": AnalysisBundle,
        "DeliveryManifest": DeliveryManifest,
    }
    return {name: cls.model_json_schema() for name, cls in models.items()}
