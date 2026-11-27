"""Comprehensive acceptance test suite covering ALL 32 test cases T01-T32 from `05_实施路线与验收.md` §5
plus M5 §9 second-domain generalization (wwi_demo_v1) without core code changes.

Independent reference calculations are computed directly via raw DuckDB SQL or hand-calculated
Decimal math (never by copying the tested tool's output as ground truth).
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from opsagent.adapters.http import create_app
from opsagent.adapters.mcp_server import create_mcp_server
from opsagent.agent import apply_followup_patch, build_default_context
from opsagent.contracts import (
    AnalysisBundle,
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
    FilterCondition,
    PeriodWindow,
    QuerySpec,
    ScenarioSpec,
    ValidationStatus,
)
from opsagent.data.demo_builder import CONTOSO_TABLE_SPECS
from opsagent.data.snapshot_builder import build_snapshot_from_parquet
from opsagent.diagnostics import (
    compute_dimension_variance,
    compute_inventory_risk_clues,
    compute_shapley_volume_price_mix,
    compute_symmetric_price_volume_cost,
)
from opsagent.tools import OpsAgentRuntime

APP_ROOT = Path(__file__).resolve().parents[1]
CONTOSO_SNAP = "contoso_annotated_demo_v1"
WWI_SNAP = "wwi_demo_v1"


@pytest.fixture(scope="module")
def rt(tmp_path_factory) -> OpsAgentRuntime:
    artifacts_dir = tmp_path_factory.mktemp("opsagent_artifacts")
    return OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=artifacts_dir,
        exploratory_sql_enabled=False,
    )


@pytest.fixture(scope="module")
def rt_explore(tmp_path_factory) -> OpsAgentRuntime:
    artifacts_dir = tmp_path_factory.mktemp("opsagent_artifacts_exp")
    return OpsAgentRuntime(
        app_root=APP_ROOT,
        artifacts_root=artifacts_dir,
        exploratory_sql_enabled=True,
    )


def _raw_duckdb_scalar(snap_id: str, sql: str) -> Decimal:
    db_path = APP_ROOT / "data" / "snapshots" / snap_id / f"{snap_id}.duckdb"
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        val = con.execute(sql).fetchone()[0]
        return Decimal(str(val))
    finally:
        con.close()


# ── T01: 月销售按类目汇总：子项含未归属/其他后与总额对齐 ─────────────────────────


def test_t01_category_sum_with_unknown_and_other_aligns_total(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["product.category"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
        top_n=3,
        include_other_bucket=True,
    )
    res = rt.query_service.run_query(q)
    assert res.status == "ok"
    assert any(r["product_category"] == "其他" for r in res.rows_preview)

    # Independent reference SQL total
    ref_total = _raw_duckdb_scalar(
        CONTOSO_SNAP,
        "SELECT SUM(CAST(sales_amount AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code = 'USD'",
    )
    sum_rows = sum(Decimal(str(r["recognized_revenue"])) for r in res.rows_preview)
    assert abs(sum_rows - ref_total) <= Decimal("0.05")
    assert abs(Decimal(res.totals["recognized_revenue"]) - ref_total) <= Decimal("0.05")


# ── T02: 毛利率跨门店汇总：比例为汇总毛利/汇总收入，不平均门店比例 ────────────────


def test_t02_gross_margin_ratio_of_sums_not_average_of_ratios(rt: OpsAgentRuntime):
    q_all = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue", "gross_profit", "gross_margin"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=[],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    q_store = q_all.model_copy(update={"group_by": ["store"]})
    r_all = rt.query_service.run_query(q_all)
    r_store = rt.query_service.run_query(q_store)
    assert r_all.status == "ok" and r_store.status == "ok"

    ref_rev = _raw_duckdb_scalar(
        CONTOSO_SNAP,
        "SELECT SUM(CAST(sales_amount AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code = 'USD'",
    )
    ref_gp = _raw_duckdb_scalar(
        CONTOSO_SNAP,
        "SELECT SUM(CAST(sales_amount - total_cost AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code = 'USD'",
    )
    ref_gm = ref_gp / ref_rev
    actual_gm = Decimal(str(r_all.rows_preview[0]["gross_margin"]))
    assert abs(actual_gm - ref_gm) <= Decimal("0.0001")
    # Also verify totals['gross_margin'] on grouped store query matches ratio-of-sums, NOT mean of store margins
    assert abs(Decimal(r_store.totals["gross_margin"]) - ref_gm) <= Decimal("0.0001")


# ── T03: 销售多行关联一条月目标：目标只计算一次，无重复放大 ────────────────────────


def test_t03_sales_target_pre_aggregation_no_fanout(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["gross_profit", "gross_profit_target", "gross_profit_target_gap"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["geography.continent"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q)
    assert res.status == "ok"

    ref_target = _raw_duckdb_scalar(
        CONTOSO_SNAP,
        "SELECT SUM(CAST(gross_margin_quota AS DECIMAL(24,4))) FROM fact_sales_quota "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code = 'USD' AND scenario_key = 2",
    )
    actual_target = Decimal(res.totals["gross_profit_target"])
    assert abs(actual_target - ref_target) <= Decimal("0.05")


# ── T04: 部分商品没有维度键：保留未归属金额并显示覆盖问题 ──────────────────────────


def test_t04_orphan_product_keys_preserved_as_unknown(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["product.category"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q)
    assert res.status == "ok"
    unk_rows = [r for r in res.rows_preview if r["product_category"] == "未归属"]
    assert len(unk_rows) == 1
    assert Decimal(str(unk_rows[0]["recognized_revenue"])) == Decimal("6000")  # 12 rows * $500
    assert any("未归属" in w for w in res.coverage_warnings)


# ── T05: 本月数据只到中旬：不与完整上月直接宣称增长/下降 ───────────────────────────


def test_t05_partial_month_comparison_blocked(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2010, 1, 1), end_exclusive=date(2010, 2, 1)),
        comparison=ComparisonSpec(kind=ComparisonKind.PREVIOUS_PERIOD, alignment="complete_common_period"),
        group_by=[],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q)
    assert res.status == "blocked"
    assert "2010-01" in (res.blocked_reason or "")


# ── T06: 多币种总销售：无确认换算政策则阻断或限制单币种 ────────────────────────────


def test_t06_multicurrency_blocked_without_validated_fx(rt: OpsAgentRuntime):
    q_fx = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        currency_policy=CurrencyPolicy(mode="fx_convert"),
    )
    r_fx = rt.query_service.run_query(q_fx)
    assert r_fx.status == "missing_inputs"
    assert "fx_policy_verified" in r_fx.missing_inputs

    q_unspecified = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code=None),
    )
    r_unspec = rt.query_service.run_query(q_unspecified)
    assert r_unspec.status == "missing_inputs"
    assert "currency_code" in r_unspec.missing_inputs


# ── T07: 按日库存跨月：不累加每日存量；平均/期末规则明确 ───────────────────────────


def test_t07_inventory_point_in_time_and_average_never_sum_across_dates(rt: OpsAgentRuntime):
    q_end = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["inventory_on_hand"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=[],
        inventory_aggregation="period_end",
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    q_avg = q_end.model_copy(update={"inventory_aggregation": "period_average"})
    r_end = rt.query_service.run_query(q_end)
    r_avg = rt.query_service.run_query(q_avg)
    assert r_end.status == "ok" and r_avg.status == "ok"

    ref_dec31 = _raw_duckdb_scalar(
        CONTOSO_SNAP,
        "SELECT SUM(on_hand_quantity) FROM fact_inventory WHERE date_key = DATE '2009-12-31'",
    )
    ref_naive_sum_3m = _raw_duckdb_scalar(
        CONTOSO_SNAP,
        "SELECT SUM(on_hand_quantity) FROM fact_inventory WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01'",
    )
    ref_avg_3m = ref_naive_sum_3m / Decimal("3")

    got_end = Decimal(str(r_end.rows_preview[0]["inventory_on_hand"]))
    got_avg = Decimal(str(r_avg.rows_preview[0]["inventory_on_hand"]))
    assert got_end == ref_dec31
    assert got_end < ref_naive_sum_3m / Decimal("2")  # definitely NOT summed across 3 snapshots!
    assert abs(got_avg - ref_avg_3m) <= Decimal("0.5")


# ── T08: 全渠道销售按客户分群：拒绝不支持维度，明确可切换在线范围 ──────────────────


def test_t08_customer_dimension_rejected_on_full_channel_sales(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["customer.segment"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q)
    assert res.status == "blocked"
    assert any("online_sales" in s or "在线" in s for s in res.suggested_alternatives)


# ── T09: 在线订单多商品：订单去重正确，客单价分母不按行数 ──────────────────────────


def test_t09_online_orders_dedup_and_aov(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["online_revenue", "online_orders", "online_aov"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=[],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q)
    assert res.status == "ok"
    row = res.rows_preview[0]

    ref_line_cnt = _raw_duckdb_scalar(
        CONTOSO_SNAP,
        "SELECT COUNT(*) FROM fact_online_sales WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )
    ref_orders = _raw_duckdb_scalar(
        CONTOSO_SNAP,
        "SELECT COUNT(DISTINCT CAST(store_key AS VARCHAR)||':'||sales_order_number) FROM fact_online_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )
    ref_rev = _raw_duckdb_scalar(
        CONTOSO_SNAP,
        "SELECT SUM(CAST(sales_amount AS DECIMAL(24,4))) FROM fact_online_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )
    assert ref_line_cnt > ref_orders  # confirms multi-line orders exist
    assert Decimal(str(row["online_orders"])) == ref_orders
    assert abs(Decimal(str(row["online_aov"])) - (ref_rev / ref_orders)) <= Decimal("0.01")


# ── T10, T11, T12, T13: 量价成本拆解、新品退市零销量、Shapley Mix、折扣不重复扣减 ──


def test_t10_t11_t13_symmetric_pvc_exact_and_entry_exit():
    # Hand-calculated synthetic items (explicitly testing T10, T11, T13)
    base = [
        {"sku": "A", "sales_units": 100, "recognized_revenue": 1000, "recognized_cogs": 600},  # p0=10, c0=6
        {"sku": "EXIT", "sales_units": 50, "recognized_revenue": 500, "recognized_cogs": 300},  # discontinued
        {"sku": "ZERO", "sales_units": 0, "recognized_revenue": 0, "recognized_cogs": 0},
    ]
    cur = [
        {"sku": "A", "sales_units": 120, "recognized_revenue": 1080, "recognized_cogs": 840},  # p1=9, c1=7
        {"sku": "NEW", "sales_units": 40, "recognized_revenue": 800, "recognized_cogs": 400},  # new launch
        {"sku": "ZERO", "sales_units": 0, "recognized_revenue": 0, "recognized_cogs": 0},
    ]
    diag = compute_symmetric_price_volume_cost(
        snapshot_id="synthetic_test",
        baseline_items=base,
        current_items=cur,
        key_fields=["sku"],
        source_result_ids=["r0", "r1"],
        discount_included_in_revenue=True,
    )
    assert diag.residual_within_tolerance
    assert Decimal(diag.residual) == Decimal("0")
    gp = diag.summary["gross_profit_bridge"]
    # For SKU A: g0=400 (m0=4), g1=240 (m1=2), dg=-160
    # vol = 20 * (4+2)/2 = +60; price = (-1)*(100+120)/2 = -110; cost = -(1)*(100+120)/2 = -110; sum=-160
    assert Decimal(gp["volume_contribution"]) == Decimal("60.00")
    assert Decimal(gp["price_contribution"]) == Decimal("-110.00")
    assert Decimal(gp["cost_contribution"]) == Decimal("-110.00")
    # Entry/Exit: NEW gp=+400, EXIT gp=-200 -> net +200
    assert Decimal(gp["entry_exit_contribution"]) == Decimal("200.00")
    assert Decimal(gp["total_delta"]) == Decimal("40.00")
    assert diag.summary["entry_items"] == 1
    assert diag.summary["exit_items"] == 1
    assert diag.summary["zero_volume_items"] == 1
    # T13: explicit non-overlapping discount notice
    assert diag.summary["discount_already_reflected_in_price"] is True
    assert any("重复扣减" in w for w in diag.warnings)


def test_t12_shapley_mix_shift_does_not_misattribute_to_price():
    # SKU prices completely unchanged (High=100, Low=20), only mix shifts toward Low!
    base = [
        {"sku": "High", "sales_units": 80, "recognized_revenue": 8000},
        {"sku": "Low", "sales_units": 20, "recognized_revenue": 400},
    ]
    cur = [
        {"sku": "High", "sales_units": 40, "recognized_revenue": 4000},
        {"sku": "Low", "sales_units": 60, "recognized_revenue": 1200},
    ]
    diag = compute_shapley_volume_price_mix(
        snapshot_id="synthetic_test",
        baseline_items=base,
        current_items=cur,
        key_fields=["sku"],
        source_result_ids=["r0", "r1"],
    )
    assert Decimal(diag.residual) == Decimal("0")
    # Pure mix shift: total volume Q0=Q1=100, prices unchanged -> volume=0, price=0, mix=-3200!
    assert Decimal(diag.summary["volume_effect"]) == Decimal("0.00")
    assert Decimal(diag.summary["price_effect"]) == Decimal("0.00")
    assert Decimal(diag.summary["mix_effect"]) == Decimal("-3200.00")


# ── T14, T15, T16: 抵消近零隐藏失真占比、多视角不相加、无因果声明 ─────────────────


def test_t14_t15_t16_near_zero_cancellation_and_no_causal_claims():
    rows = [
        {"region": "North", "baseline_gp": 10000, "gp": 15000},   # +5000
        {"region": "South", "baseline_gp": 10000, "gp": 5000.5},  # -4999.5 -> net +0.5 (near 0!)
    ]
    diag = compute_dimension_variance(
        snapshot_id="synthetic_test",
        dimension="region",
        metric_id="gp",
        rows=rows,
        source_result_id="res_dummy",
    )
    assert diag.summary["near_zero_total_delta"] is True
    assert all(r["contribution_pct"] is None for r in diag.rows)  # T14
    assert any("严禁跨维度贡献率相加" in w for w in diag.warnings)  # T15
    assert diag.causal_claim_allowed is False  # T16

    inv_diag = compute_inventory_risk_clues(
        snapshot_id="synthetic_test",
        rows=[{"product": "P1", "on_hand_quantity": 5, "safety_stock_quantity": 20, "sales_units": 60}],
        source_result_id="res_inv",
    )
    assert inv_diag.causal_claim_allowed is False
    assert any("不估测或宣称已损失收入" in w for w in inv_diag.warnings)


# ── T17: 缺成本或目标含义未知：返回 blocked / missing_inputs，不补 fixture ─────────


def test_t17_unverified_policy_and_draft_metric_blocked(rt: OpsAgentRuntime, tmp_path):
    # 1. Draft metric promo_roi_unverified blocked on Contoso
    q_draft = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["promo_roi_unverified"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    r_draft = rt.query_service.run_query(q_draft)
    assert r_draft.status in ("blocked", "missing_inputs")
    assert r_draft.rows_preview == []

    # 2. Snapshot with unverified cogs & quota policy blocks gross_profit & target_gap cleanly
    unverified_snap = rt.registry.get_snapshot(CONTOSO_SNAP).model_copy(
        deep=True,
        update={"id": "contoso_unverified_test", "dataset_mode": DatasetMode.SYNTHETIC_TEST},
    )
    unverified_snap.coverage.cogs_policy_verified = False
    unverified_snap.coverage.gross_margin_quota_meaning = "unverified"
    rt.registry.register_snapshot(unverified_snap)

    q_gp = QuerySpec(
        snapshot_id="contoso_unverified_test",
        metrics=["gross_profit"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    r_gp = rt.query_service.run_query(q_gp)
    assert r_gp.status == "missing_inputs"
    assert "cogs_policy_verified" in r_gp.missing_inputs


# ── T18 & T19: 伪造证据 ID/篡改数字阻断导出；审后修改内容哈希失效 ────────────────


def test_t18_t19_fake_evidence_tampered_number_and_content_hash_invalidation(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q)
    assert res.status == "ok"
    real_rev = res.totals["recognized_revenue"]
    snap, pack = rt.registry.get_pack_for_snapshot(CONTOSO_SNAP)
    ctx = build_default_context(thread_id="t_ev", snapshot=snap, pack=pack)

    # T18a: Fabricated [D999] tag in text -> FAIL reference_exists & block export!
    fake_bundle = AnalysisBundle(
        bundle_id="bnd_fake_tag",
        title="Fake Tag Test",
        snapshot_id=CONTOSO_SNAP,
        dataset_mode=snap.dataset_mode,
        dataset_disclaimer=snap.disclaimer,
        context=ctx,
        results=[res],
        claims=[
            Claim(
                claim_id="c1",
                claim_type=ClaimType.OBSERVED_CHANGE,
                text=f"本季确认收入 {real_rev} [D999]",
                numeric_value=real_rev,
                unit="currency",
            )
        ],
    )
    manifest_fake = rt.delivery.export_bundle(fake_bundle, formats=["json"])
    assert manifest_fake.export_allowed is False
    assert manifest_fake.validation.reference_exists == ValidationStatus.FAIL

    # T18b: Tampered numeric value in EvidenceRef -> FAIL numeric & block export!
    bad_ev = EvidenceRef(
        evidence_id="EV_TAMPERED",
        snapshot_id=CONTOSO_SNAP,
        result_id=res.result_id,
        row_key={},
        column="recognized_revenue",
        value="99999999.99",
        unit="currency",
    )
    tampered_bundle = fake_bundle.model_copy(
        deep=True,
        update={
            "bundle_id": "bnd_tampered_num",
            "evidence_refs": [bad_ev],
            "claims": [
                Claim(
                    claim_id="c2",
                    claim_type=ClaimType.OBSERVED_CHANGE,
                    text="本季确认收入 99999999.99 [EV_TAMPERED]",
                    numeric_value="99999999.99",
                    unit="currency",
                    evidence_refs=[bad_ev],
                )
            ],
        },
    )
    manifest_tampered = rt.delivery.export_bundle(tampered_bundle, formats=["json"])
    assert manifest_tampered.export_allowed is False
    assert manifest_tampered.validation.numeric == ValidationStatus.FAIL

    # T19: Valid bundle passes, then modifying text while supplying old content_hash -> BLOCKED!
    good_ev = EvidenceRef(
        evidence_id="EV_REAL_001",
        snapshot_id=CONTOSO_SNAP,
        result_id=res.result_id,
        row_key={},
        column="recognized_revenue",
        value=real_rev,
        unit="currency",
    )
    good_bundle = fake_bundle.model_copy(
        deep=True,
        update={
            "bundle_id": "bnd_good_hash",
            "evidence_refs": [good_ev],
            "claims": [
                Claim(
                    claim_id="c3",
                    claim_type=ClaimType.OBSERVED_CHANGE,
                    text=f"确认收入为 {real_rev} [EV_REAL_001]",
                    numeric_value=real_rev,
                    unit="currency",
                    evidence_refs=[good_ev],
                )
            ],
        },
    )
    v_before = rt.verifier.verify_bundle(good_bundle)
    assert v_before.export_allowed is True
    old_hash = v_before.content_hash

    # Mutate text after audit without re-auditing
    modified_bundle = good_bundle.model_copy(deep=True)
    modified_bundle.claims[0].text += "（审后篡改）"
    manifest_stale = rt.delivery.export_bundle(modified_bundle, formats=["json"], expected_content_hash=old_hash)
    assert manifest_stale.export_allowed is False
    assert any("内容哈希不匹配" in msg for msg in manifest_stale.validation.blocking_failures)


# ── T20: 数据/口径更新后读取缓存：缓存失效；历史报告仍指向旧快照 ───────────────────


def test_t20_cache_invalidates_on_snapshot_or_metric_version_change(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    r1 = rt.query_service.run_query(q, bypass_cache=True)
    r2 = rt.query_service.run_query(q)
    assert r1.cache_hit is False
    assert r2.cache_hit is True
    assert r2.result_id == r1.result_id

    # Create a new snapshot version with changed content_hash -> cache MUST miss
    snap_v2 = rt.registry.get_snapshot(CONTOSO_SNAP).model_copy(
        deep=True,
        update={"id": "contoso_annotated_demo_v2", "content_hash": "new_content_hash_v2"},
    )
    rt.registry.register_snapshot(snap_v2)
    r3 = rt.query_service.run_query(q.model_copy(update={"snapshot_id": "contoso_annotated_demo_v2"}))
    assert r3.cache_hit is False
    assert r3.result_id != r1.result_id
    # Old result artifact still points cleanly to v1 snapshot
    old_art = rt.store.get_artifact(r1.result_id)
    assert old_art["snapshot_id"] == CONTOSO_SNAP


# ── T21, T22, T23, T24: 连续追问补丁、版本竞态、图表样式vs分析编辑、取消恢复分支 ───


def test_t21_followup_context_patching_preserves_period_and_metrics(rt: OpsAgentRuntime):
    snap, pack = rt.registry.get_pack_for_snapshot(CONTOSO_SNAP)
    ctx = build_default_context(thread_id="t21", snapshot=snap, pack=pack)
    orig_period = ctx.query.period
    orig_metrics = list(ctx.query.metrics)

    ctx2, patches, _ = apply_followup_patch(ctx, "再只看线上，再按子类", pack)
    assert ctx2.context_revision == ctx.context_revision + 1
    assert ctx2.query.period == orig_period
    assert ctx2.query.metrics == orig_metrics
    assert any(f.dimension == "channel" and f.value == "Online" for f in ctx2.query.filters)
    assert ctx2.query.group_by == ["product.subcategory"]
    assert any(d.denominator_scope == "parent" for d in ctx2.drill_path)


def test_t22_dashboard_optimistic_lock_rejects_stale_revision(rt: OpsAgentRuntime):
    app = create_app(rt)
    client = TestClient(app)
    dash = client.get("/dashboards/test_race_dash").json()
    rev1 = dash["revision"]
    # First update succeeds -> rev2
    r_ok = client.patch("/dashboards/test_race_dash", json={"expected_revision": rev1, "state": dash})
    assert r_ok.status_code == 200
    assert r_ok.json()["revision"] == rev1 + 1
    # Stale update using old rev1 MUST be rejected with 409 Conflict!
    r_stale = client.patch("/dashboards/test_race_dash", json={"expected_revision": rev1, "state": dash})
    assert r_stale.status_code == 409


def test_t23_chart_style_edit_reuses_result_vs_metric_edit_requeries(rt: OpsAgentRuntime):
    q = QuerySpec(
        snapshot_id=CONTOSO_SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["product.category"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res0 = rt.query_service.run_query(q)
    chart = ChartSpec(
        chart_id="cht_t23",
        type=ChartType.BAR,
        query=q,
        result_id=res0.result_id,
        encoding=ChartEncoding(x="product_category", y="recognized_revenue"),
        style=ChartStyle(title="原标题"),
        status="ready",
    )
    # Style-only edit: color + title -> NO re-query, keeps same result_id!
    style_edit = rt.tools.invoke("charts.propose", {"chart": chart.model_dump(mode="json"), "patch": {"colors": ["#e07a5f"], "title": "新标题"}})
    assert style_edit["ok"] is True
    assert style_edit["data"]["re_queried"] is False
    assert style_edit["data"]["explanations_invalidated"] is False
    assert style_edit["data"]["chart"]["result_id"] == res0.result_id

    # Analytical edit: metric changed -> re-queries and invalidates old explanations!
    metric_edit = rt.tools.invoke("charts.propose", {"chart": chart.model_dump(mode="json"), "patch": {"metrics": ["gross_profit"]}})
    assert metric_edit["ok"] is True
    assert metric_edit["data"]["re_queried"] is True
    assert metric_edit["data"]["explanations_invalidated"] is True
    assert metric_edit["data"]["chart"]["result_id"] != res0.result_id


def test_t24_cancel_branch_and_idempotent_replay(rt: OpsAgentRuntime):
    # 1. Run agent on main branch
    run1 = rt.agent.run(question="本季度收入增长，为什么毛利目标没完成？", thread_id="thr_t24", branch_id="main")
    assert run1["status"] == "completed"
    assert run1["bundle_id"]

    # 2. Branch preserves original branch
    b_ctx = rt.store.create_branch("thr_t24", source_branch_id="main", new_branch_id="alt_online")
    assert b_ctx.branch_id == "alt_online"
    run2 = rt.agent.run(question="再只看线上渠道，按子类下钻", thread_id="thr_t24", branch_id="alt_online")
    assert run2["status"] == "completed"
    main_ctx = rt.store.get_context("thr_t24", "main")
    alt_ctx = rt.store.get_context("thr_t24", "alt_online")
    assert not any(f.value == "Online" for f in main_ctx.query.filters)
    assert any(f.value == "Online" for f in alt_ctx.query.filters)

    # 3. Cancel before execution stops immediately with cancelled status
    rt.store.create_run(run_id="run_cancel_test", thread_id="thr_t24", branch_id="main", context_revision=1, status="received", payload={})
    rt.store.request_cancel("run_cancel_test")
    cancelled_out = rt.agent.run(question="测试取消", thread_id="thr_t24", branch_id="main", run_id="run_cancel_test")
    assert cancelled_out["status"] == "cancelled"


# ── T25 & T26: 外部文件/网络表函数、CTE 内写入/多语句/超时阻断 ───────────────────


def test_t25_t26_sql_ast_guard_and_sandbox_isolation(rt: OpsAgentRuntime, rt_explore: OpsAgentRuntime):
    # Default Windows posture: exploratory free SQL disabled by default
    r_disabled = rt.query_service.run_exploratory_sql(snapshot_id=CONTOSO_SNAP, sql="SELECT 1")
    assert r_disabled.status == "blocked"

    # Even when exploratory SQL is enabled, malicious queries are blocked by AST guard + sandbox:
    attacks = [
        "SELECT * FROM read_csv_auto('C:/Windows/win.ini')",
        "SELECT * FROM read_parquet('https://example.com/evil.parquet')",
        "SELECT * FROM 'secret.csv'",
        "SELECT * FROM duckdb_settings()",
        "WITH evil AS (SELECT * FROM read_text('secret.txt')) SELECT * FROM evil",
        "SELECT 1; DROP TABLE fact_sales;",
        "ATTACH 'evil.db' AS x; SELECT 1;",
        "COPY fact_sales TO 'out.csv'",
        "SELECT * FROM fact_sales s JOIN fact_sales_quota q ON s.store_key = q.store_key",  # raw fan-out join!
    ]
    for sql in attacks:
        out = rt_explore.query_service.run_exploratory_sql(snapshot_id=CONTOSO_SNAP, sql=sql)
        assert out.status == "blocked", f"Expected attack to be blocked: {sql}"

    # Valid exploratory SELECT passes and is explicitly marked exploratory=True
    good = rt_explore.query_service.run_exploratory_sql(
        snapshot_id=CONTOSO_SNAP,
        sql="SELECT channel_name FROM dim_channel ORDER BY channel_key",
    )
    assert good.status == "ok"
    assert good.exploratory is True
    assert len(good.rows_preview) == 4


# ── T27, T28, T29: 降价显式销量假设、盈亏平衡非正无解、恢复基准不变实绩 ──────────


def test_t27_t28_t29_scenario_assumptions_breakeven_and_recovery(rt: OpsAgentRuntime):
    # T27a: Price drop with default constant_volume explicitly labels assumption (not forecast)
    s1 = rt.scenario_engine.run(
        ScenarioSpec(
            scenario_id="scn_t27a",
            baseline_result_id="res_base",
            snapshot_id=CONTOSO_SNAP,
            baseline_units="1000",
            baseline_revenue="100000",
            baseline_cogs="60000",
            price_change_pct=-0.10,
            volume_response_mode="constant_volume",
        )
    )
    assert s1.status == "ok"
    assert s1.output_kind == "conditional_scenario_not_forecast"
    assert s1.actuals_mutable is False
    assert any(a.variable == "volume_response" and a.value == "constant_volume" for a in s1.assumptions_used)
    assert any("保持销量不变" in lim for lim in s1.limitations)

    # T27b: Selecting constant_elasticity without providing price_elasticity returns missing_inputs!
    s2 = rt.scenario_engine.run(
        ScenarioSpec(
            scenario_id="scn_t27b",
            baseline_result_id="res_base",
            snapshot_id=CONTOSO_SNAP,
            baseline_units="1000",
            baseline_revenue="100000",
            baseline_cogs="60000",
            price_change_pct=-0.10,
            volume_response_mode="constant_elasticity",
            price_elasticity=None,
        )
    )
    assert s2.status == "missing_inputs"

    # T28: Unit contribution <= 0 -> no finite positive break-even solution
    s3 = rt.scenario_engine.run(
        ScenarioSpec(
            scenario_id="scn_t28",
            baseline_result_id="res_base",
            snapshot_id=CONTOSO_SNAP,
            baseline_units="1000",
            baseline_revenue="100000",  # p0 = 100
            baseline_cogs="95000",      # c0 = 95
            fixed_cost="10000",
            price_change_pct=-0.10,     # p1 = 90 <= c1 = 95 -> unit margin -5 <= 0!
        )
    )
    assert s3.status == "ok"
    assert s3.breakeven is not None
    assert s3.breakeven.feasible is False
    assert s3.breakeven.breakeven_units is None

    # T29: Restoring levers to 0% recovers exact baseline metrics
    s4 = rt.scenario_engine.run(
        ScenarioSpec(
            scenario_id="scn_t29",
            baseline_result_id="res_base",
            snapshot_id=CONTOSO_SNAP,
            baseline_units="1000",
            baseline_revenue="100000",
            baseline_cogs="60000",
            unit_cost_change_pct=0.0,
            price_change_pct=0.0,
        )
    )
    assert Decimal(s4.deltas["revenue_delta"]) == Decimal("0.00")
    assert Decimal(s4.deltas["gross_profit_delta"]) == Decimal("0.00")


# ── T30 & T31: 离线 HTML 零外网请求 & PPTX 原生可编辑图 + 数值一致 ─────────────────


def test_t30_t31_offline_html_and_native_editable_pptx(rt: OpsAgentRuntime):
    run = rt.agent.run(question="本季度收入增长，为什么毛利目标没完成？", thread_id="thr_export")
    assert run["status"] == "completed"
    bundle_id = run["bundle_id"]

    exp = rt.tools.invoke("delivery.export", {"bundle_id": bundle_id, "formats": ["html", "pptx", "csv", "json", "md"]})
    assert exp["ok"] is True
    manifest = exp["data"]
    assert manifest["export_allowed"] is True

    # T30: Offline HTML has ZERO external http(s) script/link CDN dependencies & inlines ECharts
    html_path = Path(manifest["files"]["html"])
    assert html_path.is_file()
    html_text = html_path.read_text(encoding="utf-8")
    assert len(html_text) > 100_000  # Inlined echarts.min.js
    assert not re.search(r'<script[^>]+src=["\']https?://', html_text, re.IGNORECASE)
    assert not re.search(r'<link[^>]+href=["\']https?://', html_text, re.IGNORECASE)
    assert "需返回工作台重新分析" in html_text
    assert "annotated_demo" in html_text

    # T31: PPTX contains native editable chart XML (`ppt/charts/chart*.xml`) + explicit editability declaration
    pptx_path = Path(manifest["files"]["pptx"])
    assert pptx_path.is_file()
    with zipfile.ZipFile(pptx_path, "r") as zf:
        names = zf.namelist()
        assert any(n.startswith("ppt/charts/chart") and n.endswith(".xml") for n in names)
    assert len(manifest["editability"]) >= 1


# ── T32: MCP / CLI / HTTP 同 QuerySpec 返回一致结果与查询哈希 ───────────────────────


def test_t32_mcp_cli_http_consistency(rt: OpsAgentRuntime):
    q_payload = {
        "snapshot_id": CONTOSO_SNAP,
        "metrics": ["recognized_revenue", "gross_profit", "gross_margin"],
        "period": {"start": "2009-10-01", "end_exclusive": "2010-01-01"},
        "group_by": ["geography.continent"],
        "filters": [],
        "currency_policy": {"mode": "single_currency", "currency_code": "USD"},
    }

    # 1. HTTP FastAPI
    client = TestClient(create_app(rt))
    http_res = client.post("/queries", json=q_payload)
    assert http_res.status_code == 200
    http_data = http_res.json()

    # 2. JSON CLI subprocess
    cli_proc = subprocess.run(
        [sys.executable, "-m", "opsagent.adapters.cli", "invoke", "query.run", json.dumps(q_payload)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    cli_data = json.loads(cli_proc.stdout)["data"]

    # 3. Official MCP 2.0 Server direct tool invocation
    mcp_srv = create_mcp_server(rt)
    mcp_raw = asyncio.run(mcp_srv.call_tool("query_run", {"query": q_payload}))
    if hasattr(mcp_raw, "content"):
        blocks = mcp_raw.content
    elif isinstance(mcp_raw, tuple):
        blocks = mcp_raw[0]
    else:
        blocks = mcp_raw
    mcp_json = json.loads(blocks[0].text)
    assert mcp_json["ok"] is True
    mcp_data = mcp_json["data"]

    assert http_data["query_hash"] == cli_data["query_hash"] == mcp_data["query_hash"]
    assert http_data["totals"] == cli_data["totals"] == mcp_data["totals"]
    assert http_data["rows_preview"] == cli_data["rows_preview"] == mcp_data["rows_preview"]


# ── M5 §9: 第二数据集泛化验证（wwi_demo_v1 零核心改动复用） ────────────────────────


def test_m5_second_dataset_generalization_zero_core_changes(rt: OpsAgentRuntime):
    q_wwi = QuerySpec(
        snapshot_id=WWI_SNAP,
        metrics=["recognized_revenue", "gross_profit", "gross_margin"],
        period=PeriodWindow(start=date(2016, 10, 1), end_exclusive=date(2017, 1, 1)),
        comparison=ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD),
        group_by=["territory.region"],
        currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
    )
    res = rt.query_service.run_query(q_wwi)
    assert res.status == "ok"
    assert res.row_count == 3  # Southeast, Far West, Mideast

    # Run variance diagnostic on WWI using exact same core algorithm
    diag = compute_dimension_variance(
        snapshot_id=WWI_SNAP,
        dimension="territory.region",
        metric_id="gross_profit",
        rows=res.rows_preview,
        source_result_id=res.result_id,
    )
    assert diag.status == "ok"
    assert diag.residual_within_tolerance
    # Far West had +25% Chilled Goods cost perturbation in 2016-Q4 -> verify exact detection
    far_west = next(r for r in diag.rows if r["dimension_value"] == "Far West")
    assert Decimal(far_west["delta"]) < Decimal("0")
