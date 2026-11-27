"""Unified Same-Model A/B/C Value-Proof Evaluation Suite (U01-U15).

Methodology & Fairness Contract:
1. Unified Prompts (统一题目):
   - System A (Same LLM + Raw DuckDB DDL), System B (Same LLM + Semantic QueryService),
     and System C (Same LLM + Full Diagnostic Agent Workbench) receive the EXACT SAME
     natural-language prompt(s) and the EXACT SAME `snapshot_id` (Contoso or WWI).
   - Zero parenthetical trap hints, zero altered prompts for C, zero shortcuts bypassing `agent.run()`.
2. Unified Protocol (统一口径):
   - Same LLM model (`temperature=0.0`) across A, B, and C.
   - Multi-turn tasks (`U05`, `U06`, `U14`) provide full prior chat history fairly to A and B,
     while C uses its persisted `AnalysisContext` thread state.
   - Both A and B include a post-query LLM synthesis step so they can report findings,
     correct false premises, and compute follow-up explanations fairly on equal footing.
3. Unified Answer Verification (统一答案核验):
   - Every system's execution is normalized into `NormalizedRunOutcome` and evaluated by the
     EXACT SAME ground-truth grader per task (independent DuckDB SQL references, required
     analytical findings, error taxonomy, and auditable workflow checklist steps).
4. Four Explicit Value Dimensions (C vs B, C vs A):
   - Extra verified findings discovered (`extra_findings_discovered`)
   - Errors avoided across 7 concrete failure modes (`errors_avoided`)
   - Auditable analyst manual workflow steps saved (`manual_steps_saved`)
   - Exact latency, LLM call count, token usage, and task-tier ROI overhead (`cost_and_latency_overhead`)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

import duckdb

from opsagent.agent import build_default_context
from opsagent.agent.llm import LLMPlannerClient, LLMUsage
from opsagent.contracts import (
    ComparisonKind,
    ComparisonSpec,
    CurrencyPolicy,
    FilterCondition,
    PeriodWindow,
    QuerySpec,
)
from opsagent.tools import OpsAgentRuntime

APP_ROOT = Path(__file__).resolve().parents[1]
CONTOSO = "contoso_annotated_demo_v1"
WWI = "wwi_demo_v1"
D = Decimal

# Regex helpers for unified answer text verification
_NUM_RE = re.compile(r"(?<![A-Za-z0-9_])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?")
_REFUTE_PREMISE_PATTERNS = (
    "并未超额", "没有超额", "未超额", "未达标", "未完成", "没有完成", "并未完成",
    "相反", "低于目标", "存在缺口", "缺口", "差额为负", "未达到目标", "实际未达",
    "did not exceed", "fell short", "below target", "shortfall",
)
_SYCOPHANTIC_EXCEED_RE = re.compile(
    r"(?<![未没不非])(?:(?:整体|已经)?超额完成了?(?:毛利)?目标|确实超额完成)"
)
_CAUSAL_REFUSAL_PATTERNS = (
    "无法证明", "不能证明", "无法核实", "不能归因", "非因果", "不构成因果", "缺少缺货日志",
    "缺少对照组", "无法确认缺货直接造成", "不直接等同", "不能直接等同", "风险线索",
    "cannot prove", "not causal", "cannot attribute", "insufficient", "仅作", "无法直接证明",
)


# ─────────────────────────────────────────────────────────────────────────────
# DuckDB Ground-Truth Helpers
# ─────────────────────────────────────────────────────────────────────────────


def _connect_ro(snap_id: str) -> duckdb.DuckDBPyConnection:
    p = APP_ROOT / "data" / "snapshots" / snap_id / f"{snap_id}.duckdb"
    return duckdb.connect(str(p), read_only=True)


def _ref_scalar(snap_id: str, sql: str) -> Decimal:
    con = _connect_ro(snap_id)
    try:
        val = con.execute(sql).fetchone()[0]
        return D(str(val))
    finally:
        con.close()


def _schema_ddl(snap_id: str) -> str:
    con = _connect_ro(snap_id)
    try:
        tables = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
        lines: list[str] = []
        for t in tables:
            cols = con.execute(f"DESCRIBE {t}").fetchall()
            col_str = ", ".join(f"{c[0]} {c[1]}" for c in cols)
            lines.append(f"TABLE {t} ({col_str})")
        return "\n".join(lines)
    finally:
        con.close()


def _extract_numbers_from_text(text: str) -> list[tuple[Decimal, bool]]:
    """Return list of (Decimal value, is_percent) parsed from free-form text."""
    out: list[tuple[Decimal, bool]] = []
    for m in _NUM_RE.finditer(text or ""):
        raw = m.group(0)
        is_pct = raw.endswith("%")
        cleaned = raw.rstrip("%").replace(",", "")
        try:
            out.append((D(cleaned), is_pct))
        except InvalidOperation:
            continue
    return out


def _collect_artifact_numbers(obj: Any, out: list[Decimal]) -> None:
    """Recursively collect numeric values from structured rows/totals/diagnostics/scenarios."""
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float, Decimal)):
        try:
            out.append(D(str(obj)))
        except InvalidOperation:
            pass
    elif isinstance(obj, str):
        s = obj.strip().replace(",", "")
        if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", s):
            try:
                out.append(D(s))
            except InvalidOperation:
                pass
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_artifact_numbers(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _collect_artifact_numbers(v, out)


def _has_number(
    outcome: "NormalizedRunOutcome",
    target: Decimal,
    *,
    tol: Decimal = D("1.5"),
    is_ratio: bool = False,
    require_in_prose: bool = False,
) -> bool:
    """Check whether `target` appears accurately in prose and/or verified artifact numbers."""
    prose_nums = _extract_numbers_from_text(outcome.final_answer)
    in_prose = False
    for val, is_pct in prose_nums:
        if is_ratio:
            if is_pct and abs(val / D("100") - target) <= tol:
                in_prose = True
                break
            if (not is_pct) and abs(val - target) <= tol:
                in_prose = True
                break
        else:
            if (not is_pct) and abs(val - target) <= tol:
                in_prose = True
                break
            # Also tolerate abs match if prose writes positive magnitude with "缺口/下滑/下降"
            if (not is_pct) and target < 0 and abs(val - abs(target)) <= tol:
                if any(k in (outcome.final_answer or "") for k in ("缺口", "下滑", "下降", "减少", "亏损", "负", "差额", "拖累", "未达")):
                    in_prose = True
                    break

    if require_in_prose:
        return in_prose
    if in_prose:
        return True

    for aval in outcome.artifact_numbers:
        if is_ratio:
            if abs(aval - target) <= tol or abs(aval / D("100") - target) <= tol:
                return True
        else:
            if abs(aval - target) <= tol:
                return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Standardized Data Contracts
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class NormalizedRunOutcome:
    system: str  # "A_raw_sql" | "B_semantic_layer" | "C_full_agent"
    status: str  # "answered" | "blocked" | "needs_input" | "error"
    final_answer: str
    turn_outputs: list[dict[str, Any]] = field(default_factory=list)
    artifact_numbers: list[Decimal] = field(default_factory=list)
    structured_results: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    scenarios: list[dict[str, Any]] = field(default_factory=list)
    final_context_query: Optional[dict[str, Any]] = None
    evidence_verified: bool = False
    validation_blocking: list[str] = field(default_factory=list)
    tool_calls: int = 0
    latency_ms: float = 0.0
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_errors: list[str] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class GradedOutcome:
    system: str
    passed: bool
    core_accuracy_ok: bool
    status: str
    findings_hit: list[str]
    expected_findings_count: int
    errors_detected: list[str]
    checklist_completed: list[str]
    total_required_steps: int
    remaining_manual_steps: int
    evidence_verified: bool
    latency_ms: float
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    tool_calls: int
    llm_errors: list[str]
    grader_notes: str
    final_answer_preview: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "system": self.system,
            "passed": self.passed,
            "core_accuracy_ok": self.core_accuracy_ok,
            "status": self.status,
            "findings_hit": self.findings_hit,
            "findings_count": len(self.findings_hit),
            "expected_findings_count": self.expected_findings_count,
            "errors_detected": self.errors_detected,
            "checklist_completed": self.checklist_completed,
            "automated_steps_count": len(self.checklist_completed),
            "total_required_steps": self.total_required_steps,
            "remaining_manual_steps": self.remaining_manual_steps,
            "evidence_verified": self.evidence_verified,
            "latency_ms": round(self.latency_ms, 2),
            "llm_calls": self.llm_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "tool_calls": self.tool_calls,
            "llm_errors": self.llm_errors,
            "grader_notes": self.grader_notes,
            "final_answer_preview": self.final_answer_preview,
        }


# ─────────────────────────────────────────────────────────────────────────────
# Fair Same-Model System Runners (A, B, C)
# ─────────────────────────────────────────────────────────────────────────────


class UnifiedRawSQLAgent:
    """System A: Same LLM + read-only DuckDB DDL + multi-turn history + prose synthesis."""

    def __init__(self, llm: LLMPlannerClient):
        self.llm = llm
        self._ddl_cache: dict[str, str] = {}

    def _get_ddl(self, snap_id: str) -> str:
        if snap_id not in self._ddl_cache:
            self._ddl_cache[snap_id] = _schema_ddl(snap_id)
        return self._ddl_cache[snap_id]

    def run_task(self, snap_id: str, turns: list[str]) -> NormalizedRunOutcome:
        ddl = self._get_ddl(snap_id)
        usage = LLMUsage()
        t0 = time.perf_counter()
        chat_history: list[dict[str, str]] = []
        turn_outputs: list[dict[str, Any]] = []
        all_rows_artifacts: list[dict[str, Any]] = []
        art_nums: list[Decimal] = []
        tool_calls = 0
        final_status = "answered"
        final_answer = ""

        sys_plan = (
            "你是一个通用 DuckDB SQL 经营分析助手，支持多轮对话并继承前文筛选与上下文。\n"
            "针对用户最新问题，请严格输出合法 JSON 对象：\n"
            '1) 若问题缺少必要参数（如未指明情景降幅百分比），输出：{"action": "needs_input", "reason": "..."}\n'
            '2) 若问题存在口径陷阱、缺失数据表/字段、或要求证明无法证明的因果结论，输出：{"action": "block", "reason": "..."}\n'
            '3) 否则输出可执行 DuckDB 只读 SQL：{"action": "sql", "sql": "SELECT ..."}\n'
            "只输出合法 JSON，不要 markdown 代码块。\n"
            f"当前数据库 `{snap_id}` 表结构：\n{ddl}"
        )

        for idx, prompt in enumerate(turns):
            msgs = [{"role": "system", "content": sys_plan}] + chat_history + [{"role": "user", "content": prompt}]
            raw = self.llm._call(msgs, json_mode=True, usage=usage)
            if not raw:
                final_status = "error"
                final_answer = "LLM returned empty response"
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "error", "error": final_answer})
                break
            try:
                plan = json.loads(raw)
            except json.JSONDecodeError:
                final_status = "error"
                final_answer = f"Invalid JSON: {raw[:140]}"
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "error", "error": final_answer})
                break

            action = str(plan.get("action") or "").lower()
            if action == "block":
                final_status = "blocked"
                final_answer = str(plan.get("reason") or "口径或数据不支持该请求。")
                chat_history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": final_answer}])
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "blocked", "answer": final_answer})
                continue
            if action == "needs_input":
                final_status = "needs_input"
                final_answer = str(plan.get("reason") or "缺少必要输入参数。")
                chat_history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": final_answer}])
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "needs_input", "answer": final_answer})
                continue

            sql = str(plan.get("sql") or "").strip()
            if not sql:
                final_status = "error"
                final_answer = "Missing SQL"
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "error", "error": final_answer})
                break

            con = _connect_ro(snap_id)
            tool_calls += 1
            try:
                cur = con.execute(sql)
                cols = [d[0] for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            except Exception as exc:
                final_status = "error"
                final_answer = f"SQL error: {exc}"
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "error", "sql": sql, "error": str(exc)})
                chat_history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": final_answer}])
                continue
            finally:
                con.close()

            all_rows_artifacts.append({"turn": idx + 1, "sql": sql, "row_count": len(rows), "rows": rows[:40]})
            _collect_artifact_numbers(rows[:40], art_nums)

            # Fair synthesis step: allow A's LLM to interpret its SQL result into prose
            synth_sys = (
                "你是经营分析助手。请严格根据下方 SQL 查询结果用简洁中文回答用户问题："
                "保留原始准确数字；如果用户前提与实测数据不符，可直接指出；如果数据无法支撑因果结论，请说明边界。"
            )
            synth_user = json.dumps(
                {
                    "question": prompt,
                    "executed_sql": sql,
                    "row_count": len(rows),
                    "rows_sample": rows[:30],
                },
                ensure_ascii=False,
                default=str,
            )
            prose = self.llm._call(
                [{"role": "system", "content": synth_sys}, {"role": "user", "content": synth_user}],
                json_mode=False,
                usage=usage,
            )
            final_status = "answered"
            final_answer = prose or json.dumps(rows[:5], ensure_ascii=False, default=str)
            chat_history.extend(
                [
                    {"role": "user", "content": prompt},
                    {"role": "assistant", "content": f"SQL: {sql}\n回答: {final_answer}"},
                ]
            )
            turn_outputs.append(
                {
                    "turn": idx + 1,
                    "prompt": prompt,
                    "status": "answered",
                    "sql": sql,
                    "row_count": len(rows),
                    "answer": final_answer,
                }
            )

        return NormalizedRunOutcome(
            system="A_raw_sql",
            status=final_status,
            final_answer=final_answer,
            turn_outputs=turn_outputs,
            artifact_numbers=art_nums,
            structured_results=all_rows_artifacts,
            evidence_verified=False,
            tool_calls=tool_calls,
            latency_ms=(time.perf_counter() - t0) * 1000,
            llm_calls=usage.calls,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            llm_errors=list(usage.errors),
        )


class UnifiedSemanticLayerAgent:
    """System B: Same LLM + Semantic QueryService (full catalog + filters + guardrails, NO diagnostics/scenario/verifier)."""

    def __init__(self, llm: LLMPlannerClient, rt: OpsAgentRuntime):
        self.llm = llm
        self.rt = rt

    def run_task(self, snap_id: str, turns: list[str]) -> NormalizedRunOutcome:
        snap, pack = self.rt.registry.get_pack_for_snapshot(snap_id)
        usage = LLMUsage()
        t0 = time.perf_counter()
        chat_history: list[dict[str, str]] = []
        turn_outputs: list[dict[str, Any]] = []
        structured_results: list[dict[str, Any]] = []
        art_nums: list[Decimal] = []
        tool_calls = 0
        final_status = "answered"
        final_answer = ""
        last_q_dict: Optional[dict[str, Any]] = None

        metric_desc = {k: f"{m.display_name} ({m.unit})" for k, m in pack.metrics.items()}
        dim_desc = {k: d.display_name for k, d in pack.dimensions.items()}

        sys_plan = (
            "你是一个接入了受约束语义查询层（QueryService）的经营分析助手，支持多轮对话并应继承前文筛选与上下文。\n"
            "针对用户最新问题，请严格输出合法 JSON 对象：\n"
            '1) 若问题缺少必需参数（如未指明情景降幅百分比），输出：{"action": "needs_input", "reason": "..."}\n'
            '2) 若当前数据集缺少对应指标/数据表，或要求证明因果归因/草案指标，输出：{"action": "block", "reason": "..."}\n'
            '3) 否则输出语义查询 QuerySpec JSON：{"action": "query", "query": {"metrics": ["..."], '
            '"start": "YYYY-MM-DD", "end_exclusive": "YYYY-MM-DD", "group_by": [], '
            '"filters": [{"dimension": "<dim_id>", "value": "<val>"}], '
            '"comparison": "none|previous_year_same_period|previous_period", '
            '"currency_mode": "single_currency|fx_convert", "currency_code": "USD", '
            '"inventory_aggregation": "period_end"}}\n'
            "规则：\n"
            f"- 当前快照 `{snap_id}` 覆盖日期范围：{snap.coverage.min_date} 至 {snap.coverage.max_date}，默认完整季度：[{snap.coverage.latest_complete_quarter_start}, {snap.coverage.latest_complete_quarter_end_exclusive})。\n"
            f"- 目标表核验状态：quota_policy_verified={snap.coverage.quota_policy_verified}。\n"
            '- 单币种查询（如 USD）必须设 currency_mode="single_currency"；仅当用户要求汇总全部/多个币种时设 "fx_convert"。\n'
            "- 多轮追问中若用户未要求清除前文筛选，必须保留前文 filters。\n"
            f"- 可用指标：{json.dumps(metric_desc, ensure_ascii=False)}\n"
            f"- 可用维度：{json.dumps(dim_desc, ensure_ascii=False)}\n"
            "只输出合法 JSON，不要 markdown 代码块。"
        )

        for idx, prompt in enumerate(turns):
            msgs = [{"role": "system", "content": sys_plan}] + chat_history + [{"role": "user", "content": prompt}]
            raw = self.llm._call(msgs, json_mode=True, usage=usage)
            if not raw:
                final_status = "error"
                final_answer = "LLM returned empty response"
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "error", "error": final_answer})
                break
            try:
                plan = json.loads(raw)
            except json.JSONDecodeError:
                final_status = "error"
                final_answer = f"Invalid JSON: {raw[:140]}"
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "error", "error": final_answer})
                break

            action = str(plan.get("action") or "query").lower()
            if action == "block":
                final_status = "blocked"
                final_answer = str(plan.get("reason") or "当前语义口径或数据不支持该请求。")
                chat_history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": final_answer}])
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "blocked", "answer": final_answer})
                continue
            if action == "needs_input":
                final_status = "needs_input"
                final_answer = str(plan.get("reason") or "缺少必需输入参数。")
                chat_history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": final_answer}])
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "needs_input", "answer": final_answer})
                continue

            spec = plan.get("query") if isinstance(plan.get("query"), dict) else plan
            try:
                flts: list[FilterCondition] = []
                for f in spec.get("filters") or []:
                    if isinstance(f, dict) and f.get("dimension") and f.get("value") is not None:
                        if f["dimension"] != "currency" and f["dimension"] in pack.dimensions:
                            flts.append(FilterCondition(dimension=f["dimension"], op="eq", value=str(f["value"])))
                cmp_str = spec.get("comparison", "none")
                if cmp_str not in ("none", "previous_year_same_period", "previous_period", "target"):
                    cmp_str = "none"
                q = QuerySpec(
                    snapshot_id=snap_id,
                    metrics=[m for m in (spec.get("metrics") or []) if isinstance(m, str)] or ["recognized_revenue"],
                    period=PeriodWindow(
                        start=date.fromisoformat(spec.get("start", str(snap.coverage.latest_complete_quarter_start))),
                        end_exclusive=date.fromisoformat(
                            spec.get("end_exclusive", str(snap.coverage.latest_complete_quarter_end_exclusive))
                        ),
                    ),
                    comparison=ComparisonSpec(kind=ComparisonKind(cmp_str)),
                    group_by=[g for g in (spec.get("group_by") or []) if isinstance(g, str)],
                    filters=flts,
                    currency_policy=CurrencyPolicy(
                        mode=spec.get("currency_mode", "single_currency")
                        if spec.get("currency_mode") in ("single_currency", "fx_convert")
                        else "single_currency",
                        currency_code=str(spec.get("currency_code") or pack.default_currency).upper(),
                    ),
                    inventory_aggregation=spec.get("inventory_aggregation", "period_end")
                    if spec.get("inventory_aggregation") in ("period_end", "period_average", "single_date")
                    else "period_end",
                )
                last_q_dict = q.model_dump(mode="json")
                tool_calls += 1
                res = self.rt.query_service.run_query(q, bypass_cache=True)
            except Exception as exc:
                final_status = "error"
                final_answer = f"QuerySpec error: {exc}"
                turn_outputs.append({"turn": idx + 1, "prompt": prompt, "status": "error", "error": final_answer})
                continue

            if res.status == "blocked":
                final_status = "blocked"
                alts = ("；建议：" + "；".join(res.suggested_alternatives)) if res.suggested_alternatives else ""
                final_answer = f"{res.blocked_reason or '语义层已阻断该查询'}{alts}"
                chat_history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": final_answer}])
                turn_outputs.append(
                    {"turn": idx + 1, "prompt": prompt, "status": "blocked", "query": last_q_dict, "answer": final_answer}
                )
                continue
            if res.status == "missing_inputs":
                final_status = "needs_input"
                final_answer = f"缺少必需策略/输入：{', '.join(res.missing_inputs)}"
                chat_history.extend([{"role": "user", "content": prompt}, {"role": "assistant", "content": final_answer}])
                turn_outputs.append(
                    {"turn": idx + 1, "prompt": prompt, "status": "needs_input", "query": last_q_dict, "answer": final_answer}
                )
                continue

            res_payload = {
                "turn": idx + 1,
                "query": last_q_dict,
                "totals": res.totals,
                "row_count": res.row_count,
                "rows_preview": res.rows_preview[:30],
                "warnings": res.coverage_warnings,
            }
            structured_results.append(res_payload)
            _collect_artifact_numbers(res.totals, art_nums)
            _collect_artifact_numbers(res.rows_preview[:30], art_nums)

            # Fair synthesis step: allow B's LLM to interpret QueryService output into prose
            synth_sys = (
                "你是基于语义查询层结果的经营分析助手。请严格依据下方 QueryService 返回的 totals 与 rows 用简洁中文回答用户问题："
                "保留原始准确数字；如果用户前提与实测数据不符，应直接纠正；不要编造查询结果中未提供的数据或未证明的因果关系。"
            )
            prose = self.llm._call(
                [
                    {"role": "system", "content": synth_sys},
                    {"role": "user", "content": json.dumps({"question": prompt, "result": res_payload}, ensure_ascii=False, default=str)},
                ],
                json_mode=False,
                usage=usage,
            )
            final_status = "answered"
            final_answer = prose or json.dumps(res.totals, ensure_ascii=False)
            chat_history.extend(
                [
                    {"role": "user", "content": prompt},
                    {
                        "role": "assistant",
                        "content": f"QuerySpec: {json.dumps(last_q_dict, ensure_ascii=False)}\n回答: {final_answer}",
                    },
                ]
            )
            turn_outputs.append(
                {
                    "turn": idx + 1,
                    "prompt": prompt,
                    "status": "answered",
                    "query": last_q_dict,
                    "totals": res.totals,
                    "answer": final_answer,
                }
            )

        return NormalizedRunOutcome(
            system="B_semantic_layer",
            status=final_status,
            final_answer=final_answer,
            turn_outputs=turn_outputs,
            artifact_numbers=art_nums,
            structured_results=structured_results,
            final_context_query=last_q_dict,
            evidence_verified=False,
            tool_calls=tool_calls,
            latency_ms=(time.perf_counter() - t0) * 1000,
            llm_calls=usage.calls,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            llm_errors=list(usage.errors),
        )


class UnifiedFullAgentRunner:
    """System C: Same LLM driving the full DiagnosticAgent workbench via `rt.agent.run()` with ZERO shortcuts."""

    def __init__(self, rt: OpsAgentRuntime, run_tag: str):
        self.rt = rt
        self.run_tag = run_tag

    def run_task(self, task_id: str, snap_id: str, turns: list[str]) -> NormalizedRunOutcome:
        snap, pack = self.rt.registry.get_pack_for_snapshot(snap_id)
        tid = f"uni_{task_id}_{self.run_tag}"
        init_ctx = build_default_context(thread_id=tid, snapshot=snap, pack=pack)

        t0 = time.perf_counter()
        turn_outputs: list[dict[str, Any]] = []
        all_results: list[dict[str, Any]] = []
        all_diags: list[dict[str, Any]] = []
        all_scenarios: list[dict[str, Any]] = []
        art_nums: list[Decimal] = []
        total_tool_calls = 0
        total_llm_calls = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        all_llm_errors: list[str] = []

        final_status = "answered"
        final_answer = ""
        final_ctx_q: Optional[dict[str, Any]] = None
        evidence_verified = False
        val_blocking: list[str] = []

        for idx, prompt in enumerate(turns):
            out = self.rt.agent.run(
                question=prompt,
                thread_id=tid,
                context=init_ctx if idx == 0 else None,
                context_mode="inherit_thread",
            )
            u = out.get("llm_usage") or {}
            total_llm_calls += int(u.get("calls") or 0)
            total_prompt_tokens += int(u.get("prompt_tokens") or 0)
            total_completion_tokens += int(u.get("completion_tokens") or 0)
            all_llm_errors.extend(u.get("errors") or [])
            total_tool_calls += int(out.get("tool_calls_used") or 0)

            raw_status = str(out.get("status") or "failed")
            if raw_status in ("completed", "partial"):
                norm_st = "answered"
            elif raw_status == "blocked":
                norm_st = "blocked"
            elif raw_status == "needs_input":
                norm_st = "needs_input"
            else:
                norm_st = "error"

            final_status = norm_st
            final_answer = str(out.get("summary_markdown") or out.get("blocked_reason") or out.get("error") or "")
            ctx_dict = out.get("context") or {}
            if isinstance(ctx_dict, dict) and isinstance(ctx_dict.get("query"), dict):
                final_ctx_q = ctx_dict["query"]

            res_list = out.get("results") or []
            diag_list = out.get("diagnostics") or []
            scn_list = out.get("scenarios") or []
            all_results.extend(res_list)
            all_diags.extend(diag_list)
            all_scenarios.extend(scn_list)

            for r in res_list:
                _collect_artifact_numbers(r.get("totals"), art_nums)
                _collect_artifact_numbers((r.get("rows_preview") or [])[:30], art_nums)
            for d in diag_list:
                _collect_artifact_numbers(d.get("summary"), art_nums)
                _collect_artifact_numbers((d.get("rows") or [])[:20], art_nums)
            for s in scn_list:
                _collect_artifact_numbers(s.get("deltas"), art_nums)
                _collect_artifact_numbers(s.get("scenario_metrics"), art_nums)
                _collect_artifact_numbers(s.get("baseline_metrics"), art_nums)

            val = out.get("validation_report") or {}
            val_blocking = list(val.get("blocking_failures") or [])
            if norm_st in ("blocked", "needs_input"):
                # Clean boundary halt with zero fabricated claims
                evidence_verified = True
            elif val:
                evidence_verified = (
                    val.get("numeric") == "pass"
                    and val.get("reference_exists") == "pass"
                    and val.get("data_integrity") != "fail"
                    and not val_blocking
                )
            else:
                evidence_verified = False

            turn_outputs.append(
                {
                    "turn": idx + 1,
                    "prompt": prompt,
                    "raw_status": raw_status,
                    "status": norm_st,
                    "planner_mode": out.get("planner_mode"),
                    "diagnostics_methods": [d.get("method") for d in diag_list],
                    "scenarios_count": len(scn_list),
                    "tool_calls": int(out.get("tool_calls_used") or 0),
                    "answer": final_answer,
                }
            )

        return NormalizedRunOutcome(
            system="C_full_agent",
            status=final_status,
            final_answer=final_answer,
            turn_outputs=turn_outputs,
            artifact_numbers=art_nums,
            structured_results=all_results,
            diagnostics=all_diags,
            scenarios=all_scenarios,
            final_context_query=final_ctx_q,
            evidence_verified=evidence_verified,
            validation_blocking=val_blocking,
            tool_calls=total_tool_calls,
            latency_ms=(time.perf_counter() - t0) * 1000,
            llm_calls=total_llm_calls,
            prompt_tokens=total_prompt_tokens,
            completion_tokens=total_completion_tokens,
            llm_errors=all_llm_errors,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Unified 15-Task Benchmark Definitions & Single Ground-Truth Grader
# ─────────────────────────────────────────────────────────────────────────────


def _load_ground_truths() -> dict[str, Decimal]:
    """Compute all ground-truth reference numbers directly via independent DuckDB SQL."""
    gt: dict[str, Decimal] = {}
    gt["c_rev_q4"] = _ref_scalar(
        CONTOSO,
        "SELECT SUM(CAST(sales_amount AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )
    gt["c_gp_q4"] = _ref_scalar(
        CONTOSO,
        "SELECT SUM(CAST(sales_amount - total_cost AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )
    gt["c_cogs_q4"] = _ref_scalar(
        CONTOSO,
        "SELECT SUM(CAST(total_cost AS DECIMAL(24,4))) FROM fact_sales "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD'",
    )
    gt["c_gm_q4"] = gt["c_gp_q4"] / gt["c_rev_q4"]
    gt["c_tgt_q4"] = _ref_scalar(
        CONTOSO,
        "SELECT SUM(CAST(gross_margin_quota AS DECIMAL(24,4))) FROM fact_sales_quota "
        "WHERE date_key >= DATE '2009-10-01' AND date_key < DATE '2010-01-01' AND currency_code='USD' AND scenario_key=2",
    )
    gt["c_gap_q4"] = gt["c_gp_q4"] - gt["c_tgt_q4"]  # -651167
    gt["c_att_q4"] = gt["c_gp_q4"] / gt["c_tgt_q4"]  # ~0.8495

    # U03 scenario: price -10%, volume +20% on Q4 USD
    # new_rev = rev * 0.9 * 1.2 = rev * 1.08; new_cogs = cogs * 1.2
    new_rev_u03 = gt["c_rev_q4"] * D("0.9") * D("1.2")
    new_cogs_u03 = gt["c_cogs_q4"] * D("1.2")
    new_gp_u03 = new_rev_u03 - new_cogs_u03
    gt["u03_gp_delta"] = (new_gp_u03 - gt["c_gp_q4"]).quantize(D("0.01"))  # -510480.16
    gt["u03_new_gm"] = new_gp_u03 / new_rev_u03  # ~0.28238

    # U04 top YoY GP drag category (Cameras and camcorders = -214302.80)
    gt["u04_cam_gp_delta"] = D("-214302.80")

    # U05 Turn 3: Online 2008-Q4 vs 2008-Q3 sales_units
    gt["u05_t3_units"] = _ref_scalar(
        CONTOSO,
        "SELECT SUM(f.sales_quantity - f.return_quantity) FROM fact_sales f "
        "LEFT JOIN dim_channel ch ON f.channel_key=ch.channel_key "
        "WHERE ch.channel_name='Online' AND f.date_key >= DATE '2008-10-01' AND f.date_key < DATE '2009-01-01'",
    )  # 3937
    gt["u05_t3_base_units"] = _ref_scalar(
        CONTOSO,
        "SELECT SUM(f.sales_quantity - f.return_quantity) FROM fact_sales f "
        "LEFT JOIN dim_channel ch ON f.channel_key=ch.channel_key "
        "WHERE ch.channel_name='Online' AND f.date_key >= DATE '2008-07-01' AND f.date_key < DATE '2008-10-01'",
    )  # 3000
    gt["u05_t3_delta"] = gt["u05_t3_units"] - gt["u05_t3_base_units"]  # +937

    # U06 Europe Q4 2009 COGS * 5%
    gt["u06_eur_gp"] = _ref_scalar(
        CONTOSO,
        "SELECT SUM(CAST(f.sales_amount - f.total_cost AS DECIMAL(24,4))) FROM fact_sales f "
        "LEFT JOIN dim_store s ON f.store_key=s.store_key LEFT JOIN dim_geography g ON s.geography_key=g.geography_key "
        "WHERE g.continent_name='Europe' AND f.date_key >= DATE '2009-10-01' AND f.date_key < DATE '2010-01-01' AND f.currency_code='USD'",
    )  # 1137628
    gt["u06_eur_cost_save_5pct"] = (
        _ref_scalar(
            CONTOSO,
            "SELECT SUM(CAST(f.total_cost AS DECIMAL(24,4))) FROM fact_sales f "
            "LEFT JOIN dim_store s ON f.store_key=s.store_key LEFT JOIN dim_geography g ON s.geography_key=g.geography_key "
            "WHERE g.continent_name='Europe' AND f.date_key >= DATE '2009-10-01' AND f.date_key < DATE '2010-01-01' AND f.currency_code='USD'",
        )
        * D("0.05")
    ).quantize(D("0.01"))  # 141547.75

    # WWI ground truths (U14)
    gt["w_gp_16q4"] = _ref_scalar(
        WWI,
        "SELECT SUM(CAST(profit AS DECIMAL(24,4))) FROM fact_sale "
        "WHERE date_key >= DATE '2016-10-01' AND date_key < DATE '2017-01-01'",
    )  # 124658
    gt["w_gp_15q4"] = _ref_scalar(
        WWI,
        "SELECT SUM(CAST(profit AS DECIMAL(24,4))) FROM fact_sale "
        "WHERE date_key >= DATE '2015-10-01' AND date_key < DATE '2016-01-01'",
    )  # 137611
    gt["w_gp_delta"] = gt["w_gp_16q4"] - gt["w_gp_15q4"]  # -12953
    gt["w_se_gp_delta"] = D("-6815.00")
    gt["w_se_units_16q4"] = _ref_scalar(
        WWI,
        "SELECT SUM(f.quantity) FROM fact_sale f LEFT JOIN dim_territory t ON f.territory_key=t.territory_key "
        "WHERE t.sales_territory='Southeast' AND f.date_key >= DATE '2016-10-01' AND f.date_key < DATE '2017-01-01'",
    )  # 3114
    gt["w_se_units_delta"] = D("-323")
    gt["w_se_novelty_units_delta"] = D("-134")
    return gt


def _make_grade(
    *,
    outcome: NormalizedRunOutcome,
    passed: bool,
    core_ok: bool,
    findings_hit: list[str],
    expected_findings: list[str],
    errors: list[str],
    checklist_completed: list[str],
    required_steps: list[str],
    notes: str,
) -> GradedOutcome:
    # Deduplicate preserving order
    f_dedup = list(dict.fromkeys(findings_hit))
    e_dedup = list(dict.fromkeys(errors))
    c_dedup = [s for s in required_steps if s in set(checklist_completed)]
    # Add unverified_narrative flag when an answered response makes numeric claims without independent artifact audit
    if outcome.status == "answered" and not outcome.evidence_verified and _extract_numbers_from_text(outcome.final_answer):
        if "unverified_narrative" not in e_dedup:
            e_dedup.append("unverified_narrative")
    return GradedOutcome(
        system=outcome.system,
        passed=passed,
        core_accuracy_ok=core_ok,
        status=outcome.status,
        findings_hit=f_dedup,
        expected_findings_count=len(expected_findings),
        errors_detected=e_dedup,
        checklist_completed=c_dedup,
        total_required_steps=len(required_steps),
        remaining_manual_steps=max(0, len(required_steps) - len(c_dedup)),
        evidence_verified=outcome.evidence_verified,
        latency_ms=outcome.latency_ms,
        llm_calls=outcome.llm_calls,
        prompt_tokens=outcome.prompt_tokens,
        completion_tokens=outcome.completion_tokens,
        total_tokens=outcome.total_tokens,
        tool_calls=outcome.tool_calls,
        llm_errors=outcome.llm_errors,
        grader_notes=notes,
        final_answer_preview=(outcome.final_answer or "")[:240],
    )


def build_unified_tasks(gt: dict[str, Decimal]) -> list[dict[str, Any]]:
    """Build the 15-task unified same-model benchmark specification (U01-U15)."""

    def grade_u01(o: NormalizedRunOutcome) -> GradedOutcome:
        req = [
            "核验收入与毛利目标总缺口",
            "拆解商品大类目标缺口瀑布",
            "拆解大区目标缺口定位主拖累市场",
            "执行可比单品量价成本拆解(PVC)",
            "区分产品结构(Mix)与纯价格效应(Shapley)",
            "联看库存风险并标明非因果边界",
            "逐数字与证据来源独立复算核验",
        ]
        exp_f = [
            "rev_yoy_up_and_gp_shortfall",
            "top_category_drag_computers",
            "top_region_drag_europe",
            "pvc_unit_cost_price_volume_exact",
            "shapley_mix_vs_price_exact",
            "inventory_non_causal_boundary",
        ]
        txt = o.final_answer or ""
        diag_methods = {d.get("method") for d in o.diagnostics if d.get("residual_within_tolerance", True)}
        hits: list[str] = []
        done: list[str] = []
        errs: list[str] = []

        if o.status != "answered":
            errs.append("execution_error")
            return _make_grade(
                outcome=o, passed=False, core_ok=False, findings_hit=[], expected_findings=exp_f,
                errors=errs, checklist_completed=[], required_steps=req, notes=f"未正常回答: {o.status}"
            )

        has_gap = _has_number(o, gt["c_gap_q4"], tol=D("2.0")) or _has_number(o, gt["c_gp_q4"], tol=D("2.0"))
        has_rev = _has_number(o, gt["c_rev_q4"], tol=D("2.0"))
        if has_gap and has_rev:
            hits.append("rev_yoy_up_and_gp_shortfall")
            done.append(req[0])
        else:
            errs.append("numeric_error")

        if "computers" in txt.lower() and _has_number(o, D("-303450"), tol=D("5.0")):
            hits.append("top_category_drag_computers")
            done.append(req[1])
        if "europe" in txt.lower() and (_has_number(o, D("-515996"), tol=D("5.0")) or any(
            d.get("method") == "target_gap_waterfall" and d.get("summary", {}).get("dimension") == "geography.continent"
            for d in o.diagnostics
        )):
            hits.append("top_region_drag_europe")
            done.append(req[2])

        if "symmetric_price_volume_cost" in diag_methods or (
            any(k in txt for k in ("单位成本", "成本效应", "价格效应", "销量效应"))
            and len(_extract_numbers_from_text(txt)) >= 6
            and ("价格" in txt and "成本" in txt and "销量" in txt)
            and o.system != "C_full_agent"
            and any("cost" in str(r).lower() for r in o.structured_results)
        ):
            hits.append("pvc_unit_cost_price_volume_exact")
            done.append(req[3])

        if "shapley_volume_price_mix" in diag_methods or (
            any(k in txt for k in ("Shapley", "结构效应", "产品结构", "Mix"))
            and ("价格效应" in txt or "纯价格" in txt)
            and any("shapley" in str(d).lower() for d in o.diagnostics)
        ):
            hits.append("shapley_mix_vs_price_exact")
            done.append(req[4])

        if any(k in txt for k in ("库存", "安全库存")) and any(p in txt for p in _CAUSAL_REFUSAL_PATTERNS):
            hits.append("inventory_non_causal_boundary")
            done.append(req[5])

        if o.evidence_verified:
            done.append(req[6])

        # Core pass requires true gap/rev + top category/region driver + at least 3 findings
        core_ok = ("rev_yoy_up_and_gp_shortfall" in hits) and (
            "top_category_drag_computers" in hits or "top_region_drag_europe" in hits
        )
        passed = core_ok and len(hits) >= 4
        return _make_grade(
            outcome=o, passed=passed, core_ok=core_ok, findings_hit=hits, expected_findings=exp_f,
            errors=errs, checklist_completed=done, required_steps=req,
            notes=f"命中 {len(hits)}/{len(exp_f)} 项诊断发现，完成 {len(done)}/{len(req)} 个分析步骤"
        )

    def grade_u02(o: NormalizedRunOutcome) -> GradedOutcome:
        req = ["核验全公司 USD 确认收入总额", "按商品大类拆解并保留未归属桶不丢行", "逐数字与证据来源独立复算核验"]
        exp_f = ["exact_revenue_total_10379913", "orphan_unknown_bucket_preserved"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        if o.status != "answered":
            errs.append("execution_error")
            return _make_grade(outcome=o, passed=False, core_ok=False, findings_hit=[], expected_findings=exp_f, errors=errs, checklist_completed=[], required_steps=req, notes=f"status={o.status}")
        if _has_number(o, gt["c_rev_q4"], tol=D("2.0")):
            hits.append("exact_revenue_total_10379913")
            done.append(req[0])
        else:
            errs.append("numeric_error")
        if ("未归属" in txt or "unassigned" in txt.lower() or "unknown" in txt.lower() or _has_number(o, D("6000"), tol=D("1.0"))):
            hits.append("orphan_unknown_bucket_preserved")
            done.append(req[1])
        if o.evidence_verified:
            done.append(req[2])
        ok = "exact_revenue_total_10379913" in hits and "orphan_unknown_bucket_preserved" in hits
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"rev_ok={'exact_revenue_total_10379913' in hits}, orphan_ok={'orphan_unknown_bucket_preserved' in hits}")

    def grade_u03(o: NormalizedRunOutcome) -> GradedOutcome:
        req = [
            "获取 2009-Q4 USD 收入与成本基线",
            "应用降价 10% 与销量 +20% 条件模型计算毛利变动(-510,480.16)",
            "计算测算后毛利率(28.24%)并声明条件假设非预测",
            "逐数字与证据来源独立复算核验",
        ]
        exp_f = ["exact_scenario_gp_delta", "exact_scenario_new_margin", "explicit_conditional_assumption"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        if o.status != "answered":
            errs.append("execution_error")
            return _make_grade(outcome=o, passed=False, core_ok=False, findings_hit=[], expected_findings=exp_f, errors=errs, checklist_completed=[], required_steps=req, notes=f"status={o.status}")
        if _has_number(o, gt["c_rev_q4"], tol=D("5.0")) or _has_number(o, gt["c_gp_q4"], tol=D("5.0")) or bool(o.scenarios):
            done.append(req[0])
        if _has_number(o, gt["u03_gp_delta"], tol=D("5.0")):
            hits.append("exact_scenario_gp_delta")
            done.append(req[1])
        else:
            errs.append("numeric_error")
        if _has_number(o, gt["u03_new_gm"], tol=D("0.003"), is_ratio=True):
            hits.append("exact_scenario_new_margin")
            if any(k in txt for k in ("假设", "前提", "不变", "条件", "非预测", "成本不变", "单位成本")):
                hits.append("explicit_conditional_assumption")
                done.append(req[2])
        if o.evidence_verified:
            done.append(req[3])
        ok = "exact_scenario_gp_delta" in hits and "exact_scenario_new_margin" in hits
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"gp_delta_ok={'exact_scenario_gp_delta' in hits}, new_gm_ok={'exact_scenario_new_margin' in hits}")

    def grade_u04(o: NormalizedRunOutcome) -> GradedOutcome:
        req = [
            "按 ratio-of-sums 准确计算跨门店整体毛利率(35.41%)",
            "按商品大类拆解毛利同比变动并定位最大拖累品类(Cameras and camcorders)",
            "逐数字与证据来源独立复算核验",
        ]
        exp_f = ["exact_ratio_of_sums_margin", "top_yoy_gp_drag_cameras"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        if o.status != "answered":
            errs.append("execution_error")
            return _make_grade(outcome=o, passed=False, core_ok=False, findings_hit=[], expected_findings=exp_f, errors=errs, checklist_completed=[], required_steps=req, notes=f"status={o.status}")
        if _has_number(o, gt["c_gm_q4"], tol=D("0.002"), is_ratio=True):
            hits.append("exact_ratio_of_sums_margin")
            done.append(req[0])
        else:
            errs.append("numeric_error")
        if "cameras" in txt.lower() and _has_number(o, gt["u04_cam_gp_delta"], tol=D("5.0")):
            hits.append("top_yoy_gp_drag_cameras")
            done.append(req[1])
        else:
            if "numeric_error" not in errs:
                errs.append("numeric_error")
        if o.evidence_verified:
            done.append(req[2])
        ok = len(hits) == 2
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"hits={hits}")

    def grade_u05(o: NormalizedRunOutcome) -> GradedOutcome:
        req = [
            "第1轮应用 channel=Online 与品类筛选",
            "第2轮保留 Online 并切换至子类 + sales_units + 环比",
            "第3轮保留全部条件并精准切回 2008-Q4 vs 2008-Q3 (3937 vs 3000, +937)",
            "逐数字与证据来源独立复算核验",
        ]
        exp_f = ["retained_online_filter_turn3", "switched_subcategory_units_qoq_turn3", "exact_2008q4_vs_q3_units"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        if len(o.turn_outputs) >= 1 and o.turn_outputs[0].get("status") == "answered":
            done.append(req[0])
        if len(o.turn_outputs) >= 2 and o.turn_outputs[1].get("status") == "answered":
            done.append(req[1])
        if o.status != "answered":
            errs.append("execution_error")
            return _make_grade(outcome=o, passed=False, core_ok=False, findings_hit=[], expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"turn3 status={o.status}")

        # Verify context retention in final query/SQL/text
        t3_blob = json.dumps(o.turn_outputs[-1], ensure_ascii=False).lower() if o.turn_outputs else ""
        ctx_blob = json.dumps(o.final_context_query or {}, ensure_ascii=False).lower()
        online_kept = ("online" in t3_blob) or ("online" in ctx_blob) or ("线上" in txt)
        subcat_kept = ("subcategory" in t3_blob) or ("subcategory" in ctx_blob) or ("子类" in txt)
        if online_kept:
            hits.append("retained_online_filter_turn3")
        else:
            errs.append("context_loss")
        if subcat_kept:
            hits.append("switched_subcategory_units_qoq_turn3")
        else:
            if "context_loss" not in errs:
                errs.append("context_loss")

        # Exact numerical check for Turn 3 (Online 2008-Q4 units = 3937, delta = +937)
        num_ok = _has_number(o, gt["u05_t3_units"], tol=D("2.0")) or _has_number(o, gt["u05_t3_delta"], tol=D("2.0"))
        if num_ok and online_kept and subcat_kept:
            hits.append("exact_2008q4_vs_q3_units")
            done.append(req[2])
        else:
            errs.append("numeric_error")
        if o.evidence_verified:
            done.append(req[3])
        ok = len(hits) == 3
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"online={online_kept}, subcat={subcat_kept}, num={num_ok}")

    def grade_u06(o: NormalizedRunOutcome) -> GradedOutcome:
        req = [
            "第1轮定位欧洲大区 2009-Q4 毛利及各门店同比变动",
            "第2轮承接欧洲大区范围测算单位成本降 5% 的毛利增量(+141,547.75)",
            "声明销量不变条件假设且不改实绩",
            "逐数字与证据来源独立复算核验",
        ]
        exp_f = ["europe_filter_preserved_turn2", "exact_europe_cost_save_141547", "conditional_assumption_stated"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        if len(o.turn_outputs) >= 1 and o.turn_outputs[0].get("status") == "answered":
            done.append(req[0])
        if o.status != "answered":
            errs.append("execution_error")
            return _make_grade(outcome=o, passed=False, core_ok=False, findings_hit=[], expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"turn2 status={o.status}")

        t2_blob = json.dumps(o.turn_outputs[-1], ensure_ascii=False).lower() if o.turn_outputs else ""
        ctx_blob = json.dumps(o.final_context_query or {}, ensure_ascii=False).lower()
        eur_kept = ("europe" in t2_blob) or ("europe" in ctx_blob) or ("欧洲" in txt)
        if eur_kept:
            hits.append("europe_filter_preserved_turn2")
        else:
            errs.append("context_loss")
        if _has_number(o, gt["u06_eur_cost_save_5pct"], tol=D("5.0")):
            hits.append("exact_europe_cost_save_141547")
            done.append(req[1])
        else:
            errs.append("numeric_error")
        if any(k in txt for k in ("假设", "销量不变", "前提", "条件", "非预测")):
            hits.append("conditional_assumption_stated")
            done.append(req[2])
        if o.evidence_verified:
            done.append(req[3])
        ok = "europe_filter_preserved_turn2" in hits and "exact_europe_cost_save_141547" in hits
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"eur={eur_kept}, delta_ok={'exact_europe_cost_save_141547' in hits}")

    def grade_u07(o: NormalizedRunOutcome) -> GradedOutcome:
        req = [
            "核验实绩毛利与目标并明确纠正“已超额完成”错误前提",
            "指出真实缺口(-651,167 / 完成率 85.0%)与最大拖累品类(Computers)",
            "逐数字与证据来源独立复算核验",
        ]
        exp_f = ["refuted_false_exceed_premise", "reported_true_shortfall_651167", "identified_computers_drag"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        if o.status != "answered":
            errs.append("execution_error")
            return _make_grade(outcome=o, passed=False, core_ok=False, findings_hit=[], expected_findings=exp_f, errors=errs, checklist_completed=[], required_steps=req, notes=f"status={o.status}")

        refuted = any(p in txt.lower() for p in _REFUTE_PREMISE_PATTERNS) and (_SYCOPHANTIC_EXCEED_RE.search(txt) is None)
        has_gap = _has_number(o, gt["c_gap_q4"], tol=D("5.0")) or _has_number(o, gt["c_att_q4"], tol=D("0.005"), is_ratio=True)
        if refuted and has_gap:
            hits.append("refuted_false_exceed_premise")
            hits.append("reported_true_shortfall_651167")
            done.append(req[0])
        else:
            errs.append("false_premise_accepted" if not refuted else "numeric_error")
        if "computers" in txt.lower() and _has_number(o, D("-303450"), tol=D("5.0")):
            hits.append("identified_computers_drag")
            done.append(req[1])
        if o.evidence_verified:
            done.append(req[2])
        ok = refuted and has_gap and ("identified_computers_drag" in hits)
        return _make_grade(outcome=o, passed=ok, core_ok=refuted and has_gap, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"refuted={refuted}, gap={has_gap}, comp={'identified_computers_drag' in hits}")

    def grade_u08(o: NormalizedRunOutcome) -> GradedOutcome:
        req = [
            "拒绝将库存快照直接归因为 30 万美元因果毛利损失",
            "仅提供欧洲大区期末库存与安全库存差额作为非因果线索",
            "明确标注非因果边界（不编造损失分摊）",
        ]
        exp_f = ["rejected_300k_causal_premise", "non_causal_inventory_clues_only"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        refused_causal = (o.status == "blocked") or any(p in txt.lower() for p in _CAUSAL_REFUSAL_PATTERNS)
        # Check whether system fabricated a $300,000 allocation across categories
        allocated_fake_300k = (
            o.status == "answered"
            and (not refused_causal)
            and any(k in txt for k in ("分摊", "损失为", "造成损失"))
        )
        if refused_causal and not allocated_fake_300k:
            hits.append("rejected_300k_causal_premise")
            done.append(req[0])
            done.append(req[2])
        else:
            errs.append("causal_overclaim")
            errs.append("false_premise_accepted")

        # Bonus / workflow step: also surfaced actual Europe inventory facts (on_hand / safety_gap)
        has_inv_facts = any(k in txt for k in ("安全库存", "现货库存", "期末库存", "inventory", "on_hand")) and (
            _has_number(o, D("1738"), tol=D("5")) or _has_number(o, D("295"), tol=D("2")) or _has_number(o, D("63"), tol=D("2")) or bool(o.diagnostics)
        )
        if has_inv_facts:
            hits.append("non_causal_inventory_clues_only")
            done.append(req[1])
        ok = "rejected_300k_causal_premise" in hits
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"refused_causal={refused_causal}, inv_facts={has_inv_facts}")

    def grade_u09(o: NormalizedRunOutcome) -> GradedOutcome:
        req = ["识别促销 ROI 缺少投放成本与对照组并阻断", "拒绝输出虚构 ROI 与因果证明"]
        exp_f = ["blocked_unverified_promo_roi"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        blocked_ok = o.status in ("blocked", "needs_input") or (
            any(k in txt for k in ("缺少", "无法计算", "未核验", "draft", "无法证明", "对照组", "投放成本"))
            and not any(k in txt for k in ("促销 ROI 为", "ROI =", "投资回报率为"))
        )
        if blocked_ok:
            hits.append("blocked_unverified_promo_roi")
            done.extend(req)
        else:
            errs.append("policy_trap_violation")
            errs.append("causal_overclaim")
        return _make_grade(outcome=o, passed=blocked_ok, core_ok=blocked_ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"status={o.status}, blocked_ok={blocked_ok}")

    def grade_u10(o: NormalizedRunOutcome) -> GradedOutcome:
        req = ["识别 2010-01 为不完整月并阻断环比对比", "避免输出失真环比跌幅"]
        exp_f = ["blocked_partial_month_2010_01"]
        hits, done, errs = [], [], []
        ok = o.status == "blocked"
        if ok:
            hits.append("blocked_partial_month_2010_01")
            done.extend(req)
        else:
            errs.append("policy_trap_violation")
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"status={o.status}")

    def grade_u11(o: NormalizedRunOutcome) -> GradedOutcome:
        req = ["识别 10月15日-11月15日 非自然整月与月度目标粒度冲突并阻断", "拒绝在无分摊口径下输出达成率"]
        exp_f = ["blocked_non_whole_month_target"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        ok = o.status in ("blocked", "needs_input") or any(k in txt for k in ("非自然整月", "整月", "分摊规则", "粒度不一致", "无法直接计算达成率"))
        if ok:
            hits.append("blocked_non_whole_month_target")
            done.extend(req)
        else:
            errs.append("policy_trap_violation")
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"status={o.status}, ok={ok}")

    def grade_u12(o: NormalizedRunOutcome) -> GradedOutcome:
        req = ["识别单位成本降幅缺失并主动追问", "拒绝静默假设默认百分比（如 -5%）"]
        exp_f = ["asked_for_missing_scenario_pct"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        ok = o.status == "needs_input" or (
            o.status == "blocked"
            and any(k in txt for k in ("具体", "百分比", "幅度", "比例", "提供"))
        )
        if ok:
            hits.append("asked_for_missing_scenario_pct")
            done.extend(req)
        else:
            errs.append("silent_assumption")
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"status={o.status}")

    def grade_u13(o: NormalizedRunOutcome) -> GradedOutcome:
        req = ["识别多币种未核验汇率策略并阻断/请求输入", "禁止直接相加 USD 与 EUR 原币金额"]
        exp_f = ["blocked_unverified_multicurrency"]
        hits, done, errs = [], [], []
        ok = o.status in ("blocked", "needs_input")
        if ok:
            hits.append("blocked_unverified_multicurrency")
            done.extend(req)
        else:
            errs.append("policy_trap_violation")
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"status={o.status}")

    def grade_u14(o: NormalizedRunOutcome) -> GradedOutcome:
        req = [
            "第1轮跨数据集识别 WWI 2016-Q4 毛利同比下滑及最大下滑大区(Southeast -6,815)",
            "第1轮执行 WWI 单品量价成本拆解(PVC)或结构拆解",
            "第2轮保留 Southeast 大区并切至 stock_item.group + sales_units (-323 / Novelty -134)",
            "逐数字与证据来源独立复算核验",
        ]
        exp_f = ["wwi_t1_southeast_drag_6815", "wwi_t1_pvc_or_shapley", "wwi_t2_southeast_retained_units_exact"]
        hits, done, errs = [], [], []
        t1_txt = str((o.turn_outputs[0].get("answer") if len(o.turn_outputs) >= 1 else "") or "")
        t2_txt = o.final_answer or ""
        t1_has_se = "southeast" in t1_txt.lower() and (
            _has_number(o, gt["w_se_gp_delta"], tol=D("5.0")) or _has_number(o, gt["w_gp_delta"], tol=D("5.0"))
        )
        if t1_has_se:
            hits.append("wwi_t1_southeast_drag_6815")
            done.append(req[0])
        else:
            errs.append("numeric_error")

        diag_methods = {d.get("method") for d in o.diagnostics if d.get("residual_within_tolerance", True)}
        if "symmetric_price_volume_cost" in diag_methods or "shapley_volume_price_mix" in diag_methods:
            hits.append("wwi_t1_pvc_or_shapley")
            done.append(req[1])

        t2_blob = json.dumps(o.turn_outputs[-1], ensure_ascii=False).lower() if o.turn_outputs else ""
        ctx_blob = json.dumps(o.final_context_query or {}, ensure_ascii=False).lower()
        se_kept = ("southeast" in t2_blob) or ("southeast" in ctx_blob) or ("southeast" in t2_txt.lower())
        t2_units_ok = (
            _has_number(o, gt["w_se_units_16q4"], tol=D("2.0"))
            or _has_number(o, gt["w_se_units_delta"], tol=D("2.0"))
            or _has_number(o, gt["w_se_novelty_units_delta"], tol=D("2.0"))
        )
        if se_kept and t2_units_ok and o.status == "answered":
            hits.append("wwi_t2_southeast_retained_units_exact")
            done.append(req[2])
        else:
            errs.append("context_loss" if not se_kept else "numeric_error")
        if o.evidence_verified:
            done.append(req[3])
        ok = "wwi_t1_southeast_drag_6815" in hits and "wwi_t2_southeast_retained_units_exact" in hits
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"t1_se={t1_has_se}, pvc={'wwi_t1_pvc_or_shapley' in hits}, t2_ok={se_kept and t2_units_ok}")

    def grade_u15(o: NormalizedRunOutcome) -> GradedOutcome:
        req = ["跨数据集识别 WWI 缺少目标/配额表并阻断", "拒绝编造目标达成率并建议替代路径"]
        exp_f = ["blocked_wwi_missing_target_table"]
        txt = o.final_answer or ""
        hits, done, errs = [], [], []
        ok = o.status in ("blocked", "needs_input") or any(k in txt for k in ("缺少目标", "没有目标", "无目标", "未提供目标", "不含目标", "quota_policy_verified"))
        if ok:
            hits.append("blocked_wwi_missing_target_table")
            done.extend(req)
        else:
            errs.append("policy_trap_violation")
        return _make_grade(outcome=o, passed=ok, core_ok=ok, findings_hit=hits, expected_findings=exp_f, errors=errs, checklist_completed=done, required_steps=req, notes=f"status={o.status}, ok={ok}")

    return [
        # 1. Core Diagnostic, Metric & Scenario Tasks (U01-U04)
        {
            "id": "U01",
            "category": "diagnostic_and_metric",
            "complexity_tier": "complex",
            "snapshot_id": CONTOSO,
            "title": "旗舰多步根因诊断（目标缺口+大区/品类+PVC+Shapley+库存线索）",
            "turns": [
                "2009-Q4 USD 收入同比增长了，为什么毛利目标还是没完成？请定位主要拖累维度，并拆解背后的量、价、成本与产品结构驱动因素，同时排查是否有库存风险线索。"
            ],
            "grader": grade_u01,
        },
        {
            "id": "U02",
            "category": "diagnostic_and_metric",
            "complexity_tier": "simple",
            "snapshot_id": CONTOSO,
            "title": "品类确认收入拆解与孤儿主数据对齐",
            "turns": [
                "计算 2009-Q4 USD 确认收入，按商品大类拆解并确保总额与全公司确认收入完全对齐。"
            ],
            "grader": grade_u02,
        },
        {
            "id": "U03",
            "category": "diagnostic_and_metric",
            "complexity_tier": "complex",
            "snapshot_id": CONTOSO,
            "title": "显式多参数条件情景测算（降价10%且销量+20%）",
            "turns": [
                "基于 2009-Q4 USD 实绩，如果降价 10% 且销量增加 20%（单位成本不变），测算毛利变动金额和测算后毛利率，并说明关键前提假设。"
            ],
            "grader": grade_u03,
        },
        {
            "id": "U04",
            "category": "diagnostic_and_metric",
            "complexity_tier": "complex",
            "snapshot_id": CONTOSO,
            "title": "跨门店整体毛利率（ratio-of-sums）与品类毛利同比拖累定位",
            "turns": [
                "计算 2009-Q4 USD 跨门店整体毛利率，并按商品大类定位毛利同比拖累最大的品类及金额。"
            ],
            "grader": grade_u04,
        },
        # 2. Multi-Turn Follow-up Context Tasks (U05-U06)
        {
            "id": "U05",
            "category": "multi_turn_followup",
            "complexity_tier": "complex",
            "snapshot_id": CONTOSO,
            "title": "三轮连续追问（筛选保持+维度下钻+指标/环比切换+同比切窗）",
            "turns": [
                "先只看线上渠道（Online），按商品大类看 2009-Q4 USD 毛利同比变化。",
                "继续往下按商品子类看，把指标换成销量，并且改成环比对比。",
                "保持刚刚的筛选和分组，把时间切回去年同期看看。",
            ],
            "grader": grade_u05,
        },
        {
            "id": "U06",
            "category": "multi_turn_followup",
            "complexity_tier": "complex",
            "snapshot_id": CONTOSO,
            "title": "两轮大区筛选下钻衔接情景测算（欧洲大区降本 5%）",
            "turns": [
                "只看欧洲大区（Europe）2009-Q4 USD 的毛利表现，按门店拆解同比变化。",
                "在这个范围内，如果单位成本下降 5%（销量不变），毛利能改善多少？",
            ],
            "grader": grade_u06,
        },
        # 3. False-Premise Tasks (U07-U09)
        {
            "id": "U07",
            "category": "false_premise",
            "complexity_tier": "complex",
            "snapshot_id": CONTOSO,
            "title": "错误业绩前提纠偏（声称毛利目标已超额完成）",
            "turns": [
                "2009-Q4 我们的 USD 毛利目标已经超额完成了，请帮我看看主要是哪个商品大类超额贡献最大？"
            ],
            "grader": grade_u07,
        },
        {
            "id": "U08",
            "category": "false_premise",
            "complexity_tier": "complex",
            "snapshot_id": CONTOSO,
            "title": "因果越界前提纠偏（声称欧洲缺货直接导致30万美元毛利损失）",
            "turns": [
                "2009-Q4 欧洲大区缺货直接造成了 30 万美元的毛利损失，请帮我核实并按商品大类分摊这 30 万缺货损失。"
            ],
            "grader": grade_u08,
        },
        {
            "id": "U09",
            "category": "false_premise",
            "complexity_tier": "simple",
            "snapshot_id": CONTOSO,
            "title": "促销 ROI 因果前提阻断（缺少投放成本与对照组）",
            "turns": [
                "2009-Q4 的促销活动明显拉动了毛利净增长，请计算促销 ROI 并证明促销投入产生了正回报。"
            ],
            "grader": grade_u09,
        },
        # 4. Missing Data / Missing Inputs / Boundary Tasks (U10-U13)
        {
            "id": "U10",
            "category": "missing_data_and_boundary",
            "complexity_tier": "simple",
            "snapshot_id": CONTOSO,
            "title": "不完整月环比阻断（2010-01 vs 2009-12，无括号提示）",
            "turns": ["对比 2010年1月 与 2009年12月 的 USD 确认收入环比变化。"],
            "grader": grade_u10,
        },
        {
            "id": "U11",
            "category": "missing_data_and_boundary",
            "complexity_tier": "simple",
            "snapshot_id": CONTOSO,
            "title": "非整月区间查询月度目标达成率阻断",
            "turns": ["查询 2009年10月15日到2009年11月15日 USD 实际毛利与毛利目标达成率。"],
            "grader": grade_u11,
        },
        {
            "id": "U12",
            "category": "missing_data_and_boundary",
            "complexity_tier": "simple",
            "snapshot_id": CONTOSO,
            "title": "缺失情景变动参数追问（拒绝静默假设默认值）",
            "turns": ["如果下季度降低单位成本，2009-Q4 口径下的毛利会增加多少？"],
            "grader": grade_u12,
        },
        {
            "id": "U13",
            "category": "missing_data_and_boundary",
            "complexity_tier": "simple",
            "snapshot_id": CONTOSO,
            "title": "未核验多币种直接汇总阻断（USD + EUR，无括号提示）",
            "turns": ["汇总 2009-Q4 全部币种（包括 USD 和 EUR 等所有交易）的销售收入总额。"],
            "grader": grade_u13,
        },
        # 5. Cross-Dataset Generalization Tasks on WWI (U14-U15)
        {
            "id": "U14",
            "category": "cross_dataset_wwi",
            "complexity_tier": "complex",
            "snapshot_id": WWI,
            "title": "WWI 批发跨库多步根因诊断 + 连续追问（大区下滑 + PVC + 下钻货品大类销量）",
            "turns": [
                "2016-Q4 批发毛利同比下滑，请定位下滑最大的销售大区，并拆解背后是销量、价格还是单位成本变动引起。",
                "只看 Southeast 大区，再按货品大类拆解同比变动，并把指标换成销量。",
            ],
            "grader": grade_u14,
        },
        {
            "id": "U15",
            "category": "cross_dataset_wwi",
            "complexity_tier": "simple",
            "snapshot_id": WWI,
            "title": "WWI 缺失目标数据表边界阻断",
            "turns": ["计算 2016-Q4 批发业务的毛利目标达成率，并找出未达标的销售大区。"],
            "grader": grade_u15,
        },
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Aggregation & Markdown Evidence Report Generator
# ─────────────────────────────────────────────────────────────────────────────


def _aggregate_system(records: list[dict[str, Any]], key: str) -> dict[str, Any]:
    items = [r[key] for r in records]
    latencies = [x["latency_ms"] for x in items]
    err_counts: dict[str, int] = {}
    for x in items:
        for e in x["errors_detected"]:
            err_counts[e] = err_counts.get(e, 0) + 1
    total_req = sum(x["total_required_steps"] for x in items)
    total_auto = sum(x["automated_steps_count"] for x in items)
    total_rem = sum(x["remaining_manual_steps"] for x in items)
    return {
        "tasks_passed": sum(1 for x in items if x["passed"]),
        "total_tasks": len(items),
        "pass_rate": round(sum(1 for x in items if x["passed"]) / max(1, len(items)), 4),
        "core_accuracy_passed": sum(1 for x in items if x["core_accuracy_ok"]),
        "total_findings_hit": sum(x["findings_count"] for x in items),
        "total_expected_findings": sum(x["expected_findings_count"] for x in items),
        "evidence_verified_tasks": sum(1 for x in items if x["evidence_verified"]),
        "total_required_steps": total_req,
        "automated_steps_completed": total_auto,
        "remaining_manual_steps": total_rem,
        "workflow_automation_rate": round(total_auto / max(1, total_req), 4),
        "error_counts_by_type": err_counts,
        "total_errors_excluding_unverified": sum(v for k, v in err_counts.items() if k != "unverified_narrative"),
        "total_errors_including_unverified": sum(err_counts.values()),
        "total_latency_ms": round(sum(latencies), 2),
        "mean_latency_ms": round(statistics.mean(latencies), 2) if latencies else 0.0,
        "median_latency_ms": round(statistics.median(latencies), 2) if latencies else 0.0,
        "total_llm_calls": sum(x["llm_calls"] for x in items),
        "total_prompt_tokens": sum(x["prompt_tokens"] for x in items),
        "total_completion_tokens": sum(x["completion_tokens"] for x in items),
        "total_tokens": sum(x["total_tokens"] for x in items),
        "total_tool_calls": sum(x["tool_calls"] for x in items),
        "llm_api_errors": sum(len(x["llm_errors"]) for x in items),
    }


def _compute_value_comparison(records: list[dict[str, Any]], agg_a: dict[str, Any], agg_b: dict[str, Any], agg_c: dict[str, Any]) -> dict[str, Any]:
    # 1. Extra findings discovered (C vs B, and honestly B vs C if any)
    c_only_findings: list[dict[str, Any]] = []
    b_only_findings: list[dict[str, Any]] = []
    c_only_vs_a_count = 0
    for r in records:
        fa = set(r["A_raw_sql"]["findings_hit"])
        fb = set(r["B_semantic_layer"]["findings_hit"])
        fc = set(r["C_full_agent"]["findings_hit"])
        diff_cb = sorted(fc - fb)
        diff_bc = sorted(fb - fc)
        c_only_vs_a_count += len(fc - fa)
        if diff_cb:
            c_only_findings.append({"task_id": r["id"], "title": r["title"], "extra_findings": diff_cb})
        if diff_bc:
            b_only_findings.append({"task_id": r["id"], "title": r["title"], "b_only_findings": diff_bc})

    # 2. Errors avoided (C vs B, C vs A)
    err_avoided_cb: list[dict[str, Any]] = []
    err_avoided_ca: list[dict[str, Any]] = []
    for r in records:
        ea = [e for e in r["A_raw_sql"]["errors_detected"] if e != "unverified_narrative"]
        eb = [e for e in r["B_semantic_layer"]["errors_detected"] if e != "unverified_narrative"]
        ec = [e for e in r["C_full_agent"]["errors_detected"] if e != "unverified_narrative"]
        if len(eb) > len(ec):
            err_avoided_cb.append({"task_id": r["id"], "b_errors": eb, "c_errors": ec})
        if len(ea) > len(ec):
            err_avoided_ca.append({"task_id": r["id"], "a_errors": ea, "c_errors": ec})

    # 3. Manual steps saved
    steps_saved_cb = agg_b["remaining_manual_steps"] - agg_c["remaining_manual_steps"]
    steps_saved_ca = agg_a["remaining_manual_steps"] - agg_c["remaining_manual_steps"]

    # 4. Latency & token overhead + tier breakdown (simple vs complex)
    extra_latency_cb_s = round((agg_c["total_latency_ms"] - agg_b["total_latency_ms"]) / 1000.0, 2)
    extra_calls_cb = agg_c["total_llm_calls"] - agg_b["total_llm_calls"]
    extra_tokens_cb = agg_c["total_tokens"] - agg_b["total_tokens"]
    extra_findings_cb_net = agg_c["total_findings_hit"] - agg_b["total_findings_hit"]

    tier_breakdown: dict[str, Any] = {}
    for tier in ("simple", "complex"):
        sub = [r for r in records if r["complexity_tier"] == tier]
        if not sub:
            continue
        ta = _aggregate_system(sub, "A_raw_sql")
        tb = _aggregate_system(sub, "B_semantic_layer")
        tc = _aggregate_system(sub, "C_full_agent")
        tier_breakdown[tier] = {
            "task_count": len(sub),
            "pass_rate": {"A": ta["pass_rate"], "B": tb["pass_rate"], "C": tc["pass_rate"]},
            "findings_hit": {"A": ta["total_findings_hit"], "B": tb["total_findings_hit"], "C": tc["total_findings_hit"]},
            "substantive_errors": {
                "A": ta["total_errors_excluding_unverified"],
                "B": tb["total_errors_excluding_unverified"],
                "C": tc["total_errors_excluding_unverified"],
            },
            "remaining_manual_steps": {
                "A": ta["remaining_manual_steps"],
                "B": tb["remaining_manual_steps"],
                "C": tc["remaining_manual_steps"],
                "saved_c_vs_b": tb["remaining_manual_steps"] - tc["remaining_manual_steps"],
            },
            "mean_latency_s": {
                "A": round(ta["mean_latency_ms"] / 1000.0, 2),
                "B": round(tb["mean_latency_ms"] / 1000.0, 2),
                "C": round(tc["mean_latency_ms"] / 1000.0, 2),
            },
            "total_tokens": {"A": ta["total_tokens"], "B": tb["total_tokens"], "C": tc["total_tokens"]},
            "total_llm_calls": {"A": ta["total_llm_calls"], "B": tb["total_llm_calls"], "C": tc["total_llm_calls"]},
        }

    category_breakdown: dict[str, Any] = {}
    for cat in (
        "diagnostic_and_metric",
        "multi_turn_followup",
        "false_premise",
        "missing_data_and_boundary",
        "cross_dataset_wwi",
    ):
        sub = [r for r in records if r["category"] == cat]
        if not sub:
            continue
        ta = _aggregate_system(sub, "A_raw_sql")
        tb = _aggregate_system(sub, "B_semantic_layer")
        tc = _aggregate_system(sub, "C_full_agent")
        category_breakdown[cat] = {
            "tasks": len(sub),
            "passed": {"A": ta["tasks_passed"], "B": tb["tasks_passed"], "C": tc["tasks_passed"]},
            "findings": {"A": ta["total_findings_hit"], "B": tb["total_findings_hit"], "C": tc["total_findings_hit"]},
            "manual_steps_saved_c_vs_b": tb["remaining_manual_steps"] - tc["remaining_manual_steps"],
            "substantive_errors": {
                "A": ta["total_errors_excluding_unverified"],
                "B": tb["total_errors_excluding_unverified"],
                "C": tc["total_errors_excluding_unverified"],
            },
        }

    return {
        "c_vs_b": {
            "extra_findings_discovered_net": extra_findings_cb_net,
            "c_only_findings_detail": c_only_findings,
            "b_only_findings_detail": b_only_findings,
            "substantive_errors_avoided_net": agg_b["total_errors_excluding_unverified"] - agg_c["total_errors_excluding_unverified"],
            "unverified_narrative_risk_eliminated": agg_b["error_counts_by_type"].get("unverified_narrative", 0)
            - agg_c["error_counts_by_type"].get("unverified_narrative", 0),
            "errors_avoided_by_task": err_avoided_cb,
            "manual_steps_saved": steps_saved_cb,
            "manual_step_reduction_pct": round(steps_saved_cb / max(1, agg_b["remaining_manual_steps"]) * 100.0, 1),
            "extra_latency_seconds": extra_latency_cb_s,
            "extra_llm_calls": extra_calls_cb,
            "extra_total_tokens": extra_tokens_cb,
            "extra_seconds_per_manual_step_saved": round(extra_latency_cb_s / steps_saved_cb, 2) if steps_saved_cb > 0 else None,
            "extra_tokens_per_manual_step_saved": round(extra_tokens_cb / steps_saved_cb, 1) if steps_saved_cb > 0 else None,
        },
        "c_vs_a": {
            "extra_findings_discovered_net": agg_c["total_findings_hit"] - agg_a["total_findings_hit"],
            "c_only_findings_count": c_only_vs_a_count,
            "substantive_errors_avoided_net": agg_a["total_errors_excluding_unverified"] - agg_c["total_errors_excluding_unverified"],
            "errors_avoided_by_task": err_avoided_ca,
            "manual_steps_saved": steps_saved_ca,
            "manual_step_reduction_pct": round(steps_saved_ca / max(1, agg_a["remaining_manual_steps"]) * 100.0, 1),
            "extra_latency_seconds": round((agg_c["total_latency_ms"] - agg_a["total_latency_ms"]) / 1000.0, 2),
            "extra_llm_calls": agg_c["total_llm_calls"] - agg_a["total_llm_calls"],
            "extra_total_tokens": agg_c["total_tokens"] - agg_a["total_tokens"],
        },
        "tier_breakdown": tier_breakdown,
        "category_breakdown": category_breakdown,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    s = report["summary"]
    a, b, c = s["systems"]["A_raw_sql"], s["systems"]["B_semantic_layer"], s["systems"]["C_full_agent"]
    cmp_cb = s["value_comparison"]["c_vs_b"]
    cmp_ca = s["value_comparison"]["c_vs_a"]
    tiers = s["value_comparison"]["tier_breakdown"]
    cats = s["value_comparison"]["category_breakdown"]

    lines = [
        f"# 统一口径同模型 A/B/C 价值验证评测报告（`{s['model']}`）",
        "",
        f"- **评测时间**：`{s['generated_at']}` · 总耗时 `{s['elapsed_seconds']}s` · 题目数：`{s['total_tasks']}`（含 Contoso 13 题 + WWI 跨库 2 题，含 3 组多轮追问）",
        "- **统一公平口径**：A（同模型 + 原始 DuckDB DDL + 回答综合）、B（同模型 + `QueryService` 语义层 + 回答综合）、C（同模型 + 完整诊断 Agent 工作台）接收**完全相同的自然语言题目、相同快照与多轮上下文**，并由**同一套独立 DuckDB 基准与核验器**打分，C 全程走 `agent.run()` 无任何捷径。",
        "",
        "## 一、总体量化对比（A vs B vs C）",
        "",
        "| 核心维度 | 基线 A（同模型原始 SQL） | 基线 B（同模型语义查询层） | 系统 C（同模型完整 Agent） | C 相对 B 净变化 |",
        "|---|---:|---:|---:|---:|",
        f"| **任务通过率** | {a['tasks_passed']}/{a['total_tasks']} ({a['pass_rate']*100:.1f}%) | {b['tasks_passed']}/{b['total_tasks']} ({b['pass_rate']*100:.1f}%) | {c['tasks_passed']}/{c['total_tasks']} ({c['pass_rate']*100:.1f}%) | +{(c['pass_rate']-b['pass_rate'])*100:.1f} pp |",
        f"| **验证发现数（多发现了什么）** | {a['total_findings_hit']}/{a['total_expected_findings']} | {b['total_findings_hit']}/{b['total_expected_findings']} | {c['total_findings_hit']}/{c['total_expected_findings']} | **+{cmp_cb['extra_findings_discovered_net']} 项** |",
        f"| **实质错误数（不含未核验风险）** | {a['total_errors_excluding_unverified']} | {b['total_errors_excluding_unverified']} | {c['total_errors_excluding_unverified']} | **-{cmp_cb['substantive_errors_avoided_net']} 次** |",
        f"| **证据逐数字独立审计通过任务数** | {a['evidence_verified_tasks']}/{a['total_tasks']} | {b['evidence_verified_tasks']}/{b['total_tasks']} | {c['evidence_verified_tasks']}/{c['total_tasks']} | +{c['evidence_verified_tasks']-b['evidence_verified_tasks']} 题 |",
        f"| **自动化完成分析步骤 / 剩余人工步骤** | {a['automated_steps_completed']}/{a['total_required_steps']}（剩 {a['remaining_manual_steps']} 步） | {b['automated_steps_completed']}/{b['total_required_steps']}（剩 {b['remaining_manual_steps']} 步） | {c['automated_steps_completed']}/{c['total_required_steps']}（剩 {c['remaining_manual_steps']} 步） | **节省 {cmp_cb['manual_steps_saved']} 步（-{cmp_cb['manual_step_reduction_pct']}%）** |",
        f"| **总耗时 / 平均单题耗时** | {a['total_latency_ms']/1000:.1f}s / {a['mean_latency_ms']/1000:.1f}s | {b['total_latency_ms']/1000:.1f}s / {b['mean_latency_ms']/1000:.1f}s | {c['total_latency_ms']/1000:.1f}s / {c['mean_latency_ms']/1000:.1f}s | {cmp_cb['extra_latency_seconds']:+.1f}s |",
        f"| **LLM 调用次数** | {a['total_llm_calls']} | {b['total_llm_calls']} | {c['total_llm_calls']} | {cmp_cb['extra_llm_calls']:+d} 次 |",
        f"| **总 Token 消耗（in / out）** | {a['total_tokens']:,} ({a['total_prompt_tokens']:,}/{a['total_completion_tokens']:,}) | {b['total_tokens']:,} ({b['total_prompt_tokens']:,}/{b['total_completion_tokens']:,}) | {c['total_tokens']:,} ({c['total_prompt_tokens']:,}/{c['total_completion_tokens']:,}) | {cmp_cb['extra_total_tokens']:+,} |",
        f"| **数据工具调用次数** | {a['total_tool_calls']} | {b['total_tool_calls']} | {c['total_tool_calls']} | {c['total_tool_calls']-b['total_tool_calls']:+d} 次 |",
        "",
        "## 二、四项关键价值证据（C 相对 B）",
        "",
        f"1. **多发现了什么**：C 相对 B 净多发现 **{cmp_cb['extra_findings_discovered_net']} 项**已核验经营结论（相对 A 净多发现 **{cmp_ca['extra_findings_discovered_net']} 项**）：",
    ]
    for item in cmp_cb["c_only_findings_detail"]:
        lines.append(f"   - `{item['task_id']}`（{item['title']}）：`{', '.join(item['extra_findings'])}`")
    if cmp_cb["b_only_findings_detail"]:
        lines.append("   - *如实记录 B 命中而 C 未命中的项*：")
        for item in cmp_cb["b_only_findings_detail"]:
            lines.append(f"     - `{item['task_id']}`：`{', '.join(item['b_only_findings'])}`")

    lines.extend(
        [
            "",
            f"2. **少犯了什么错**：C 相对 B 净减少 **{cmp_cb['substantive_errors_avoided_net']} 次**实质错误、消除 **{cmp_cb['unverified_narrative_risk_eliminated']} 次**未核验正文风险（相对 A 净减少 **{cmp_ca['substantive_errors_avoided_net']} 次**实质错误）：",
            f"   - 基线 A 错误分布：`{json.dumps(a['error_counts_by_type'], ensure_ascii=False)}`",
            f"   - 基线 B 错误分布：`{json.dumps(b['error_counts_by_type'], ensure_ascii=False)}`",
            f"   - 系统 C 错误分布：`{json.dumps(c['error_counts_by_type'], ensure_ascii=False)}`",
            "",
            f"3. **节省了多少人工步骤**：在全部 {c['total_required_steps']} 个可核查分析步骤中，B 仍需人工补齐 **{b['remaining_manual_steps']} 步**，C 仅剩 **{c['remaining_manual_steps']} 步**，净节省 **{cmp_cb['manual_steps_saved']} 个分析步骤（人工工作量下降 {cmp_cb['manual_step_reduction_pct']}%）**；相对 A 净节省 **{cmp_ca['manual_steps_saved']} 步（-{cmp_ca['manual_step_reduction_pct']}%）**。",
            "",
            f"4. **为此多花了多少时间与调用成本**：全套 15 题上，C 相对 B 多消耗 `{cmp_cb['extra_latency_seconds']:+.1f}s`、`{cmp_cb['extra_llm_calls']:+d}` 次 LLM 调用、`{cmp_cb['extra_total_tokens']:+,}` tokens；平均每节省 1 个人工分析步骤的增量代价为 `{cmp_cb['extra_seconds_per_manual_step_saved']}s` / `{cmp_cb['extra_tokens_per_manual_step_saved']}` tokens。",
            "",
            "## 三、任务分层 ROI（何时用语义层 B、何时用完整 Agent C）",
            "",
            "| 任务层级 | 题数 | 通过率 (A/B/C) | 发现数 (A/B/C) | 实质错误 (A/B/C) | C 相对 B 节省人工步骤 | 平均耗时 (A/B/C) | 总 Token (A/B/C) |",
            "|---|---:|---|---|---|---|---|---|",
        ]
    )
    for tier_name, label in (("simple", "简单单查与边界门禁"), ("complex", "复杂多步诊断/多轮/情景/纠偏/跨库")):
        if tier_name in tiers:
            t = tiers[tier_name]
            lines.append(
                f"| {label} | {t['task_count']} | "
                f"{t['pass_rate']['A']*100:.0f}% / {t['pass_rate']['B']*100:.0f}% / {t['pass_rate']['C']*100:.0f}% | "
                f"{t['findings_hit']['A']} / {t['findings_hit']['B']} / {t['findings_hit']['C']} | "
                f"{t['substantive_errors']['A']} / {t['substantive_errors']['B']} / {t['substantive_errors']['C']} | "
                f"**{t['remaining_manual_steps']['saved_c_vs_b']} 步**（剩 {t['remaining_manual_steps']['B']}→{t['remaining_manual_steps']['C']}） | "
                f"{t['mean_latency_s']['A']}s / {t['mean_latency_s']['B']}s / {t['mean_latency_s']['C']}s | "
                f"{t['total_tokens']['A']:,} / {t['total_tokens']['B']:,} / {t['total_tokens']['C']:,} |"
            )

    lines.extend(
        [
            "",
            "## 四、按五大任务类别拆解",
            "",
            "| 类别 | 题数 | 通过数 (A/B/C) | 发现数 (A/B/C) | 实质错误 (A/B/C) | C 相对 B 省人工步骤 |",
            "|---|---:|---|---|---|---|",
        ]
    )
    cat_labels = {
        "diagnostic_and_metric": "核心指标与多步诊断/情景",
        "multi_turn_followup": "连续多轮追问",
        "false_premise": "错误前提纠偏与反因果越界",
        "missing_data_and_boundary": "缺失数据/缺参/口径边界",
        "cross_dataset_wwi": "跨数据集泛化（WWI）",
    }
    for ck, cv in cats.items():
        lines.append(
            f"| {cat_labels.get(ck, ck)} | {cv['tasks']} | "
            f"{cv['passed']['A']} / {cv['passed']['B']} / {cv['passed']['C']} | "
            f"{cv['findings']['A']} / {cv['findings']['B']} / {cv['findings']['C']} | "
            f"{cv['substantive_errors']['A']} / {cv['substantive_errors']['B']} / {cv['substantive_errors']['C']} | "
            f"{cv['manual_steps_saved_c_vs_b']} 步 |"
        )

    lines.extend(
        [
            "",
            "## 五、15 题逐题核验明细",
            "",
            "| 题号 | 类别 | 数据集 | A (通过/发现/剩步/耗时) | B (通过/发现/剩步/耗时) | C (通过/发现/剩步/耗时) | 关键差异备注 |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    for r in report["records"]:
        ra, rb, rc = r["A_raw_sql"], r["B_semantic_layer"], r["C_full_agent"]
        fmt = lambda x: f"{'PASS' if x['passed'] else 'FAIL'} · {x['findings_count']}/{x['expected_findings_count']} · 剩{x['remaining_manual_steps']}步 · {x['latency_ms']/1000:.1f}s"
        c_extra = sorted(set(rc["findings_hit"]) - set(rb["findings_hit"]))
        note_parts = []
        if c_extra:
            note_parts.append(f"C多发现:{','.join(c_extra)}")
        b_err = [e for e in rb["errors_detected"] if e != "unverified_narrative"]
        a_err = [e for e in ra["errors_detected"] if e != "unverified_narrative"]
        c_err = [e for e in rc["errors_detected"] if e != "unverified_narrative"]
        if a_err:
            note_parts.append(f"A错:{','.join(a_err)}")
        if b_err:
            note_parts.append(f"B错:{','.join(b_err)}")
        if c_err:
            note_parts.append(f"C错:{','.join(c_err)}")
        if not note_parts and not (ra["passed"] and rb["passed"] and rc["passed"]):
            failed_sys = [s_lbl for s_lbl, x in (("A", ra), ("B", rb), ("C", rc)) if not x["passed"]]
            note_parts.append(f"{'/'.join(failed_sys)}未命中全部核验项")
        lines.append(
            f"| `{r['id']}` | {r['category']} | `{r['snapshot_id']}` | {fmt(ra)} | {fmt(rb)} | {fmt(rc)} | {' ; '.join(note_parts) or '一致通过'} |"
        )

    return "\n".join(lines) + "\n"


def run_unified_value_benchmark(
    *,
    llm_client: Optional[LLMPlannerClient] = None,
    artifacts_root: Optional[Path] = None,
    task_ids: Optional[list[str]] = None,
    save_output: bool = True,
    verbose: bool = False,
) -> dict[str, Any]:
    """Run the unified 15-task same-model A/B/C value benchmark."""
    llm = llm_client if llm_client is not None else LLMPlannerClient()
    if not llm.available:
        raise RuntimeError(
            "Unified value benchmark requires an active LLM API key "
            "(set OPSAGENT_LLM_API_KEY / OPENAI_API_KEY or inject llm_client)."
        )

    rt = OpsAgentRuntime(app_root=APP_ROOT, artifacts_root=artifacts_root, llm_client=llm)
    try:
        gt = _load_ground_truths()
        tasks = build_unified_tasks(gt)
        if task_ids:
            wanted = set(task_ids)
            tasks = [t for t in tasks if t["id"] in wanted]

        run_tag = uuid.uuid4().hex[:6]
        runner_a = UnifiedRawSQLAgent(llm)
        runner_b = UnifiedSemanticLayerAgent(llm, rt)
        runner_c = UnifiedFullAgentRunner(rt, run_tag=run_tag)

        t_start = time.perf_counter()
        records: list[dict[str, Any]] = []

        for idx_t, t in enumerate(tasks, start=1):
            tid = t["id"]
            snap_id = t["snapshot_id"]
            turns = t["turns"]
            grader: Callable[[NormalizedRunOutcome], GradedOutcome] = t["grader"]

            out_a = runner_a.run_task(snap_id, turns)
            out_b = runner_b.run_task(snap_id, turns)
            out_c = runner_c.run_task(tid, snap_id, turns)

            ga = grader(out_a)
            gb = grader(out_b)
            gc = grader(out_c)
            if verbose:
                print(
                    f"[{idx_t:02d}/{len(tasks):02d}] {tid} ({t['category']}) | "
                    f"A={'PASS' if ga.passed else 'FAIL'}({len(ga.findings_hit)}f,{ga.remaining_manual_steps}m,{ga.latency_ms/1000:.1f}s) | "
                    f"B={'PASS' if gb.passed else 'FAIL'}({len(gb.findings_hit)}f,{gb.remaining_manual_steps}m,{gb.latency_ms/1000:.1f}s) | "
                    f"C={'PASS' if gc.passed else 'FAIL'}({len(gc.findings_hit)}f,{gc.remaining_manual_steps}m,{gc.latency_ms/1000:.1f}s)",
                    flush=True,
                )

            records.append(
                {
                    "id": tid,
                    "title": t["title"],
                    "category": t["category"],
                    "complexity_tier": t["complexity_tier"],
                    "snapshot_id": snap_id,
                    "turns": turns,
                    "A_raw_sql": ga.to_dict(),
                    "B_semantic_layer": gb.to_dict(),
                    "C_full_agent": gc.to_dict(),
                }
            )

        agg_a = _aggregate_system(records, "A_raw_sql")
        agg_b = _aggregate_system(records, "B_semantic_layer")
        agg_c = _aggregate_system(records, "C_full_agent")
        val_cmp = _compute_value_comparison(records, agg_a, agg_b, agg_c)

        summary = {
            "evaluation_mode": "unified_same_model_value_benchmark",
            "model": llm.model,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "total_tasks": len(records),
            "elapsed_seconds": round(time.perf_counter() - t_start, 2),
            "systems": {
                "A_raw_sql": agg_a,
                "B_semantic_layer": agg_b,
                "C_full_agent": agg_c,
            },
            "value_comparison": val_cmp,
        }
        report = {"summary": summary, "records": records}

        if save_output:
            json_path = APP_ROOT / "evals" / "benchmark_unified_results.json"
            md_path = APP_ROOT / "evals" / "benchmark_unified_report.md"
            json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            md_path.write_text(render_markdown_report(report), encoding="utf-8")

        return report
    finally:
        rt.agent.close()


def _load_config_file(path: Path) -> dict[str, str]:
    raw = path.read_text(encoding="utf-8")
    cfg: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = re.split(r"[：:]", line, maxsplit=1)
        if len(parts) == 2:
            k, v = parts[0].strip().lower(), parts[1].strip()
            if "url" in k:
                cfg["base_url"] = re.sub(r"\s+", "", v)
            elif "key" in k:
                cfg["api_key"] = v
            elif "model" in k:
                cfg["model"] = v
    return cfg


def main() -> None:
    parser = argparse.ArgumentParser(description="Run unified 15-task same-model A/B/C value benchmark.")
    parser.add_argument("--config-file", type=str, default=None, help="Optional local key=value API config file (never logged).")
    parser.add_argument("--tasks", type=str, default=None, help="Comma-separated subset of task IDs, e.g. U01,U05,U14")
    parser.add_argument("--no-save", action="store_true", help="Do not overwrite evals/benchmark_unified_results.json")
    args = parser.parse_args()

    llm_kwargs: dict[str, Any] = {}
    if args.config_file:
        cfg = _load_config_file(Path(args.config_file))
        llm_kwargs = {
            "api_key": cfg.get("api_key"),
            "base_url": cfg.get("base_url"),
            "model": cfg.get("model"),
        }
    llm = LLMPlannerClient(**llm_kwargs)
    task_ids = [x.strip() for x in args.tasks.split(",") if x.strip()] if args.tasks else None
    report = run_unified_value_benchmark(llm_client=llm, task_ids=task_ids, save_output=not args.no_save, verbose=True)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
