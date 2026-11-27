"""FastAPI application server (loopback-only by default, per 02_技术架构与接口.md §8 & §10).

Implements all designed routes:
- GET  /health
- GET  /snapshots
- GET  /catalog
- GET  /metrics
- POST /queries
- POST /queries/explore
- POST /diagnostics
- POST /scenarios
- POST /charts/propose
- POST /runs
- GET  /runs/{run_id}
- GET  /runs/{run_id}/events  (SSE stream carrying context_revision)
- POST /runs/{run_id}/cancel
- GET  /threads/{thread_id}/branches
- POST /threads/{thread_id}/branches
- GET  /dashboards/{dashboard_id}
- PATCH /dashboards/{dashboard_id} (optimistic revision lock)
- POST /exports
- GET  /exports/{export_id}/download/{fmt}
- GET  /artifacts/{artifact_id}
- POST /tools/{tool_name}
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import uuid
from datetime import date
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from opsagent.agent import build_default_context
from opsagent.artifacts import RevisionConflictError
from opsagent.contracts import (
    AnalysisBundle,
    AnalysisContext,
    AnalysisResult,
    ChartEncoding,
    ChartSpec,
    ChartStyle,
    ChartType,
    Claim,
    ClaimType,
    ComparisonKind,
    ComparisonSpec,
    CurrencyPolicy,
    DashboardCard,
    DashboardState,
    EvidenceRef,
    PeriodWindow,
    QuerySpec,
    ValidationStatus,
)
from opsagent.tools import OpsAgentRuntime

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


class RunRequest(BaseModel):
    question: str
    thread_id: Optional[str] = None
    branch_id: str = "main"
    context: Optional[dict[str, Any]] = None
    context_mode: str = "inherit_thread"  # "inherit_thread" | "reset_from_dashboard"
    async_mode: bool = False


class BranchRequest(BaseModel):
    source_branch_id: str = "main"
    new_branch_id: Optional[str] = None


class DashboardPatchRequest(BaseModel):
    expected_revision: int
    state: dict[str, Any]


class ExportRequest(BaseModel):
    bundle_id: Optional[str] = None
    bundle: Optional[dict[str, Any]] = None
    formats: list[str] = Field(default_factory=lambda: ["html", "pptx", "csv", "json", "md"])
    expected_content_hash: Optional[str] = None
    snapshot_id: Optional[str] = None
    title: Optional[str] = None
    run_id: Optional[str] = None
    charts: Optional[list[dict[str, Any]]] = None
    context: Optional[dict[str, Any]] = None
    claims_stale: bool = False
    include_bundle_claims: bool = True
    dashboard_id: Optional[str] = None
    dashboard_revision: Optional[int] = None


def create_app(runtime: Optional[OpsAgentRuntime] = None) -> FastAPI:
    rt = runtime or OpsAgentRuntime()

    app = FastAPI(
        title="经营诊断工作台 API (Operations Analyst Workbench)",
        version="0.1.0",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:5173",
            "http://localhost:5173",
            "http://127.0.0.1:8088",
            "http://localhost:8088",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.runtime = rt

    @app.get("/health")
    def health() -> dict[str, Any]:
        from opsagent import __version__

        snaps = rt.registry.list_snapshots()
        llm_ok = bool(rt.agent.llm.available)
        return {
            "status": "ok",
            "service": "opsagent",
            "version": __version__,
            "planner_mode": "llm_guided" if llm_ok else "deterministic_heuristic",
            "llm_available": llm_ok,
            "llm_model": rt.agent.llm.model if llm_ok else None,
            "snapshots": [s.id for s in snaps],
        }

    @app.get("/snapshots")
    def list_snapshots() -> dict[str, Any]:
        return {
            "snapshots": [
                {
                    "id": s.id,
                    "pack_id": s.pack_id,
                    "dataset_mode": s.dataset_mode.value,
                    "display_label": s.display_label,
                    "disclaimer": s.disclaimer,
                    "coverage": s.coverage.model_dump(mode="json"),
                    "row_counts": s.row_counts,
                }
                for s in rt.registry.list_snapshots()
            ]
        }

    @app.get("/catalog")
    def get_catalog(
        snapshot_id: Optional[str] = Query(default=None),
        entity_scope: Optional[str] = Query(default=None),
    ) -> dict[str, Any]:
        res = rt.tools.invoke("catalog.describe", {"snapshot_id": snapshot_id, "entity_scope": entity_scope})
        if not res["ok"]:
            raise HTTPException(status_code=400, detail=res)
        return res["data"]

    @app.get("/metrics")
    def get_metrics(
        snapshot_id: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
    ) -> dict[str, Any]:
        res = rt.tools.invoke("metrics.resolve", {"snapshot_id": snapshot_id, "question": q})
        if not res["ok"]:
            raise HTTPException(status_code=400, detail=res)
        return res["data"]

    @app.post("/queries")
    def post_query(payload: dict[str, Any]) -> JSONResponse:
        res = rt.tools.invoke("query.run", payload)
        if not res["ok"]:
            code = 422 if res.get("code") in ("MISSING_INPUTS", "QUERY_BLOCKED") else 400
            return JSONResponse(status_code=code, content=res)
        return JSONResponse(status_code=200, content=res["data"])

    @app.post("/queries/explore")
    def post_explore_sql(payload: dict[str, Any]) -> JSONResponse:
        res = rt.tools.invoke("query.explore", payload)
        if not res["ok"]:
            return JSONResponse(status_code=403, content=res)
        return JSONResponse(status_code=200, content=res["data"])

    @app.post("/diagnostics")
    def post_diagnostics(payload: dict[str, Any]) -> JSONResponse:
        res = rt.tools.invoke("diagnostics.run", payload)
        if not res["ok"]:
            return JSONResponse(status_code=422, content=res)
        return JSONResponse(status_code=200, content=res["data"])

    @app.post("/scenarios")
    def post_scenarios(payload: dict[str, Any]) -> JSONResponse:
        res = rt.tools.invoke("scenario.run", payload)
        if not res["ok"]:
            return JSONResponse(status_code=422, content=res)
        return JSONResponse(status_code=200, content=res["data"])

    @app.post("/charts/propose")
    def post_charts_propose(payload: dict[str, Any]) -> JSONResponse:
        res = rt.tools.invoke("charts.propose", payload)
        if not res["ok"]:
            return JSONResponse(status_code=422, content=res)
        return JSONResponse(status_code=200, content=res["data"])

    @app.post("/tools/{tool_name}")
    def post_tool(tool_name: str, payload: dict[str, Any]) -> JSONResponse:
        res = rt.tools.invoke(tool_name, payload)
        return JSONResponse(status_code=200 if res["ok"] else 422, content=res)

    # ── Diagnostic Runs & SSE Progress ────────────────────────────────────────

    @app.post("/runs")
    def post_run(req: RunRequest) -> dict[str, Any]:
        run_id = f"run_{uuid.uuid4().hex[:10]}"
        thread_id = req.thread_id or f"thr_{uuid.uuid4().hex[:8]}"
        ctx = AnalysisContext(**req.context) if req.context else None
        ctx_mode = "reset_from_dashboard" if req.context_mode == "reset_from_dashboard" else "inherit_thread"

        if req.async_mode:
            rt.store.create_run(
                run_id=run_id,
                thread_id=thread_id,
                branch_id=req.branch_id,
                context_revision=ctx.context_revision if ctx else 1,
                status="received",
                payload={"question": req.question, "context_mode": ctx_mode},
            )
            t = threading.Thread(
                target=rt.agent.run,
                kwargs={
                    "question": req.question,
                    "thread_id": thread_id,
                    "branch_id": req.branch_id,
                    "context": ctx,
                    "context_mode": ctx_mode,
                    "run_id": run_id,
                },
                daemon=True,
            )
            t.start()
            return {"run_id": run_id, "thread_id": thread_id, "branch_id": req.branch_id, "status": "received"}

        final = rt.agent.run(
            question=req.question,
            thread_id=thread_id,
            branch_id=req.branch_id,
            context=ctx,
            context_mode=ctx_mode,
            run_id=run_id,
        )
        return final

    @app.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = rt.store.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        return run

    @app.get("/runs/{run_id}/events")
    async def stream_run_events(run_id: str) -> StreamingResponse:
        async def event_gen():
            last_seq = 0
            terminal = {"completed", "partial", "blocked", "needs_input", "failed", "cancelled"}
            # Allow up to 10 minutes (2400 * 0.25s) for multi-step live LLM diagnostics, with 10s SSE heartbeats
            for tick in range(2400):
                events = rt.store.list_events(run_id, after_seq=last_seq)
                for ev in events:
                    last_seq = ev["seq"]
                    yield f"id: {ev['seq']}\nevent: {ev['event_type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                run = rt.store.get_run(run_id)
                if run and run["status"] in terminal:
                    # Flush any final events emitted right before status update
                    tail_events = rt.store.list_events(run_id, after_seq=last_seq)
                    for ev in tail_events:
                        last_seq = ev["seq"]
                        yield f"id: {ev['seq']}\nevent: {ev['event_type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    yield f"event: done\ndata: {json.dumps({'run_id': run_id, 'status': run['status'], 'context_revision': run['context_revision']}, ensure_ascii=False)}\n\n"
                    break
                if tick > 0 and tick % 40 == 0:
                    yield ": keep-alive\n\n"
                await asyncio.sleep(0.25)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/runs/{run_id}/cancel")
    def cancel_run(run_id: str) -> dict[str, Any]:
        found = rt.store.request_cancel(run_id)
        killed = rt.executor.cancel(run_id)
        if not found:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        rt.store.update_run(run_id, "cancelled")
        return {"run_id": run_id, "status": "cancelled", "worker_terminated": killed}

    # ── Threads & Branches ────────────────────────────────────────────────────

    @app.get("/threads/{thread_id}/branches")
    def get_branches(thread_id: str) -> dict[str, Any]:
        return {"thread_id": thread_id, "branches": rt.store.list_branches(thread_id)}

    @app.post("/threads/{thread_id}/branches")
    def create_branch(thread_id: str, req: BranchRequest) -> dict[str, Any]:
        try:
            ctx = rt.store.create_branch(thread_id, req.source_branch_id, req.new_branch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return ctx.model_dump(mode="json")

    # ── Dashboards (Optimistic Locking) ───────────────────────────────────────

    @app.get("/dashboards/{dashboard_id}")
    def get_dashboard(dashboard_id: str, snapshot_id: Optional[str] = Query(default=None)) -> dict[str, Any]:
        state = rt.store.get_dashboard(dashboard_id)
        if state is None:
            snap, pack = rt.registry.get_pack_for_snapshot(snapshot_id)
            cov = snap.coverage
            q_start = date.fromisoformat(cov.latest_complete_quarter_start)
            q_end = date.fromisoformat(cov.latest_complete_quarter_end_exclusive)
            trend_q = QuerySpec(
                snapshot_id=snap.id,
                metrics=["recognized_revenue", "gross_profit"],
                period=PeriodWindow(start=date(q_start.year, 1, 1), end_exclusive=q_end),
                group_by=["date.month"],
                currency_policy=CurrencyPolicy(mode="single_currency", currency_code=pack.default_currency),
            )
            cat_dim = "product.category" if "product.category" in pack.dimensions else next(iter(pack.dimensions.keys()))
            contrib_q = QuerySpec(
                snapshot_id=snap.id,
                metrics=["gross_profit"],
                period=PeriodWindow(start=q_start, end_exclusive=q_end),
                comparison=ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD),
                group_by=[cat_dim],
                currency_policy=CurrencyPolicy(mode="single_currency", currency_code=pack.default_currency),
            )
            state = DashboardState(
                dashboard_id=dashboard_id,
                snapshot_id=snap.id,
                revision=1,
                context_revision=1,
                cards=[
                    DashboardCard(
                        card_id="card_trend",
                        tab="overview",
                        col_span=1,
                        chart=ChartSpec(
                            chart_id="chart_trend",
                            type=ChartType.LINE,
                            query=trend_q,
                            encoding=ChartEncoding(x="date_month", y="recognized_revenue", y_secondary="gross_profit"),
                            style=ChartStyle(title="收入与毛利月度趋势"),
                        ),
                    ),
                    DashboardCard(
                        card_id="card_contrib",
                        tab="overview",
                        col_span=1,
                        chart=ChartSpec(
                            chart_id="chart_contrib",
                            type=ChartType.BAR,
                            query=contrib_q,
                            encoding=ChartEncoding(x=cat_dim.replace(".", "_"), y="delta_gross_profit"),
                            style=ChartStyle(title="毛利同比变动贡献（按品类）"),
                        ),
                    ),
                ],
            )
            state = rt.store.save_dashboard(state)
        return state.model_dump(mode="json")

    @app.patch("/dashboards/{dashboard_id}")
    def patch_dashboard(dashboard_id: str, req: DashboardPatchRequest) -> dict[str, Any]:
        new_state = DashboardState(**{**req.state, "dashboard_id": dashboard_id})
        try:
            saved = rt.store.save_dashboard(new_state, expected_revision=req.expected_revision)
        except RevisionConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return saved.model_dump(mode="json")

    # ── Exports & Artifacts ───────────────────────────────────────────────────

    @app.post("/exports")
    def post_export(req: ExportRequest) -> JSONResponse:
        # Hard gate: forbid exporting stale agent claims alongside a changed dashboard scope
        if req.claims_stale and req.include_bundle_claims:
            return JSONResponse(
                status_code=422,
                content={
                    "ok": False,
                    "code": "STALE_CLAIMS_EXPORT_BLOCKED",
                    "error": "看板筛选或指标已变化，历史诊断结论已过期；禁止将旧结论与新看板混合导出。请先重新运行诊断，或显式选择仅导出当前看板图表（include_bundle_claims=false）。",
                },
            )

        bundle_id = req.bundle_id
        if not bundle_id and req.run_id:
            run = rt.store.get_run(req.run_id)
            if run and run.get("result") and run["result"].get("bundle_id"):
                bundle_id = run["result"]["bundle_id"]

        # When live edited dashboard charts are submitted, assemble a fresh bundle bound to those EXACT ChartSpecs & results!
        if req.charts:
            snap, pack = rt.registry.get_pack_for_snapshot(req.snapshot_id)
            ctx = (
                AnalysisContext(**req.context)
                if req.context
                else build_default_context(thread_id="dashboard_export", snapshot=snap, pack=pack)
            )
            chart_objs: list[ChartSpec] = []
            results_by_id: dict[str, AnalysisResult] = {}
            ev_refs: list[EvidenceRef] = []
            claims: list[Claim] = []
            diags = []
            scns = []

            # Optionally merge non-stale claims & diagnostics from matching-revision bundle
            if bundle_id and req.include_bundle_claims and not req.claims_stale:
                art = rt.store.get_artifact(bundle_id)
                if art and "data" in art:
                    prev_bundle = AnalysisBundle(**(art["data"].get("bundle") or art["data"]))
                    if prev_bundle.context.context_revision == ctx.context_revision and prev_bundle.snapshot_id == snap.id:
                        for pr in prev_bundle.results:
                            results_by_id[pr.result_id] = pr
                        claims.extend(prev_bundle.claims)
                        ev_refs.extend(prev_bundle.evidence_refs)
                        diags.extend(prev_bundle.diagnostics)
                        scns.extend(prev_bundle.scenarios)

            for idx_c, raw_ch in enumerate(req.charts, start=1):
                ch = ChartSpec(**raw_ch)
                res_obj: Optional[AnalysisResult] = None
                if ch.result_id:
                    # Mandatory independent binding check: NEVER export a result whose QuerySpec mismatches chart.query!
                    ok_bind, bind_msg = rt.verifier.verify_chart_binding(ch, snap.id)
                    if not ok_bind:
                        return JSONResponse(
                            status_code=422,
                            content={
                                "ok": False,
                                "code": "CHART_RESULT_MISMATCH",
                                "error": bind_msg,
                            },
                        )
                    loaded = rt.store.load_result(ch.result_id)
                    res_obj = AnalysisResult(**loaded["result"])
                else:
                    res_obj = rt.query_service.run_query(ch.query)
                    if res_obj.status != "ok":
                        return JSONResponse(
                            status_code=422,
                            content={
                                "ok": False,
                                "code": "CHART_QUERY_BLOCKED",
                                "error": res_obj.blocked_reason or f"Chart '{ch.chart_id}' query failed.",
                            },
                        )
                    ch = ch.model_copy(update={"result_id": res_obj.result_id, "status": "ready"})
                if res_obj is not None and res_obj.status == "ok":
                    results_by_id[res_obj.result_id] = res_obj
                    # Attach a verified evidence ref for the primary metric total/top cell of each exported chart
                    if not claims and res_obj.rows_preview:
                        y_col = ch.encoding.y or (res_obj.columns[-1] if res_obj.columns else "")
                        if y_col and y_col in res_obj.totals and res_obj.totals[y_col] is not None:
                            ev = EvidenceRef(
                                evidence_id=f"EV_CHT_{idx_c:02d}_{res_obj.result_id[-4:]}",
                                snapshot_id=snap.id,
                                result_id=res_obj.result_id,
                                row_key={},
                                column=y_col,
                                value=str(res_obj.totals[y_col]),
                                unit=res_obj.column_units.get(y_col, "currency"),
                                operation="cell",
                                calculation_rule=f"chart({ch.chart_id} v{ch.revision}) total({y_col})",
                            )
                            ev_refs.append(ev)
                            claims.append(
                                Claim(
                                    claim_id=f"clm_cht_{idx_c:02d}_{uuid.uuid4().hex[:6]}",
                                    claim_type=ClaimType.OBSERVED_CHANGE,
                                    text=f"看板图表“{ch.style.title}”（v{ch.revision}）汇总 {y_col} 为 {res_obj.totals[y_col]} [{ev.evidence_id}]。",
                                    numeric_value=str(res_obj.totals[y_col]),
                                    unit=ev.unit,
                                    evidence_refs=[ev],
                                    support_status=ValidationStatus.PASS,
                                )
                            )
                chart_objs.append(ch)

            live_bundle_id = f"bnd_dash_{uuid.uuid4().hex[:10]}"
            live_bundle = AnalysisBundle(
                bundle_id=live_bundle_id,
                title=req.title or f"经营诊断看板导出（rev {ctx.context_revision}）",
                project_id=ctx.project_id,
                snapshot_id=snap.id,
                dataset_mode=snap.dataset_mode,
                dataset_disclaimer=snap.disclaimer,
                context=ctx,
                results=list(results_by_id.values()),
                diagnostics=diags,
                scenarios=scns,
                charts=chart_objs,
                claims=claims,
                evidence_refs=ev_refs,
                metric_definitions=[
                    pack.metrics[m].model_dump(mode="json")
                    for m in pack.metrics
                    if pack.metrics[m].status.value in ("published", "validated")
                ],
            )
            res = rt.tools.invoke(
                "delivery.export",
                {
                    "bundle": live_bundle.model_dump(mode="json"),
                    "formats": req.formats,
                    "expected_content_hash": req.expected_content_hash,
                },
            )
            if not res["ok"]:
                return JSONResponse(status_code=422, content=res)
            return JSONResponse(status_code=200, content=res["data"])

        if not bundle_id and not req.bundle:
            run_out = rt.agent.run(question="本季度收入增长，为什么毛利目标没完成？")
            bundle_id = run_out.get("bundle_id")

        res = rt.tools.invoke(
            "delivery.export",
            {
                "bundle_id": bundle_id,
                "bundle": req.bundle,
                "formats": req.formats,
                "expected_content_hash": req.expected_content_hash,
            },
        )
        if not res["ok"]:
            return JSONResponse(status_code=422, content=res)
        return JSONResponse(status_code=200, content=res["data"])

    @app.get("/exports/{export_id}/download/{fmt}")
    def download_export(export_id: str, fmt: str) -> FileResponse:
        art = rt.store.get_artifact(export_id)
        if not art or "data" not in art:
            raise HTTPException(status_code=404, detail=f"Export not found: {export_id}")
        files = art["data"].get("files") or {}
        fpath = files.get(fmt.lower())
        if not fpath or not Path(fpath).is_file():
            raise HTTPException(status_code=404, detail=f"Format '{fmt}' not found in export '{export_id}'")
        return FileResponse(fpath, filename=Path(fpath).name)

    @app.get("/artifacts/{artifact_id}")
    def get_artifact(
        artifact_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=2000),
    ) -> dict[str, Any]:
        res = rt.tools.invoke("artifacts.get", {"artifact_id": artifact_id, "offset": offset, "limit": limit})
        if not res["ok"]:
            raise HTTPException(status_code=404, detail=res)
        return res["data"]

    # Serve built React frontend if present
    dist_dir = rt.app_root / "frontend" / "dist"
    if dist_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(dist_dir), html=True), name="frontend")

    return app


def _load_llm_config_env(config_path: str) -> None:
    """Safely load UTF-8 key:value LLM config file into env vars without echoing secrets."""
    import os
    import re

    p = Path(config_path)
    if not p.is_file():
        raise FileNotFoundError(f"LLM config file not found: {config_path}")
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = re.split(r"[：:]", s, maxsplit=1)
        if len(parts) != 2:
            continue
        k, v = parts[0].strip().lower(), parts[1].strip()
        if "url" in k:
            os.environ["OPSAGENT_LLM_BASE_URL"] = re.sub(r"\s+", "", v)
        elif "key" in k:
            os.environ["OPSAGENT_LLM_API_KEY"] = v
        elif "model" in k:
            os.environ["OPSAGENT_LLM_MODEL"] = v


def main() -> None:
    import argparse
    import uvicorn
    from opsagent.env_bootstrap import ensure_demo_snapshots, load_dotenv_if_present

    parser = argparse.ArgumentParser(description="Start Operations Analyst Workbench HTTP server.")
    parser.add_argument("--llm-config", type=str, default=None, help="Path to UTF-8 key:value LLM config file.")
    parser.add_argument("--port", type=int, default=8088)
    args = parser.parse_args()
    load_dotenv_if_present()
    if args.llm_config:
        _load_llm_config_env(args.llm_config)
    ensure_demo_snapshots()

    app = create_app()
    rt: OpsAgentRuntime = app.state.runtime
    mode = f"llm_guided ({rt.agent.llm.model})" if rt.agent.llm.available else "deterministic_heuristic (offline)"
    print(f"[opsagent] starting on http://127.0.0.1:{args.port} | planner_mode={mode}", flush=True)
    # Strictly loopback only (127.0.0.1)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
