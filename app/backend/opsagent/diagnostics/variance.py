"""Dimension variance contribution & scoped drill-down analysis (T01, T14, T15)."""
from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Literal, Optional

from opsagent.catalog.normalization import quantize_money, safe_divide, to_decimal
from opsagent.contracts import (
    Claim,
    ClaimType,
    ContributionRow,
    DiagnosticResult,
    EvidenceRef,
    ValidationStatus,
)


def compute_dimension_variance(
    *,
    snapshot_id: str,
    dimension: str,
    metric_id: str,
    rows: list[dict[str, Any]],
    source_result_id: str,
    baseline_col: Optional[str] = None,
    current_col: Optional[str] = None,
    top_n: int = 8,
    scope_description: str = "全部有效业务",
    denominator_scope: Literal["global", "parent"] = "global",
    near_zero_ratio: Decimal = Decimal("0.005"),
    near_zero_abs: Decimal = Decimal("1.00"),
    source_truncated: bool = False,
) -> DiagnosticResult:
    """Decompose total variance Δ = ΣΔ_i across one mutually exclusive dimension.

    Invariants:
    - Keeps '其他' bucket for tail items so ΣΔ_i == total_delta (residual = 0).
    - When |total_delta| is near zero (cancelling sub-items, T14), hides contribution_pct
      and reports absolute contribution only.
    - Explicitly marks denominator_scope and warns not to add across parallel dimensions (T15).
    """
    dim_col = dimension.replace(".", "_")
    b_col = baseline_col or f"baseline_{metric_id}"
    c_col = current_col or metric_id

    parsed: list[dict[str, Any]] = []
    total_base = Decimal("0")
    total_cur = Decimal("0")
    for r in rows:
        label = str(r.get(dim_col) if r.get(dim_col) is not None else "未归属")
        b = to_decimal(r.get(b_col), Decimal("0")) or Decimal("0")
        c = to_decimal(r.get(c_col), Decimal("0")) or Decimal("0")
        delta = c - b
        total_base += b
        total_cur += c
        parsed.append(
            {
                "label": label,
                "baseline": b,
                "current": c,
                "delta": delta,
                "is_unknown": label == "未归属",
            }
        )

    total_delta = total_cur - total_base
    scale_ref = max(abs(total_base), abs(total_cur), Decimal("1"))
    near_zero = abs(total_delta) <= near_zero_abs or (abs(total_delta) / scale_ref) < near_zero_ratio

    # Sort by absolute contribution descending (largest driver first)
    parsed.sort(key=lambda x: abs(x["delta"]), reverse=True)

    warnings: list[str] = [
        f"本表仅沿单一维度 '{dimension}' 拆解（分母范围：{denominator_scope} - {scope_description}）；"
        "地区、渠道、商品为不同观察视角，严禁跨维度贡献率相加。"
    ]
    if near_zero:
        warnings.append(
            f"总差异 Δ={quantize_money(total_delta, 2)} 接近于 0（子项正负抵消），"
            "已隐藏失真贡献比例，仅展示绝对贡献金额。"
        )

    if len(parsed) > top_n:
        kept = parsed[:top_n]
        rest = parsed[top_n:]
        other_b = sum((x["baseline"] for x in rest), Decimal("0"))
        other_c = sum((x["current"] for x in rest), Decimal("0"))
        kept.append(
            {
                "label": "其他",
                "baseline": other_b,
                "current": other_c,
                "delta": other_c - other_b,
                "is_other": True,
                "is_unknown": False,
                "row_count": len(rest),
            }
        )
    else:
        kept = parsed

    out_rows: list[dict[str, Any]] = []
    sum_deltas = Decimal("0")
    evidence_refs: list[EvidenceRef] = []

    for idx, item in enumerate(kept, start=1):
        delta = item["delta"]
        sum_deltas += delta
        contrib_pct = None if near_zero else safe_divide(delta, total_delta, scale=4)
        share_cur = safe_divide(item["current"], total_cur, scale=4) if total_cur != 0 else None
        crow = ContributionRow(
            dimension_value=item["label"],
            baseline=str(quantize_money(item["baseline"], 2)),
            current=str(quantize_money(item["current"], 2)),
            delta=str(quantize_money(delta, 2)),
            contribution_pct=str(contrib_pct) if contrib_pct is not None else None,
            share_of_current=str(share_cur) if share_cur is not None else None,
            is_other=bool(item.get("is_other", False)),
            is_unknown=bool(item.get("is_unknown", False)),
            row_count=int(item.get("row_count", 1)),
        )
        out_rows.append(crow.model_dump(mode="json"))

        if idx <= 3 and not crow.is_other:
            evidence_refs.append(
                EvidenceRef(
                    evidence_id=f"EV_VAR_{source_result_id[-4:]}_{idx:03d}",
                    snapshot_id=snapshot_id,
                    result_id=source_result_id,
                    row_key={dim_col: item["label"]},
                    column=f"delta_{metric_id}",
                    value=str(quantize_money(delta, 2)),
                    unit="currency",
                    operation="difference",
                    operand_columns=[c_col, b_col],
                    calculation_rule=f"delta = {c_col} - {b_col}",
                )
            )

    if source_truncated:
        warnings.append("源查询已触达行数上限被截断，本分解仅覆盖已返回样本，不代表全量业务总额。")

    residual = quantize_money(total_delta - sum_deltas, 4)

    claims: list[Claim] = []
    if out_rows:
        top = out_rows[0]
        pct_text = (
            f"，占总差异 {Decimal(top['contribution_pct']) * 100:.1f}%"
            if top["contribution_pct"] is not None
            else "（总差异接近于 0，仅展示绝对变动）"
        )
        claims.append(
            Claim(
                claim_id=f"clm_var_{uuid.uuid4().hex[:8]}",
                claim_type=ClaimType.DESCRIPTIVE_CONTRIBUTION,
                text=(
                    f"按 {dimension} 维度观察（范围：{scope_description}），"
                    f"'{top['dimension_value']}' 贡献最大，绝对变动 {top['delta']}{pct_text}。"
                    "该排序仅代表差异贡献集中度，不构成因果结论。"
                ),
                numeric_value=top["delta"],
                unit="currency",
                evidence_refs=evidence_refs[:1],
                support_status=ValidationStatus.PASS if evidence_refs else ValidationStatus.NOT_CHECKED,
            )
        )
        # Also surface largest negative drag item when top absolute mover is positive
        neg_items = [r for r in out_rows if not r.get("is_other") and Decimal(r["delta"]) < 0]
        if neg_items:
            neg_items.sort(key=lambda r: Decimal(r["delta"]))
            worst_neg = neg_items[0]
            if worst_neg["dimension_value"] != top["dimension_value"]:
                neg_ev = next(
                    (e for e in evidence_refs if e.row_key.get(dim_col) == worst_neg["dimension_value"]),
                    None,
                )
                if neg_ev is None:
                    neg_ev = EvidenceRef(
                        evidence_id=f"EV_VAR_{source_result_id[-4:]}_NEG",
                        snapshot_id=snapshot_id,
                        result_id=source_result_id,
                        row_key={dim_col: worst_neg["dimension_value"]},
                        column=f"delta_{metric_id}",
                        value=worst_neg["delta"],
                        unit="currency",
                        operation="difference",
                        operand_columns=[c_col, b_col],
                        calculation_rule=f"delta = {c_col} - {b_col}",
                    )
                    evidence_refs.append(neg_ev)
                claims.append(
                    Claim(
                        claim_id=f"clm_var_neg_{uuid.uuid4().hex[:8]}",
                        claim_type=ClaimType.DESCRIPTIVE_CONTRIBUTION,
                        text=(
                            f"负向拖累最显著项为 '{worst_neg['dimension_value']}'，"
                            f"{metric_id} 绝对变动 {worst_neg['delta']}。"
                        ),
                        numeric_value=worst_neg["delta"],
                        unit="currency",
                        evidence_refs=[neg_ev],
                        support_status=ValidationStatus.PASS,
                    )
                )

    return DiagnosticResult(
        diagnostic_id=f"diag_var_{uuid.uuid4().hex[:10]}",
        method="dimension_variance",
        method_version="1.0",
        status="partial" if source_truncated else "ok",
        snapshot_id=snapshot_id,
        source_result_ids=[source_result_id],
        scope_description=scope_description,
        denominator_scope=denominator_scope,
        summary={
            "dimension": dimension,
            "metric_id": metric_id,
            "total_baseline": str(quantize_money(total_base, 2)),
            "total_current": str(quantize_money(total_cur, 2)),
            "total_delta": str(quantize_money(total_delta, 2)),
            "near_zero_total_delta": near_zero,
            "item_count": len(parsed),
            "top_driver": out_rows[0]["dimension_value"] if out_rows else None,
        },
        rows=out_rows,
        residual=str(residual),
        residual_within_tolerance=(abs(residual) <= Decimal("0.01")),
        causal_claim_allowed=False,
        warnings=warnings,
        evidence_refs=evidence_refs,
        claims=claims,
    )
