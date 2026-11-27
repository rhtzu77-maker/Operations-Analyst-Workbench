"""Unified Tool Service (rewritten from R03 sdk/domain_tools.py).

Single service shared identically by:
- Built-in FastAPI HTTP server & BI workbench
- Built-in LangGraph diagnostic agent
- JSON CLI (`opsagent.adapters.cli`)
- Official MCP server (`opsagent.adapters.mcp_server`)

Same QuerySpec returns identical values and query hashes across all 3 entry points (T32).
Zero silent fixtures: missing inputs always return explicit `missing_inputs` / error codes.
"""
from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path
from typing import Any, Callable, Optional

from opsagent.agent import DiagnosticAgent, LLMPlannerClient, build_default_context
from opsagent.artifacts import ArtifactStore, VersionedCache
from opsagent.catalog import CatalogRegistry
from opsagent.contracts import (
    AnalysisBundle,
    AnalysisContext,
    AnalysisResult,
    ChartSpec,
    ComparisonKind,
    ComparisonSpec,
    CurrencyPolicy,
    PeriodWindow,
    QuerySpec,
    ScenarioSpec,
    canonical_hash,
)
from opsagent.delivery import DeliveryService
from opsagent.diagnostics import (
    compute_dimension_variance,
    compute_inventory_risk_clues,
    compute_shapley_volume_price_mix,
    compute_symmetric_price_volume_cost,
    compute_target_gap_waterfall,
)
from opsagent.evidence import EvidenceVerifier
from opsagent.query import IsolatedQueryExecutor, QueryService, compute_comparison_window
from opsagent.scenarios import ScenarioEngine


class ToolError(Exception):
    def __init__(self, code: str, message: str, details: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "code": self.code,
            "error": self.message,
            "details": self.details,
        }


class OpsAgentRuntime:
    """Dependency container wiring all core services for one local app root."""

    def __init__(
        self,
        app_root: Optional[Path] = None,
        *,
        artifacts_root: Optional[Path] = None,
        exploratory_sql_enabled: Optional[bool] = None,
        llm_client: Optional[LLMPlannerClient] = None,
    ):
        self.app_root = Path(app_root or Path(__file__).resolve().parents[3]).resolve()
        self.registry = CatalogRegistry(self.app_root)
        self.store = ArtifactStore(artifacts_root or (self.app_root / "artifacts"))
        self.cache = VersionedCache(self.store.cache_dir)
        self.executor = IsolatedQueryExecutor()
        self.query_service = QueryService(
            registry=self.registry,
            executor=self.executor,
            store=self.store,
            cache=self.cache,
            exploratory_sql_enabled=exploratory_sql_enabled,
        )
        self.scenario_engine = ScenarioEngine()
        self.verifier = EvidenceVerifier(self.store)
        self.delivery = DeliveryService(self.app_root, self.store, self.verifier)
        self.agent = DiagnosticAgent(
            registry=self.registry,
            query_service=self.query_service,
            scenario_engine=self.scenario_engine,
            verifier=self.verifier,
            store=self.store,
            llm_client=llm_client,
        )
        self.tools = ToolService(self)


class ToolService:
    """Unified registry exposing the exact 9 analysis tools from `02_技术架构与接口.md` §8."""

    TOOL_DESCRIPTIONS: list[dict[str, str]] = [
        {"name": "catalog.describe", "description": "Inspect snapshot schema, table audits, relationships, hierarchies, coverage, and capabilities."},
        {"name": "metrics.resolve", "description": "Resolve registered MetricSpec candidates, versions, definitions, readiness, and ambiguities."},
        {"name": "query.run", "description": "Compile and execute a constrained QuerySpec on immutable read-only DuckDB snapshots."},
        {"name": "query.explore", "description": "Run strictly guarded exploratory SQL (disabled by default unless isolation flag enabled; marked exploratory)."},
        {"name": "diagnostics.run", "description": "Run deterministic diagnostic methods (dimension_variance, symmetric_price_volume_cost, shapley_volume_price_mix, target_gap_waterfall, inventory_risk_clues)."},
        {"name": "scenario.run", "description": "Run conditional unit-economics scenario, sensitivity grid, and break-even analysis with explicit assumptions."},
        {"name": "charts.propose", "description": "Propose or edit a ChartSpec; separates style-only edits (reuses result_id) from analytical edits (re-queries and marks old explanations stale)."},
        {"name": "artifacts.get", "description": "Retrieve paginated query results, bundles, evidence, or delivery manifests by artifact_id."},
        {"name": "delivery.export", "description": "Validate content_hash and export an AnalysisBundle to offline HTML, native PPTX, CSV, JSON, and Markdown."},
    ]

    def __init__(self, runtime: OpsAgentRuntime):
        self.rt = runtime
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "catalog.describe": self._catalog_describe,
            "metrics.resolve": self._metrics_resolve,
            "query.run": self._query_run,
            "query.explore": self._query_explore,
            "diagnostics.run": self._diagnostics_run,
            "scenario.run": self._scenario_run,
            "charts.propose": self._charts_propose,
            "artifacts.get": self._artifacts_get,
            "delivery.export": self._delivery_export,
        }

    def list_tools(self) -> list[dict[str, str]]:
        return list(self.TOOL_DESCRIPTIONS)

    def invoke(self, tool_name: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        handler = self._handlers.get(tool_name)
        if handler is None:
            return ToolError(
                "UNKNOWN_TOOL",
                f"Unknown tool: {tool_name}",
                {"available": [t["name"] for t in self.TOOL_DESCRIPTIONS]},
            ).to_dict()
        try:
            data = handler(dict(payload or {}))
        except ToolError as exc:
            return exc.to_dict()
        except Exception as exc:
            return ToolError("EXECUTION_ERROR", f"{type(exc).__name__}: {exc}").to_dict()
        return {"ok": True, "tool": tool_name, "data": data}

    # ── Tool Implementations ──────────────────────────────────────────────────

    def _catalog_describe(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.rt.registry.describe_catalog(
            snapshot_id=payload.get("snapshot_id"),
            entity_scope=payload.get("entity_scope"),
        )

    def _metrics_resolve(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.rt.registry.resolve_metrics(
            query_text=payload.get("question") or payload.get("query"),
            metric_ids=payload.get("metric_ids"),
            snapshot_id=payload.get("snapshot_id"),
        )

    def _query_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_spec = payload.get("query") if "query" in payload and isinstance(payload["query"], dict) else payload
        if not raw_spec.get("snapshot_id"):
            raw_spec = {**raw_spec, "snapshot_id": self.rt.registry.get_snapshot().id}
        spec = QuerySpec(**raw_spec)
        res = self.rt.query_service.run_query(
            spec,
            bypass_cache=bool(payload.get("bypass_cache", False)),
        )
        out = res.model_dump(mode="json")
        if res.status != "ok":
            raise ToolError(
                "MISSING_INPUTS" if res.status == "missing_inputs" else "QUERY_BLOCKED",
                res.blocked_reason or "Query did not succeed.",
                {
                    "status": res.status,
                    "missing_inputs": res.missing_inputs,
                    "suggested_alternatives": res.suggested_alternatives,
                    "result": out,
                },
            )
        return out

    def _query_explore(self, payload: dict[str, Any]) -> dict[str, Any]:
        sql = str(payload.get("sql") or "").strip()
        if not sql:
            raise ToolError("INVALID_ARGS", "sql is required")
        snap_id = payload.get("snapshot_id") or self.rt.registry.get_snapshot().id
        res = self.rt.query_service.run_exploratory_sql(snapshot_id=snap_id, sql=sql)
        out = res.model_dump(mode="json")
        if res.status != "ok":
            raise ToolError("EXPLORATORY_BLOCKED", res.blocked_reason or "Exploratory SQL blocked", {"result": out})
        return out

    def _diagnostics_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        method = str(payload.get("method") or "").strip()
        if not method:
            raise ToolError("INVALID_ARGS", "method is required")
        snap_id = payload.get("snapshot_id") or self.rt.registry.get_snapshot().id
        snap, pack = self.rt.registry.get_pack_for_snapshot(snap_id)

        if method == "dimension_variance":
            res_id = payload.get("result_id")
            dim = payload.get("dimension") or "product.category"
            metric_id = payload.get("metric_id") or "gross_profit"
            source_truncated = False
            if res_id:
                loaded = self.rt.store.load_result(res_id)
                if not loaded:
                    raise ToolError("NOT_FOUND", f"Result not found: {res_id}")
                rows = loaded["rows"]
                source_truncated = bool((loaded.get("result") or {}).get("truncated", False))
            else:
                q_dict = payload.get("query")
                if not q_dict:
                    cov = snap.coverage
                    q = QuerySpec(
                        snapshot_id=snap.id,
                        metrics=[metric_id],
                        period=PeriodWindow(
                            start=date.fromisoformat(cov.latest_complete_quarter_start),
                            end_exclusive=date.fromisoformat(cov.latest_complete_quarter_end_exclusive),
                        ),
                        comparison=ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD),
                        group_by=[dim],
                        filters=payload.get("filters", []),
                        currency_policy=CurrencyPolicy(mode="single_currency", currency_code=pack.default_currency),
                        limit=10_000,
                    )
                else:
                    q = QuerySpec(**q_dict)
                r = self.rt.query_service.run_query(q)
                if r.status != "ok":
                    raise ToolError("QUERY_BLOCKED", r.blocked_reason or "Underlying query failed")
                res_id = r.result_id
                rows, source_truncated = self.rt.query_service.load_full_rows(r)
            diag = compute_dimension_variance(
                snapshot_id=snap.id,
                dimension=dim,
                metric_id=metric_id,
                rows=rows,
                source_result_id=res_id,
                top_n=int(payload.get("top_n", 8)),
                scope_description=str(payload.get("scope_description", "全部有效业务")),
                denominator_scope=payload.get("denominator_scope", "global"),
                source_truncated=source_truncated,
            )
            return diag.model_dump(mode="json")

        if method in ("symmetric_price_volume_cost", "shapley_volume_price_mix"):
            base_id = payload.get("baseline_result_id")
            cur_id = payload.get("current_result_id")
            key_fields = payload.get("key_fields") or ["product"]
            source_truncated = False
            if base_id and cur_id:
                b_loaded = self.rt.store.load_result(base_id)
                c_loaded = self.rt.store.load_result(cur_id)
                if not b_loaded or not c_loaded:
                    raise ToolError("NOT_FOUND", "baseline_result_id or current_result_id not found")
                b_rows, c_rows = b_loaded["rows"], c_loaded["rows"]
                source_truncated = bool((b_loaded.get("result") or {}).get("truncated", False)) or bool(
                    (c_loaded.get("result") or {}).get("truncated", False)
                )
                src_ids = [base_id, cur_id]
            else:
                cov = snap.coverage
                p_cur = PeriodWindow(
                    start=date.fromisoformat(payload.get("start", cov.latest_complete_quarter_start)),
                    end_exclusive=date.fromisoformat(payload.get("end_exclusive", cov.latest_complete_quarter_end_exclusive)),
                )
                p_base = compute_comparison_window(p_cur, ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD)
                assert p_base is not None
                dim_key = key_fields[0]
                row_lim = int(payload.get("limit", 10_000))
                q_c = QuerySpec(
                    snapshot_id=snap.id,
                    metrics=["sales_units", "recognized_revenue", "recognized_cogs"],
                    period=p_cur,
                    group_by=[dim_key],
                    filters=payload.get("filters", []),
                    currency_policy=CurrencyPolicy(mode="single_currency", currency_code=pack.default_currency),
                    limit=row_lim,
                )
                q_b = q_c.model_copy(update={"period": p_base})
                rc = self.rt.query_service.run_query(q_c)
                rb = self.rt.query_service.run_query(q_b)
                if rc.status != "ok" or rb.status != "ok":
                    raise ToolError("QUERY_BLOCKED", rc.blocked_reason or rb.blocked_reason or "PVC query failed")
                b_rows, trunc_b = self.rt.query_service.load_full_rows(rb)
                c_rows, trunc_c = self.rt.query_service.load_full_rows(rc)
                source_truncated = trunc_b or trunc_c
                src_ids = [rb.result_id, rc.result_id]
                key_fields = [dim_key.replace(".", "_")]

            if method == "symmetric_price_volume_cost":
                diag = compute_symmetric_price_volume_cost(
                    snapshot_id=snap.id,
                    baseline_items=b_rows,
                    current_items=c_rows,
                    key_fields=key_fields,
                    source_result_ids=src_ids,
                    discount_included_in_revenue=bool(payload.get("discount_included_in_revenue", True)),
                    scope_description=str(payload.get("scope_description", "可比单品集合")),
                    source_truncated=source_truncated,
                )
            else:
                diag = compute_shapley_volume_price_mix(
                    snapshot_id=snap.id,
                    baseline_items=b_rows,
                    current_items=c_rows,
                    key_fields=key_fields,
                    source_result_ids=src_ids,
                    scope_description=str(payload.get("scope_description", "可比单品结构分析")),
                    source_truncated=source_truncated,
                )
            return diag.model_dump(mode="json")

        if method == "target_gap_waterfall":
            dim = payload.get("dimension") or "geography.continent"
            cov = snap.coverage
            q = QuerySpec(
                snapshot_id=snap.id,
                metrics=["gross_profit", "gross_profit_target", "gross_profit_target_gap", "gross_profit_target_attainment"],
                period=PeriodWindow(
                    start=date.fromisoformat(payload.get("start", cov.latest_complete_quarter_start)),
                    end_exclusive=date.fromisoformat(payload.get("end_exclusive", cov.latest_complete_quarter_end_exclusive)),
                ),
                group_by=[dim],
                filters=payload.get("filters", []),
                currency_policy=CurrencyPolicy(mode="single_currency", currency_code=pack.default_currency),
                limit=10_000,
            )
            r = self.rt.query_service.run_query(q)
            if r.status != "ok":
                raise ToolError("QUERY_BLOCKED", r.blocked_reason or "Target query blocked")
            full_rows, trunc = self.rt.query_service.load_full_rows(r)
            diag = compute_target_gap_waterfall(
                snapshot_id=snap.id,
                dimension=dim,
                rows=full_rows,
                source_result_id=r.result_id,
                scope_description=str(payload.get("scope_description", "全部有效业务")),
                source_truncated=trunc,
            )
            return diag.model_dump(mode="json")

        if method == "inventory_risk_clues":
            cov = snap.coverage
            q = QuerySpec(
                snapshot_id=snap.id,
                metrics=["inventory_on_hand", "inventory_value", "inventory_safety_gap"],
                period=PeriodWindow(
                    start=date.fromisoformat(payload.get("start", cov.latest_complete_quarter_start)),
                    end_exclusive=date.fromisoformat(payload.get("end_exclusive", cov.latest_complete_quarter_end_exclusive)),
                ),
                group_by=[payload.get("dimension", "product.category")],
                filters=payload.get("filters", []),
                currency_policy=CurrencyPolicy(mode="single_currency", currency_code=pack.default_currency),
                limit=10_000,
            )
            r = self.rt.query_service.run_query(q)
            if r.status != "ok":
                raise ToolError("QUERY_BLOCKED", r.blocked_reason or "Inventory query blocked")
            full_rows, _ = self.rt.query_service.load_full_rows(r)
            diag = compute_inventory_risk_clues(
                snapshot_id=snap.id,
                rows=full_rows,
                source_result_id=r.result_id,
            )
            return diag.model_dump(mode="json")

        raise ToolError("INVALID_ARGS", f"Unsupported diagnostic method: {method}")

    def _scenario_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        p = dict(payload)
        p.setdefault("scenario_id", f"scn_{uuid.uuid4().hex[:8]}")
        p.setdefault("snapshot_id", self.rt.registry.get_snapshot().id)
        # If baseline_result_id provided without explicit baseline numbers, hydrate from frozen AnalysisResult
        if p.get("baseline_result_id") and not p.get("baseline_revenue"):
            loaded = self.rt.store.load_result(p["baseline_result_id"])
            if loaded:
                row0 = (loaded.get("rows") or [{}])[0]
                totals = (loaded.get("result") or {}).get("totals") or {}
                p.setdefault("baseline_units", str(totals.get("sales_units") or row0.get("sales_units") or ""))
                p.setdefault("baseline_revenue", str(totals.get("recognized_revenue") or row0.get("recognized_revenue") or ""))
                p.setdefault("baseline_cogs", str(totals.get("recognized_cogs") or row0.get("recognized_cogs") or ""))
        p.setdefault("baseline_result_id", "manual_baseline")
        spec = ScenarioSpec(**p)
        res = self.rt.scenario_engine.run(spec)
        if res.status == "missing_inputs":
            raise ToolError(
                "MISSING_INPUTS",
                f"Scenario missing required inputs: {', '.join(res.missing_inputs)}",
                {"scenario": res.model_dump(mode="json")},
            )
        return res.model_dump(mode="json")

    def _charts_propose(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Edit or propose ChartSpec: style edits reuse result_id; analytical edits re-query & invalidate claims (T23)."""
        base_raw = payload.get("chart")
        patch = payload.get("patch") or {}
        if not base_raw:
            raise ToolError("INVALID_ARGS", "chart object is required")
        chart = ChartSpec(**base_raw)
        if "data_values" in patch or "rows" in patch:
            raise ToolError("FORBIDDEN_EDIT", "Chart editor does not allow overwriting computed data values directly.")

        analytical_keys = {"metrics", "group_by", "filters", "period", "comparison", "sort", "top_n", "currency_policy"}
        is_analytical = any(k in patch for k in analytical_keys)

        new_style = chart.style.model_copy(deep=True)
        for sk in ("title", "subtitle", "colors", "number_format", "legend", "show_data_labels", "hidden_series"):
            if sk in patch:
                setattr(new_style, sk, patch[sk])

        new_type = patch.get("type", chart.type)
        new_query = chart.query.model_copy(deep=True)
        new_encoding = chart.encoding.model_copy(deep=True)

        re_queried = False
        explanations_invalidated = False
        new_result_id = chart.result_id
        new_result_payload: Optional[dict[str, Any]] = None

        if is_analytical:
            if "metrics" in patch:
                new_query.metrics = patch["metrics"]
                new_encoding.y = patch["metrics"][0]
            if "group_by" in patch:
                new_query.group_by = patch["group_by"]
                if patch["group_by"]:
                    new_encoding.x = patch["group_by"][0].replace(".", "_")
            if "filters" in patch:
                new_query.filters = patch["filters"]
            if "period" in patch:
                new_query.period = PeriodWindow(**patch["period"])
            if "comparison" in patch:
                new_query.comparison = ComparisonSpec(**patch["comparison"])
            if "top_n" in patch:
                new_query.top_n = patch["top_n"]
                new_query.include_other_bucket = True

            res = self.rt.query_service.run_query(new_query)
            if res.status != "ok":
                raise ToolError("QUERY_BLOCKED", res.blocked_reason or "Updated chart query blocked")
            new_result_id = res.result_id
            new_result_payload = res.model_dump(mode="json")
            re_queried = True
            explanations_invalidated = True

        updated_chart = chart.model_copy(
            deep=True,
            update={
                "revision": chart.revision + 1,
                "type": new_type,
                "query": new_query,
                "result_id": new_result_id,
                "encoding": new_encoding,
                "style": new_style,
                "context_revision": chart.context_revision + (1 if is_analytical else 0),
                "status": "ready" if new_result_id else "waiting_for_data",
            },
        )
        return {
            "chart": updated_chart.model_dump(mode="json"),
            "edit_kind": "analytical" if is_analytical else "style_only",
            "re_queried": re_queried,
            "explanations_invalidated": explanations_invalidated,
            "result": new_result_payload,
        }

    def _artifacts_get(self, payload: dict[str, Any]) -> dict[str, Any]:
        aid = str(payload.get("artifact_id") or "").strip()
        if not aid:
            raise ToolError("INVALID_ARGS", "artifact_id is required")
        art = self.rt.store.get_artifact(
            aid,
            offset=int(payload.get("offset", 0)),
            limit=int(payload.get("limit", 200)),
        )
        if not art:
            raise ToolError("NOT_FOUND", f"Artifact not found: {aid}")
        return art

    def _delivery_export(self, payload: dict[str, Any]) -> dict[str, Any]:
        bundle_id = payload.get("bundle_id")
        formats = payload.get("formats") or ["html", "pptx", "json", "csv", "md"]
        expected_hash = payload.get("expected_content_hash")

        if bundle_id:
            art = self.rt.store.get_artifact(bundle_id)
            if not art or "data" not in art:
                raise ToolError("NOT_FOUND", f"AnalysisBundle not found: {bundle_id}")
            bundle_raw = art["data"].get("bundle") or art["data"]
            bundle = AnalysisBundle(**bundle_raw)
        elif payload.get("bundle"):
            bundle = AnalysisBundle(**payload["bundle"])
        else:
            raise ToolError("INVALID_ARGS", "bundle_id or bundle object is required")

        manifest = self.rt.delivery.export_bundle(
            bundle,
            formats=formats,
            expected_content_hash=expected_hash,
        )
        if not manifest.export_allowed:
            raise ToolError(
                "EXPORT_BLOCKED",
                manifest.blocked_reason or "Verification gate blocked export.",
                {"manifest": manifest.model_dump(mode="json")},
            )
        return manifest.model_dump(mode="json")
