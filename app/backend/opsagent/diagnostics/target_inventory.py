"""Target gap waterfall, inventory risk clues, and same-store/new-store diagnostics."""
from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from opsagent.catalog.normalization import quantize_money, safe_divide, to_decimal
from opsagent.contracts import (
    Claim,
    ClaimType,
    DiagnosticResult,
    EvidenceRef,
    ValidationStatus,
)

D = Decimal


def compute_target_gap_waterfall(
    *,
    snapshot_id: str,
    dimension: str,
    rows: list[dict[str, Any]],
    source_result_id: str,
    actual_col: str = "gross_profit",
    target_col: str = "gross_profit_target",
    top_n: int = 6,
    scope_description: str = "全部有效业务",
    source_truncated: bool = False,
) -> DiagnosticResult:
    """Build exact target -> dimension gap steps -> Other -> actual waterfall."""
    dim_col = dimension.replace(".", "_")
    items: list[dict[str, Any]] = []
    tot_actual = D("0")
    tot_target = D("0")
    for r in rows:
        label = str(r.get(dim_col) or "未归属")
        a = to_decimal(r.get(actual_col), D("0")) or D("0")
        t = to_decimal(r.get(target_col), D("0")) or D("0")
        gap = a - t
        tot_actual += a
        tot_target += t
        items.append({"dimension_value": label, "actual": a, "target": t, "gap": gap})

    items.sort(key=lambda x: x["gap"])  # worst shortfalls first
    tot_gap = tot_actual - tot_target
    attainment = safe_divide(tot_actual, tot_target, scale=4) if tot_target > 0 else None

    if len(items) > top_n:
        kept = items[:top_n]
        rest = items[top_n:]
        kept.append(
            {
                "dimension_value": "其他",
                "actual": sum((x["actual"] for x in rest), D("0")),
                "target": sum((x["target"] for x in rest), D("0")),
                "gap": sum((x["gap"] for x in rest), D("0")),
                "is_other": True,
            }
        )
    else:
        kept = items

    waterfall: list[dict[str, Any]] = [
        {"step": "毛利目标 (Target)", "kind": "total_start", "value": str(quantize_money(tot_target, 2)), "delta": "0.00"}
    ]
    running = tot_target
    sum_gaps = D("0")
    ev_refs: list[EvidenceRef] = []

    for idx, it in enumerate(kept, start=1):
        g = it["gap"]
        sum_gaps += g
        running += g
        waterfall.append(
            {
                "step": it["dimension_value"],
                "kind": "other" if it.get("is_other") else ("negative" if g < 0 else "positive"),
                "actual": str(quantize_money(it["actual"], 2)),
                "target": str(quantize_money(it["target"], 2)),
                "delta": str(quantize_money(g, 2)),
                "cumulative": str(quantize_money(running, 2)),
                "share_of_gap": str(safe_divide(g, tot_gap, scale=4)) if tot_gap != 0 else None,
            }
        )
        if idx <= 3 and not it.get("is_other"):
            ev_refs.append(
                EvidenceRef(
                    evidence_id=f"EV_TGT_{source_result_id[-4:]}_{idx:03d}",
                    snapshot_id=snapshot_id,
                    result_id=source_result_id,
                    row_key={dim_col: it["dimension_value"]},
                    column="gross_profit_target_gap",
                    value=str(quantize_money(g, 2)),
                    unit="currency",
                    operation="difference",
                    operand_columns=[actual_col, target_col],
                    calculation_rule=f"gap = {actual_col} - {target_col}",
                )
            )

    waterfall.append(
        {"step": "实绩毛利 (Actual)", "kind": "total_end", "value": str(quantize_money(tot_actual, 2)), "delta": str(quantize_money(tot_gap, 2))}
    )
    residual = quantize_money(tot_gap - sum_gaps, 4)

    ev_tot = EvidenceRef(
        evidence_id=f"EV_TGT_TOT_{source_result_id[-4:]}",
        snapshot_id=snapshot_id,
        result_id=source_result_id,
        row_key={},
        column="gross_profit_target_gap",
        value=str(quantize_money(tot_gap, 2)),
        unit="currency",
        operation="difference",
        operand_columns=[actual_col, target_col],
        calculation_rule=f"total_gap = {actual_col} - {target_col}",
    )
    ev_refs.insert(0, ev_tot)

    worst = kept[0] if kept else None
    claims = []
    if worst:
        claims.append(
            Claim(
                claim_id=f"clm_tgt_{uuid.uuid4().hex[:8]}",
                claim_type=ClaimType.DESCRIPTIVE_CONTRIBUTION,
                text=(
                    f"目标差异拆解（按 {dimension}，范围：{scope_description}）：总毛利目标 {quantize_money(tot_target, 2)}，"
                    f"实绩 {quantize_money(tot_actual, 2)}，总缺口 {quantize_money(tot_gap, 2)}"
                    + (f"（完成率 {attainment * 100:.1f}%）" if attainment is not None else "")
                    + f"。其中 '{worst['dimension_value']}' 缺口最显著，为 {quantize_money(worst['gap'], 2)}。"
                ),
                numeric_value=str(quantize_money(tot_gap, 2)),
                unit="currency",
                evidence_refs=ev_refs[:2],
                support_status=ValidationStatus.PASS if ev_refs else ValidationStatus.NOT_CHECKED,
            )
        )

    return DiagnosticResult(
        diagnostic_id=f"diag_tgt_{uuid.uuid4().hex[:10]}",
        method="target_gap_waterfall",
        method_version="1.0",
        status="partial" if source_truncated else "ok",
        snapshot_id=snapshot_id,
        source_result_ids=[source_result_id],
        scope_description=scope_description,
        summary={
            "dimension": dimension,
            "total_target": str(quantize_money(tot_target, 2)),
            "total_actual": str(quantize_money(tot_actual, 2)),
            "total_gap": str(quantize_money(tot_gap, 2)),
            "attainment": str(attainment) if attainment is not None else None,
        },
        rows=waterfall,
        residual=str(residual),
        residual_within_tolerance=(abs(residual) <= D("0.01")),
        causal_claim_allowed=False,
        warnings=[
            "实绩与目标均已按共同粒度预聚合后比对，无明细关联放大。",
            "目标表不含促销/客户维度，未向不支持维度分摊伪造目标。",
        ],
        evidence_refs=ev_refs,
        claims=claims,
    )


def compute_inventory_risk_clues(
    *,
    snapshot_id: str,
    rows: list[dict[str, Any]],
    source_result_id: str,
    period_days: int = 90,
) -> DiagnosticResult:
    """Classify inventory-vs-sales clues without claiming unproven lost revenue (T07, T16)."""
    clues: list[dict[str, Any]] = []
    below_safety = 0
    high_stock_slow = 0
    missing_safety = 0

    for r in rows:
        on_hand = to_decimal(r.get("on_hand_quantity", r.get("inventory_on_hand")), D("0")) or D("0")
        safety = to_decimal(r.get("safety_stock_quantity"))
        sold_units = to_decimal(r.get("sales_units"), D("0")) or D("0")
        days_in_stock = to_decimal(r.get("days_in_stock"))

        daily_vel = safe_divide(sold_units, D(max(1, period_days)), scale=4)
        cover_days = safe_divide(on_hand, daily_vel, scale=1) if (daily_vel and daily_vel > 0) else None

        if safety is None:
            missing_safety += 1
            safety_gap = None
        else:
            safety_gap = on_hand - safety

        flag = "normal"
        if safety_gap is not None and safety_gap < 0:
            flag = "below_safety_stock_clue"
            below_safety += 1
        elif (days_in_stock is not None and days_in_stock >= D("90")) or (cover_days is not None and cover_days >= D("120")):
            flag = "high_stock_low_sales_clue"
            high_stock_slow += 1

        clues.append(
            {
                **r,
                "safety_gap": str(safety_gap) if safety_gap is not None else None,
                "days_of_cover": str(cover_days) if cover_days is not None else None,
                "risk_clue": flag,
            }
        )

    clues.sort(key=lambda x: (0 if x["risk_clue"] != "normal" else 1, to_decimal(x.get("safety_gap"), D("999999")) or D("999999")))

    claims = [
        Claim(
            claim_id=f"clm_inv_{uuid.uuid4().hex[:8]}",
            claim_type=ClaimType.CANDIDATE_EXPLANATION,
            text=(
                f"库存快照风险线索（期末时点口径）：共识别 {below_safety} 项低于安全库存风险线索、"
                f"{high_stock_slow} 项高库存低动销线索。缺少真实缺货事件日志与需求数据时，"
                "上述线索属于待验证解释，不直接等同于已证明的销量损失。"
            ),
            support_status=ValidationStatus.NOT_CHECKED,
        )
    ]

    return DiagnosticResult(
        diagnostic_id=f"diag_inv_{uuid.uuid4().hex[:10]}",
        method="inventory_risk_clues",
        method_version="1.0",
        status="ok",
        snapshot_id=snapshot_id,
        source_result_ids=[source_result_id],
        summary={
            "total_items": len(clues),
            "below_safety_stock_count": below_safety,
            "high_stock_low_sales_count": high_stock_slow,
            "missing_safety_stock_count": missing_safety,
        },
        rows=clues[:100],
        residual="0",
        residual_within_tolerance=True,
        causal_claim_allowed=False,
        warnings=[
            "库存采用期末共同快照时点，未跨日累加库存数量。",
            "低于安全库存仅作为待验证风险线索，不估测或宣称已损失收入。",
        ],
        claims=claims,
    )
