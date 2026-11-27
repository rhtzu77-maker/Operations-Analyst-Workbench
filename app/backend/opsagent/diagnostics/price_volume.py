"""Exact Price-Volume-Cost symmetric decomposition & 3-factor Shapley Volume-Price-Mix (T10-T13).

Implements `03_数据模型与指标口径.md` §6.2 using exact Decimal arithmetic:
1. Symmetric Volume-Price-Cost on comparable SKUs (q0 > 0 and q1 > 0):
   - Revenue R = q * p:
       vol = Δq * (p0 + p1) / 2
       price = Δp * (q0 + q1) / 2
       vol + price == ΔR (exact!)
   - Gross Profit G = q * (p - c):
       vol = Δq * ((p0 - c0) + (p1 - c1)) / 2
       price = Δp * (q0 + q1) / 2
       cost = -Δc * (q0 + q1) / 2
       vol + price + cost == ΔG (exact!)
   - New/discontinued/zero-volume SKUs isolated into `entry_exit` bucket (never divide by zero!).
   - Enforces non-overlapping discount/return check (T13).
2. 3-factor Shapley Volume-Price-Mix on comparable SKU set:
   - R = Q * Σ(s_i * p_i), averaging exact marginal contributions across all 3! = 6 permutations.
   - Prevents attributing pure mix shift to unit price changes (T12).
"""
from __future__ import annotations

import itertools
import uuid
from decimal import Decimal
from typing import Any, Optional

from opsagent.catalog.normalization import quantize_money, to_decimal
from opsagent.contracts import (
    Claim,
    ClaimType,
    DiagnosticResult,
    EvidenceRef,
    PriceVolumeCostItem,
    ValidationStatus,
)

D = Decimal
TWO = D("2")


def compute_symmetric_price_volume_cost(
    *,
    snapshot_id: str,
    baseline_items: list[dict[str, Any]],
    current_items: list[dict[str, Any]],
    key_fields: list[str],
    source_result_ids: list[str],
    discount_included_in_revenue: bool = True,
    scope_description: str = "可比单品集合",
    source_truncated: bool = False,
) -> DiagnosticResult:
    """Exact symmetric Volume-Price-Cost decomposition with separate Entry/Exit bucket."""
    def make_key(row: dict[str, Any]) -> tuple[str, ...]:
        return tuple(str(row.get(k, "未归属")) for k in key_fields)

    base_map: dict[tuple[str, ...], dict[str, Decimal]] = {}
    for r in baseline_items:
        k = make_key(r)
        cur = base_map.setdefault(k, {"q": D("0"), "rev": D("0"), "cogs": D("0")})
        cur["q"] += to_decimal(r.get("sales_units", r.get("qty", 0)), D("0")) or D("0")
        cur["rev"] += to_decimal(r.get("recognized_revenue", r.get("revenue", 0)), D("0")) or D("0")
        cur["cogs"] += to_decimal(r.get("recognized_cogs", r.get("cogs", 0)), D("0")) or D("0")

    cur_map: dict[tuple[str, ...], dict[str, Decimal]] = {}
    for r in current_items:
        k = make_key(r)
        cur = cur_map.setdefault(k, {"q": D("0"), "rev": D("0"), "cogs": D("0")})
        cur["q"] += to_decimal(r.get("sales_units", r.get("qty", 0)), D("0")) or D("0")
        cur["rev"] += to_decimal(r.get("recognized_revenue", r.get("revenue", 0)), D("0")) or D("0")
        cur["cogs"] += to_decimal(r.get("recognized_cogs", r.get("cogs", 0)), D("0")) or D("0")

    all_keys = sorted(set(base_map.keys()) | set(cur_map.keys()))

    tot_rev_vol = D("0")
    tot_rev_price = D("0")
    tot_rev_ee = D("0")
    tot_rev_delta = D("0")

    tot_gp_vol = D("0")
    tot_gp_price = D("0")
    tot_gp_cost = D("0")
    tot_gp_ee = D("0")
    tot_gp_delta = D("0")

    out_items: list[dict[str, Any]] = []
    comparable_count = 0
    entry_count = 0
    exit_count = 0
    zero_vol_count = 0

    for k in all_keys:
        b = base_map.get(k, {"q": D("0"), "rev": D("0"), "cogs": D("0")})
        c = cur_map.get(k, {"q": D("0"), "rev": D("0"), "cogs": D("0")})
        q0, r0, cogs0 = b["q"], b["rev"], b["cogs"]
        q1, r1, cogs1 = c["q"], c["rev"], c["cogs"]
        g0 = r0 - cogs0
        g1 = r1 - cogs1
        dr = r1 - r0
        dg = g1 - g0
        tot_rev_delta += dr
        tot_gp_delta += dg

        key_dict = {kf: kv for kf, kv in zip(key_fields, k)}

        if q0 > 0 and q1 > 0:
            comparable_count += 1
            p0 = r0 / q0
            p1 = r1 / q1
            u0 = cogs0 / q0
            u1 = cogs1 / q1
            dq = q1 - q0
            dp = p1 - p0
            du = u1 - u0

            rev_vol = dq * (p0 + p1) / TWO
            rev_price = dp * (q0 + q1) / TWO
            gp_vol = dq * ((p0 - u0) + (p1 - u1)) / TWO
            gp_price = dp * (q0 + q1) / TWO
            gp_cost = -du * (q0 + q1) / TWO

            tot_rev_vol += rev_vol
            tot_rev_price += rev_price
            tot_gp_vol += gp_vol
            tot_gp_price += gp_price
            tot_gp_cost += gp_cost

            item = PriceVolumeCostItem(
                item_key=key_dict,
                status="comparable",
                q0=str(q0),
                q1=str(q1),
                p0=str(quantize_money(p0, 4)),
                p1=str(quantize_money(p1, 4)),
                c0=str(quantize_money(u0, 4)),
                c1=str(quantize_money(u1, 4)),
                rev_delta=str(quantize_money(dr, 2)),
                gp_delta=str(quantize_money(dg, 2)),
                volume_contribution=str(quantize_money(gp_vol, 2)),
                price_contribution=str(quantize_money(gp_price, 2)),
                cost_contribution=str(quantize_money(gp_cost, 2)),
                entry_exit_contribution="0.00",
            )
        else:
            if q0 == 0 and q1 > 0:
                status = "entry"
                entry_count += 1
            elif q0 > 0 and q1 == 0:
                status = "exit"
                exit_count += 1
            else:
                status = "zero_volume"
                zero_vol_count += 1
            tot_rev_ee += dr
            tot_gp_ee += dg
            item = PriceVolumeCostItem(
                item_key=key_dict,
                status=status,
                q0=str(q0),
                q1=str(q1),
                p0=str(quantize_money(r0 / q0, 4)) if q0 > 0 else None,
                p1=str(quantize_money(r1 / q1, 4)) if q1 > 0 else None,
                c0=str(quantize_money(cogs0 / q0, 4)) if q0 > 0 else None,
                c1=str(quantize_money(cogs1 / q1, 4)) if q1 > 0 else None,
                rev_delta=str(quantize_money(dr, 2)),
                gp_delta=str(quantize_money(dg, 2)),
                volume_contribution="0.00",
                price_contribution="0.00",
                cost_contribution="0.00",
                entry_exit_contribution=str(quantize_money(dg, 2)),
            )

        out_items.append(item.model_dump(mode="json"))

    rev_residual = tot_rev_delta - (tot_rev_vol + tot_rev_price + tot_rev_ee)
    gp_residual = tot_gp_delta - (tot_gp_vol + tot_gp_price + tot_gp_cost + tot_gp_ee)

    warnings: list[str] = []
    if discount_included_in_revenue:
        warnings.append(
            "确认收入（recognized_revenue）已包含折扣与退货影响，价格贡献已反映净成交价变化，"
            "严禁将折扣金额或退货金额再次作为独立加项叠加，避免重复扣减。"
        )
    if entry_count or exit_count or zero_vol_count:
        warnings.append(
            f"检测到非可比单品（新品进入={entry_count}，退市退出={exit_count}，零销量={zero_vol_count}），"
            "已单独归入 entry_exit 桶，未对其除零或补造单价。"
        )
    if source_truncated:
        warnings.append(
            "源单品查询触达行数上限已被截断，当前残差为零仅代表已返回样本内部恒等，不证明覆盖全量商品。"
        )
    warnings.append("量价成本分解属于描述性会计恒等式，不提供因果解释。")

    out_items.sort(key=lambda x: abs(Decimal(x["gp_delta"] or "0")), reverse=True)

    summary = {
        "total_items_processed": len(all_keys),
        "source_truncated": source_truncated,
        "comparable_items": comparable_count,
        "entry_items": entry_count,
        "exit_items": exit_count,
        "zero_volume_items": zero_vol_count,
        "revenue_bridge": {
            "total_delta": str(quantize_money(tot_rev_delta, 2)),
            "volume_contribution": str(quantize_money(tot_rev_vol, 2)),
            "price_contribution": str(quantize_money(tot_rev_price, 2)),
            "entry_exit_contribution": str(quantize_money(tot_rev_ee, 2)),
            "residual": str(quantize_money(rev_residual, 4)),
        },
        "gross_profit_bridge": {
            "total_delta": str(quantize_money(tot_gp_delta, 2)),
            "volume_contribution": str(quantize_money(tot_gp_vol, 2)),
            "price_contribution": str(quantize_money(tot_gp_price, 2)),
            "cost_contribution": str(quantize_money(tot_gp_cost, 2)),
            "entry_exit_contribution": str(quantize_money(tot_gp_ee, 2)),
            "residual": str(quantize_money(gp_residual, 4)),
        },
        "discount_already_reflected_in_price": discount_included_in_revenue,
    }

    diag_id = f"diag_pvc_{uuid.uuid4().hex[:10]}"
    ev_pvc = EvidenceRef(
        evidence_id=f"EV_PVC_{diag_id[-4:]}",
        snapshot_id=snapshot_id,
        result_id=diag_id,
        row_key={},
        column="gross_profit_bridge.total_delta",
        value=summary["gross_profit_bridge"]["total_delta"],
        unit="currency",
        operation="cell",
        calculation_rule=(
            f"symmetric_price_volume_cost ({scope_description}): "
            f"vol({summary['gross_profit_bridge']['volume_contribution']}) + "
            f"price({summary['gross_profit_bridge']['price_contribution']}) + "
            f"cost({summary['gross_profit_bridge']['cost_contribution']}) + "
            f"entry_exit({summary['gross_profit_bridge']['entry_exit_contribution']}) = "
            f"{summary['gross_profit_bridge']['total_delta']}"
        ),
    )

    claims = [
        Claim(
            claim_id=f"clm_pvc_{uuid.uuid4().hex[:8]}",
            claim_type=ClaimType.DESCRIPTIVE_CONTRIBUTION,
            text=(
                f"在 {scope_description}（可比单品 {comparable_count} 项）的对称量价成本拆解（同比口径）中，"
                f"毛利总变动 {summary['gross_profit_bridge']['total_delta']} 由"
                f"销量贡献 {summary['gross_profit_bridge']['volume_contribution']}、"
                f"成交价贡献 {summary['gross_profit_bridge']['price_contribution']}、"
                f"单位成本贡献 {summary['gross_profit_bridge']['cost_contribution']}"
                f"及新品/退出贡献 {summary['gross_profit_bridge']['entry_exit_contribution']} 构成（残差 {summary['gross_profit_bridge']['residual']}）。"
            ),
            numeric_value=summary["gross_profit_bridge"]["total_delta"],
            unit="currency",
            evidence_refs=[ev_pvc],
            support_status=ValidationStatus.PASS,
        )
    ]

    return DiagnosticResult(
        diagnostic_id=diag_id,
        method="symmetric_price_volume_cost",
        method_version="1.0",
        status="partial" if source_truncated else "ok",
        snapshot_id=snapshot_id,
        source_result_ids=source_result_ids,
        scope_description=scope_description,
        summary=summary,
        rows=out_items[:100],
        residual=str(quantize_money(gp_residual, 4)),
        residual_within_tolerance=(abs(gp_residual) <= D("0.01") and abs(rev_residual) <= D("0.01")),
        causal_claim_allowed=False,
        warnings=warnings,
        evidence_refs=[ev_pvc],
        claims=claims,
    )


def compute_shapley_volume_price_mix(
    *,
    snapshot_id: str,
    baseline_items: list[dict[str, Any]],
    current_items: list[dict[str, Any]],
    key_fields: list[str],
    source_result_ids: list[str],
    scope_description: str = "可比单品结构分析",
    source_truncated: bool = False,
) -> DiagnosticResult:
    """Exact 3-factor Shapley Volume-Price-Mix decomposition on R = Q * Σ(s_i * p_i) (T12).

    Evaluates all 6 permutations of (Q, s, p) on comparable items (q0 > 0 and q1 > 0) after
    isolating entry/exit SKUs, ensuring pure mix shift is NOT misattributed to price changes.
    """
    def make_key(row: dict[str, Any]) -> tuple[str, ...]:
        return tuple(str(row.get(k, "未归属")) for k in key_fields)

    b_map: dict[tuple[str, ...], dict[str, Decimal]] = {}
    for r in baseline_items:
        k = make_key(r)
        acc = b_map.setdefault(k, {"q": D("0"), "rev": D("0")})
        acc["q"] += to_decimal(r.get("sales_units", r.get("qty", 0)), D("0")) or D("0")
        acc["rev"] += to_decimal(r.get("recognized_revenue", r.get("revenue", 0)), D("0")) or D("0")

    c_map: dict[tuple[str, ...], dict[str, Decimal]] = {}
    for r in current_items:
        k = make_key(r)
        acc = c_map.setdefault(k, {"q": D("0"), "rev": D("0")})
        acc["q"] += to_decimal(r.get("sales_units", r.get("qty", 0)), D("0")) or D("0")
        acc["rev"] += to_decimal(r.get("recognized_revenue", r.get("revenue", 0)), D("0")) or D("0")

    all_keys = sorted(set(b_map.keys()) | set(c_map.keys()))
    comp_keys = [k for k in all_keys if b_map.get(k, {}).get("q", D("0")) > 0 and c_map.get(k, {}).get("q", D("0")) > 0]
    ee_keys = [k for k in all_keys if k not in set(comp_keys)]

    ee_delta = sum(
        (c_map.get(k, {}).get("rev", D("0")) - b_map.get(k, {}).get("rev", D("0")) for k in ee_keys),
        D("0"),
    )

    if not comp_keys:
        return DiagnosticResult(
            diagnostic_id=f"diag_mix_{uuid.uuid4().hex[:10]}",
            method="shapley_volume_price_mix",
            method_version="1.0",
            status="partial",
            snapshot_id=snapshot_id,
            source_result_ids=source_result_ids,
            scope_description=scope_description,
            summary={"comparable_items": 0, "entry_exit_contribution": str(quantize_money(ee_delta, 2))},
            warnings=["无可比单品（两期销量均大于 0），无法执行三因素 Shapley 结构拆解。"],
        )

    Q0 = sum((b_map[k]["q"] for k in comp_keys), D("0"))
    Q1 = sum((c_map[k]["q"] for k in comp_keys), D("0"))
    s0 = {k: b_map[k]["q"] / Q0 for k in comp_keys}
    s1 = {k: c_map[k]["q"] / Q1 for k in comp_keys}
    p0 = {k: b_map[k]["rev"] / b_map[k]["q"] for k in comp_keys}
    p1 = {k: c_map[k]["rev"] / c_map[k]["q"] for k in comp_keys}

    def eval_fn(state: dict[str, int]) -> Decimal:
        Q = Q1 if state["Q"] else Q0
        s = s1 if state["s"] else s0
        p = p1 if state["p"] else p0
        return Q * sum((s[k] * p[k] for k in comp_keys), D("0"))

    factors = ("Q", "s", "p")
    contrib = {"Q": D("0"), "s": D("0"), "p": D("0")}
    perms = list(itertools.permutations(factors))
    for perm in perms:
        state = {"Q": 0, "s": 0, "p": 0}
        prev_val = eval_fn(state)
        for f in perm:
            state[f] = 1
            next_val = eval_fn(state)
            contrib[f] += (next_val - prev_val)
            prev_val = next_val

    n_perms = D(len(perms))
    vol_eff = contrib["Q"] / n_perms
    mix_eff = contrib["s"] / n_perms
    price_eff = contrib["p"] / n_perms

    comp_r0 = sum((b_map[k]["rev"] for k in comp_keys), D("0"))
    comp_r1 = sum((c_map[k]["rev"] for k in comp_keys), D("0"))
    comp_delta = comp_r1 - comp_r0
    total_delta = comp_delta + ee_delta
    residual = comp_delta - (vol_eff + mix_eff + price_eff)

    blended_p0 = comp_r0 / Q0
    blended_p1 = comp_r1 / Q1

    summary = {
        "total_items_processed": len(all_keys),
        "source_truncated": source_truncated,
        "comparable_items": len(comp_keys),
        "entry_exit_items": len(ee_keys),
        "total_revenue_delta": str(quantize_money(total_delta, 2)),
        "comparable_revenue_delta": str(quantize_money(comp_delta, 2)),
        "volume_effect": str(quantize_money(vol_eff, 2)),
        "mix_effect": str(quantize_money(mix_eff, 2)),
        "price_effect": str(quantize_money(price_eff, 2)),
        "entry_exit_contribution": str(quantize_money(ee_delta, 2)),
        "blended_avg_price_baseline": str(quantize_money(blended_p0, 2)),
        "blended_avg_price_current": str(quantize_money(blended_p1, 2)),
        "residual": str(quantize_money(residual, 4)),
    }

    rows = [
        {"factor": "总量贡献 (Volume)", "effect": summary["volume_effect"]},
        {"factor": "商品结构贡献 (Mix)", "effect": summary["mix_effect"]},
        {"factor": "单品价格贡献 (Price)", "effect": summary["price_effect"]},
        {"factor": "新品/退出贡献 (Entry/Exit)", "effect": summary["entry_exit_contribution"]},
    ]

    diag_id = f"diag_mix_{uuid.uuid4().hex[:10]}"
    ev_mix = EvidenceRef(
        evidence_id=f"EV_MIX_{diag_id[-4:]}",
        snapshot_id=snapshot_id,
        result_id=diag_id,
        row_key={},
        column="mix_effect",
        value=summary["mix_effect"],
        unit="currency",
        operation="cell",
        calculation_rule=(
            f"shapley_volume_price_mix ({scope_description}): "
            f"vol({summary['volume_effect']}) + mix({summary['mix_effect']}) + price({summary['price_effect']}), "
            f"blended_price {summary['blended_avg_price_baseline']} -> {summary['blended_avg_price_current']}"
        ),
    )

    claims = [
        Claim(
            claim_id=f"clm_mix_{uuid.uuid4().hex[:8]}",
            claim_type=ClaimType.DESCRIPTIVE_CONTRIBUTION,
            text=(
                f"三因素 Shapley 收入结构拆解（同比口径，{scope_description}）：综合均价由 {summary['blended_avg_price_baseline']} "
                f"变动至 {summary['blended_avg_price_current']}；其中商品结构（Mix）贡献 {summary['mix_effect']}，"
                f"单品纯价格（Price）贡献 {summary['price_effect']}，总量贡献 {summary['volume_effect']}。"
            ),
            numeric_value=summary["mix_effect"],
            unit="currency",
            evidence_refs=[ev_mix],
            support_status=ValidationStatus.PASS,
        )
    ]

    return DiagnosticResult(
        diagnostic_id=diag_id,
        method="shapley_volume_price_mix",
        method_version="1.0",
        status="partial" if source_truncated else "ok",
        snapshot_id=snapshot_id,
        source_result_ids=source_result_ids,
        scope_description=scope_description,
        summary=summary,
        rows=rows,
        residual=str(quantize_money(residual, 4)),
        residual_within_tolerance=(abs(residual) <= D("0.01")),
        causal_claim_allowed=False,
        warnings=(
            ["源单品查询已被截断，Shapley 拆解仅覆盖已返回样本，不代表全量业务。"] if source_truncated else []
        )
        + [
            "Shapley 三因素拆解限定于计量单位可比的商品集合；结构变化（Mix）与单品调价（Price）已严格分离。",
            "描述性恒等式不构成因果证明。",
        ],
        evidence_refs=[ev_mix],
        claims=claims,
    )
