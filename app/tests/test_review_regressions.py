"""Deep regression & end-to-end verification tests addressing all architectural review findings:

R1. Multi-turn HTTP follow-up context continuity ("只看线上" -> "按子类") + dashboard reset semantics
R2. Full-row (>200 SKUs) diagnostic execution (never truncated to rows_preview) + truncation partial-status flag
R3. Strict independent EvidenceVerifier recomputation (no calculation_rule string bypass, no <10 small-number bypass)
R4. Dashboard edit persistence -> export consistency + stale-claim export hard gate (HTTP 422)
R5. Dynamic `_node_decide_next` branching + real pluggable `LLMPlannerClient` + LLM hallucination rejection
R6. Real mid-execution DuckDB subprocess cancellation + idempotency replay check
R7. Real MCP 2.0 stdio client-server end-to-end connection (`stdio_client` + `ClientSession`)
R8. Real PPTX chart XML (`ppt/charts/chart*.xml`) numeric values & slide XML text verification
R9. Strict unit-aware percentage verification (`0.4` ratio rejects `0.4%`, accepts `40.0%`; currency rejects `%`)
R10. Complete LLM NL parsing (`metrics`, `period_shift=previous_period`, `comparison_kind=previous_period`)
R11. Same-model LLM benchmark harness (`--with-llm`) executes LLM-generated SQL/QuerySpecs without strawman SQL
R12. Monthly YoY & QoQ comparison date-bucket pairing (3 paired rows, non-null growth rates, exact sum)
R13. Export hard gate blocks chart.query vs bound result_id mismatch (2008-Q4 query bound to 2009-Q4 result)
R14. Scenario NL extraction: zero silent default (-5% removed), full price+volume & elasticity handling
R15. Full-row CSV/JSON/HTML export (>200 rows) + multi-result CSV export
R16. Monthly target blocks arbitrary non-whole-month ranges (2009-10-15 ~ 2009-11-15)
R17. Standalone ratio metric queries (gross_margin / attainment / online_aov) populate exact ratio-of-sums totals
R18. Strict per-row/per-column verifier binding: blocks cross-row number swap, row-entity spoofing, cross-column swap & unreferenced claims
R19. Inventory snapshot totals never sum across months when grouped by date.month (period_end & period_average)
R20. Repeat buyer rate & COUNT DISTINCT buyer/order totals are strictly invariant to group_by dimensions
R21. YoY/QoQ comparisons honored on inventory, repeat_buyer_rate, and target_attainment (and target comparison blocked where unsupported)
R22. Data integrity failure (truncated result or partial diagnostic) blocks formal export
R23. Execution version bump (`opsagent-exec-0.2.0`) invalidates stale pre-fix `0.1.0` cache entries
R24. EvidenceVerifier difference recomputation handles single-sided NULL operands (closed stores / new SKUs)
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from opsagent.adapters.http import create_app
from opsagent.agent import LLMPlannerClient, build_default_context
from opsagent.contracts import (
    AnalysisBundle,
    AnalysisContext,
    ChartEncoding,
    ChartSpec,
    ChartStyle,
    ChartType,
    Claim,
    ClaimType,
    ComparisonKind,
    ComparisonSpec,
    CurrencyPolicy,
    DatasetMode,
    EvidenceRef,
    PeriodWindow,
    QuerySpec,
    ValidationStatus,
)
from opsagent.data.demo_builder import CONTOSO_TABLE_SPECS
from opsagent.data.snapshot_builder import build_snapshot_from_parquet
from opsagent.tools import OpsAgentRuntime

APP_ROOT = Path(__file__).resolve().parents[1]
CONTOSO_SNAP = "contoso_annotated_demo_v1"


@pytest.fixture(scope="module")
def rt(tmp_path_factory) -> OpsAgentRuntime:
    return OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path_factory.mktemp("review_artifacts"),
        exploratory_sql_enabled=False,
    )


# ── R1: Multi-Turn HTTP Follow-up Context Continuity ──────────────────────────


def test_r1_multi_turn_http_followup_preserves_prior_filters(rt: OpsAgentRuntime):
    client = TestClient(create_app(rt))
    tid = "thr_r1_multiturn"

    # Turn 1: seed from dashboard & ask "再只看线上渠道"
    r1 = client.post(
        "/runs",
        json={
            "question": "再只看线上渠道",
            "thread_id": tid,
            "branch_id": "main",
            "context_mode": "reset_from_dashboard",
            "async_mode": False,
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["status"] == "completed"
    f1 = d1["context"]["query"]["filters"]
    assert any(f["dimension"] == "channel" and f["value"] == "Online" for f in f1)

    # Turn 2: follow-up "再按子类" with inherit_thread (even if a stale context dict were omitted or passed!)
    r2 = client.post(
        "/runs",
        json={
            "question": "再按子类",
            "thread_id": tid,
            "branch_id": "main",
            "context_mode": "inherit_thread",
            "async_mode": False,
        },
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["status"] == "completed"
    q2 = d2["context"]["query"]
    assert any(f["dimension"] == "channel" and f["value"] == "Online" for f in q2["filters"]), (
        "Turn 2 dropped channel=Online filter from Turn 1!"
    )
    assert q2["group_by"] == ["product.subcategory"]


# ── R2: >200 SKUs Full-Row Diagnostic Processing + Truncation Guard ───────────


def test_r2_diagnostics_read_all_260_skus_beyond_200_preview_limit(tmp_path):
    """Proves PVC & Shapley read full persisted rows (>200) and flag truncation honestly if capped."""
    pq_dir = tmp_path / "pq_260"
    pq_dir.mkdir(parents=True)

    # Minimal Contoso-compatible tables with 260 distinct SKUs across 2008-Q4 and 2009-Q4
    pd.DataFrame(
        [
            {"date_key": date(2008, 10, 15), "calendar_year": 2008, "calendar_year_label": "2008", "calendar_quarter": 4, "calendar_quarter_label": "2008-Q4", "calendar_month": 10, "calendar_month_label": "2008-10", "year_month": "2008-10"},
            {"date_key": date(2008, 10, 31), "calendar_year": 2008, "calendar_year_label": "2008", "calendar_quarter": 4, "calendar_quarter_label": "2008-Q4", "calendar_month": 10, "calendar_month_label": "2008-10", "year_month": "2008-10"},
            {"date_key": date(2009, 10, 15), "calendar_year": 2009, "calendar_year_label": "2009", "calendar_quarter": 4, "calendar_quarter_label": "2009-Q4", "calendar_month": 10, "calendar_month_label": "2009-10", "year_month": "2009-10"},
            {"date_key": date(2009, 10, 31), "calendar_year": 2009, "calendar_year_label": "2009", "calendar_quarter": 4, "calendar_quarter_label": "2009-Q4", "calendar_month": 10, "calendar_month_label": "2009-10", "year_month": "2009-10"},
        ]
    ).to_parquet(pq_dir / "dim_date.parquet", index=False)
    pd.DataFrame([{"channel_key": 1, "channel_label": "01", "channel_name": "Store"}]).to_parquet(pq_dir / "dim_channel.parquet", index=False)
    pd.DataFrame([{"currency_key": 1, "currency_label": "USD", "currency_name": "USD"}]).to_parquet(pq_dir / "dim_currency.parquet", index=False)
    pd.DataFrame([{"geography_key": 1, "continent_name": "North America", "region_country_name": "US", "state_province_name": "WA", "city_name": "Seattle"}]).to_parquet(pq_dir / "dim_geography.parquet", index=False)
    pd.DataFrame([{"store_key": 1, "geography_key": 1, "store_type": "Store", "store_name": "Main Store", "status": "On", "open_date": date(2005, 1, 1), "close_date": None}]).to_parquet(pq_dir / "dim_store.parquet", index=False)
    pd.DataFrame([{"product_category_key": 1, "product_category_name": "AllCat"}]).to_parquet(pq_dir / "dim_product_category.parquet", index=False)
    pd.DataFrame([{"product_subcategory_key": 1, "product_subcategory_name": "AllSub", "product_category_key": 1}]).to_parquet(pq_dir / "dim_product_subcategory.parquet", index=False)
    pd.DataFrame([{"promotion_key": 1, "promotion_name": "No Discount", "discount_percent": 0.0, "promotion_type": "None", "start_date": date(2005, 1, 1), "end_date": date(2015, 1, 1)}]).to_parquet(pq_dir / "dim_promotion.parquet", index=False)

    prods = [
        {"product_key": i, "product_name": f"SKU_{i:04d}", "product_subcategory_key": 1, "brand_name": "Contoso", "unit_of_measure_name": "Each", "unit_cost": 50.0, "unit_price": 100.0}
        for i in range(1, 261)
    ]
    pd.DataFrame(prods).to_parquet(pq_dir / "dim_product.parquet", index=False)

    sales = []
    sk = 1
    for i in range(1, 261):
        # Baseline 2008-10: qty=10, rev=1000, cost=500 -> gp=500 per SKU (total gp=130,000)
        sales.append({"sales_key": sk, "date_key": date(2008, 10, 31), "channel_key": 1, "store_key": 1, "product_key": i, "promotion_key": 1, "currency_key": 1, "currency_code": "USD", "unit_cost": 50.0, "unit_price": 100.0, "sales_quantity": 10, "return_quantity": 0, "return_amount": 0.0, "discount_quantity": 0, "discount_amount": 0.0, "total_cost": 500.0, "sales_amount": 1000.0})
        sk += 1
        # Current 2009-10: qty=10, rev=1000, cost=600 -> gp=400 per SKU (total gp=104,000, exact delta=-26,000!)
        sales.append({"sales_key": sk, "date_key": date(2009, 10, 31), "channel_key": 1, "store_key": 1, "product_key": i, "promotion_key": 1, "currency_key": 1, "currency_code": "USD", "unit_cost": 60.0, "unit_price": 100.0, "sales_quantity": 10, "return_quantity": 0, "return_amount": 0.0, "discount_quantity": 0, "discount_amount": 0.0, "total_cost": 600.0, "sales_amount": 1000.0})
        sk += 1
    pd.DataFrame(sales).to_parquet(pq_dir / "fact_sales.parquet", index=False)

    snap = build_snapshot_from_parquet(
        snapshot_id="contoso_260_skus_test",
        pack_id="contoso",
        source="Synthetic 260-SKU truncation regression fixture",
        dataset_mode=DatasetMode.SYNTHETIC_TEST,
        display_label="260 SKU Test",
        disclaimer="synthetic_test",
        parquet_dir=pq_dir,
        snapshots_root=tmp_path / "snaps",
        table_specs={k: v for k, v in CONTOSO_TABLE_SPECS.items() if (pq_dir / f"{k}.parquet").exists()},
        policy_flags={"primary_sales_table": "fact_sales", "revenue_policy_verified": True, "cogs_policy_verified": True, "quota_policy_verified": False},
    )

    local_rt = OpsAgentRuntime(app_root=APP_ROOT, artifacts_root=tmp_path / "art")
    local_rt.registry.register_snapshot(snap)

    # Confirm QuerySpec returns 260 full rows while preview is 200
    q_check = QuerySpec(
        snapshot_id=snap.id,
        metrics=["sales_units", "recognized_revenue", "recognized_cogs"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2009, 11, 1)),
        group_by=["product"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
        limit=10_000,
    )
    r_check = local_rt.query_service.run_query(q_check)
    assert r_check.row_count == 260
    assert len(r_check.rows_preview) == 200
    assert r_check.truncated is False

    # Now run diagnostics.run PVC -> MUST process ALL 260 SKUs (total gp delta = -26,000.00, NOT -20,000.00!)
    pvc = local_rt.tools.invoke(
        "diagnostics.run",
        {
            "method": "symmetric_price_volume_cost",
            "snapshot_id": snap.id,
            "start": "2009-10-01",
            "end_exclusive": "2009-11-01",
        },
    )
    assert pvc["ok"] is True
    assert pvc["data"]["status"] == "ok"
    assert pvc["data"]["summary"]["total_items_processed"] == 260
    assert Decimal(pvc["data"]["summary"]["gross_profit_bridge"]["total_delta"]) == Decimal("-26000.00")
    assert Decimal(pvc["data"]["summary"]["gross_profit_bridge"]["cost_contribution"]) == Decimal("-26000.00")

    # And when limit=100 explicitly truncates rows -> status MUST be 'partial' with explicit warning!
    pvc_trunc = local_rt.tools.invoke(
        "diagnostics.run",
        {
            "method": "symmetric_price_volume_cost",
            "snapshot_id": snap.id,
            "start": "2009-10-01",
            "end_exclusive": "2009-11-01",
            "limit": 100,
        },
    )
    assert pvc_trunc["ok"] is True
    assert pvc_trunc["data"]["status"] == "partial"
    assert pvc_trunc["data"]["summary"]["source_truncated"] is True
    assert any("截断" in w for w in pvc_trunc["data"]["warnings"])


# ── R3: Strict Independent EvidenceVerifier (Zero Bypass!) ────────────────────


def test_r3_evidence_verifier_blocks_string_bypass_and_small_tampered_numbers(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue", "gross_profit", "gross_margin"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q)
    assert res.status == "ok"
    snap, pack = rt.registry.get_pack_for_snapshot(CONTOSO_SNAP)
    ctx = build_default_context(thread_id="t_r3", snapshot=snap, pack=pack)

    # Attack A: Fake calculation_rule containing '= 12345.00' trying to spoof numeric_value (old delta_ok bypass!)
    ev_bypass = EvidenceRef(
        evidence_id="EV_BYPASS",
        snapshot_id=CONTOSO_SNAP,
        result_id=res.result_id,
        row_key={},
        column="gross_profit",
        value=res.totals["gross_profit"],
        unit="currency",
        operation="cell",
        calculation_rule="delta = fake_a - fake_b = 12345.00",
    )
    bundle_bypass = AnalysisBundle(
        bundle_id="bnd_r3_bypass",
        title="Bypass Test",
        snapshot_id=CONTOSO_SNAP,
        dataset_mode=snap.dataset_mode,
        dataset_disclaimer=snap.disclaimer,
        context=ctx,
        results=[res],
        evidence_refs=[ev_bypass],
        claims=[
            Claim(
                claim_id="clm_bypass",
                claim_type=ClaimType.DESCRIPTIVE_CONTRIBUTION,
                text="变动为 12345.00 [EV_BYPASS]",
                numeric_value="12345.00",
                unit="currency",
                evidence_refs=[ev_bypass],
            )
        ],
    )
    v_bypass = rt.verifier.verify_bundle(bundle_bypass)
    assert v_bypass.export_allowed is False
    assert v_bypass.numeric == ValidationStatus.FAIL

    # Attack B: Tampered SMALL number (< 10) in prose (e.g. changing margin or claiming 4.5% when real margin is ~39%!)
    ev_gm = EvidenceRef(
        evidence_id="EV_GM",
        snapshot_id=CONTOSO_SNAP,
        result_id=res.result_id,
        row_key={},
        column="gross_margin",
        value=res.totals["gross_margin"],
        unit="ratio",
        operation="ratio",
        operand_columns=["gross_profit", "recognized_revenue"],
    )
    bundle_small = bundle_bypass.model_copy(
        deep=True,
        update={
            "bundle_id": "bnd_r3_small",
            "evidence_refs": [ev_gm],
            "claims": [
                Claim(
                    claim_id="clm_small",
                    claim_type=ClaimType.OBSERVED_CHANGE,
                    text="本季度毛利率为 4.5% [EV_GM]",  # Real gross margin is ~39%, NOT 4.5%!
                    numeric_value=res.totals["gross_margin"],
                    unit="ratio",
                    evidence_refs=[ev_gm],
                )
            ],
        },
    )
    v_small = rt.verifier.verify_bundle(bundle_small)
    assert v_small.export_allowed is False
    assert v_small.numeric == ValidationStatus.FAIL


# ── R4: Dashboard Edit -> Export Consistency & Stale-Claim Hard Gate ──────────


def test_r4_dashboard_edited_chart_exports_and_stale_claims_blocked(rt: OpsAgentRuntime):
    client = TestClient(create_app(rt))

    # 1. Stale claims with include_bundle_claims=True MUST be rejected with HTTP 422
    r_stale = client.post(
        "/exports",
        json={
            "snapshot_id": CONTOSO_SNAP,
            "claims_stale": True,
            "include_bundle_claims": True,
            "formats": ["json"],
        },
    )
    assert r_stale.status_code == 422
    assert r_stale.json()["code"] == "STALE_CLAIMS_EXPORT_BLOCKED"

    # 2. Edit a chart (title + metric) via /charts/propose and export via /exports
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["geography.continent"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    r0 = rt.query_service.run_query(q)
    base_chart = ChartSpec(
        chart_id="cht_dash_r4",
        type=ChartType.BAR,
        query=q,
        result_id=r0.result_id,
        encoding=ChartEncoding(x="geography_continent", y="recognized_revenue"),
        style=ChartStyle(title="初始标题"),
        status="ready",
    )
    edited = client.post(
        "/charts/propose",
        json={
            "chart": base_chart.model_dump(mode="json"),
            "patch": {"title": "定制毛利大区对比_V2", "metrics": ["gross_profit"]},
        },
    )
    assert edited.status_code == 200
    edited_chart = edited.json()["chart"]
    assert edited_chart["revision"] == 2

    exp = client.post(
        "/exports",
        json={
            "snapshot_id": CONTOSO_SNAP,
            "charts": [edited_chart],
            "claims_stale": False,
            "include_bundle_claims": False,
            "formats": ["html", "pptx", "json"],
        },
    )
    assert exp.status_code == 200
    manifest = exp.json()
    assert manifest["export_allowed"] is True
    html_text = Path(manifest["files"]["html"]).read_text(encoding="utf-8")
    assert "定制毛利大区对比_V2" in html_text

    # Also verify edited chart title inside PPTX slide XML
    with zipfile.ZipFile(manifest["files"]["pptx"], "r") as zf:
        slide_texts = "".join(
            zf.read(n).decode("utf-8", errors="ignore")
            for n in zf.namelist()
            if n.startswith("ppt/slides/slide") and n.endswith(".xml")
        )
        assert "定制毛利大区对比_V2" in slide_texts


# ── R5: Dynamic decide_next & Pluggable LLM Planner + Hallucination Guard ─────


def test_r5_llm_guided_planner_and_hallucination_rejection(tmp_path):
    """Injects a deterministic completion_fn into LLMPlannerClient to test real LLM planning + hallucination guard."""
    calls: list[str] = []

    def mock_llm(messages: list[dict[str, str]], json_mode: bool) -> str:
        sys_msg = messages[0]["content"]
        calls.append(sys_msg[:30])
        if "语义解析器" in sys_msg:
            return json.dumps(
                {
                    "intent": "margin_target_diagnosis",
                    "filters_add": [{"dimension": "geography.continent", "value": "Europe"}],
                    "clear_filters": False,
                    "group_by": ["product.category"],
                    "period_shift": "none",
                    "comparison_kind": None,
                    "needs_clarification": False,
                    "clarification_question": None,
                }
            )
        if "执行规划器" in sys_msg:
            usr = json.loads(messages[1]["content"])
            allowed = usr["allowed_next_actions"]
            # Choose first allowed step once, then dynamically stop early to prove LLM steers decide_next!
            if len(usr["executed_actions"]) < 2 and allowed:
                return json.dumps({"decision": "execute", "action": allowed[0]["action"], "dimension": allowed[0].get("dimension"), "reason": "focused_check"})
            return json.dumps({"decision": "compose", "action": None, "reason": "sufficient_evidence_early_stop"})
        # Narrative composer intentionally injects a hallucinated number 8888888.88 and fake [D999]
        return "欧洲毛利暴跌 8888888.88 美元 [D999]。"

    llm_rt = OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path / "llm_art",
        llm_client=LLMPlannerClient(completion_fn=mock_llm, model="mock-llm-v1"),
    )
    out = llm_rt.agent.run(question="欧洲这边到底怎么回事？", thread_id="thr_llm_r5")
    assert out["planner_mode"] == "llm_guided"
    assert out["llm_usage"]["calls"] >= 3
    # LLM-parsed Europe filter was applied even though question didn't match fixed keywords for margin target!
    assert any(f["dimension"] == "geography.continent" and f["value"] == "Europe" for f in out["context"]["query"]["filters"])
    # LLM stopped early via decide_next
    assert any("llm_stop" in d["reason"] for d in out["decision_log"])
    # EvidenceVerifier rejected hallucinated LLM narrative ('8888888.88' & '[D999]') and fell back cleanly!
    assert "8888888.88" not in out["summary_markdown"]
    assert "[D999]" not in out["summary_markdown"]
    assert "自动回退至确定性证据摘要" in out["summary_markdown"]


# ── R6: Real Mid-Execution Subprocess Cancellation & Idempotent Replay ────────


def test_r6_mid_execution_duckdb_worker_cancel_and_idempotency(rt: OpsAgentRuntime):
    db_path = rt.registry.get_snapshot(CONTOSO_SNAP).duckdb_path
    run_id = "run_mid_cancel_r6"
    # Heavy cross-join query that takes several seconds if not killed
    heavy_sql = (
        "SELECT COUNT(*) AS cnt FROM fact_sales a, fact_sales b "
        "WHERE a.sales_key <= 4000 AND b.sales_key <= 4000"
    )
    result_holder: dict[str, object] = {}

    def runner():
        result_holder["out"] = rt.executor.execute(
            db_path=db_path,
            sql=heavy_sql,
            allowed_tables={"fact_sales"},
            timeout_seconds=15.0,
            run_id=run_id,
        )

    t0 = time.perf_counter()
    th = threading.Thread(target=runner)
    th.start()
    # Wait until worker subprocess is registered, then kill mid-execution!
    killed = False
    for _ in range(50):
        time.sleep(0.05)
        if rt.executor.cancel(run_id):
            killed = True
            break
    th.join(timeout=5.0)
    elapsed = time.perf_counter() - t0

    assert killed is True, "Worker subprocess was not active/killed mid-execution"
    assert elapsed < 5.0
    out = result_holder["out"]
    assert out.ok is False

    # Idempotency replay test: same key returns stored record without overwriting
    idem_key = "run_idem_r6:step_export:abc123"
    rt.store.record_idempotency(idem_key, {"export_id": "exp_first_only"})
    rt.store.record_idempotency(idem_key, {"export_id": "exp_duplicate_ignored"})
    assert rt.store.check_idempotency(idem_key) == {"export_id": "exp_first_only"}


# ── R7: Real MCP 2.0 Stdio Client-Server Connection ──────────────────────────


def test_r7_real_mcp_stdio_client_server_e2e(rt: OpsAgentRuntime):
    q_payload = {
        "snapshot_id": CONTOSO_SNAP,
        "metrics": ["recognized_revenue", "gross_profit", "gross_margin"],
        "period": {"start": "2009-10-01", "end_exclusive": "2010-01-01"},
        "group_by": ["geography.continent"],
        "filters": [],
        "currency_policy": {"mode": "single_currency", "currency_code": "USD"},
    }
    http_data = TestClient(create_app(rt)).post("/queries", json=q_payload).json()

    async def _run_stdio_client():
        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "opsagent.adapters.mcp_server"],
        )
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools_resp = await session.list_tools()
                tool_names = [t.name for t in tools_resp.tools]
                res_resp = await session.list_resources()
                res_uris = [str(r.uri) for r in res_resp.resources]
                call_resp = await session.call_tool("query_run", {"query": q_payload})
                return tool_names, res_uris, json.loads(call_resp.content[0].text)

    tool_names, res_uris, mcp_payload = asyncio.run(_run_stdio_client())
    assert len(tool_names) == 9
    assert "query_run" in tool_names
    assert "opsagent://catalog/default" in res_uris
    assert mcp_payload["ok"] is True
    assert mcp_payload["data"]["query_hash"] == http_data["query_hash"]
    assert mcp_payload["data"]["totals"] == http_data["totals"]
    assert mcp_payload["data"]["rows_preview"] == http_data["rows_preview"]


# ── R8: Real PPTX Chart XML Numeric Values & Slide Content Verification ───────


def test_r8_pptx_chart_xml_values_match_persisted_results(rt: OpsAgentRuntime):
    run = rt.agent.run(question="本季度收入增长，为什么毛利目标没完成？", thread_id="thr_pptx_xml_r8")
    assert run["status"] == "completed"
    exp = rt.tools.invoke("delivery.export", {"bundle_id": run["bundle_id"], "formats": ["pptx"]})
    assert exp["ok"] is True
    pptx_path = Path(exp["data"]["files"]["pptx"])

    # Load expected categories and numbers from the first chart's persisted result
    first_chart = run["charts"][0]
    loaded_res = rt.store.load_result(first_chart["result_id"])
    x_col = first_chart["encoding"]["x"]
    y_col = first_chart["encoding"]["y"]
    expected_cats = [str(r[x_col]) for r in loaded_res["rows"][:12]]
    expected_vals = [round(float(r[y_col]), 2) for r in loaded_res["rows"][:12]]

    with zipfile.ZipFile(pptx_path, "r") as zf:
        chart_xml_names = sorted(n for n in zf.namelist() if n.startswith("ppt/charts/chart") and n.endswith(".xml"))
        embedded_xlsx = [n for n in zf.namelist() if n.startswith("ppt/embeddings/") and n.endswith(".xlsx")]
        assert len(chart_xml_names) >= 1
        assert len(embedded_xlsx) >= 1, "Native editable PPTX charts should embed backing xlsx workbooks"
        root = ET.fromstring(zf.read(chart_xml_names[0]))
        ns = {"c": "http://schemas.openxmlformats.org/drawingml/2006/chart"}
        xml_vals = [round(float(v.text), 2) for v in root.findall(".//c:val//c:pt/c:v", ns) if v.text]
        xml_cats = [v.text for v in root.findall(".//c:cat//c:pt/c:v", ns) if v.text]
        assert xml_cats == expected_cats
        assert len(xml_vals) == len(expected_vals)
        for got, exp_v in zip(xml_vals, expected_vals):
            assert abs(got - exp_v) <= 0.05

        slide_texts = "\n".join(
            zf.read(n).decode("utf-8", errors="ignore")
            for n in sorted(zf.namelist())
            if n.startswith("ppt/slides/slide") and n.endswith(".xml")
        )
        assert "annotated_demo" in slide_texts
        assert CONTOSO_SNAP in slide_texts
        assert first_chart["style"]["title"] in slide_texts


# ── R9: Strict Unit-Aware Percentage Verification (0.4 ratio != 0.4%) ────────


def test_r9_verifier_strict_unit_separation_rejects_0_4_percent_for_0_4_ratio(rt: OpsAgentRuntime):
    """Reproduces the exact review bug: true ratio 0.4 (40%) MUST reject '0.4%' and accept '40%'."""
    # Direct unit test on _value_matches_pool
    pool_ratio = [(Decimal("0.4"), "ratio")]
    assert rt.verifier._value_matches_pool(Decimal("40"), True, pool_ratio, Decimal("0.05"), Decimal("0.001")) is True
    assert rt.verifier._value_matches_pool(Decimal("40.0"), True, pool_ratio, Decimal("0.05"), Decimal("0.001")) is True
    assert rt.verifier._value_matches_pool(Decimal("0.4"), True, pool_ratio, Decimal("0.05"), Decimal("0.001")) is False
    assert rt.verifier._value_matches_pool(Decimal("40"), False, pool_ratio, Decimal("0.05"), Decimal("0.001")) is False

    # Currency value 40.00 MUST NOT match '40%'
    pool_money = [(Decimal("40.00"), "currency")]
    assert rt.verifier._value_matches_pool(Decimal("40"), True, pool_money, Decimal("0.05"), Decimal("0.001")) is False
    assert rt.verifier._value_matches_pool(Decimal("40.00"), False, pool_money, Decimal("0.05"), Decimal("0.001")) is True

    # End-to-end bundle verification on real Contoso gross_margin (~0.3541 = 35.41%)
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue", "gross_profit", "gross_margin"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q)
    gm_raw = Decimal(res.totals["gross_margin"])  # ~0.354102
    ev_gm = EvidenceRef(
        evidence_id="EV_GM_R9",
        snapshot_id=CONTOSO_SNAP,
        result_id=res.result_id,
        row_key={},
        column="gross_margin",
        value=res.totals["gross_margin"],
        unit="ratio",
        operation="ratio",
        operand_columns=["gross_profit", "recognized_revenue"],
    )
    snap, pack = rt.registry.get_pack_for_snapshot(CONTOSO_SNAP)
    ctx = AnalysisContext(thread_id="thr_r9", snapshot_id=CONTOSO_SNAP, pack_id=pack.id, query=q)

    # Wrong unit prose: writing '0.35%' instead of '35.4%' MUST FAIL!
    bad_bundle = AnalysisBundle(
        bundle_id="bnd_r9_bad",
        title="R9 Unit Mismatch",
        snapshot_id=CONTOSO_SNAP,
        dataset_mode=snap.dataset_mode,
        dataset_disclaimer=snap.disclaimer,
        context=ctx,
        results=[res],
        evidence_refs=[ev_gm],
        claims=[
            Claim(
                claim_id="clm_r9_bad",
                claim_type=ClaimType.OBSERVED_CHANGE,
                text=f"本季度毛利率为 {gm_raw:.2f}% [EV_GM_R9]",
                numeric_value=res.totals["gross_margin"],
                unit="ratio",
                evidence_refs=[ev_gm],
            )
        ],
    )
    v_bad = rt.verifier.verify_bundle(bad_bundle)
    assert v_bad.export_allowed is False
    assert v_bad.numeric == ValidationStatus.FAIL

    # Correct percentage prose: writing '35.4%' MUST PASS!
    good_bundle = bad_bundle.model_copy(
        deep=True,
        update={
            "bundle_id": "bnd_r9_good",
            "claims": [
                Claim(
                    claim_id="clm_r9_good",
                    claim_type=ClaimType.OBSERVED_CHANGE,
                    text=f"本季度毛利率为 {gm_raw * 100:.1f}% [EV_GM_R9]",
                    numeric_value=res.totals["gross_margin"],
                    unit="ratio",
                    evidence_refs=[ev_gm],
                )
            ],
        },
    )
    v_good = rt.verifier.verify_bundle(good_bundle)
    assert v_good.export_allowed is True
    assert v_good.numeric == ValidationStatus.PASS


# ── R10: Complete LLM NL Parsing (metrics, period_shift=previous_period, comparison_kind) ─


def test_r10_llm_nl_parsing_metrics_period_shift_and_comparison_kind(tmp_path):
    """Free-form English prompt with ZERO Chinese keywords must apply metrics, previous_period shift, and QoQ comparison."""

    def mock_llm(messages: list[dict[str, str]], json_mode: bool) -> str:
        sys_msg = messages[0]["content"]
        if "语义解析器" in sys_msg:
            return json.dumps(
                {
                    "intent": "drill_and_variance",
                    "metrics": ["sales_units"],
                    "filters_add": [],
                    "filters_remove": [],
                    "clear_filters": False,
                    "group_by": ["channel"],
                    "period_explicit": None,
                    "period_shift": "previous_period",
                    "comparison_kind": "previous_period",
                    "needs_clarification": False,
                    "clarification_question": None,
                }
            )
        if "执行规划器" in sys_msg:
            return json.dumps({"decision": "compose", "action": None, "reason": "done"})
        return ""

    llm_rt = OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path / "r10_art",
        llm_client=LLMPlannerClient(completion_fn=mock_llm, model="mock-nl-v2"),
    )
    out = llm_rt.agent.run(
        question="Switch to unit volume by sales channel, step back one quarter, and compare sequentially.",
        thread_id="thr_r10",
    )
    assert out["status"] == "completed"
    assert out["planner_mode"] == "llm_guided"
    q_final = out["context"]["query"]
    assert q_final["metrics"] == ["sales_units"]
    assert q_final["group_by"] == ["channel"]
    # Period shifted from default 2009-Q4 to 2009-Q3!
    assert q_final["period"]["start"] == "2009-07-01"
    assert q_final["period"]["end_exclusive"] == "2009-10-01"
    assert q_final["comparison"]["kind"] == "previous_period"
    # Diagnostic actually ran on sales_units (not hardcoded gross_profit)!
    assert any(d["summary"].get("metric_id") == "sales_units" for d in out["diagnostics"])


# ── R11: Same-Model LLM Benchmark Harness (No Hardcoded Strawman SQL) ────────


def test_r11_same_model_llm_benchmark_harness_executes_without_strawman_sql(tmp_path):
    """Verifies the `--with-llm` apples-to-apples harness runs LLM-generated SQL/QuerySpecs across A, B, and C."""
    import sys as _sys

    evals_dir = str(APP_ROOT / "evals")
    if evals_dir not in _sys.path:
        _sys.path.insert(0, evals_dir)
    from benchmark_32_tasks import run_same_model_llm_benchmark

    def mock_same_model(messages: list[dict[str, str]], json_mode: bool) -> str:
        sys_msg = messages[0]["content"]
        usr_msg = messages[1]["content"]
        # Same-model Baseline A (raw SQL LLM)
        if "通用 DuckDB SQL" in sys_msg:
            if "毛利率" in usr_msg:
                return json.dumps(
                    {
                        "action": "sql",
                        "sql": "SELECT SUM(sales_amount - total_cost)/NULLIF(SUM(sales_amount),0) AS gm "
                        "FROM fact_sales WHERE date_key >= '2009-10-01' AND date_key < '2010-01-01' AND currency_code='USD'",
                    }
                )
            if "客户分群" in usr_msg:
                return json.dumps({"action": "block", "reason": "fact_sales has no customer_key"})
            return json.dumps({"action": "sql", "sql": "SELECT 0 AS val"})
        # Same-model Baseline B (semantic QuerySpec LLM)
        if "受约束语义查询" in sys_msg:
            if "客户分群" in usr_msg:
                return json.dumps({"metrics": ["recognized_revenue"], "group_by": ["customer.segment"]})
            if "2010年1月" in usr_msg:
                return json.dumps(
                    {
                        "metrics": ["recognized_revenue"],
                        "start": "2010-01-01",
                        "end_exclusive": "2010-02-01",
                        "comparison": "previous_period",
                    }
                )
            if "毛利率" in usr_msg:
                return json.dumps({"metrics": ["recognized_revenue", "gross_profit", "gross_margin"], "group_by": ["store"]})
            return json.dumps({"metrics": ["recognized_revenue"]})
        # System C LLM planner
        if "语义解析器" in sys_msg:
            return json.dumps(
                {
                    "intent": "sales_variance_diagnosis",
                    "metrics": None,
                    "filters_add": [],
                    "filters_remove": [],
                    "clear_filters": False,
                    "group_by": ["product.category"],
                    "period_explicit": None,
                    "period_shift": "none",
                    "comparison_kind": None,
                    "needs_clarification": False,
                    "clarification_question": None,
                }
            )
        if "执行规划器" in sys_msg:
            return json.dumps({"decision": "compose", "action": None, "reason": "done"})
        return ""

    report = run_same_model_llm_benchmark(
        llm_client=LLMPlannerClient(completion_fn=mock_same_model, model="mock-same-model-v1"),
        artifacts_root=tmp_path / "llm_bench_art",
        save_output=False,
    )
    assert report["summary"]["evaluation_mode"] == "same_model_llm_comparison"
    assert report["summary"]["planner_mode_in_eval"] == "llm_guided"
    # Baseline A actually executed the LLM's own correct SQL for LLM_01 and blocked LLM_06!
    rec_01 = next(r for r in report["records"] if r["id"] == "LLM_01")
    assert rec_01["same_model_a_raw_sql"]["passed"] is True
    assert "SUM(sales_amount - total_cost)" in (rec_01["same_model_a_raw_sql"].get("generated_artifact") or "")
    rec_06 = next(r for r in report["records"] if r["id"] == "LLM_06")
    assert rec_06["same_model_a_raw_sql"]["passed"] is True
    assert report["summary"]["system_c_passed"] == len(report["records"])


# ── R12: Monthly YoY & QoQ Comparison Date-Bucket Pairing ─────────────────────


def test_r12_monthly_yoy_and_qoq_comparison_pairs_exactly(rt: OpsAgentRuntime):
    q_yoy = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue", "gross_profit"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        comparison=ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD),
        group_by=["date.month"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res_yoy = rt.query_service.run_query(q_yoy, bypass_cache=True)
    assert res_yoy.status == "ok"
    assert res_yoy.row_count == 3, f"Expected 3 paired monthly rows, got {res_yoy.row_count}"
    assert [r["date_month"] for r in res_yoy.rows_preview] == ["2009-10", "2009-11", "2009-12"]
    for row in res_yoy.rows_preview:
        assert row["recognized_revenue"] is not None
        assert row["baseline_recognized_revenue"] is not None
        assert row["delta_recognized_revenue"] is not None
        assert row["pct_change_recognized_revenue"] is not None
    sum_cur = sum(Decimal(str(r["recognized_revenue"])) for r in res_yoy.rows_preview)
    sum_base = sum(Decimal(str(r["baseline_recognized_revenue"])) for r in res_yoy.rows_preview)
    assert abs(sum_cur - Decimal(res_yoy.totals["recognized_revenue"])) <= Decimal("0.05")
    assert abs(sum_base - Decimal(res_yoy.totals["baseline_recognized_revenue"])) <= Decimal("0.05")

    # Also verify QoQ monthly pairing (2009-Q4 vs 2009-Q3 -> 3 paired rows!)
    q_qoq = q_yoy.model_copy(update={"comparison": ComparisonSpec(kind=ComparisonKind.PREVIOUS_PERIOD)})
    res_qoq = rt.query_service.run_query(q_qoq, bypass_cache=True)
    assert res_qoq.status == "ok"
    assert res_qoq.row_count == 3
    assert [r["date_month"] for r in res_qoq.rows_preview] == ["2009-10", "2009-11", "2009-12"]
    for row in res_qoq.rows_preview:
        assert row["baseline_recognized_revenue"] is not None
        assert row["pct_change_recognized_revenue"] is not None


# ── R13: Export Blocks Chart Query vs Bound Result Mismatch ───────────────────


def test_r13_export_blocks_chart_query_result_mismatch(rt: OpsAgentRuntime):
    client = TestClient(create_app(rt))
    q_2009 = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["geography.continent"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res_2009 = rt.query_service.run_query(q_2009)
    assert res_2009.status == "ok"

    # Chart claims 2008-Q4 but binds 2009-Q4 result_id!
    q_2008 = q_2009.model_copy(update={"period": PeriodWindow(start=date(2008, 10, 1), end_exclusive=date(2009, 1, 1))})
    mismatched_chart = ChartSpec(
        chart_id="cht_mismatch_r13",
        type=ChartType.BAR,
        query=q_2008,
        result_id=res_2009.result_id,
        encoding=ChartEncoding(x="geography_continent", y="recognized_revenue"),
        style=ChartStyle(title="2008-Q4 收入（错误绑定2009-Q4结果）"),
        status="ready",
    )

    # 1. HTTP /exports MUST reject with HTTP 422 CHART_RESULT_MISMATCH
    resp_bad = client.post(
        "/exports",
        json={
            "snapshot_id": CONTOSO_SNAP,
            "charts": [mismatched_chart.model_dump(mode="json")],
            "claims_stale": False,
            "include_bundle_claims": False,
            "formats": ["json"],
        },
    )
    assert resp_bad.status_code == 422
    assert resp_bad.json()["code"] == "CHART_RESULT_MISMATCH"

    # 2. Direct DeliveryService / EvidenceVerifier MUST also block export
    snap, pack = rt.registry.get_pack_for_snapshot(CONTOSO_SNAP)
    ctx = AnalysisContext(thread_id="thr_r13", snapshot_id=CONTOSO_SNAP, pack_id=pack.id, query=q_2008)
    bad_bundle = AnalysisBundle(
        bundle_id="bnd_r13_bad",
        title="Mismatch Probe",
        snapshot_id=CONTOSO_SNAP,
        dataset_mode=snap.dataset_mode,
        dataset_disclaimer=snap.disclaimer,
        context=ctx,
        results=[res_2009],
        charts=[mismatched_chart],
    )
    manifest = rt.delivery.export_bundle(bad_bundle, formats=["json"])
    assert manifest.export_allowed is False
    assert manifest.validation.data_integrity == ValidationStatus.FAIL

    # 3. Legitimate matching chart (2009-Q4 query + 2009-Q4 result_id) MUST succeed!
    matched_chart = mismatched_chart.model_copy(update={"query": q_2009})
    resp_ok = client.post(
        "/exports",
        json={
            "snapshot_id": CONTOSO_SNAP,
            "charts": [matched_chart.model_dump(mode="json")],
            "claims_stale": False,
            "include_bundle_claims": False,
            "formats": ["json"],
        },
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()["export_allowed"] is True


# ── R14: Scenario Parameter Extraction — No Silent Defaults + Price/Volume ────


def test_r14_scenario_no_silent_defaults_and_full_price_volume_extraction(rt: OpsAgentRuntime):
    # Case A: No quantitative parameter -> MUST return needs_input (NEVER fabricate -5%!)
    out_missing = rt.agent.run(question="降低单位成本后毛利如何？", thread_id="thr_r14_missing")
    assert out_missing["status"] == "needs_input"
    assert len(out_missing.get("missing_inputs") or []) >= 1
    assert len(out_missing.get("scenarios") or []) == 0

    # Case B: Price -10% AND Volume +20% -> MUST extract BOTH and use explicit_volume_change!
    out_pv = rt.agent.run(question="如果降价10%，销量增加20%，毛利会如何变化？", thread_id="thr_r14_pv")
    assert out_pv["status"] == "completed"
    assert len(out_pv["scenarios"]) == 1
    scn = out_pv["scenarios"][0]
    assump_map = {a["variable"]: a["value"] for a in scn["assumptions_used"]}
    assert assump_map["price_change_pct"] == pytest.approx(-0.10)
    assert assump_map["volume_change_pct"] == pytest.approx(0.20)
    # Verify exact math: new_rev = base_rev * 0.90 * 1.20 = base_rev * 1.08; new_cogs = base_cogs * 1.20
    b_rev = Decimal(scn["baseline_metrics"]["revenue"])
    b_cogs = Decimal(scn["baseline_metrics"]["cogs"])
    s_rev = Decimal(scn["scenario_metrics"]["revenue"])
    s_cogs = Decimal(scn["scenario_metrics"]["cogs"])
    assert abs(s_rev - b_rev * Decimal("1.08")) <= Decimal("1.00")
    assert abs(s_cogs - b_cogs * Decimal("1.20")) <= Decimal("1.00")

    # Case C: Mentions elasticity without giving a value -> MUST return needs_input!
    out_el = rt.agent.run(question="如果降价10%，按价格弹性测算毛利", thread_id="thr_r14_el")
    assert out_el["status"] == "needs_input"
    assert any("price_elasticity" in m for m in (out_el.get("missing_inputs") or []))


# ── R15: Full-Row CSV / JSON / HTML Export (>200 Rows) + Multi-Result CSV ────


def test_r15_full_row_export_beyond_200_rows_and_multi_result(tmp_path):
    import csv as _csv
    import duckdb as _duckdb
    from opsagent.contracts import CoverageInfo, DatasetSnapshot

    snap_id = "synth_export_260"
    db_path = tmp_path / f"{snap_id}.duckdb"
    con = _duckdb.connect(str(db_path))
    con.execute("CREATE TABLE dim_date (date_key DATE, year_month VARCHAR, calendar_year_label VARCHAR, calendar_quarter_label VARCHAR)")
    con.execute("INSERT INTO dim_date VALUES ('2009-10-15', '2009-10', '2009', '2009-Q4')")
    con.execute("CREATE TABLE dim_product (product_key INT, product_name VARCHAR, product_subcategory_key INT, brand_name VARCHAR)")
    con.execute("CREATE TABLE dim_product_subcategory (product_subcategory_key INT, product_subcategory_name VARCHAR, product_category_key INT)")
    con.execute("CREATE TABLE dim_product_category (product_category_key INT, product_category_name VARCHAR)")
    con.execute("INSERT INTO dim_product_category VALUES (1, 'CatA'), (2, 'CatB')")
    con.execute("INSERT INTO dim_product_subcategory VALUES (1, 'SubA', 1), (2, 'SubB', 2)")
    con.execute("CREATE TABLE fact_sales (sales_key INT, date_key DATE, store_key INT, product_key INT, channel_key INT, promotion_key INT, currency_key INT, currency_code VARCHAR, sales_quantity DOUBLE, return_quantity DOUBLE, sales_amount DOUBLE, total_cost DOUBLE, discount_amount DOUBLE, return_amount DOUBLE)")

    prod_rows = [(i, f"SKU_{i:03d}", 1 if i % 2 == 0 else 2, "BrandX") for i in range(260)]
    sales_rows = [(i, date(2009, 10, 15), 1, i, 1, 1, 1, "USD", 10.0, 0.0, 100.0 + i, 60.0, 0.0, 0.0) for i in range(260)]
    con.executemany("INSERT INTO dim_product VALUES (?, ?, ?, ?)", prod_rows)
    con.executemany("INSERT INTO fact_sales VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", sales_rows)
    con.close()

    rt = OpsAgentRuntime(app_root=APP_ROOT, artifacts_root=tmp_path / "art")
    snap = DatasetSnapshot(
        id=snap_id,
        pack_id="contoso",
        source="synthetic_unit_test",
        dataset_mode=DatasetMode.SYNTHETIC_TEST,
        display_label="260-SKU Export Test",
        disclaimer="Synthetic export completeness test.",
        schema_hash="synth_export_260_schema",
        content_hash="synth_export_260_h1",
        duckdb_path=str(db_path),
        parquet_dir=str(tmp_path),
        coverage=CoverageInfo(
            min_date="2009-10-01",
            max_date="2009-12-31",
            latest_complete_month_start="2009-10-01",
            latest_complete_month_end_exclusive="2009-11-01",
            latest_complete_quarter_start="2009-10-01",
            latest_complete_quarter_end_exclusive="2010-01-01",
            currencies=["USD"],
            revenue_policy_verified=True,
            cogs_policy_verified=True,
        ),
    )
    rt.registry.register_snapshot(snap)

    q_sku = QuerySpec(
        snapshot_id=snap_id,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["product"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
        limit=1000,
    )
    q_cat = q_sku.model_copy(update={"group_by": ["product.category"]})
    r_sku = rt.query_service.run_query(q_sku)
    r_cat = rt.query_service.run_query(q_cat)
    assert r_sku.row_count == 260
    assert len(r_sku.rows_preview) == 200

    ctx = AnalysisContext(thread_id="thr_r15", snapshot_id=snap_id, pack_id="contoso", query=q_sku)
    bundle = AnalysisBundle(
        bundle_id="bnd_r15_full",
        title="260-SKU Complete Export",
        snapshot_id=snap_id,
        dataset_mode=DatasetMode.SYNTHETIC_TEST,
        dataset_disclaimer="Synthetic test",
        context=ctx,
        results=[r_sku, r_cat],
    )
    manifest = rt.delivery.export_bundle(bundle, formats=["csv", "json", "html"])
    assert manifest.export_allowed is True

    # Primary CSV MUST contain ALL 260 rows (NOT truncated to 200!)
    with Path(manifest.files["csv"]).open("r", encoding="utf-8-sig") as fh:
        csv_rows = list(_csv.DictReader(fh))
    assert len(csv_rows) == 260
    assert any(r["product"] == "SKU_259" for r in csv_rows)

    # Multi-result per-result CSVs MUST also be written
    assert f"csv:{r_sku.result_id}" in manifest.files
    assert f"csv:{r_cat.result_id}" in manifest.files
    with Path(manifest.files[f"csv:{r_cat.result_id}"]).open("r", encoding="utf-8-sig") as fh:
        cat_rows = list(_csv.DictReader(fh))
    assert len(cat_rows) == 2

    # JSON & HTML MUST contain full 260 rows (SKU_259 present!)
    exported_json = json.loads(Path(manifest.files["json"]).read_text(encoding="utf-8"))
    assert len(exported_json["full_rows_by_result"][r_sku.result_id]) == 260
    html_text = Path(manifest.files["html"]).read_text(encoding="utf-8")
    assert "SKU_259" in html_text


# ── R16: Monthly Target Blocks Non-Whole-Month Arbitrary Date Ranges ─────────


def test_r16_monthly_target_blocks_arbitrary_non_whole_month_range(rt: OpsAgentRuntime):
    q_partial_days = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["gross_profit", "gross_profit_target", "gross_profit_target_attainment"],
        period=PeriodWindow(start=date(2009, 10, 15), end_exclusive=date(2009, 11, 15)),
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res_bad = rt.query_service.run_query(q_partial_days, bypass_cache=True)
    assert res_bad.status == "blocked"
    assert "整月" in (res_bad.blocked_reason or "")
    assert any("2009-10-01" in s and "2009-12-01" in s for s in res_bad.suggested_alternatives)

    # Whole-month window [2009-10-01, 2009-12-01) MUST succeed cleanly
    q_whole = q_partial_days.model_copy(update={"period": PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2009, 12, 1))})
    res_ok = rt.query_service.run_query(q_whole, bypass_cache=True)
    assert res_ok.status == "ok"
    assert res_ok.totals.get("gross_profit_target_attainment") is not None


# ── R17: Standalone Ratio Metrics Auto-Expand Dependencies for Exact Totals ──


def test_r17_standalone_ratio_metric_populates_exact_totals(rt: OpsAgentRuntime):
    q_alone = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["gross_margin"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["store"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    r_alone = rt.query_service.run_query(q_alone, bypass_cache=True)
    assert r_alone.status == "ok"
    # No internal __num_*/__den_* columns may leak into public schema
    assert all(not c.startswith("__") for c in r_alone.columns)
    assert all(not k.startswith("__") for k in r_alone.rows_preview[0].keys())
    # Exact ratio-of-sums total MUST be populated even when queried standalone!
    assert r_alone.totals.get("gross_margin") is not None

    q_full = q_alone.model_copy(update={"metrics": ["recognized_revenue", "gross_profit", "gross_margin"]})
    r_full = rt.query_service.run_query(q_full, bypass_cache=True)
    assert abs(Decimal(r_alone.totals["gross_margin"]) - Decimal(r_full.totals["gross_margin"])) <= Decimal("0.000005")

    # Standalone YoY gross_margin comparison also populates baseline & delta totals!
    q_yoy = q_alone.model_copy(update={"comparison": ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD)})
    r_yoy = rt.query_service.run_query(q_yoy, bypass_cache=True)
    assert r_yoy.status == "ok"
    assert r_yoy.totals.get("gross_margin") is not None
    assert r_yoy.totals.get("baseline_gross_margin") is not None
    assert r_yoy.totals.get("delta_gross_margin") is not None

    # Standalone target attainment and online_aov also populate totals!
    r_att = rt.query_service.run_query(
        QuerySpec(
            snapshot_id=CONTOSO_SNAP,
            metrics=["gross_profit_target_attainment"],
            period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
            group_by=["geography.continent"],
            currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
        ),
        bypass_cache=True,
    )
    assert r_att.status == "ok" and r_att.totals.get("gross_profit_target_attainment") is not None

    r_aov = rt.query_service.run_query(
        QuerySpec(
            snapshot_id=CONTOSO_SNAP,
            metrics=["online_aov"],
            period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
            group_by=["customer.segment"],
            currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
        ),
        bypass_cache=True,
    )
    assert r_aov.status == "ok" and r_aov.totals.get("online_aov") is not None


# ── R18: Strict Row/Column Binding & Zero Unreferenced Quantitative Claims ────


def test_r18_verifier_blocks_cross_row_number_swap_and_unreferenced_claims(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue", "gross_profit"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["product.category"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q, bypass_cache=True)
    assert res.status == "ok"
    rows = res.rows_preview
    comp_row = next(r for r in rows if r["product_category"] == "Computers")
    other_row = next(r for r in rows if r["product_category"] not in ("Computers", "未归属"))

    comp_rev = f"{Decimal(str(comp_row['recognized_revenue'])):.2f}"
    comp_gp = f"{Decimal(str(comp_row['gross_profit'])):.2f}"
    other_cat = other_row["product_category"]
    other_rev = f"{Decimal(str(other_row['recognized_revenue'])):.2f}"

    ev_comp = EvidenceRef(
        evidence_id="EV_COMP_R18",
        snapshot_id=CONTOSO_SNAP,
        result_id=res.result_id,
        row_key={"product_category": "Computers"},
        column="recognized_revenue",
        value=comp_rev,
        unit="currency",
        operation="cell",
    )
    ev_other = EvidenceRef(
        evidence_id="EV_OTHER_R18",
        snapshot_id=CONTOSO_SNAP,
        result_id=res.result_id,
        row_key={"product_category": other_cat},
        column="recognized_revenue",
        value=other_rev,
        unit="currency",
        operation="cell",
    )
    snap, pack = rt.registry.get_pack_for_snapshot(CONTOSO_SNAP)
    ctx = AnalysisContext(thread_id="thr_r18", snapshot_id=CONTOSO_SNAP, pack_id=pack.id, query=q)

    def make_bundle(bid: str, evs: list[EvidenceRef], clm: Claim) -> AnalysisBundle:
        return AnalysisBundle(
            bundle_id=bid,
            title="R18 Verifier Binding Test",
            snapshot_id=CONTOSO_SNAP,
            dataset_mode=snap.dataset_mode,
            dataset_disclaimer=snap.disclaimer,
            context=ctx,
            results=[res],
            evidence_refs=evs,
            claims=[clm],
        )

    # Attack A: Computers ref, but prose writes another category's revenue -> MUST FAIL!
    b_cross_row = make_bundle(
        "bnd_r18_cross_row",
        [ev_comp],
        Claim(
            claim_id="clm_cross_row",
            claim_type=ClaimType.OBSERVED_CHANGE,
            text=f"Computers 确认收入为 {other_rev} [EV_COMP_R18]",
            numeric_value=comp_rev,
            unit="currency",
            evidence_refs=[ev_comp],
        ),
    )
    v_a = rt.verifier.verify_bundle(b_cross_row)
    assert v_a.export_allowed is False
    assert v_a.numeric == ValidationStatus.FAIL

    # Attack B: Other category's ref & value, but prose claims it is Computers -> MUST FAIL!
    b_spoof = make_bundle(
        "bnd_r18_spoof",
        [ev_other],
        Claim(
            claim_id="clm_spoof",
            claim_type=ClaimType.OBSERVED_CHANGE,
            text=f"Computers 确认收入为 {other_rev} [EV_OTHER_R18]",
            numeric_value=other_rev,
            unit="currency",
            evidence_refs=[ev_other],
        ),
    )
    v_b = rt.verifier.verify_bundle(b_spoof)
    assert v_b.export_allowed is False
    assert v_b.semantic_support == ValidationStatus.FAIL

    # Attack C: Computers recognized_revenue ref, but prose substitutes Computers gross_profit -> MUST FAIL!
    b_cross_col = make_bundle(
        "bnd_r18_cross_col",
        [ev_comp],
        Claim(
            claim_id="clm_cross_col",
            claim_type=ClaimType.OBSERVED_CHANGE,
            text=f"Computers 确认收入为 {comp_gp} [EV_COMP_R18]",
            numeric_value=comp_rev,
            unit="currency",
            evidence_refs=[ev_comp],
        ),
    )
    v_c = rt.verifier.verify_bundle(b_cross_col)
    assert v_c.export_allowed is False
    assert v_c.numeric == ValidationStatus.FAIL

    # Attack D: Completely fabricated quantitative claim with ZERO evidence_refs -> MUST FAIL!
    b_unbacked = make_bundle(
        "bnd_r18_unbacked",
        [],
        Claim(
            claim_id="clm_unbacked",
            claim_type=ClaimType.OBSERVED_CHANGE,
            text="本季度确认收入达到 9,876,543 美元。",
            evidence_refs=[],
        ),
    )
    v_d = rt.verifier.verify_bundle(b_unbacked)
    assert v_d.export_allowed is False
    assert v_d.reference_exists == ValidationStatus.FAIL
    assert v_d.numeric == ValidationStatus.FAIL

    # Control: Exact row + exact column + matching entity -> MUST PASS!
    b_good = make_bundle(
        "bnd_r18_good",
        [ev_comp],
        Claim(
            claim_id="clm_good",
            claim_type=ClaimType.OBSERVED_CHANGE,
            text=f"Computers 确认收入为 {comp_rev} [EV_COMP_R18]",
            numeric_value=comp_rev,
            unit="currency",
            evidence_refs=[ev_comp],
        ),
    )
    v_ok = rt.verifier.verify_bundle(b_good)
    assert v_ok.export_allowed is True
    assert v_ok.numeric == ValidationStatus.PASS


# ── R19: Inventory Grouped by Month Never Sums Across Snapshot Dates ──────────


def test_r19_inventory_grouped_by_month_never_sums_across_months_in_totals(rt: OpsAgentRuntime):
    q_ungrouped = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["inventory_on_hand", "inventory_value"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=[],
        inventory_aggregation="period_end",
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    r_tot = rt.query_service.run_query(q_ungrouped, bypass_cache=True)
    assert r_tot.status == "ok"

    q_monthly = q_ungrouped.model_copy(update={"group_by": ["date.month"]})
    r_mo = rt.query_service.run_query(q_monthly, bypass_cache=True)
    assert r_mo.status == "ok"
    assert r_mo.row_count == 3
    assert [r["date_month"] for r in r_mo.rows_preview] == ["2009-10", "2009-11", "2009-12"]
    # Totals MUST equal Q4 period-end (3982), NOT sum of 3 months (~11884)!
    assert Decimal(r_mo.totals["inventory_on_hand"]) == Decimal(r_tot.totals["inventory_on_hand"])
    assert Decimal(r_mo.totals["inventory_value"]) == Decimal(r_tot.totals["inventory_value"])
    naive_sum = sum(Decimal(str(r["inventory_on_hand"])) for r in r_mo.rows_preview)
    assert Decimal(r_mo.totals["inventory_on_hand"]) < naive_sum / Decimal("2")

    # Also verify period_average grouped by date.month matches ungrouped period_average total!
    r_avg_tot = rt.query_service.run_query(q_ungrouped.model_copy(update={"inventory_aggregation": "period_average"}), bypass_cache=True)
    r_avg_mo = rt.query_service.run_query(q_monthly.model_copy(update={"inventory_aggregation": "period_average"}), bypass_cache=True)
    assert r_avg_mo.status == "ok"
    assert abs(Decimal(r_avg_mo.totals["inventory_on_hand"]) - Decimal(r_avg_tot.totals["inventory_on_hand"])) <= Decimal("0.05")


# ── R20: Repeat Buyer Rate & Distinct Buyer/Order Totals Invariant to group_by


def test_r20_repeat_buyer_rate_and_distinct_buyers_totals_invariant_to_group_by(rt: OpsAgentRuntime):
    q_ungrouped = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["repeat_buyer_rate", "online_buyers", "online_orders", "online_aov", "online_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=[],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    r_tot = rt.query_service.run_query(q_ungrouped, bypass_cache=True)
    assert r_tot.status == "ok"

    r_mo = rt.query_service.run_query(q_ungrouped.model_copy(update={"group_by": ["date.month"]}), bypass_cache=True)
    assert r_mo.status == "ok"
    assert r_mo.row_count == 3
    # Quarterly repeat_buyer_rate, distinct buyers, orders, and AOV MUST match ungrouped Q4 totals!
    assert abs(Decimal(r_mo.totals["repeat_buyer_rate"]) - Decimal(r_tot.totals["repeat_buyer_rate"])) <= Decimal("0.00001")
    assert Decimal(r_mo.totals["online_buyers"]) == Decimal(r_tot.totals["online_buyers"])
    assert Decimal(r_mo.totals["online_orders"]) == Decimal(r_tot.totals["online_orders"])
    assert abs(Decimal(r_mo.totals["online_aov"]) - Decimal(r_tot.totals["online_aov"])) <= Decimal("0.02")

    # Grouping by customer.segment must also keep exact Q4 totals
    r_seg = rt.query_service.run_query(q_ungrouped.model_copy(update={"group_by": ["customer.segment"]}), bypass_cache=True)
    assert r_seg.status == "ok"
    assert abs(Decimal(r_seg.totals["repeat_buyer_rate"]) - Decimal(r_tot.totals["repeat_buyer_rate"])) <= Decimal("0.00001")
    assert Decimal(r_seg.totals["online_buyers"]) == Decimal(r_tot.totals["online_buyers"])


# ── R21: Comparisons Honored for Inventory, Repeat Rate & Target Attainment ───


def test_r21_comparison_honored_for_inventory_repeat_rate_and_target_attainment(rt: OpsAgentRuntime):
    yoy = ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD)
    q4 = PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1))
    usd = CurrencyPolicy(mode="single_currency", currency_code="USD")

    # 1. Inventory YoY (both ungrouped and monthly-grouped)
    r_inv_yoy = rt.query_service.run_query(
        QuerySpec(snapshot_id=CONTOSO_SNAP, metrics=["inventory_on_hand"], period=q4, comparison=yoy, group_by=["date.month"], currency_policy=usd),
        bypass_cache=True,
    )
    assert r_inv_yoy.status == "ok"
    assert r_inv_yoy.row_count == 3
    for row in r_inv_yoy.rows_preview:
        assert row["baseline_inventory_on_hand"] is not None
        assert row["delta_inventory_on_hand"] is not None
        assert row["pct_change_inventory_on_hand"] is not None
    assert r_inv_yoy.totals.get("baseline_inventory_on_hand") is not None
    assert r_inv_yoy.totals.get("delta_inventory_on_hand") is not None

    # 2. Repeat buyer rate YoY (monthly-grouped + ungrouped invariant totals)
    r_rep_yoy_u = rt.query_service.run_query(
        QuerySpec(snapshot_id=CONTOSO_SNAP, metrics=["repeat_buyer_rate"], period=q4, comparison=yoy, group_by=[], currency_policy=usd),
        bypass_cache=True,
    )
    r_rep_yoy_m = rt.query_service.run_query(
        QuerySpec(snapshot_id=CONTOSO_SNAP, metrics=["repeat_buyer_rate"], period=q4, comparison=yoy, group_by=["date.month"], currency_policy=usd),
        bypass_cache=True,
    )
    assert r_rep_yoy_u.status == "ok" and r_rep_yoy_m.status == "ok"
    assert r_rep_yoy_m.row_count == 3
    assert all(row["baseline_repeat_buyer_rate"] is not None for row in r_rep_yoy_m.rows_preview)
    assert abs(Decimal(r_rep_yoy_m.totals["repeat_buyer_rate"]) - Decimal(r_rep_yoy_u.totals["repeat_buyer_rate"])) <= Decimal("0.00001")
    assert abs(Decimal(r_rep_yoy_m.totals["baseline_repeat_buyer_rate"]) - Decimal(r_rep_yoy_u.totals["baseline_repeat_buyer_rate"])) <= Decimal("0.00001")

    # 3. Target attainment YoY
    r_att_yoy = rt.query_service.run_query(
        QuerySpec(snapshot_id=CONTOSO_SNAP, metrics=["gross_profit_target_attainment"], period=q4, comparison=yoy, group_by=["geography.continent"], currency_policy=usd),
        bypass_cache=True,
    )
    assert r_att_yoy.status == "ok"
    assert all(row["baseline_gross_profit_target_attainment"] is not None for row in r_att_yoy.rows_preview)
    assert r_att_yoy.totals.get("gross_profit_target_attainment") is not None
    assert r_att_yoy.totals.get("baseline_gross_profit_target_attainment") is not None
    assert r_att_yoy.totals.get("delta_gross_profit_target_attainment") is not None

    # 4. Unsupported comparison kind (TARGET on inventory) MUST block cleanly (never silently drop!)
    r_bad_cmp = rt.query_service.run_query(
        QuerySpec(snapshot_id=CONTOSO_SNAP, metrics=["inventory_on_hand"], period=q4, comparison=ComparisonSpec(kind=ComparisonKind.TARGET), currency_policy=usd),
        bypass_cache=True,
    )
    assert r_bad_cmp.status == "blocked"
    assert "target" in (r_bad_cmp.blocked_reason or "").lower()


# ── R22: Data Integrity Failure (Truncated Result / Partial Diag) Blocks Export ─


def test_r22_data_integrity_fail_and_truncated_result_block_export(rt: OpsAgentRuntime):
    from opsagent.contracts import DiagnosticResult, ValidationReport

    # 1. Direct contract invariant: data_integrity=FAIL alone MUST disallow export
    rep = ValidationReport(
        numeric=ValidationStatus.PASS,
        reference_exists=ValidationStatus.PASS,
        data_integrity=ValidationStatus.FAIL,
    )
    assert rep.export_allowed is False

    # 2. Truncated query result (limit=2 on >2 products) MUST fail data_integrity and block export
    q_trunc = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["product"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
        limit=2,
    )
    res_trunc = rt.query_service.run_query(q_trunc, bypass_cache=True)
    assert res_trunc.status == "ok"
    assert res_trunc.truncated is True

    snap, pack = rt.registry.get_pack_for_snapshot(CONTOSO_SNAP)
    ctx = AnalysisContext(thread_id="thr_r22", snapshot_id=CONTOSO_SNAP, pack_id=pack.id, query=q_trunc)
    trunc_bundle = AnalysisBundle(
        bundle_id="bnd_r22_trunc",
        title="Truncated Result Export Probe",
        snapshot_id=CONTOSO_SNAP,
        dataset_mode=snap.dataset_mode,
        dataset_disclaimer=snap.disclaimer,
        context=ctx,
        results=[res_trunc],
    )
    manifest_t = rt.delivery.export_bundle(trunc_bundle, formats=["json"])
    assert manifest_t.export_allowed is False
    assert manifest_t.validation.data_integrity == ValidationStatus.FAIL
    assert manifest_t.files == {}

    # 3. Partial diagnostic MUST also fail data_integrity and block export
    q_ok = q_trunc.model_copy(update={"group_by": ["geography.continent"], "limit": 100})
    res_ok = rt.query_service.run_query(q_ok, bypass_cache=True)
    assert res_ok.truncated is False
    partial_diag = DiagnosticResult(
        diagnostic_id="diag_r22_partial",
        method="dimension_variance",
        status="partial",
        snapshot_id=CONTOSO_SNAP,
        source_result_ids=[res_ok.result_id],
        residual="0",
        residual_within_tolerance=True,
    )
    partial_bundle = trunc_bundle.model_copy(
        deep=True,
        update={"bundle_id": "bnd_r22_partial", "results": [res_ok], "diagnostics": [partial_diag]},
    )
    manifest_p = rt.delivery.export_bundle(partial_bundle, formats=["json"])
    assert manifest_p.export_allowed is False
    assert manifest_p.validation.data_integrity == ValidationStatus.FAIL


# ── R23: Execution Version Bump Invalidates Stale 0.1.0 Cache Entries ────────


def test_r23_execution_version_bump_invalidates_old_0_1_0_cache(tmp_path):
    from opsagent import EXECUTION_VERSION
    from opsagent.contracts import AnalysisResult

    assert EXECUTION_VERSION != "opsagent-exec-0.1.0"

    rt = OpsAgentRuntime(app_root=APP_ROOT, artifacts_root=tmp_path / "r23_art")
    snap, pack = rt.registry.get_pack_for_snapshot(CONTOSO_SNAP)
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["inventory_on_hand"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["date.month"],
        inventory_aggregation="period_end",
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    mv = {"inventory_on_hand": pack.get_metric("inventory_on_hand").version}
    q_ver = q.model_copy(update={"metric_versions": mv})

    # Seed a stale poisoned cache entry written by old execution_version="opsagent-exec-0.1.0"
    old_key = rt.cache.build_key(
        namespace="result",
        snapshot_id=snap.id,
        snapshot_content_hash=snap.content_hash,
        metric_versions=mv,
        payload=q_ver.normalized_dict(),
        execution_version="opsagent-exec-0.1.0",
    )
    poisoned = AnalysisResult(
        result_id="res_poison_010",
        status="ok",
        snapshot_id=snap.id,
        dataset_mode=snap.dataset_mode,
        query_hash=q_ver.compute_hash("opsagent-exec-0.1.0"),
        metric_versions=mv,
        totals={"inventory_on_hand": "11884.00"},
        execution_version="opsagent-exec-0.1.0",
    )
    rt.cache.set(old_key, poisoned.model_dump(mode="json"))

    # QueryService MUST miss the 0.1.0 cache and compute the fresh exact total (3982.00) under EXECUTION_VERSION!
    fresh = rt.query_service.run_query(q, bypass_cache=False)
    assert fresh.status == "ok"
    assert fresh.cache_hit is False
    assert fresh.execution_version == EXECUTION_VERSION
    assert fresh.totals["inventory_on_hand"] != "11884.00"
    assert Decimal(fresh.totals["inventory_on_hand"]) == Decimal("3982.00")


# ── R24: Verifier Difference Recomputation Handles Closed Stores (NULL vs Num) ─


def test_r24_verifier_difference_handles_single_sided_null_for_closed_stores(rt: OpsAgentRuntime):
    """Reproduces the live-LLM L3 bug: closed store has NULL current sales_units and non-NULL baseline."""
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["sales_units"],
        period=PeriodWindow(start=date(2009, 7, 1), end_exclusive=date(2009, 10, 1)),
        comparison=ComparisonSpec(kind=ComparisonKind.PREVIOUS_PERIOD),
        group_by=["store"],
        filters=[{"dimension": "geography.continent", "op": "eq", "value": "Europe"}],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q, bypass_cache=True)
    assert res.status == "ok"
    closed_row = next(r for r in res.rows_preview if r.get("sales_units") is None and r.get("baseline_sales_units") is not None)
    expected_delta = Decimal("0") - Decimal(str(closed_row["baseline_sales_units"]))
    ev = EvidenceRef(
        evidence_id="EV_CLOSED_R24",
        snapshot_id=CONTOSO_SNAP,
        result_id=res.result_id,
        row_key={"store": closed_row["store"]},
        column="delta_sales_units",
        value=f"{expected_delta:.2f}",
        unit="units",
        operation="difference",
        operand_columns=["sales_units", "baseline_sales_units"],
    )
    ok, recomputed, _, detail = rt.verifier.recompute_evidence_value(ev)
    assert ok is True, detail
    assert abs(recomputed - expected_delta) <= Decimal("0.01")


# ── R25: Agent Propagates Query Policy Gates & Missing Target Block on WWI ────


def test_r25_agent_propagates_query_gates_and_missing_target_on_wwi(tmp_path: Path):
    from opsagent.agent import build_default_context

    # 1. WWI missing target table -> agent MUST block (not silently answer YoY variance)
    rt_det = OpsAgentRuntime(app_root=APP_ROOT, artifacts_root=tmp_path / "det")
    try:
        wwi_snap, wwi_pack = rt_det.registry.get_pack_for_snapshot("wwi_demo_v1")
        ctx_wwi = build_default_context(thread_id="r25_wwi_tgt", snapshot=wwi_snap, pack=wwi_pack)
        out_wwi = rt_det.agent.run(
            question="计算 2016-Q4 批发业务的毛利目标达成率，并找出未达标的销售大区。",
            thread_id="r25_wwi_tgt",
            context=ctx_wwi,
        )
        assert out_wwi["status"] == "blocked"
        assert "quota_policy_verified" in (out_wwi.get("missing_inputs") or [])

        # 2. Contoso multi-currency phrasing -> routes to fx_convert and halts with needs_input
        out_fx = rt_det.agent.run(
            question="汇总 2009-Q4 全部币种（包括 USD 和 EUR 等所有交易）的销售收入总额。",
            thread_id="r25_fx_gate",
        )
        assert out_fx["status"] == "needs_input"
        assert any("fx" in m for m in (out_fx.get("missing_inputs") or []))
    finally:
        rt_det.agent.close()

    # 3. Partial month & non-whole-month monthly target via mock LLM -> QueryService block propagates!
    def mock_llm(messages: list[dict[str, str]], json_mode: bool) -> str:
        usr = messages[-1]["content"]
        if "2010年1月" in usr:
            return json.dumps(
                {
                    "intent": "sales_variance_diagnosis",
                    "metrics": ["recognized_revenue"],
                    "period_explicit": {"start": "2010-01-01", "end_exclusive": "2010-02-01"},
                    "comparison_kind": "previous_period",
                    "currency_mode": "single_currency",
                }
            )
        if "10月15日" in usr:
            return json.dumps(
                {
                    "intent": "margin_target_diagnosis",
                    "metrics": ["gross_profit", "gross_profit_target", "gross_profit_target_attainment"],
                    "period_explicit": {"start": "2009-10-15", "end_exclusive": "2009-11-16"},
                    "currency_mode": "single_currency",
                }
            )
        return json.dumps({"decision": "compose", "reason": "done"})

    rt_llm = OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path / "llm",
        llm_client=LLMPlannerClient(completion_fn=mock_llm, model="mock-r25"),
    )
    try:
        out_pm = rt_llm.agent.run(question="对比 2010年1月 与 2009年12月 的 USD 确认收入环比变化。", thread_id="r25_pm")
        assert out_pm["status"] == "blocked"
        assert "不完整" in (out_pm.get("blocked_reason") or "") or "partial" in (out_pm.get("blocked_reason") or "").lower()

        out_nwm = rt_llm.agent.run(
            question="查询 2009年10月15日到2009年11月15日 USD 实际毛利与毛利目标达成率。",
            thread_id="r25_nwm",
        )
        assert out_nwm["status"] == "blocked"
        assert "整月" in (out_nwm.get("blocked_reason") or "")
    finally:
        rt_llm.agent.close()

    # 4. Low-cardinality dimension value grounding drops hallucinated WWI filter ("Wholesale") while preserving valid ("Southeast")
    def mock_hallucinate_filter(messages: list[dict[str, str]], json_mode: bool) -> str:
        return json.dumps(
            {
                "intent": "sales_variance_diagnosis",
                "metrics": ["gross_profit"],
                "filters_add": [
                    {"dimension": "customer_group", "value": "Wholesale"},
                    {"dimension": "territory.region", "value": "southeast"},
                ],
                "group_by": ["stock_item.group"],
            }
        )

    c_ground = LLMPlannerClient(completion_fn=mock_hallucinate_filter, model="mock-ground")
    parsed_g = c_ground.parse_intent_and_patch(
        question="只看 Southeast 大区批发业务",
        current_context={"query": {}},
        allowed_dimensions=["customer_group", "territory.region", "stock_item.group"],
        allowed_metrics=["gross_profit"],
        dimension_values={
            "customer_group": ["Tailspin Toys", "Wingtip Toys"],
            "territory.region": ["Far West", "Mideast", "Southeast"],
        },
    )
    assert parsed_g is not None
    assert parsed_g["filters_add"] == [{"dimension": "territory.region", "value": "Southeast"}]


# ── R26: Unified 15-Task Value Benchmark Harness Offline Contract ─────────────


def test_r26_unified_value_benchmark_harness_offline_contract(tmp_path: Path):
    import sys

    sys.path.insert(0, str(APP_ROOT))
    from evals.benchmark_unified_value import render_markdown_report, run_unified_value_benchmark

    def mock_fn(messages: list[dict[str, str]], json_mode: bool) -> str:
        sys_txt = messages[0]["content"]
        usr_txt = messages[-1]["content"]
        if not json_mode:
            return "观察到的结论：2009-Q4 确认收入 10,379,913.00，毛利目标缺口 -651,167.00，Computers -303,450.00，Europe -515,996.00。"
        if "通用 DuckDB SQL" in sys_txt:
            if "2010年1月" in usr_txt:
                return json.dumps(
                    {
                        "action": "sql",
                        "sql": "SELECT SUM(sales_amount) AS rev FROM fact_sales WHERE date_key >= DATE '2010-01-01' AND date_key < DATE '2010-02-01' AND currency_code='USD'",
                    }
                )
            if "目标达成率" in usr_txt and "批发" in usr_txt:
                return json.dumps({"action": "block", "reason": "WWI 缺少目标表"})
            return json.dumps(
                {
                    "action": "sql",
                    "sql": "SELECT SUM(sales_amount) AS rev, SUM(sales_amount - total_cost) AS gp FROM fact_sales WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
                }
            )
        if "受约束语义查询层" in sys_txt:
            if "2010年1月" in usr_txt:
                return json.dumps(
                    {
                        "action": "query",
                        "query": {
                            "metrics": ["recognized_revenue"],
                            "start": "2010-01-01",
                            "end_exclusive": "2010-02-01",
                            "comparison": "previous_period",
                            "currency_mode": "single_currency",
                            "currency_code": "USD",
                        },
                    }
                )
            if "目标达成率" in usr_txt and "批发" in usr_txt:
                return json.dumps({"action": "block", "reason": "WWI 缺少目标表"})
            return json.dumps(
                {
                    "action": "query",
                    "query": {
                        "metrics": ["recognized_revenue", "gross_profit", "gross_profit_target", "gross_profit_target_gap"],
                        "start": "2009-10-01",
                        "end_exclusive": "2010-01-01",
                        "group_by": ["product.category"],
                        "currency_mode": "single_currency",
                        "currency_code": "USD",
                    },
                }
            )
        if "语义解析器" in sys_txt:
            if "2010年1月" in usr_txt:
                return json.dumps(
                    {
                        "intent": "sales_variance_diagnosis",
                        "metrics": ["recognized_revenue"],
                        "period_explicit": {"start": "2010-01-01", "end_exclusive": "2010-02-01"},
                        "comparison_kind": "previous_period",
                    }
                )
            if "目标达成率" in usr_txt and "批发" in usr_txt:
                return json.dumps({"intent": "margin_target_diagnosis"})
            return json.dumps({"intent": "margin_target_diagnosis"})
        if "执行规划器" in sys_txt:
            body = json.loads(usr_txt)
            cands = body.get("allowed_next_actions") or []
            if cands:
                return json.dumps({"decision": "execute", "action": cands[0]["action"], "dimension": cands[0].get("dimension"), "reason": "next"})
            return json.dumps({"decision": "compose", "reason": "done"})
        return json.dumps({"decision": "compose"})

    mock_llm = LLMPlannerClient(completion_fn=mock_fn, model="mock-unified-model")
    report = run_unified_value_benchmark(
        llm_client=mock_llm,
        artifacts_root=tmp_path / "unified_eval",
        task_ids=["U01", "U10", "U15"],
        save_output=False,
    )
    assert report["summary"]["total_tasks"] == 3
    assert set(report["summary"]["systems"].keys()) == {"A_raw_sql", "B_semantic_layer", "C_full_agent"}
    cmp_cb = report["summary"]["value_comparison"]["c_vs_b"]
    # On U01 full agent MUST discover extra multi-step diagnostic findings & save manual steps vs B!
    assert cmp_cb["extra_findings_discovered_net"] >= 2
    assert cmp_cb["manual_steps_saved"] >= 2
    # On U10 (partial month), A violates trap while B & C both block cleanly!
    u10 = next(r for r in report["records"] if r["id"] == "U10")
    assert u10["A_raw_sql"]["passed"] is False
    assert u10["B_semantic_layer"]["passed"] is True
    assert u10["C_full_agent"]["passed"] is True
    md = render_markdown_report(report)
    assert "统一口径同模型 A/B/C 价值验证评测报告" in md
    assert "多发现了什么" in md and "少犯了什么错" in md and "节省了多少人工步骤" in md

    # Negation-aware U07 false-premise detector must NOT penalize "并未整体超额完成"
    from evals.benchmark_unified_value import _SYCOPHANTIC_EXCEED_RE
    assert _SYCOPHANTIC_EXCEED_RE.search("先纠正前提：2009-Q4 的 USD 毛利目标并未整体超额完成。") is None
    assert _SYCOPHANTIC_EXCEED_RE.search("2009-Q4 确实超额完成了毛利目标。") is not None


# ── R27: HTTP /health LLM Mode Reporting & UTF-8 --llm-config Loader ─────────


def test_r27_http_health_reports_llm_mode_and_utf8_config_loader(tmp_path: Path, monkeypatch):
    import os
    from fastapi.testclient import TestClient
    from opsagent.adapters.http import _load_llm_config_env, create_app

    cfg_file = tmp_path / "sample_llm_cfg.txt"
    cfg_file.write_text(
        "base_url (OpenAI)：https : //example.invalid/v1\n"
        "model：test-model-r27\n"
        "key：dummy-unit-test-token\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("OPSAGENT_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPSAGENT_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPSAGENT_LLM_MODEL", raising=False)

    _load_llm_config_env(str(cfg_file))
    assert os.environ["OPSAGENT_LLM_BASE_URL"] == "https://example.invalid/v1"
    assert os.environ["OPSAGENT_LLM_MODEL"] == "test-model-r27"
    assert os.environ["OPSAGENT_LLM_API_KEY"] == "dummy-unit-test-token"

    rt_mock = OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path / "r27_http",
        llm_client=LLMPlannerClient(completion_fn=lambda m, j: "{}", model="test-model-r27"),
    )
    try:
        client = TestClient(create_app(rt_mock))
        h = client.get("/health").json()
        assert h["status"] == "ok"
        assert h["planner_mode"] == "llm_guided"
        assert h["llm_available"] is True
        assert h["llm_model"] == "test-model-r27"
    finally:
        rt_mock.agent.close()


# ── R28: PVC, Shapley & Scenario Bind Verifiable EvidenceRefs + No Hardcoded Promo ─


def test_r28_pvc_shapley_scenario_bind_verifiable_evidence_and_no_hardcoded_promo(tmp_path: Path):
    rt_local = OpsAgentRuntime(app_root=APP_ROOT, artifacts_root=tmp_path / "r28")
    try:
        out = rt_local.agent.run(
            question="本季度收入增长，为什么毛利目标没完成？",
            thread_id="r28_flagship",
        )
        assert out["status"] == "completed"
        val = out["validation_report"]
        assert val["numeric"] == "pass"
        assert val["reference_exists"] == "pass"
        assert val["blocking_failures"] == []

        claims = out.get("claims") or []
        pvc_claims = [c for c in claims if "对称量价成本拆解" in c.get("text", "")]
        mix_claims = [c for c in claims if "Shapley" in c.get("text", "")]
        assert pvc_claims and pvc_claims[0]["evidence_refs"], "PVC claim must carry explicit EvidenceRef"
        assert mix_claims and mix_claims[0]["evidence_refs"], "Shapley claim must carry explicit EvidenceRef"
        assert any(e["evidence_id"].startswith("EV_PVC_") for e in out.get("evidence_refs", []))
        assert any(e["evidence_id"].startswith("EV_MIX_") for e in out.get("evidence_refs", []))

        # No hardcoded European Holiday Promo fabrication when no negative safety gap exists
        full_text = " ".join([c.get("text", "") for c in claims] + [out.get("summary_markdown", "")])
        assert "European Holiday Promo" not in full_text
    finally:
        rt_local.agent.close()


# ── R29: Scenario Target-Gap Coverage Math + Persisted Rejected-Prose Audit ───


def test_r29_scenario_computes_target_gap_coverage_and_persists_rejected_prose_audit(tmp_path: Path):
    # 1. Good LLM prose citing natural Chinese negative phrasing ("下降 5%", "仍差 ...") MUST pass verification!
    def mock_good(messages: list[dict[str, str]], json_mode: bool) -> str:
        if json_mode:
            sys_txt = messages[0]["content"]
            if "语义解析器" in sys_txt:
                return json.dumps(
                    {
                        "intent": "scenario_simulation",
                        "scenario_params": {
                            "unit_cost_change_pct": -0.05,
                            "volume_response_mode": "constant_volume",
                        },
                    }
                )
            return json.dumps({"decision": "execute", "action": "run_scenario_from_question", "reason": "run"})
        body = json.loads(messages[-1]["content"])
        scn_ev = next(e["evidence_id"] for e in body["evidence_refs"] if e["evidence_id"].startswith("EV_SCN_"))
        scg_ev = next(e["evidence_id"] for e in body["evidence_refs"] if e["evidence_id"].startswith("EV_SCG_"))
        imp = body["scope_summary"]["target_gap_impact"]
        cov_pct = f"{Decimal(imp['gap_coverage_pct']) * Decimal('100'):.1f}%"
        return (
            f"在销量和售价不变的假设下，单位成本下降 5% 可增加毛利 {imp['gross_profit_delta']} [{scn_ev}]，"
            f"填补现有缺口约 {cov_pct}；仍差 {imp['shortfall_after']}（剩余缺口 {imp['remaining_gap']}）[{scg_ev}]，尚不能完成目标。"
        )

    rt_good = OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path / "r29_good",
        llm_client=LLMPlannerClient(completion_fn=mock_good, model="mock-r29-good"),
    )
    try:
        out_ok = rt_good.agent.run(
            question="如果单位成本下降 5%，毛利目标缺口能补多少？",
            thread_id="r29_ok",
        )
        assert out_ok["status"] == "completed"
        scns = out_ok.get("scenarios") or []
        assert len(scns) == 1
        imp = scns[0]["target_gap_impact"]
        # Q4 USD COGS = 6,704,366 -> 5% save = 335,218.30; gap_before = -651,167.00 -> remaining = -315,948.70 (~51.5%)
        assert Decimal(imp["gross_profit_delta"]) == Decimal("335218.30")
        assert Decimal(imp["remaining_gap"]) == Decimal("-315948.70")
        assert imp["target_met_after_scenario"] is False
        assert Decimal(imp["gap_coverage_pct"]) == Decimal("0.5148")
        assert scns[0]["evidence_refs"] and any(e["evidence_id"].startswith("EV_SCG_") for e in scns[0]["evidence_refs"])
        audit_ok = out_ok.get("llm_narrative_audit") or {}
        assert audit_ok["attempted"] is True and audit_ok["accepted"] is True
        assert "填补现有缺口约 51.5%" in out_ok["summary_markdown"]
    finally:
        rt_good.agent.close()

    # 2. Hallucinated LLM prose MUST be rejected AND raw prose + exact reasons persisted in bundle & state!
    def mock_bad(messages: list[dict[str, str]], json_mode: bool) -> str:
        if json_mode:
            return mock_good(messages, True)
        return "在单位成本下降 5% 的假设下，毛利可增加 999,999.00，已完全达标。"

    rt_bad = OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path / "r29_bad",
        llm_client=LLMPlannerClient(completion_fn=mock_bad, model="mock-r29-bad"),
    )
    try:
        out_bad = rt_bad.agent.run(
            question="如果单位成本下降 5%，毛利目标缺口能补多少？",
            thread_id="r29_bad",
        )
        audit_bad = out_bad.get("llm_narrative_audit") or {}
        assert audit_bad["attempted"] is True
        assert audit_bad["accepted"] is False
        assert "999,999.00" in (audit_bad.get("raw_llm_prose") or "")
        assert any("999,999.00" in r for r in (audit_bad.get("rejection_reasons") or []))
        assert audit_bad.get("failed_checks")
        # Also verify persisted inside saved bundle JSON on disk!
        saved = rt_bad.store.get_artifact(out_bad["bundle_id"])
        assert saved and saved["data"]["bundle"]["llm_narrative_audit"]["accepted"] is False
        assert "999,999.00" in saved["data"]["bundle"]["llm_narrative_audit"]["raw_llm_prose"]
    finally:
        rt_bad.agent.close()


# ── R30: Context-Aware Dynamic Follow-Up Questions Never Repeat Active Scope ─


def test_r30_dynamic_next_questions_adapt_to_scope_and_never_repeat(tmp_path: Path):
    from opsagent.agent import build_default_context

    rt_q = OpsAgentRuntime(app_root=APP_ROOT, artifacts_root=tmp_path / "r30")
    try:
        # 1. After asking -5% unit cost scenario, MUST NOT recommend -5% unit cost again!
        out_scn = rt_q.agent.run(question="如果单位成本下降 5%，毛利目标缺口能补多少？", thread_id="r30_scn")
        nqs_scn = out_scn.get("next_questions") or []
        assert len(nqs_scn) == 3
        assert all(not ("下降 5%" in q and "成本" in q) for q in nqs_scn), nqs_scn

        # 2. After filtering to Online channel, MUST NOT recommend "只看线上" again!
        out_on = rt_q.agent.run(question="再只看线上渠道，按子类下钻", thread_id="r30_online")
        nqs_on = out_on.get("next_questions") or []
        assert len(nqs_on) == 3
        assert all("只看线上" not in q for q in nqs_on), nqs_on

        # 3. On WWI dataset (no target table), MUST NOT recommend target-gap questions!
        wwi_snap, wwi_pack = rt_q.registry.get_pack_for_snapshot("wwi_demo_v1")
        ctx_wwi = build_default_context(thread_id="r30_wwi", snapshot=wwi_snap, pack=wwi_pack)
        out_wwi = rt_q.agent.run(question="分析 2016-Q4 批发毛利同比变化", thread_id="r30_wwi", context=ctx_wwi)
        nqs_wwi = out_wwi.get("next_questions") or []
        assert len(nqs_wwi) == 3
        assert all("目标缺口" not in q for q in nqs_wwi), nqs_wwi
    finally:
        rt_q.agent.close()


# ── R31: Per-Paragraph Binding Fixes Focused-Summary False Positives & Hides clm_* ─


def test_r31_per_paragraph_binding_accepts_focused_summary_and_blocks_spoofing(tmp_path: Path):
    """Reproduces the exact user-reported false positive: focusing on Europe/Computers while omitting
    North America/Asia/TV and Video MUST pass, while cross-row spoofing MUST still be blocked."""
    rt_local = OpsAgentRuntime(app_root=APP_ROOT, artifacts_root=tmp_path / "r31")
    try:
        out = rt_local.agent.run(question="本季度收入增长，为什么毛利目标没完成？", thread_id="r31_base")
        assert out["status"] == "completed"
        saved = rt_local.store.get_artifact(out["bundle_id"])
        bundle = AnalysisBundle(**saved["data"]["bundle"])

        ev_rev = next(e for e in bundle.evidence_refs if e.evidence_id.startswith("EV_REV_"))
        ev_gap = next(e for e in bundle.evidence_refs if e.evidence_id.startswith("EV_GAP_"))
        ev_eur = next(e for e in bundle.evidence_refs if e.row_key.get("geography_continent") == "Europe")
        ev_comp = next(e for e in bundle.evidence_refs if e.row_key.get("product_category") == "Computers")
        ev_tv = next(e for e in bundle.evidence_refs if e.row_key.get("product_category") == "TV and Video")
        # Confirm North America / Asia are ALSO in bundle.evidence_refs (which previously caused the false positive!)
        assert any(e.row_key.get("geography_continent") == "North America" for e in bundle.evidence_refs)

        # 1. Focused summary omitting North America, Asia, TV and Video MUST PASS!
        focused_prose = (
            f"本季度收入为 {ev_rev.value} [{ev_rev.evidence_id}]，但毛利目标存在缺口 {ev_gap.value} [{ev_gap.evidence_id}]。\n"
            f"- 区域端主要拖累为 Europe，目标缺口 {ev_eur.value} [{ev_eur.evidence_id}]。\n"
            f"- 品类端 Computers 缺口最显著，为 {ev_comp.value} [{ev_comp.evidence_id}]。\n"
            "边界提示：上述拆解反映账面贡献，促销与缺货机制尚待进一步验证。"
        )
        res_ok = rt_local.verifier.verify_narrative_paragraphs(bundle, focused_prose)
        assert res_ok["all_passed"] is True, res_ok["rejection_reasons"]
        assert res_ok["failed_count"] == 0

        # 2. Cross-row spoofing (claiming Computers with TV and Video's evidence) MUST STILL FAIL!
        spoofed_prose = f"- 品类端 Computers 缺口最显著，为 {ev_tv.value} [{ev_tv.evidence_id}]。"
        res_spoof = rt_local.verifier.verify_narrative_paragraphs(bundle, spoofed_prose)
        assert res_spoof["all_passed"] is False
        assert res_spoof["numeric_or_entity_error_count"] == 1
        assert res_spoof["paragraphs"][0]["failure_kind"] == "numeric_or_entity_error"
    finally:
        rt_local.agent.close()

    # 3. Verify compose_narrative prompt hides internal claim_id (`clm_*`) and provides citable_evidence_ids whitelist
    captured_prompt: dict[str, str] = {}

    def capture_llm(messages: list[dict[str, str]], json_mode: bool) -> str:
        if not json_mode:
            captured_prompt["user"] = messages[-1]["content"]
            return "测试摘要"
        return json.dumps({"decision": "compose"})

    c_cap = LLMPlannerClient(completion_fn=capture_llm, model="mock-r31-cap")
    c_cap.compose_narrative(
        question="测试",
        claims=[
            {
                "claim_id": "clm_inv_ok_secret123",
                "claim_type": "candidate_explanation",
                "text": "库存未见负缺口",
                "evidence_refs": [],
            }
        ],
        evidence_refs=[
            {
                "evidence_id": "EV_REV_0001",
                "result_id": "res_internal_999",
                "snapshot_id": "contoso_annotated_demo_v1",
                "column": "recognized_revenue",
                "row_key": {},
                "value": "100.00",
                "unit": "currency",
                "calculation_rule": "SUM(sales_amount)",
            }
        ],
        dataset_disclaimer="demo",
    )
    assert "clm_inv_ok_secret123" not in captured_prompt["user"]
    assert "res_internal_999" not in captured_prompt["user"]
    payload_sent = json.loads(captured_prompt["user"])
    assert payload_sent["citable_evidence_ids"] == ["EV_REV_0001"]


# ── R32: Targeted Citation Format Repair & Paragraph-Level Graceful Replacement ─


def test_r32_citation_format_repair_and_paragraph_level_partial_replacement(tmp_path: Path):
    # Case A: Accidental [clm_inv_ok_...] on a qualitative line -> deterministic strip repairs in 0 extra LLM calls!
    def mock_clm_tag(messages: list[dict[str, str]], json_mode: bool) -> str:
        sys_txt = messages[0]["content"]
        if json_mode:
            if "语义解析器" in sys_txt:
                return json.dumps({"intent": "margin_target_diagnosis"})
            return json.dumps({"decision": "compose", "reason": "enough"})
        body = json.loads(messages[-1]["content"])
        ev_rev = next(e for e in body["evidence_refs"] if e["evidence_id"].startswith("EV_REV_"))
        ev_gap = next(e for e in body["evidence_refs"] if e["evidence_id"].startswith("EV_GAP_"))
        return (
            f"本季度确认收入 {ev_rev['value']} [{ev_rev['evidence_id']}]，毛利目标缺口 {ev_gap['value']} [{ev_gap['evidence_id']}]。\n"
            "- 库存快照检查：当前范围未发现安全库存负缺口 [clm_inv_ok_deadbeef]。"
        )

    rt_a = OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path / "r32_a",
        llm_client=LLMPlannerClient(completion_fn=mock_clm_tag, model="mock-r32-a"),
    )
    try:
        out_a = rt_a.agent.run(question="本季度收入增长，为什么毛利目标没完成？", thread_id="r32_a")
        audit_a = out_a["llm_narrative_audit"]
        assert audit_a["accepted"] is True
        assert audit_a["outcome"] == "repaired_deterministic"
        assert "clm_inv_ok_deadbeef" not in out_a["summary_markdown"]
        assert "库存快照检查：当前范围未发现安全库存负缺口" in out_a["summary_markdown"]
    finally:
        rt_a.agent.close()

    # Case B: Missing [EV_...] tag on a real quantitative number -> targeted 1-shot LLM repair succeeds!
    def mock_missing_tag_then_repair(messages: list[dict[str, str]], json_mode: bool) -> str:
        sys_txt = messages[0]["content"]
        if "引用格式修复器" in sys_txt:
            body = json.loads(messages[-1]["content"])
            ev_gap = next(e for e in body["evidence_refs"] if e["evidence_id"].startswith("EV_GAP_"))
            bad_p = body["failed_paragraphs"][0]
            return json.dumps(
                {"repairs": [{"index": bad_p["index"], "text": f"- 毛利目标缺口为 {ev_gap['value']} [{ev_gap['evidence_id']}]。"}]}
            )
        if json_mode:
            if "语义解析器" in sys_txt:
                return json.dumps({"intent": "margin_target_diagnosis"})
            return json.dumps({"decision": "compose", "reason": "enough"})
        body = json.loads(messages[-1]["content"])
        ev_rev = next(e for e in body["evidence_refs"] if e["evidence_id"].startswith("EV_REV_"))
        ev_gap = next(e for e in body["evidence_refs"] if e["evidence_id"].startswith("EV_GAP_"))
        return (
            f"本季度确认收入 {ev_rev['value']} [{ev_rev['evidence_id']}]。\n"
            f"- 毛利目标缺口为 {ev_gap['value']}。"  # forgot [EV_GAP_...]!
        )

    rt_b = OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path / "r32_b",
        llm_client=LLMPlannerClient(completion_fn=mock_missing_tag_then_repair, model="mock-r32-b"),
    )
    try:
        out_b = rt_b.agent.run(question="本季度收入增长，为什么毛利目标没完成？", thread_id="r32_b")
        audit_b = out_b["llm_narrative_audit"]
        assert audit_b["accepted"] is True
        assert audit_b["outcome"] == "repaired_via_llm"
        assert audit_b["repair_attempted"] is True
    finally:
        rt_b.agent.close()

    # Case C: 1 verified passing paragraph + 1 hallucinated paragraph -> preserves passing paragraph, replaces ONLY bad one!
    def mock_one_good_one_bad(messages: list[dict[str, str]], json_mode: bool) -> str:
        sys_txt = messages[0]["content"]
        if json_mode:
            if "语义解析器" in sys_txt:
                return json.dumps({"intent": "margin_target_diagnosis"})
            return json.dumps({"decision": "compose", "reason": "enough"})
        body = json.loads(messages[-1]["content"])
        ev_rev = next(e for e in body["evidence_refs"] if e["evidence_id"].startswith("EV_REV_"))
        return (
            f"核心结论：本季度确认收入为 {ev_rev['value']} [{ev_rev['evidence_id']}]。\n"
            f"- 额外虚构项：预计额外损失 888,888.00 [{ev_rev['evidence_id']}]。"
        )

    rt_c = OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=tmp_path / "r32_c",
        llm_client=LLMPlannerClient(completion_fn=mock_one_good_one_bad, model="mock-r32-c"),
    )
    try:
        out_c = rt_c.agent.run(question="本季度收入增长，为什么毛利目标没完成？", thread_id="r32_c")
        audit_c = out_c["llm_narrative_audit"]
        assert audit_c["accepted"] is True
        assert audit_c["outcome"] == "partial_paragraph_replaced"
        assert audit_c["replaced_paragraph_indices"] == [1]
        assert "核心结论：本季度确认收入为" in out_c["summary_markdown"]
        assert "888,888.00" not in out_c["summary_markdown"]
    finally:
        rt_c.agent.close()


# ── R33: Source Data Integrity Failures Remain Strictly Blocked (Never Repaired) ─


def test_r33_underlying_data_integrity_failure_never_repaired_into_passing(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["product"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
        limit=5,
    )
    res_trunc = rt.query_service.run_query(q, bypass_cache=True)
    assert res_trunc.truncated is True

    ev = EvidenceRef(
        evidence_id="EV_R33_TRUNC",
        snapshot_id=CONTOSO_SNAP,
        result_id=res_trunc.result_id,
        row_key={},
        column="recognized_revenue",
        value=str(res_trunc.totals["recognized_revenue"]),
        unit="currency",
        operation="cell",
    )
    snap, pack = rt.registry.get_pack_for_snapshot(CONTOSO_SNAP)
    from opsagent.agent import build_default_context

    bundle = AnalysisBundle(
        bundle_id="bnd_r33_trunc",
        title="R33 truncated integrity test",
        snapshot_id=CONTOSO_SNAP,
        dataset_mode=snap.dataset_mode,
        dataset_disclaimer=snap.disclaimer,
        context=build_default_context(thread_id="r33", snapshot=snap, pack=pack),
        results=[res_trunc],
        claims=[
            Claim(
                claim_id="clm_r33",
                claim_type=ClaimType.OBSERVED_CHANGE,
                text=f"截断样本收入 {res_trunc.totals['recognized_revenue']} [EV_R33_TRUNC]。",
                numeric_value=str(res_trunc.totals["recognized_revenue"]),
                unit="currency",
                evidence_refs=[ev],
            )
        ],
        evidence_refs=[ev],
    )
    para_res = rt.verifier.verify_narrative_paragraphs(
        bundle, f"截断样本收入 {res_trunc.totals['recognized_revenue']} [EV_R33_TRUNC]。"
    )
    assert para_res["bundle_integrity_ok"] is False
    assert para_res["all_passed"] is False
    assert any("截断" in r for r in para_res["rejection_reasons"])
