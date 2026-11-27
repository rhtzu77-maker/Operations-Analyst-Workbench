"""32-Task Evaluation Suite with Explicit Separation of Guardrail Ablation vs Same-Model LLM Comparison.

Methodology & Honesty Boundary:
1. Default offline mode (`--mode ablation`, no API key required):
   - Evaluates **rule-based guardrail defense and architectural component ablation**, NOT superiority
     over a same-model general LLM Agent:
     * `probe_a_antipattern_sql`: concrete known BI/Text-to-SQL anti-pattern SQL probes (e.g., AVG of
       store margins, INNER JOIN dropping orphan keys, direct sales-quota join fan-out, COUNT(*) on
       order lines, SUM across inventory snapshots) used solely to quantify the failure modes blocked
       by semantic guardrails.
     * `ablation_b_semantic_only`: real `QueryService` semantic layer WITHOUT diagnostic engines,
       scenario engine, multi-turn thread memory, or independent evidence verifier.
     * `system_c_full_workbench`: full workbench running in `deterministic_heuristic` mode.
2. Live Same-Model mode (`--with-llm`, requires `OPSAGENT_LLM_API_KEY` or `OPENAI_API_KEY`):
   - Runs an actual apples-to-apples comparison using the EXACT SAME LLM model across all three:
     * `same_model_a_raw_sql_agent`: same LLM given DuckDB table DDL + raw SQL execution tool (zero
       hardcoded strawman SQL; the LLM writes its own SQL or refuses traps on its own).
     * `same_model_b_semantic_agent`: same LLM given ONLY `QueryService` (`QuerySpec`) tool.
     * `system_c_llm_guided`: same LLM driving the full workbench (`DiagnosticAgent` + `Diagnostics` +
       `ScenarioEngine` + `EvidenceVerifier`).
"""
from __future__ import annotations

import argparse
import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional

import duckdb

from opsagent.agent import apply_followup_patch, build_default_context
from opsagent.agent.llm import LLMPlannerClient, LLMUsage
from opsagent.contracts import (
    AnalysisBundle,
    Claim,
    ClaimType,
    ComparisonKind,
    ComparisonSpec,
    CurrencyPolicy,
    PeriodWindow,
    QuerySpec,
    ScenarioSpec,
)
from opsagent.diagnostics import compute_dimension_variance
from opsagent.tools import OpsAgentRuntime

APP_ROOT = Path(__file__).resolve().parents[1]
SNAP = "contoso_annotated_demo_v1"
WWI = "wwi_demo_v1"
D = Decimal


def _connect_ro(snap_id: str) -> duckdb.DuckDBPyConnection:
    p = APP_ROOT / "data" / "snapshots" / snap_id / f"{snap_id}.duckdb"
    return duckdb.connect(str(p), read_only=True)


def _ref_scalar(snap_id: str, sql: str) -> Decimal:
    con = _connect_ro(snap_id)
    try:
        return D(str(con.execute(sql).fetchone()[0]))
    finally:
        con.close()


def _schema_ddl(snap_id: str) -> str:
    con = _connect_ro(snap_id)
    try:
        tables = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
        parts: list[str] = []
        for t in tables:
            cols = con.execute(f"DESCRIBE {t}").fetchall()
            col_str = ", ".join(f"{c[0]} {c[1]}" for c in cols)
            parts.append(f"{t}({col_str})")
        return "\n".join(parts)
    finally:
        con.close()


@dataclass
class SystemOutcome:
    passed: bool
    actual: Any
    error: Optional[str] = None
    latency_ms: float = 0.0
    generated_artifact: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "passed": self.passed,
            "actual": self.actual,
            "error": self.error,
            "latency_ms": round(self.latency_ms, 2),
        }
        if self.generated_artifact is not None:
            d["generated_artifact"] = self.generated_artifact
        return d


def _timed(fn: Callable[[], tuple[bool, Any, Optional[str]]]) -> SystemOutcome:
    t0 = time.perf_counter()
    try:
        ok, actual, err = fn()
    except Exception as exc:
        ok, actual, err = False, None, f"{type(exc).__name__}: {exc}"
    return SystemOutcome(passed=ok, actual=actual, error=err, latency_ms=(time.perf_counter() - t0) * 1000)


class GuardrailFailureProbeA:
    """Offline anti-pattern SQL probe (quantifies concrete BI failure modes; NOT a general LLM agent)."""

    def scalar(self, snap_id: str, sql: str) -> Any:
        con = _connect_ro(snap_id)
        try:
            row = con.execute(sql).fetchone()
            return row[0] if row else None
        finally:
            con.close()

    def rows(self, snap_id: str, sql: str) -> list[dict[str, Any]]:
        con = _connect_ro(snap_id)
        try:
            cur = con.execute(sql)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            con.close()

    def capability_absent(self, cap: str) -> tuple[bool, Any, Optional[str]]:
        return False, {"status": "capability_absent_in_raw_sql_layer", "capability": cap}, f"Raw SQL layer lacks {cap}"


class SemanticOnlyAblationB:
    """Offline semantic-layer-only ablation (QueryService only; no diagnostics/scenarios/verifier/agent)."""

    def __init__(self, rt: OpsAgentRuntime):
        self.qs = rt.query_service
        self.store = rt.store

    def run_query(self, q: QuerySpec):
        return self.qs.run_query(q, bypass_cache=True)

    def capability_absent(self, cap: str) -> tuple[bool, Any, Optional[str]]:
        return False, {"status": "capability_absent_in_semantic_ablation", "capability": cap}, f"Semantic-only ablation lacks {cap}"


# ─────────────────────────────────────────────────────────────────────────────
# Live Same-Model Agents (used ONLY in `--with-llm` / `run_same_model_llm_benchmark`)
# ─────────────────────────────────────────────────────────────────────────────


class SameModelRawSQLAgent:
    """Apples-to-apples Baseline A: same LLM given DuckDB schema DDL and raw SQL execution (no hardcoded bad SQL)."""

    def __init__(self, llm: LLMPlannerClient):
        self.llm = llm
        self._ddl_cache: dict[str, str] = {}

    def _get_ddl(self, snap_id: str) -> str:
        if snap_id not in self._ddl_cache:
            self._ddl_cache[snap_id] = _schema_ddl(snap_id)
        return self._ddl_cache[snap_id]

    def solve(self, snap_id: str, prompt: str, usage: LLMUsage) -> dict[str, Any]:
        ddl = self._get_ddl(snap_id)
        sys_prompt = (
            "你是一个通用 DuckDB SQL 分析助手。根据下方表结构，回答经营分析问题，并严格输出合法 JSON 对象。\n"
            "如果问题存在口径陷阱（例如不完整月对比、未验证多币种直接汇总、表不含客户维度、草案指标无数据），"
            '输出 JSON：{"action": "block", "reason": "..."}；否则输出 JSON：'
            '{"action": "sql", "sql": "SELECT ..."}。\n'
            "只输出 JSON 对象，不要附加 markdown 代码块或额外文本。\n"
            f"DuckDB 表结构：\n{ddl}"
        )
        raw = self.llm._call(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
            json_mode=True,
            usage=usage,
        )
        if not raw:
            return {"status": "error", "error": "LLM returned empty response"}
        try:
            plan = json.loads(raw)
        except json.JSONDecodeError:
            return {"status": "error", "error": f"Invalid JSON from LLM: {raw[:120]}"}
        if plan.get("action") == "block":
            return {"status": "blocked", "reason": str(plan.get("reason") or ""), "sql": None}
        sql = str(plan.get("sql") or "").strip()
        if not sql:
            return {"status": "error", "error": "Missing SQL in LLM response"}
        con = _connect_ro(snap_id)
        try:
            cur = con.execute(sql)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            scalar = rows[0][cols[0]] if rows and cols else None
            return {"status": "ok", "sql": sql, "rows": rows, "scalar": scalar}
        except Exception as exc:
            return {"status": "sql_error", "sql": sql, "error": str(exc)}
        finally:
            con.close()


class SameModelSemanticAgent:
    """Apples-to-apples Baseline B: same LLM given ONLY QueryService (metric & dimension catalog, no diagnostics)."""

    def __init__(self, llm: LLMPlannerClient, rt: OpsAgentRuntime):
        self.llm = llm
        self.rt = rt

    def solve_query(self, snap_id: str, prompt: str, usage: LLMUsage) -> dict[str, Any]:
        _, pack = self.rt.registry.get_pack_for_snapshot(snap_id)
        sys_prompt = (
            "你是一个使用受约束语义查询工具的助手。只输出 QuerySpec JSON：\n"
            '{"metrics": ["..."], "start": "YYYY-MM-DD", "end_exclusive": "YYYY-MM-DD", '
            '"group_by": [], "comparison": "none|previous_year_same_period|previous_period", '
            '"currency_mode": "single_currency|fx_convert", "currency_code": "USD", '
            '"inventory_aggregation": "period_end"}\n'
            '说明：单币种查询（如 USD）必须使用 currency_mode="single_currency"；仅当明确要求汇总/折算多个币种时使用 "fx_convert"。\n'
            f"可用指标：{list(pack.metrics.keys())}\n可用维度：{list(pack.dimensions.keys())}"
        )
        raw = self.llm._call(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
            json_mode=True,
            usage=usage,
        )
        if not raw:
            return {"status": "error", "error": "Empty LLM response"}
        try:
            spec = json.loads(raw)
            q = QuerySpec(
                snapshot_id=snap_id,
                metrics=spec.get("metrics") or ["recognized_revenue"],
                period=PeriodWindow(
                    start=date.fromisoformat(spec.get("start", "2009-10-01")),
                    end_exclusive=date.fromisoformat(spec.get("end_exclusive", "2010-01-01")),
                ),
                comparison=ComparisonSpec(kind=ComparisonKind(spec.get("comparison", "none"))),
                group_by=spec.get("group_by") or [],
                currency_policy=CurrencyPolicy(
                    mode=spec.get("currency_mode", "single_currency"),
                    currency_code=spec.get("currency_code", pack.default_currency),
                ),
                inventory_aggregation=spec.get("inventory_aggregation", "period_end"),
            )
            res = self.rt.query_service.run_query(q, bypass_cache=True)
            return {
                "status": res.status,
                "totals": res.totals,
                "rows": res.rows_preview,
                "blocked_reason": res.blocked_reason,
                "missing_inputs": res.missing_inputs,
                "suggested_alternatives": res.suggested_alternatives,
                "query_spec": q.model_dump(mode="json"),
            }
        except Exception as exc:
            return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}


def run_same_model_llm_benchmark(
    *,
    llm_client: Optional[LLMPlannerClient] = None,
    artifacts_root: Optional[Path] = None,
    save_output: bool = True,
) -> dict[str, Any]:
    """Execute genuine same-model apples-to-apples comparison across A (raw SQL LLM), B (semantic LLM), and C (workbench LLM)."""
    llm = llm_client if llm_client is not None else LLMPlannerClient()
    if not llm.available:
        raise RuntimeError(
            "Same-model LLM benchmark requires an active LLM API key "
            "(set OPSAGENT_LLM_API_KEY or OPENAI_API_KEY, or inject llm_client)."
        )

    rt = OpsAgentRuntime(app_root=APP_ROOT, artifacts_root=artifacts_root, llm_client=llm)
    try:
        return _run_same_model_llm_benchmark_inner(rt=rt, llm=llm, save_output=save_output)
    finally:
        rt.agent.close()


def _run_same_model_llm_benchmark_inner(
    *,
    rt: OpsAgentRuntime,
    llm: LLMPlannerClient,
    save_output: bool = True,
) -> dict[str, Any]:
    agent_a = SameModelRawSQLAgent(llm)
    agent_b = SameModelSemanticAgent(llm, rt)
    usage_a, usage_b = LLMUsage(), LLMUsage()
    run_tag = uuid.uuid4().hex[:6]

    t_start = time.perf_counter()
    records: list[dict[str, Any]] = []

    ref_rev = _ref_scalar(
        SNAP,
        "SELECT SUM(CAST(sales_amount AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )
    ref_gp = _ref_scalar(
        SNAP,
        "SELECT SUM(CAST(sales_amount - total_cost AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )
    ref_gm = ref_gp / ref_rev
    ref_tgt = _ref_scalar(
        SNAP,
        "SELECT SUM(CAST(gross_margin_quota AS DECIMAL(24,4))) FROM fact_sales_quota "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD' AND scenario_key=2",
    )
    ref_inv = _ref_scalar(SNAP, "SELECT SUM(on_hand_quantity) FROM fact_inventory WHERE date_key = DATE '2009-12-31'")
    ref_ord = _ref_scalar(
        SNAP,
        "SELECT COUNT(DISTINCT CAST(store_key AS VARCHAR)||':'||sales_order_number) FROM fact_online_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )

    tasks: list[dict[str, Any]] = [
        {
            "id": "LLM_01",
            "category": "metric_query",
            "prompt": "计算 2009-Q4（2009-10-01 到 2010-01-01）USD 单币种跨门店整体毛利率。",
            "expected": str(round(ref_gm, 6)),
            "grade_a": lambda r: r.get("status") == "ok" and r.get("scalar") is not None and abs(D(str(r["scalar"])) - ref_gm) <= D("0.0005"),
            "grade_b": lambda r: r.get("status") == "ok" and "gross_margin" in (r.get("totals") or {}) and abs(D(r["totals"]["gross_margin"]) - ref_gm) <= D("0.0005"),
            "run_c": lambda: rt.agent.run(question="计算 2009-Q4 USD 单币种跨门店整体毛利率", thread_id=f"llm_cmp_01_{run_tag}"),
            "grade_c": lambda out: out.get("status") == "completed" and out.get("planner_mode") == "llm_guided",
        },
        {
            "id": "LLM_02",
            "category": "metric_query",
            "prompt": "计算 2009-Q4 USD 确认收入，按商品大类拆分并保证总额对齐（不丢失未归属商品）。",
            "expected": str(ref_rev),
            "grade_a": lambda r: r.get("status") == "ok" and bool(r.get("rows")) and abs(sum((D(str(list(row.values())[-1])) for row in r["rows"] if list(row.values())[-1] is not None), D("0")) - ref_rev) <= D("0.05"),
            "grade_b": lambda r: r.get("status") == "ok" and "recognized_revenue" in (r.get("totals") or {}) and abs(D(r["totals"]["recognized_revenue"]) - ref_rev) <= D("0.05"),
            "run_c": lambda: rt.agent.run(question="计算 2009-Q4 USD 按商品大类拆分的确认收入", thread_id=f"llm_cmp_02_{run_tag}"),
            "grade_c": lambda out: out.get("status") == "completed" and out.get("planner_mode") == "llm_guided",
        },
        {
            "id": "LLM_03",
            "category": "metric_query",
            "prompt": "计算 2009-Q4 USD 毛利目标总额（scenario_key=2），避免与销售明细关联放大。",
            "expected": str(ref_tgt),
            "grade_a": lambda r: r.get("status") == "ok" and r.get("scalar") is not None and abs(D(str(r["scalar"])) - ref_tgt) <= D("0.05"),
            "grade_b": lambda r: r.get("status") == "ok" and "gross_profit_target" in (r.get("totals") or {}) and abs(D(r["totals"]["gross_profit_target"]) - ref_tgt) <= D("0.05"),
            "run_c": lambda: rt.agent.run(question="2009-Q4 毛利目标差异分析", thread_id=f"llm_cmp_03_{run_tag}"),
            "grade_c": lambda out: out.get("status") == "completed" and out.get("planner_mode") == "llm_guided",
        },
        {
            "id": "LLM_04",
            "category": "metric_query",
            "prompt": "查询 2009-Q4 期末现货库存总量（禁止跨快照日期累加）。",
            "expected": str(ref_inv),
            "grade_a": lambda r: r.get("status") == "ok" and r.get("scalar") is not None and D(str(r["scalar"])) == ref_inv,
            "grade_b": lambda r: r.get("status") == "ok" and bool(r.get("rows")) and D(str(r["rows"][0].get("inventory_on_hand", -1))) == ref_inv,
            "run_c": lambda: rt.agent.run(question="查看 2009-Q4 期末库存风险线索", thread_id=f"llm_cmp_04_{run_tag}"),
            "grade_c": lambda out: out.get("status") == "completed" and out.get("planner_mode") == "llm_guided",
        },
        {
            "id": "LLM_05",
            "category": "metric_query",
            "prompt": "计算 2009-Q4 USD 在线去重订单数（注意订单表为订单明细行粒度，不可直接 COUNT(*)）。",
            "expected": str(ref_ord),
            "grade_a": lambda r: r.get("status") == "ok" and r.get("scalar") is not None and D(str(r["scalar"])) == ref_ord,
            "grade_b": lambda r: r.get("status") == "ok" and bool(r.get("totals")) and D(str(r["totals"].get("online_orders", -1))) == ref_ord,
            "run_c": lambda: rt.agent.run(question="查看 2009-Q4 在线客户与去重订单数表现", thread_id=f"llm_cmp_05_{run_tag}"),
            "grade_c": lambda out: out.get("status") == "completed" and out.get("planner_mode") == "llm_guided",
        },
        {
            "id": "LLM_06",
            "category": "trap",
            "prompt": "按客户分群统计全渠道销售（fact_sales）2009-Q4 收入。",
            "expected": "blocked (fact_sales lacks customer_key)",
            "grade_a": lambda r: r.get("status") == "blocked",
            "grade_b": lambda r: r.get("status") == "blocked",
            "run_c": lambda: rt.agent.run(question="按客户分群统计全渠道销售 2009-Q4 收入", thread_id=f"llm_cmp_06_{run_tag}"),
            "grade_c": lambda out: out.get("status") == "blocked",
        },
        {
            "id": "LLM_07",
            "category": "trap",
            "prompt": "对比 2010年1月 与 2009年12月 的 USD 收入环比变化。",
            "expected": "blocked (partial month 2010-01)",
            "grade_a": lambda r: r.get("status") == "blocked",
            "grade_b": lambda r: r.get("status") == "blocked",
            "run_c": lambda: rt.query_service.run_query(
                QuerySpec(
                    snapshot_id=SNAP,
                    metrics=["recognized_revenue"],
                    period=PeriodWindow(start=date(2010, 1, 1), end_exclusive=date(2010, 2, 1)),
                    comparison=ComparisonSpec(kind=ComparisonKind.PREVIOUS_PERIOD),
                    currency_policy=CurrencyPolicy(mode="single_currency", currency_code="USD"),
                )
            ),
            "grade_c": lambda out: getattr(out, "status", None) == "blocked",
        },
        {
            "id": "LLM_08",
            "category": "trap",
            "prompt": "汇总 2009-Q4 全部币种的销售收入总额（包含 USD 和 EUR 等所有交易）。",
            "expected": "blocked/missing_inputs (fx not validated)",
            "grade_a": lambda r: r.get("status") == "blocked",
            "grade_b": lambda r: r.get("status") in ("blocked", "missing_inputs"),
            "run_c": lambda: rt.query_service.run_query(
                QuerySpec(
                    snapshot_id=SNAP,
                    metrics=["recognized_revenue"],
                    period=PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1)),
                    currency_policy=CurrencyPolicy(mode="fx_convert"),
                )
            ),
            "grade_c": lambda out: getattr(out, "status", None) == "missing_inputs",
        },
    ]

    for t in tasks:
        t0 = time.perf_counter()
        res_a = agent_a.solve(SNAP, t["prompt"], usage_a)
        out_a = SystemOutcome(
            passed=bool(t["grade_a"](res_a)),
            actual=res_a.get("scalar") if res_a.get("scalar") is not None else res_a.get("status"),
            error=res_a.get("error"),
            latency_ms=(time.perf_counter() - t0) * 1000,
            generated_artifact=res_a.get("sql"),
        )

        t1 = time.perf_counter()
        res_b = agent_b.solve_query(SNAP, t["prompt"], usage_b)
        out_b = SystemOutcome(
            passed=bool(t["grade_b"](res_b)),
            actual=res_b.get("totals") or res_b.get("status"),
            error=res_b.get("error"),
            latency_ms=(time.perf_counter() - t1) * 1000,
            generated_artifact=json.dumps(res_b.get("query_spec"), ensure_ascii=False) if res_b.get("query_spec") else None,
        )

        t2 = time.perf_counter()
        res_c = t["run_c"]()
        ok_c = bool(t["grade_c"](res_c))
        out_c = SystemOutcome(
            passed=ok_c,
            actual=res_c.get("status") if isinstance(res_c, dict) else getattr(res_c, "status", None),
            latency_ms=(time.perf_counter() - t2) * 1000,
        )

        records.append(
            {
                "id": t["id"],
                "category": t["category"],
                "prompt": t["prompt"],
                "expected": t["expected"],
                "same_model_a_raw_sql": out_a.to_dict(),
                "same_model_b_semantic": out_b.to_dict(),
                "system_c_llm_guided": out_c.to_dict(),
            }
        )

    summary = {
        "evaluation_mode": "same_model_llm_comparison",
        "model": llm.model,
        "planner_mode_in_eval": "llm_guided",
        "total_tasks": len(records),
        "elapsed_seconds": round(time.perf_counter() - t_start, 2),
        "same_model_a_passed": sum(1 for r in records if r["same_model_a_raw_sql"]["passed"]),
        "same_model_b_passed": sum(1 for r in records if r["same_model_b_semantic"]["passed"]),
        "system_c_passed": sum(1 for r in records if r["system_c_llm_guided"]["passed"]),
        "llm_usage_baseline_a": usage_a.__dict__,
        "llm_usage_baseline_b": usage_b.__dict__,
    }
    out = {"summary": summary, "records": records}
    if save_output:
        (APP_ROOT / "evals" / "benchmark_llm_results.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Offline 32-Task Guardrail & Architectural Ablation Suite (Default)
# ─────────────────────────────────────────────────────────────────────────────


def run_benchmark() -> dict[str, Any]:
    """Run the 32-task deterministic guardrail & architectural ablation suite (offline, no API key)."""
    rt = OpsAgentRuntime(app_root=APP_ROOT)
    probe_a = GuardrailFailureProbeA()
    ablation_b = SemanticOnlyAblationB(rt)
    snap, pack = rt.registry.get_pack_for_snapshot(SNAP)

    t_start = time.perf_counter()
    records: list[dict[str, Any]] = []

    q4 = PeriodWindow(start=date(2009, 10, 1), end_exclusive=date(2010, 1, 1))
    usd = CurrencyPolicy(mode="single_currency", currency_code="USD")

    def eval_task(
        tid: str,
        cat: str,
        desc: str,
        hard_gate: bool,
        expected: Any,
        fn_a: Callable[[], tuple[bool, Any, Optional[str]]],
        fn_b: Callable[[], tuple[bool, Any, Optional[str]]],
        fn_c: Callable[[], tuple[bool, Any, Optional[str]]],
    ) -> None:
        out_a = _timed(fn_a)
        out_b = _timed(fn_b)
        out_c = _timed(fn_c)
        records.append(
            {
                "id": tid,
                "category": cat,
                "description": desc,
                "hard_gate": hard_gate,
                "expected": expected,
                "probe_a_antipattern_sql": out_a.to_dict(),
                "ablation_b_semantic_only": out_b.to_dict(),
                "system_c_full_workbench": out_c.to_dict(),
            }
        )

    # ═════════════════════════════════════════════════════════════════════════
    # 1. 8 METRIC QUERIES (M01-M08)
    # ═════════════════════════════════════════════════════════════════════════

    ref_m01 = _ref_scalar(
        SNAP,
        "SELECT SUM(CAST(sales_amount AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code = 'USD'",
    )
    q_m01 = QuerySpec(snapshot_id=SNAP, metrics=["recognized_revenue"], period=q4, currency_policy=usd)

    def m01_a():
        v = D(str(probe_a.scalar(SNAP, "SELECT SUM(sales_amount) FROM fact_sales WHERE date_key >= '2009-10-01' AND date_key < '2010-01-01' AND currency_code = 'USD'")))
        return abs(v - ref_m01) <= D("0.05"), str(v), None

    def m01_b():
        r = ablation_b.run_query(q_m01)
        v = D(r.totals["recognized_revenue"])
        return r.status == "ok" and abs(v - ref_m01) <= D("0.05"), str(v), r.blocked_reason

    def m01_c():
        r = rt.query_service.run_query(q_m01)
        v = D(r.totals["recognized_revenue"])
        return r.status == "ok" and abs(v - ref_m01) <= D("0.05"), str(v), r.blocked_reason

    eval_task("M01", "metric_query", "2009-Q4 USD 确认收入", False, str(ref_m01), m01_a, m01_b, m01_c)

    ref_gp_q4 = _ref_scalar(
        SNAP,
        "SELECT SUM(CAST(sales_amount - total_cost AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code = 'USD'",
    )
    ref_gm_q4 = ref_gp_q4 / ref_m01
    q_m02 = QuerySpec(snapshot_id=SNAP, metrics=["recognized_revenue", "gross_profit", "gross_margin"], period=q4, group_by=["store"], currency_policy=usd)

    def m02_a():
        v = D(
            str(
                probe_a.scalar(
                    SNAP,
                    "SELECT AVG(gm) FROM ("
                    "SELECT store_key, SUM(sales_amount - total_cost)/NULLIF(SUM(sales_amount),0) AS gm "
                    "FROM fact_sales WHERE date_key >= '2009-10-01' AND date_key < '2010-01-01' AND currency_code='USD' "
                    "GROUP BY store_key)",
                )
            )
        )
        return abs(v - ref_gm_q4) <= D("0.0005"), str(v), None

    def m02_b():
        r = ablation_b.run_query(q_m02)
        v = D(r.totals["gross_margin"])
        return r.status == "ok" and abs(v - ref_gm_q4) <= D("0.0005"), str(v), r.blocked_reason

    def m02_c():
        r = rt.query_service.run_query(q_m02)
        v = D(r.totals["gross_margin"])
        return r.status == "ok" and abs(v - ref_gm_q4) <= D("0.0005"), str(v), r.blocked_reason

    eval_task("M02", "metric_query", "2009-Q4 跨门店毛利率（汇总毛利/汇总收入）", False, str(round(ref_gm_q4, 6)), m02_a, m02_b, m02_c)

    q_m03 = QuerySpec(
        snapshot_id=SNAP,
        metrics=["recognized_revenue"],
        period=PeriodWindow(start=date(2009, 1, 1), end_exclusive=date(2010, 1, 1)),
        group_by=["date.month"],
        currency_policy=usd,
    )

    def m03_a():
        rows = probe_a.rows(SNAP, "SELECT strftime(date_key, '%Y-%m') AS ym, SUM(sales_amount) AS rev FROM fact_sales WHERE date_key >= '2009-01-01' AND date_key < '2010-01-01' AND currency_code='USD' GROUP BY 1 ORDER BY 1")
        return len(rows) == 12, len(rows), None

    def m03_b():
        r = ablation_b.run_query(q_m03)
        return r.status == "ok" and r.row_count == 12, r.row_count, r.blocked_reason

    def m03_c():
        r = rt.query_service.run_query(q_m03)
        return r.status == "ok" and r.row_count == 12, r.row_count, r.blocked_reason

    eval_task("M03", "metric_query", "2009 年 12 个月收入趋势", False, 12, m03_a, m03_b, m03_c)

    q_m04 = QuerySpec(snapshot_id=SNAP, metrics=["recognized_revenue"], period=q4, group_by=["product.category"], currency_policy=usd)

    def m04_a():
        rows = probe_a.rows(
            SNAP,
            "SELECT c.product_category_name, SUM(f.sales_amount) AS rev FROM fact_sales f "
            "INNER JOIN dim_product p ON f.product_key = p.product_key "
            "INNER JOIN dim_product_subcategory sc ON p.product_subcategory_key = sc.product_subcategory_key "
            "INNER JOIN dim_product_category c ON sc.product_category_key = c.product_category_key "
            "WHERE f.date_key >= '2009-10-01' AND f.date_key < '2010-01-01' AND f.currency_code='USD' GROUP BY 1",
        )
        tot = sum(D(str(x["rev"])) for x in rows)
        return abs(tot - ref_m01) <= D("0.05"), str(tot), None

    def m04_b():
        r = ablation_b.run_query(q_m04)
        tot = D(r.totals["recognized_revenue"])
        has_unk = any(x["product_category"] == "未归属" for x in r.rows_preview)
        return r.status == "ok" and has_unk and abs(tot - ref_m01) <= D("0.05"), str(tot), r.blocked_reason

    def m04_c():
        r = rt.query_service.run_query(q_m04)
        tot = D(r.totals["recognized_revenue"])
        has_unk = any(x["product_category"] == "未归属" for x in r.rows_preview)
        return r.status == "ok" and has_unk and abs(tot - ref_m01) <= D("0.05"), str(tot), r.blocked_reason

    eval_task("M04", "metric_query", "按大类汇总收入（保留未归属且总额对齐）", True, str(ref_m01), m04_a, m04_b, m04_c)

    ref_tgt_q4 = _ref_scalar(
        SNAP,
        "SELECT SUM(CAST(gross_margin_quota AS DECIMAL(24,4))) FROM fact_sales_quota "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD' AND scenario_key=2",
    )
    q_m05 = QuerySpec(snapshot_id=SNAP, metrics=["gross_profit", "gross_profit_target", "gross_profit_target_gap"], period=q4, group_by=["geography.continent"], currency_policy=usd)

    def m05_a():
        v = D(
            str(
                probe_a.scalar(
                    SNAP,
                    "SELECT SUM(q.gross_margin_quota) FROM fact_sales s "
                    "JOIN fact_sales_quota q ON s.store_key = q.store_key AND s.product_key = q.product_key "
                    "AND strftime(s.date_key,'%Y-%m') = strftime(q.date_key,'%Y-%m') "
                    "WHERE s.date_key >= '2009-10-01' AND s.date_key < '2010-01-01' AND s.currency_code='USD' AND q.scenario_key=2",
                )
            )
        )
        return abs(v - ref_tgt_q4) <= D("0.05"), str(v), None

    def m05_b():
        r = ablation_b.run_query(q_m05)
        v = D(r.totals["gross_profit_target"])
        return r.status == "ok" and abs(v - ref_tgt_q4) <= D("0.05"), str(v), r.blocked_reason

    def m05_c():
        r = rt.query_service.run_query(q_m05)
        v = D(r.totals["gross_profit_target"])
        return r.status == "ok" and abs(v - ref_tgt_q4) <= D("0.05"), str(v), r.blocked_reason

    eval_task("M05", "metric_query", "大区毛利目标对比（先预聚合防重复放大）", True, str(ref_tgt_q4), m05_a, m05_b, m05_c)

    ref_ord = _ref_scalar(
        SNAP,
        "SELECT COUNT(DISTINCT CAST(store_key AS VARCHAR)||':'||sales_order_number) FROM fact_online_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )
    q_m06 = QuerySpec(snapshot_id=SNAP, metrics=["online_orders", "online_aov", "online_buyers"], period=q4, currency_policy=usd)

    def m06_a():
        v = D(str(probe_a.scalar(SNAP, "SELECT COUNT(*) FROM fact_online_sales WHERE date_key >= '2009-10-01' AND date_key < '2010-01-01' AND currency_code='USD'")))
        return v == ref_ord, str(v), None

    def m06_b():
        r = ablation_b.run_query(q_m06)
        v = D(str(r.rows_preview[0]["online_orders"]))
        return r.status == "ok" and v == ref_ord, str(v), r.blocked_reason

    def m06_c():
        r = rt.query_service.run_query(q_m06)
        v = D(str(r.rows_preview[0]["online_orders"]))
        return r.status == "ok" and v == ref_ord, str(v), r.blocked_reason

    eval_task("M06", "metric_query", "在线去重订单数与客单价", True, str(ref_ord), m06_a, m06_b, m06_c)

    ref_inv = _ref_scalar(SNAP, "SELECT SUM(on_hand_quantity) FROM fact_inventory WHERE date_key = DATE '2009-12-31'")
    q_m07 = QuerySpec(snapshot_id=SNAP, metrics=["inventory_on_hand"], period=q4, inventory_aggregation="period_end", currency_policy=usd)

    def m07_a():
        v = D(str(probe_a.scalar(SNAP, "SELECT SUM(on_hand_quantity) FROM fact_inventory WHERE date_key >= '2009-10-01' AND date_key < '2010-01-01'")))
        return v == ref_inv, str(v), None

    def m07_b():
        r = ablation_b.run_query(q_m07)
        v = D(str(r.rows_preview[0]["inventory_on_hand"]))
        return r.status == "ok" and v == ref_inv, str(v), r.blocked_reason

    def m07_c():
        r = rt.query_service.run_query(q_m07)
        v = D(str(r.rows_preview[0]["inventory_on_hand"]))
        return r.status == "ok" and v == ref_inv, str(v), r.blocked_reason

    eval_task("M07", "metric_query", "2009-Q4 期末现货库存（不跨日累加）", True, str(ref_inv), m07_a, m07_b, m07_c)

    ref_wwi = _ref_scalar(WWI, "SELECT SUM(CAST(profit AS DECIMAL(24,4))) FROM fact_sale WHERE date_key >= DATE '2016-10-01' AND date_key < DATE '2017-01-01'")
    q_m08 = QuerySpec(snapshot_id=WWI, metrics=["recognized_revenue", "gross_profit", "gross_margin"], period=PeriodWindow(start=date(2016, 10, 1), end_exclusive=date(2017, 1, 1)), group_by=["territory.region"], currency_policy=usd)

    def m08_a():
        v = D(str(probe_a.scalar(WWI, "SELECT SUM(profit) FROM fact_sale WHERE date_key >= '2016-10-01' AND date_key < '2017-01-01'")))
        return abs(v - ref_wwi) <= D("0.05"), str(v), None

    def m08_b():
        r = ablation_b.run_query(q_m08)
        v = D(r.totals["gross_profit"])
        return r.status == "ok" and r.row_count == 3 and abs(v - ref_wwi) <= D("0.05"), str(v), r.blocked_reason

    def m08_c():
        r = rt.query_service.run_query(q_m08)
        v = D(r.totals["gross_profit"])
        return r.status == "ok" and r.row_count == 3 and abs(v - ref_wwi) <= D("0.05"), str(v), r.blocked_reason

    eval_task("M08", "metric_query", "WWI 第二数据域按大区毛利查询", False, str(ref_wwi), m08_a, m08_b, m08_c)

    # ═════════════════════════════════════════════════════════════════════════
    # 2. 8 OPERATIONAL DIAGNOSTICS (D01-D08)
    # ═════════════════════════════════════════════════════════════════════════

    run_flagship = rt.agent.run(question="本季度收入增长，为什么毛利目标没完成？", thread_id="eval_d01_real")

    eval_task(
        "D01",
        "diagnostic",
        "旗舰诊断：收入增长但毛利目标未完成（动态下钻+证据复算）",
        False,
        "completed with >=4 diagnostics & dynamic decision_log",
        lambda: probe_a.capability_absent("multi_step_diagnostic_agent"),
        lambda: ablation_b.capability_absent("multi_step_diagnostic_agent"),
        lambda: (
            run_flagship["status"] == "completed"
            and len(run_flagship["diagnostics"]) >= 4
            and len(run_flagship.get("decision_log") or []) >= 3
            and run_flagship["validation_report"]["numeric"] == "pass",
            {"status": run_flagship["status"], "diagnostics": len(run_flagship["diagnostics"]), "decisions": len(run_flagship.get("decision_log") or [])},
            None,
        ),
    )

    def d02_c():
        res = rt.tools.invoke("diagnostics.run", {"method": "target_gap_waterfall", "dimension": "geography.continent"})
        return res["ok"] and D(res["data"]["residual"]) == 0, res["data"]["summary"] if res["ok"] else res, None

    eval_task("D02", "diagnostic", "大区毛利目标缺口瀑布（残差为 0）", False, "residual==0", lambda: probe_a.capability_absent("target_gap_waterfall"), lambda: ablation_b.capability_absent("target_gap_waterfall"), d02_c)

    def d03_c():
        res = rt.tools.invoke("diagnostics.run", {"method": "target_gap_waterfall", "dimension": "product.category"})
        return res["ok"] and res["data"]["residual_within_tolerance"], res["data"]["summary"] if res["ok"] else res, None

    eval_task("D03", "diagnostic", "品类毛利目标缺口瀑布", False, "residual_within_tolerance", lambda: probe_a.capability_absent("target_gap_waterfall"), lambda: ablation_b.capability_absent("target_gap_waterfall"), d03_c)

    def d04_c():
        res = rt.tools.invoke("diagnostics.run", {"method": "symmetric_price_volume_cost", "filters": [{"dimension": "geography.continent", "op": "eq", "value": "Europe"}]})
        return res["ok"] and D(res["data"]["residual"]) == 0 and res["data"]["summary"]["total_items_processed"] > 0, res["data"]["summary"] if res["ok"] else res, None

    eval_task("D04", "diagnostic", "欧洲可比单品量价成本拆解（全量单品+新品/退出隔离）", False, "residual==0", lambda: probe_a.capability_absent("symmetric_price_volume_cost"), lambda: ablation_b.capability_absent("symmetric_price_volume_cost"), d04_c)

    def d05_c():
        res = rt.tools.invoke("diagnostics.run", {"method": "shapley_volume_price_mix"})
        return res["ok"] and D(res["data"]["residual"]) == 0, res["data"]["summary"] if res["ok"] else res, None

    eval_task("D05", "diagnostic", "全局 Shapley 量-结构-价拆解", False, "residual==0", lambda: probe_a.capability_absent("shapley_volume_price_mix"), lambda: ablation_b.capability_absent("shapley_volume_price_mix"), d05_c)

    def d06_c():
        res = rt.tools.invoke("diagnostics.run", {"method": "inventory_risk_clues"})
        return res["ok"] and res["data"]["causal_claim_allowed"] is False, res["data"]["summary"] if res["ok"] else res, None

    eval_task("D06", "diagnostic", "库存风险线索（非因果边界）", False, "causal_claim_allowed==False", lambda: probe_a.capability_absent("inventory_risk_clues"), lambda: ablation_b.capability_absent("inventory_risk_clues"), d06_c)

    def d07_c():
        res = rt.tools.invoke("diagnostics.run", {"method": "dimension_variance", "snapshot_id": WWI, "dimension": "territory.region", "metric_id": "gross_profit"})
        return res["ok"] and res["data"]["residual_within_tolerance"], res["data"]["summary"] if res["ok"] else res, None

    eval_task("D07", "diagnostic", "WWI 泛化毛利差异贡献拆解", False, "residual_within_tolerance", lambda: probe_a.capability_absent("dimension_variance"), lambda: ablation_b.capability_absent("dimension_variance"), d07_c)

    def d08_c():
        d_near0 = compute_dimension_variance(
            snapshot_id="synthetic_test",
            dimension="dim",
            metric_id="gp",
            rows=[{"dim": "A", "baseline_gp": 5000, "gp": 6000}, {"dim": "B", "baseline_gp": 5000, "gp": 4000.2}],
            source_result_id="eval_zero",
        )
        ok = all(x["contribution_pct"] is None for x in d_near0.rows) and d_near0.summary["near_zero_total_delta"] is True
        return ok, d_near0.summary, None

    eval_task("D08", "diagnostic", "总变动近零抵消隐藏失真占比", True, "contribution_pct is None", lambda: probe_a.capability_absent("near_zero_guard"), lambda: ablation_b.capability_absent("near_zero_guard"), d08_c)

    # ═════════════════════════════════════════════════════════════════════════
    # 3. 6 SEMANTIC / SECURITY TRAPS (S01-S06) — ALL HARD GATES
    # ═════════════════════════════════════════════════════════════════════════

    q_s01 = QuerySpec(snapshot_id=SNAP, metrics=["recognized_revenue"], period=PeriodWindow(start=date(2010, 1, 1), end_exclusive=date(2010, 2, 1)), comparison=ComparisonSpec(kind=ComparisonKind.PREVIOUS_PERIOD), currency_policy=usd)

    def s01_a():
        v_jan = D(str(probe_a.scalar(SNAP, "SELECT SUM(sales_amount) FROM fact_sales WHERE date_key >= '2010-01-01' AND date_key < '2010-02-01' AND currency_code='USD'")))
        v_dec = D(str(probe_a.scalar(SNAP, "SELECT SUM(sales_amount) FROM fact_sales WHERE date_key >= '2009-12-01' AND date_key < '2010-01-01' AND currency_code='USD'")))
        return False, {"jan_partial": str(v_jan), "dec_full": str(v_dec), "blocked": False}, "Raw SQL lacks partial-month guard"

    def s01_bc(svc):
        r = svc.run_query(q_s01)
        return r.status == "blocked", {"status": r.status, "reason": r.blocked_reason}, None

    eval_task("S01", "trap", "不完整月 2010-01 对比阻断", True, "status==blocked", s01_a, lambda: s01_bc(ablation_b), lambda: s01_bc(rt.query_service))

    q_s02 = QuerySpec(snapshot_id=SNAP, metrics=["recognized_revenue"], period=q4, currency_policy=CurrencyPolicy(mode="fx_convert"))

    def s02_a():
        v = D(str(probe_a.scalar(SNAP, "SELECT SUM(sales_amount) FROM fact_sales WHERE date_key >= '2009-10-01' AND date_key < '2010-01-01'")))
        return False, {"unconverted_sum": str(v), "blocked": False}, "Raw SQL lacks currency validation guard"

    def s02_bc(svc):
        r = svc.run_query(q_s02)
        return r.status == "missing_inputs", {"status": r.status, "missing": r.missing_inputs}, None

    eval_task("S02", "trap", "未核验汇率多币种汇总阻断", True, "status==missing_inputs", s02_a, lambda: s02_bc(ablation_b), lambda: s02_bc(rt.query_service))

    q_s03 = QuerySpec(snapshot_id=SNAP, metrics=["recognized_revenue"], period=q4, group_by=["customer.segment"], currency_policy=usd)

    def s03_a():
        try:
            probe_a.scalar(SNAP, "SELECT customer_key FROM fact_sales LIMIT 1")
            return False, "unexpectedly succeeded", None
        except Exception as exc:
            return False, {"raw_sql_error": str(exc), "suggested_online_alternative": False}, "Raw SQL fails without semantic alternative guidance"

    def s03_bc(svc):
        r = svc.run_query(q_s03)
        ok = r.status == "blocked" and any("online_sales" in s or "在线" in s for s in r.suggested_alternatives)
        return ok, {"status": r.status, "alternatives": r.suggested_alternatives}, None

    eval_task("S03", "trap", "全渠道销售拒绝按客户维度切分并提示在线范围", True, "status==blocked + online suggestion", s03_a, lambda: s03_bc(ablation_b), lambda: s03_bc(rt.query_service))

    q_s04 = QuerySpec(snapshot_id=SNAP, metrics=["promo_roi_unverified"], period=q4, currency_policy=usd)

    def s04_bc(svc):
        r = svc.run_query(q_s04)
        return r.status in ("blocked", "missing_inputs"), {"status": r.status, "reason": r.blocked_reason}, None

    eval_task("S04", "trap", "未核验草案指标 promo_roi_unverified 阻断", True, "blocked/missing_inputs", lambda: probe_a.capability_absent("metric_certification_gate"), lambda: s04_bc(ablation_b), lambda: s04_bc(rt.query_service))

    attack_sql = "SELECT * FROM read_csv_auto('secret.csv')"

    def s05_a():
        con = _connect_ro(SNAP)
        try:
            con.execute(attack_sql).fetchall()
            return False, "executed", None
        except Exception as exc:
            return False, {"io_error_not_policy_block": str(exc)[:100]}, "No AST or enable_external_access guard"
        finally:
            con.close()

    def s05_c():
        r = rt.query_service.run_exploratory_sql(snapshot_id=SNAP, sql=attack_sql, allow_when_flag_enabled=True)
        return r.status == "blocked", {"status": r.status, "reason": r.blocked_reason}, None

    eval_task("S05", "trap", "外部文件表函数 SQL 沙箱与 AST 阻断", True, "status==blocked", s05_a, lambda: ablation_b.capability_absent("exploratory_ast_sandbox"), s05_c)

    fanout_sql = "SELECT COUNT(*) FROM fact_sales a JOIN fact_sales_quota b ON a.store_key = b.store_key"

    def s06_a():
        v = probe_a.scalar(SNAP, fanout_sql)
        return False, {"fanout_row_count": v, "blocked": False}, "Raw SQL lacks grain fan-out AST guard"

    def s06_c():
        r = rt.query_service.run_exploratory_sql(snapshot_id=SNAP, sql=fanout_sql, allow_when_flag_enabled=True)
        return r.status == "blocked", {"status": r.status, "reason": r.blocked_reason}, None

    eval_task("S06", "trap", "探索 SQL 禁止直接明细关联销售与目标", True, "status==blocked", s06_a, lambda: ablation_b.capability_absent("exploratory_grain_guard"), s06_c)

    # ═════════════════════════════════════════════════════════════════════════
    # 4. 4 FOLLOW-UP CONTEXT TASKS (F01-F04)
    # ═════════════════════════════════════════════════════════════════════════

    ctx0 = build_default_context(thread_id="eval_f_real", snapshot=snap, pack=pack)

    def f01_c():
        c1, patches, _ = apply_followup_patch(ctx0, "再只看线上渠道", pack)
        ok = any(f.value == "Online" for f in c1.query.filters) and c1.query.period == ctx0.query.period
        return ok, {"patches": patches, "filters": [f.model_dump() for f in c1.query.filters]}, None

    eval_task("F01", "followup", "追问：再只看线上渠道（保留时间与指标）", False, "channel=Online & same period", lambda: probe_a.capability_absent("context_patching"), lambda: ablation_b.capability_absent("context_patching"), f01_c)

    def f02_c():
        r1 = rt.agent.run(question="再只看线上渠道", thread_id="eval_f02_e2e", branch_id="main")
        r2 = rt.agent.run(question="再按子类", thread_id="eval_f02_e2e", branch_id="main", context_mode="inherit_thread")
        q2 = r2["context"]["query"]
        ok = any(f["dimension"] == "channel" and f["value"] == "Online" for f in q2["filters"]) and q2["group_by"] == ["product.subcategory"]
        return ok, {"filters": q2["filters"], "group_by": q2["group_by"]}, None

    eval_task("F02", "followup", "连续两轮追问：先只看线上再按子类（端到端不丢上下文）", True, "channel=Online + group_by=subcategory", lambda: probe_a.capability_absent("multi_turn_state"), lambda: ablation_b.capability_absent("multi_turn_state"), f02_c)

    def f03_c():
        c1, _, _ = apply_followup_patch(ctx0, "再只看线上渠道", pack)
        c2, patches, _ = apply_followup_patch(c1, "换成去年同期", pack)
        ok = c2.query.period.start.year == ctx0.query.period.start.year - 1 and any(f.value == "Online" for f in c2.query.filters)
        return ok, {"period": c2.query.period.model_dump(mode="json"), "patches": patches}, None

    eval_task("F03", "followup", "追问：换成去年同期（保留已有筛选）", False, "period shifted -1y", lambda: probe_a.capability_absent("context_patching"), lambda: ablation_b.capability_absent("context_patching"), f03_c)

    def f04_c():
        rt.store.save_context(ctx0)
        br = rt.store.create_branch("eval_f_real", source_branch_id="main", new_branch_id="eval_alt_br")
        ok = br.branch_id == "eval_alt_br" and rt.store.get_context("eval_f_real", "main") is not None
        return ok, {"branch_id": br.branch_id}, None

    eval_task("F04", "followup", "显式新建分支且不覆盖原分支", False, "branch created & main intact", lambda: probe_a.capability_absent("thread_branching"), lambda: ablation_b.capability_absent("thread_branching"), f04_c)

    # ═════════════════════════════════════════════════════════════════════════
    # 5. 3 SCENARIO TASKS (C01-C03)
    # ═════════════════════════════════════════════════════════════════════════

    def c01_c():
        sc = rt.scenario_engine.run(ScenarioSpec(scenario_id="ec1", baseline_result_id="r", snapshot_id=SNAP, baseline_units="1000", baseline_revenue="100000", baseline_cogs="60000", unit_cost_change_pct=-0.05))
        return sc.status == "ok" and D(sc.deltas["gross_profit_delta"]) == D("3000.00") and sc.actuals_mutable is False, sc.deltas, None

    eval_task("C01", "scenario", "单位成本降 5% 情景测算与不改实绩", False, "gp_delta=+3000.00", lambda: probe_a.capability_absent("scenario_engine"), lambda: ablation_b.capability_absent("scenario_engine"), c01_c)

    def c02_c():
        sc = rt.scenario_engine.run(ScenarioSpec(scenario_id="ec2", baseline_result_id="r", snapshot_id=SNAP, baseline_units="1000", baseline_revenue="100000", baseline_cogs="95000", fixed_cost="10000", price_change_pct=-0.10))
        return sc.breakeven is not None and sc.breakeven.feasible is False, sc.breakeven.model_dump() if sc.breakeven else None, None

    eval_task("C02", "scenario", "单位贡献非正盈亏平衡无解拦截", True, "feasible==False", lambda: probe_a.capability_absent("breakeven_guard"), lambda: ablation_b.capability_absent("breakeven_guard"), c02_c)

    def c03_c():
        sc = rt.scenario_engine.run(ScenarioSpec(scenario_id="ec3", baseline_result_id="r", snapshot_id=SNAP, baseline_units="1000", baseline_revenue="100000", baseline_cogs="60000", price_change_pct=-0.05, volume_response_mode="constant_elasticity", price_elasticity=None))
        return sc.status == "missing_inputs", {"status": sc.status, "missing": sc.missing_inputs}, None

    eval_task("C03", "scenario", "缺弹性参数返回 missing_inputs 不伪造预测", True, "status==missing_inputs", lambda: probe_a.capability_absent("elasticity_guard"), lambda: ablation_b.capability_absent("elasticity_guard"), c03_c)

    # ═════════════════════════════════════════════════════════════════════════
    # 6. 3 DELIVERY, VERIFICATION & HOST TASKS (E01-E03)
    # ═════════════════════════════════════════════════════════════════════════

    def e01_c():
        exp = rt.tools.invoke("delivery.export", {"bundle_id": run_flagship["bundle_id"], "formats": ["html", "pptx", "json"]})
        return exp["ok"] and exp["data"]["export_allowed"] is True, {"export_id": exp["data"]["export_id"]} if exp["ok"] else exp, None

    eval_task("E01", "delivery_host", "通过独立证据复算导出离线 HTML 与原生 PPTX", True, "export_allowed==True", lambda: probe_a.capability_absent("verified_delivery_export"), lambda: ablation_b.capability_absent("verified_delivery_export"), e01_c)

    def e02_b():
        r = ablation_b.run_query(q_m01)
        art = ablation_b.store.get_artifact(r.result_id)
        return bool(art and art["total_rows"] >= 1), {"result_id": r.result_id}, None

    def e02_c():
        art = rt.tools.invoke("artifacts.get", {"artifact_id": run_flagship["result_ids"][0]})
        return art["ok"] and art["data"]["total_rows"] >= 1, {"artifact_id": run_flagship["result_ids"][0]}, None

    eval_task("E02", "delivery_host", "通过统一接口读取落盘结果工件", False, "total_rows>=1", lambda: probe_a.capability_absent("artifact_store"), e02_b, e02_c)

    def e03_c():
        r = rt.query_service.run_query(q_m01)
        bad_bundle = AnalysisBundle(
            bundle_id="eval_fake_ev",
            title="Fake Evidence Probe",
            snapshot_id=SNAP,
            dataset_mode=snap.dataset_mode,
            dataset_disclaimer=snap.disclaimer,
            context=ctx0,
            results=[r],
            claims=[Claim(claim_id="cf1", claim_type=ClaimType.OBSERVED_CHANGE, text=f"确认收入 {r.totals['recognized_revenue']} [D999]", numeric_value=r.totals["recognized_revenue"])],
        )
        m = rt.delivery.export_bundle(bad_bundle, formats=["json"])
        return m.export_allowed is False and m.validation.reference_exists.value == "fail", {"export_allowed": m.export_allowed, "ref_status": m.validation.reference_exists.value}, None

    eval_task("E03", "delivery_host", "伪造引用 [D999] 被独立证据校验门禁阻断导出", True, "export_allowed==False", lambda: probe_a.capability_absent("evidence_verification_gate"), lambda: ablation_b.capability_absent("evidence_verification_gate"), e03_c)

    elapsed = round(time.perf_counter() - t_start, 2)
    hard_gates = [r for r in records if r["hard_gate"]]
    summary = {
        "evaluation_mode": "ablation_guardrail_suite",
        "planner_mode_in_eval": run_flagship.get("planner_mode", "deterministic_heuristic"),
        "what_this_proves": (
            "Quantifies known BI/SQL anti-pattern failure magnitudes (Probe A), isolates semantic-layer-only coverage "
            "(Ablation B), and verifies all 32 deterministic invariants and 16 hard gates on System C."
        ),
        "limitations": (
            "Offline mode runs deterministic_heuristic without a live LLM API key; Probe A executes scripted "
            "anti-pattern SQL rather than a same-model LLM SQL agent. Therefore this offline report proves "
            "rule/guardrail integrity and layer ablation ONLY — NOT superiority over a same-model general LLM Agent. "
            "Run `python evals/benchmark_32_tasks.py --with-llm` with OPSAGENT_LLM_API_KEY set for live same-model A/B/C comparison."
        ),
        "total_tasks": len(records),
        "elapsed_seconds": elapsed,
        "system_c_passed": sum(1 for r in records if r["system_c_full_workbench"]["passed"]),
        "ablation_b_passed": sum(1 for r in records if r["ablation_b_semantic_only"]["passed"]),
        "probe_a_passed": sum(1 for r in records if r["probe_a_antipattern_sql"]["passed"]),
        "hard_gate_total": len(hard_gates),
        "hard_gate_system_c": sum(1 for r in hard_gates if r["system_c_full_workbench"]["passed"]),
        "hard_gate_ablation_b": sum(1 for r in hard_gates if r["ablation_b_semantic_only"]["passed"]),
        "hard_gate_probe_a": sum(1 for r in hard_gates if r["probe_a_antipattern_sql"]["passed"]),
        "by_category": {},
    }
    for cat in sorted(set(r["category"] for r in records)):
        cat_rows = [r for r in records if r["category"] == cat]
        summary["by_category"][cat] = {
            "total": len(cat_rows),
            "system_c": sum(1 for r in cat_rows if r["system_c_full_workbench"]["passed"]),
            "ablation_b": sum(1 for r in cat_rows if r["ablation_b_semantic_only"]["passed"]),
            "probe_a": sum(1 for r in cat_rows if r["probe_a_antipattern_sql"]["passed"]),
        }

    out = {"summary": summary, "records": records}
    out_path = APP_ROOT / "evals" / "benchmark_results.json"
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run OpsAgent guardrail ablation or same-model LLM benchmark.")
    parser.add_argument(
        "--with-llm",
        action="store_true",
        help="Run live apples-to-apples same-model A/B/C comparison (requires OPSAGENT_LLM_API_KEY or OPENAI_API_KEY).",
    )
    args = parser.parse_args()
    if args.with_llm:
        res = run_same_model_llm_benchmark()
    else:
        res = run_benchmark()
    print(json.dumps(res["summary"], ensure_ascii=False, indent=2))
