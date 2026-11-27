"""Explicit-assumption Scenario Engine (T27, T28, T29).

Guarantees:
- Historical actuals are strictly immutable (`actuals_mutable=False`).
- Every output is tagged `conditional_scenario_not_forecast`.
- Price changes without explicit volume/elasticity default to explicit `constant_volume`
  assumption (clearly labeled as NOT a demand forecast) or report missing_inputs if
  `constant_elasticity` is selected without `price_elasticity`.
- Restoring parameters to 0% recovers baseline within exact tolerance.
"""
from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from opsagent.catalog.normalization import quantize_money, safe_divide, to_decimal
from opsagent.contracts import (
    BreakevenResult,
    Claim,
    ClaimType,
    EvidenceRef,
    ScenarioAssumption,
    ScenarioResult,
    ScenarioSpec,
    ValidationStatus,
)
from opsagent.scenarios.formulas import (
    apply_constant_elasticity,
    compute_breakeven,
    compute_unit_economics,
)

D = Decimal


class ScenarioEngine:
    """Runs conditional what-if comparisons & 2D sensitivity grids."""

    def run(self, spec: ScenarioSpec) -> ScenarioResult:
        q0 = to_decimal(spec.baseline_units)
        r0 = to_decimal(spec.baseline_revenue)
        c0_tot = to_decimal(spec.baseline_cogs)
        fixed_cost = to_decimal(spec.fixed_cost)
        extra_cost = to_decimal(spec.extra_campaign_cost)

        missing: list[str] = []
        if q0 is None or q0 <= 0:
            missing.append("baseline_units (>0)")
        if r0 is None or r0 <= 0:
            missing.append("baseline_revenue (>0)")
        if c0_tot is None or c0_tot < 0:
            missing.append("baseline_cogs (>=0)")
        if spec.volume_response_mode == "constant_elasticity" and spec.price_elasticity is None:
            missing.append("price_elasticity (required when volume_response_mode='constant_elasticity')")
        if spec.volume_response_mode == "explicit_volume_change" and spec.volume_change_pct is None:
            missing.append("volume_change_pct (required when volume_response_mode='explicit_volume_change')")

        if missing:
            return ScenarioResult(
                scenario_id=spec.scenario_id,
                status="missing_inputs",
                formula_version=spec.formula_version,
                baseline_result_id=spec.baseline_result_id,
                snapshot_id=spec.snapshot_id,
                missing_inputs=missing,
                limitations=["缺少必要基准输入或显式参数，未自动补造默认值。"],
            )

        assert q0 is not None and r0 is not None and c0_tot is not None
        p0 = r0 / q0
        u0 = c0_tot / q0

        baseline = compute_unit_economics(
            units=q0,
            unit_price=p0,
            unit_cost=u0,
            fixed_cost=fixed_cost,
            extra_campaign_cost=D("0") if extra_cost is not None else None,
        )

        # Apply levers
        p_mult = D("1") + D(str(spec.price_change_pct))
        c_mult = D("1") + D(str(spec.unit_cost_change_pct))
        p1 = p0 * p_mult
        u1 = u0 * c_mult

        assumptions: list[ScenarioAssumption] = [
            ScenarioAssumption(
                variable="unit_cost_change_pct",
                value=spec.unit_cost_change_pct,
                unit="ratio",
                source="user_input",
            ),
            ScenarioAssumption(
                variable="price_change_pct",
                value=spec.price_change_pct,
                unit="ratio",
                source="user_input",
            ),
        ]
        limitations: list[str] = [
            "情景测算仅反映给定假设下的条件计算结果（conditional_scenario_not_forecast），不构成市场需求预测。",
            "历史实绩快照不可变（actuals_mutable=false），测算结果独立存储。",
        ]

        if spec.volume_response_mode == "constant_volume":
            q1 = q0
            assumptions.append(
                ScenarioAssumption(
                    variable="volume_response",
                    value="constant_volume",
                    source="explicit_scenario_assumption",
                    note="显式假设销量保持基准不变（非需求预测）。",
                )
            )
            if spec.price_change_pct != 0:
                limitations.append(
                    "价格发生变动但未提供需求弹性，当前采用“保持销量不变”情景假设；如需计入销量反应，请显式输入销量变化或弹性 ε。"
                )
        elif spec.volume_response_mode == "explicit_volume_change":
            v_pct = D(str(spec.volume_change_pct or 0.0))
            q1 = (q0 * (D("1") + v_pct)).quantize(D("0.01"))
            assumptions.append(
                ScenarioAssumption(
                    variable="volume_change_pct",
                    value=spec.volume_change_pct,
                    unit="ratio",
                    source="user_input",
                    note="用户显式指定的销量变化情景假设。",
                )
            )
        else:
            eps = D(str(spec.price_elasticity))
            q1 = apply_constant_elasticity(q0=q0, p0=p0, p1=p1, elasticity=eps)
            assumptions.append(
                ScenarioAssumption(
                    variable="price_elasticity",
                    value=spec.price_elasticity,
                    unit="elasticity",
                    source="user_input",
                    bounds=(-10.0, 0.0),
                    note=spec.elasticity_source or "用户提供的常弹性参数（非由单次促销拟合估计）。",
                )
            )
            limitations.append(
                f"采用常弹性假设 q1 = q0 * (p1/p0)^({spec.price_elasticity})；不得视为因果估计。"
            )

        if extra_cost is None:
            limitations.append("未提供活动投放费用（extra_campaign_cost），不计算或宣称促销 ROI。")

        scenario = compute_unit_economics(
            units=q1,
            unit_price=p1,
            unit_cost=u1,
            fixed_cost=fixed_cost,
            extra_campaign_cost=extra_cost,
        )

        # Break-even analysis (T28)
        be_ok, be_units, be_rev, be_reason = compute_breakeven(
            unit_price=p1,
            unit_cost=u1,
            fixed_cost=fixed_cost,
        )
        breakeven = BreakevenResult(
            feasible=be_ok,
            unit_contribution_margin=str(quantize_money(p1 - u1, 4)),
            fixed_cost=str(fixed_cost) if fixed_cost is not None else None,
            breakeven_units=str(be_units) if be_units is not None else None,
            breakeven_revenue=str(be_rev) if be_rev is not None else None,
            reason=be_reason,
        )

        # 5x5 Sensitivity grid: unit_cost_change x price_change
        cost_steps = [-0.10, -0.05, 0.0, 0.05, 0.10]
        price_steps = [-0.10, -0.05, 0.0, 0.05, 0.10]
        grid: list[dict[str, Any]] = []
        for cs in cost_steps:
            for ps in price_steps:
                p_cell = p0 * (D("1") + D(str(ps)))
                u_cell = u0 * (D("1") + D(str(cs)))
                if spec.volume_response_mode == "constant_elasticity" and spec.price_elasticity is not None:
                    q_cell = apply_constant_elasticity(q0=q0, p0=p0, p1=p_cell, elasticity=D(str(spec.price_elasticity)))
                elif spec.volume_response_mode == "explicit_volume_change":
                    q_cell = q1
                else:
                    q_cell = q0
                cell_econ = compute_unit_economics(units=q_cell, unit_price=p_cell, unit_cost=u_cell)
                grid.append(
                    {
                        "unit_cost_change_pct": cs,
                        "price_change_pct": ps,
                        "gross_profit": str(cell_econ["gross_profit"]),
                        "gross_margin": str(cell_econ["gross_margin"]) if cell_econ["gross_margin"] is not None else None,
                        "gross_profit_delta": str(quantize_money(cell_econ["gross_profit"] - baseline["gross_profit"], 2)),
                    }
                )

        def _fmt_map(m: dict[str, Any]) -> dict[str, str]:
            return {k: (str(v) if v is not None else "null") for k, v in m.items()}

        deltas = {
            "revenue_delta": str(quantize_money(scenario["revenue"] - baseline["revenue"], 2)),
            "cogs_delta": str(quantize_money(scenario["cogs"] - baseline["cogs"], 2)),
            "gross_profit_delta": str(quantize_money(scenario["gross_profit"] - baseline["gross_profit"], 2)),
            "gross_margin_delta_pp": (
                str(quantize_money((scenario["gross_margin"] - baseline["gross_margin"]) * D("100"), 2))
                if scenario["gross_margin"] is not None and baseline["gross_margin"] is not None
                else "null"
            ),
        }

        # Deterministic target-gap coverage computation (never leave coverage math to the LLM!)
        target_gap_impact: dict[str, Any] = {}
        ev_refs: list[EvidenceRef] = [
            EvidenceRef(
                evidence_id=f"EV_SCN_{spec.scenario_id[-4:]}",
                snapshot_id=spec.snapshot_id,
                result_id=spec.scenario_id,
                row_key={},
                column="deltas.gross_profit_delta",
                value=deltas["gross_profit_delta"],
                unit="currency",
                operation="cell",
                calculation_rule=(
                    f"unit_economics_v1 ({spec.volume_response_mode}): "
                    f"cost={spec.unit_cost_change_pct:+.4f}, price={spec.price_change_pct:+.4f}, "
                    f"gp {baseline['gross_profit']} -> {scenario['gross_profit']} (delta {deltas['gross_profit_delta']})"
                ),
            )
        ]

        gp_target = to_decimal(spec.baseline_gross_profit_target)
        gap_txt = ""
        if gp_target is not None:
            gap_before = quantize_money(baseline["gross_profit"] - gp_target, 2)
            remaining_gap = quantize_money(scenario["gross_profit"] - gp_target, 2)
            gp_delta_dec = quantize_money(scenario["gross_profit"] - baseline["gross_profit"], 2)
            shortfall_before = max(D("0"), gp_target - baseline["gross_profit"])
            shortfall_after = max(D("0"), gp_target - scenario["gross_profit"])
            target_met = scenario["gross_profit"] >= gp_target
            gap_cov = safe_divide(gp_delta_dec, shortfall_before, scale=4) if shortfall_before > 0 else None
            target_gap_impact = {
                "baseline_target": str(quantize_money(gp_target, 2)),
                "gap_before": str(gap_before),
                "shortfall_before": str(quantize_money(shortfall_before, 2)),
                "gross_profit_delta": str(gp_delta_dec),
                "gap_coverage_pct": str(gap_cov) if gap_cov is not None else None,
                "remaining_gap": str(remaining_gap),
                "shortfall_after": str(quantize_money(shortfall_after, 2)),
                "target_met_after_scenario": target_met,
            }
            ev_refs.append(
                EvidenceRef(
                    evidence_id=f"EV_SCG_{spec.scenario_id[-4:]}",
                    snapshot_id=spec.snapshot_id,
                    result_id=spec.scenario_id,
                    row_key={},
                    column="target_gap_impact.remaining_gap",
                    value=str(remaining_gap),
                    unit="currency",
                    operation="cell",
                    calculation_rule=(
                        f"remaining_gap = scenario_gp({scenario['gross_profit']}) - target({quantize_money(gp_target, 2)}) = {remaining_gap}; "
                        f"coverage={gap_cov}"
                    ),
                )
            )
            if shortfall_before > 0:
                cov_str = f"约 {gap_cov * D('100'):.1f}%" if gap_cov is not None else "不可计算"
                if target_met:
                    gap_txt = (
                        f"，可完全填补现有缺口 {quantize_money(shortfall_before, 2)}（覆盖率 {cov_str}），"
                        f"测算后超出目标 {remaining_gap}，能够达成目标"
                    )
                else:
                    gap_txt = (
                        f"，填补现有目标缺口（{gap_before}）{cov_str}；"
                        f"仍差 {quantize_money(shortfall_after, 2)}（剩余缺口 {remaining_gap}），尚不能完成目标"
                    )
            else:
                gap_txt = f"，测算后较目标差异为 {remaining_gap}（{'可达成目标' if target_met else '低于目标'}）"

        gm_txt = (
            f"，测算后毛利率 {scenario['gross_margin'] * D('100'):.2f}%（较基准 {deltas['gross_margin_delta_pp']}pp）"
            if scenario["gross_margin"] is not None
            else ""
        )
        vol_txt = (
            f"、销量变动 {spec.volume_change_pct * 100:+.1f}%"
            if spec.volume_response_mode == "explicit_volume_change" and spec.volume_change_pct is not None
            else ("、销量保持不变" if spec.volume_response_mode == "constant_volume" else f"、价格弹性 {spec.price_elasticity}")
        )
        claims = [
            Claim(
                claim_id=f"clm_scn_{uuid.uuid4().hex[:8]}",
                claim_type=ClaimType.SCENARIO_ASSUMPTION,
                text=(
                    f"在单位成本变动 {spec.unit_cost_change_pct * 100:+.1f}%、成交价变动 {spec.price_change_pct * 100:+.1f}%{vol_txt}的假设下，"
                    f"条件测算毛利变动 {deltas['gross_profit_delta']}（测算后毛利 {scenario['gross_profit']}{gm_txt}）"
                    f"{gap_txt}。此为显式假设下的情景测算，非需求预测。"
                ),
                numeric_value=deltas["gross_profit_delta"],
                unit="currency",
                evidence_refs=ev_refs,
                support_status=ValidationStatus.PASS,
            )
        ]

        return ScenarioResult(
            scenario_id=spec.scenario_id,
            status="ok",
            formula_version=spec.formula_version,
            baseline_result_id=spec.baseline_result_id,
            snapshot_id=spec.snapshot_id,
            baseline_metrics=_fmt_map(baseline),
            scenario_metrics=_fmt_map(scenario),
            deltas=deltas,
            target_gap_impact=target_gap_impact,
            assumptions_used=assumptions,
            limitations=limitations,
            breakeven=breakeven,
            sensitivity_grid=grid,
            evidence_refs=ev_refs,
            claims=claims,
        )
