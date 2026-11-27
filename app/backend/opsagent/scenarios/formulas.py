"""Domain-agnostic unit economics & scenario formulas (extracted generic math ideas from R04).

Zero equity/ticker/DCF coupling. Exact Decimal arithmetic with explicit bounds and
infeasibility handling (T27, T28, T29).
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from opsagent.catalog.normalization import quantize_money, safe_divide

D = Decimal


def compute_unit_economics(
    *,
    units: Decimal,
    unit_price: Decimal,
    unit_cost: Decimal,
    fixed_cost: Optional[Decimal] = None,
    extra_campaign_cost: Optional[Decimal] = None,
) -> dict[str, Optional[Decimal]]:
    revenue = quantize_money(units * unit_price, 2)
    cogs = quantize_money(units * unit_cost, 2)
    gross_profit = quantize_money(revenue - cogs, 2)
    gross_margin = safe_divide(gross_profit, revenue, scale=6)
    unit_contrib = unit_price - unit_cost

    extra = extra_campaign_cost if extra_campaign_cost is not None else D("0")
    contribution_profit: Optional[Decimal] = None
    if fixed_cost is not None or extra_campaign_cost is not None:
        fc = fixed_cost if fixed_cost is not None else D("0")
        contribution_profit = quantize_money(gross_profit - fc - extra, 2)

    return {
        "units": units.quantize(D("0.01"), rounding=ROUND_HALF_UP),
        "unit_price": unit_price.quantize(D("0.0001"), rounding=ROUND_HALF_UP),
        "unit_cost": unit_cost.quantize(D("0.0001"), rounding=ROUND_HALF_UP),
        "unit_contribution": unit_contrib.quantize(D("0.0001"), rounding=ROUND_HALF_UP),
        "revenue": revenue,
        "cogs": cogs,
        "gross_profit": gross_profit,
        "gross_margin": gross_margin,
        "contribution_profit": contribution_profit,
    }


def apply_constant_elasticity(
    *,
    q0: Decimal,
    p0: Decimal,
    p1: Decimal,
    elasticity: Decimal,
) -> Decimal:
    """q1 = q0 * (p1 / p0) ^ ε. Requires p0 > 0, p1 > 0, elasticity <= 0."""
    if p0 <= 0 or p1 <= 0:
        raise ValueError("Constant elasticity requires strictly positive p0 and p1.")
    if elasticity > 0:
        raise ValueError("Price elasticity must be <= 0 for standard downward-sloping demand.")
    ratio = float(p1 / p0)
    factor = Decimal(str(ratio ** float(elasticity)))
    return (q0 * factor).quantize(D("0.01"), rounding=ROUND_HALF_UP)


def compute_breakeven(
    *,
    unit_price: Decimal,
    unit_cost: Decimal,
    fixed_cost: Optional[Decimal],
) -> tuple[bool, Optional[Decimal], Optional[Decimal], str]:
    """q_BE = F / (p - c); returns (feasible, units, revenue, reason) (T28)."""
    unit_margin = unit_price - unit_cost
    if unit_margin <= 0:
        return (
            False,
            None,
            None,
            f"单位贡献毛利 (p - c = {quantize_money(unit_margin, 4)}) 非正，不存在有限正销量盈亏平衡解。",
        )
    if fixed_cost is None:
        return (
            False,
            None,
            None,
            "缺少完整的固定成本（fixed_cost）输入，无法计算盈亏平衡销量；不自动补造默认值。",
        )
    if fixed_cost < 0:
        return (False, None, None, "固定成本不能为负数。")
    be_units = (fixed_cost / unit_margin).quantize(D("0.01"), rounding=ROUND_HALF_UP)
    be_rev = quantize_money(be_units * unit_price, 2)
    return (True, be_units, be_rev, "ok")
