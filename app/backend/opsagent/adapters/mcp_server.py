"""Official MCP SDK 2.0 stdio server exposing the exact unified ToolService + read-only resources.

Per `02_技术架构与接口.md` §8:
- External host agents call the 9 deterministic analysis tools directly without being
  forced to spawn an inner diagnostic agent.
- Read-only resources expose catalog schema, metrics dictionary, and persisted artifacts.
- Scope and snapshot access checks remain enforced inside ToolService (not transport-assumed).

Usage:
    python -m opsagent.adapters.mcp_server
"""
from __future__ import annotations

import json
from typing import Any, Optional

from mcp.server import MCPServer

from opsagent.tools import OpsAgentRuntime


def create_mcp_server(runtime: Optional[OpsAgentRuntime] = None) -> MCPServer:
    rt = runtime or OpsAgentRuntime()
    server = MCPServer(
        name="opsagent",
        title="Operations Analyst Workbench MCP Server",
        description="Reproducible BI query, diagnostic decomposition, scenario modeling, and evidence verification tools.",
        version="0.1.0",
    )

    @server.tool(name="catalog_describe", description="Inspect dataset snapshot schema, coverage, relationships, and capabilities.")
    def catalog_describe(snapshot_id: Optional[str] = None, entity_scope: Optional[str] = None) -> str:
        res = rt.tools.invoke("catalog.describe", {"snapshot_id": snapshot_id, "entity_scope": entity_scope})
        return json.dumps(res, ensure_ascii=False, default=str)

    @server.tool(name="metrics_resolve", description="Resolve registered MetricSpecs, versions, definitions, readiness, and ambiguities.")
    def metrics_resolve(question: Optional[str] = None, metric_ids: Optional[list[str]] = None, snapshot_id: Optional[str] = None) -> str:
        res = rt.tools.invoke("metrics.resolve", {"question": question, "metric_ids": metric_ids, "snapshot_id": snapshot_id})
        return json.dumps(res, ensure_ascii=False, default=str)

    @server.tool(name="query_run", description="Compile and execute a constrained QuerySpec on immutable read-only DuckDB snapshots.")
    def query_run(query: dict[str, Any], bypass_cache: bool = False) -> str:
        res = rt.tools.invoke("query.run", {"query": query, "bypass_cache": bypass_cache})
        return json.dumps(res, ensure_ascii=False, default=str)

    @server.tool(name="query_explore", description="Run strictly guarded exploratory SQL (marked exploratory; blocked unless isolation enabled).")
    def query_explore(sql: str, snapshot_id: Optional[str] = None) -> str:
        res = rt.tools.invoke("query.explore", {"sql": sql, "snapshot_id": snapshot_id})
        return json.dumps(res, ensure_ascii=False, default=str)

    @server.tool(name="diagnostics_run", description="Run deterministic diagnostic method: dimension_variance, symmetric_price_volume_cost, shapley_volume_price_mix, target_gap_waterfall, or inventory_risk_clues.")
    def diagnostics_run(method: str, params: Optional[dict[str, Any]] = None) -> str:
        payload = {"method": method, **(params or {})}
        res = rt.tools.invoke("diagnostics.run", payload)
        return json.dumps(res, ensure_ascii=False, default=str)

    @server.tool(name="scenario_run", description="Run conditional unit-economics scenario, sensitivity grid, and break-even calculation with explicit assumptions.")
    def scenario_run(spec: dict[str, Any]) -> str:
        res = rt.tools.invoke("scenario.run", spec)
        return json.dumps(res, ensure_ascii=False, default=str)

    @server.tool(name="charts_propose", description="Propose or edit a structured ChartSpec; separates style-only edits from analytical re-queries.")
    def charts_propose(chart: dict[str, Any], patch: dict[str, Any]) -> str:
        res = rt.tools.invoke("charts.propose", {"chart": chart, "patch": patch})
        return json.dumps(res, ensure_ascii=False, default=str)

    @server.tool(name="artifacts_get", description="Retrieve paginated result rows, bundles, or delivery manifests by artifact_id.")
    def artifacts_get(artifact_id: str, offset: int = 0, limit: int = 200) -> str:
        res = rt.tools.invoke("artifacts.get", {"artifact_id": artifact_id, "offset": offset, "limit": limit})
        return json.dumps(res, ensure_ascii=False, default=str)

    @server.tool(name="delivery_export", description="Validate content_hash and export an AnalysisBundle to offline HTML, native PPTX, CSV, JSON, and Markdown.")
    def delivery_export(bundle_id: str, formats: Optional[list[str]] = None, expected_content_hash: Optional[str] = None) -> str:
        res = rt.tools.invoke(
            "delivery.export",
            {"bundle_id": bundle_id, "formats": formats or ["html", "pptx", "json"], "expected_content_hash": expected_content_hash},
        )
        return json.dumps(res, ensure_ascii=False, default=str)

    # Read-only MCP Resources
    @server.resource("opsagent://catalog/default", name="default_catalog", description="Default snapshot schema, coverage, and capabilities.")
    def res_default_catalog() -> str:
        return json.dumps(rt.registry.describe_catalog(), ensure_ascii=False, default=str)

    @server.resource("opsagent://metrics/default", name="default_metrics", description="Registered MetricSpecs for default snapshot.")
    def res_default_metrics() -> str:
        return json.dumps(rt.registry.resolve_metrics(), ensure_ascii=False, default=str)

    @server.resource("opsagent://artifacts/{artifact_id}", name="artifact_by_id", description="Read persisted artifact metadata & preview rows.")
    def res_artifact(artifact_id: str) -> str:
        art = rt.store.get_artifact(artifact_id)
        return json.dumps(art or {"error": "not_found"}, ensure_ascii=False, default=str)

    return server


def main() -> None:
    from opsagent.env_bootstrap import ensure_demo_snapshots, load_dotenv_if_present

    load_dotenv_if_present()
    ensure_demo_snapshots(quiet=True)
    server = create_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
