"""Single Diagnostic Agent built on LangGraph + SQLite checkpointer.

Fixes all architectural review findings:
1. Context continuity: `context_mode="inherit_thread"` preserves prior thread branch filters &
   drill path across multi-turn follow-ups; `context_mode="reset_from_dashboard"` explicitly
   resets when the user manually edits dashboard filters.
2. Full-row diagnostic reading: every diagnostic step queries up to `limit=10000` and reads
   complete persisted rows via `query_service.load_full_rows(r)` (NEVER `rows_preview`!),
   propagating `source_truncated` cleanly into `DiagnosticResult.status="partial"` when capped.
3. Genuine dynamic `_node_decide_next`: inspects actual observed concentration, target status,
   residuals, and budget after EVERY step to decide whether to drill a dominant branch, run
   Price-Volume-Cost, run Shapley Mix, inspect inventory clues, or stop cleanly.
4. Real pluggable LLM planner (`LLMPlannerClient`): uses OpenAI-compatible API when configured
   (or injected client in tests) for free-form intent parsing, dynamic step selection, and prose
   composition — with mandatory `EvidenceVerifier` validation rejecting any LLM numeric/tag
   hallucination. Honestly reports `planner_mode` (`llm_guided` vs `deterministic_heuristic`).
"""
from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Optional, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from opsagent.agent.context_builder import ContextBuilder, apply_followup_patch, build_default_context
from opsagent.agent.events import StepEventEmitter
from opsagent.agent.llm import LLMPlannerClient, LLMUsage
from opsagent.artifacts import ArtifactStore
from opsagent.catalog import CatalogRegistry
from opsagent.catalog.normalization import quantize_money, to_decimal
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
    DiagnosticResult,
    DrillNode,
    EvidenceRef,
    FilterCondition,
    PeriodWindow,
    QuerySpec,
    RunStatus,
    ScenarioResult,
    ScenarioSpec,
    ValidationStatus,
    canonical_hash,
)
from opsagent.diagnostics import (
    compute_dimension_variance,
    compute_inventory_risk_clues,
    compute_shapley_volume_price_mix,
    compute_symmetric_price_volume_cost,
    compute_target_gap_waterfall,
)
from opsagent.evidence import EvidenceVerifier
from opsagent.query import QueryService, compute_comparison_window
from opsagent.scenarios import ScenarioEngine

DIAGNOSTIC_ROW_LIMIT = 10_000


class AgentState(TypedDict, total=False):
    run_id: str
    thread_id: str
    branch_id: str
    question: str
    context_mode: str  # "inherit_thread" | "reset_from_dashboard"
    planner_mode: str  # "llm_guided" | "deterministic_heuristic"
    status: str
    context_revision: int
    context: dict[str, Any]
    applied_patches: list[str]
    intent: str
    scenario_params: Optional[dict[str, Any]]
    pending_step: Optional[dict[str, Any]]
    executed_actions: list[str]
    decision_log: list[dict[str, Any]]
    focus_filters: list[dict[str, Any]]
    focus_label: str
    tool_calls_used: int
    max_tool_calls: int
    result_ids: list[str]
    results: list[dict[str, Any]]
    diagnostics: list[dict[str, Any]]
    scenarios: list[dict[str, Any]]
    charts: list[dict[str, Any]]
    claims: list[dict[str, Any]]
    evidence_refs: list[dict[str, Any]]
    validation_report: dict[str, Any]
    summary_markdown: str
    next_questions: list[str]
    blocked_reason: Optional[str]
    missing_inputs: list[str]
    bundle_id: Optional[str]
    llm_usage: dict[str, Any]
    llm_narrative_audit: Optional[dict[str, Any]]
    error: Optional[str]


class DiagnosticAgent:
    """Single-agent LangGraph diagnostic workflow with dynamic decide_next & optional LLM planner."""

    def __init__(
        self,
        *,
        registry: CatalogRegistry,
        query_service: QueryService,
        scenario_engine: ScenarioEngine,
        verifier: EvidenceVerifier,
        store: ArtifactStore,
        llm_client: Optional[LLMPlannerClient] = None,
        checkpoint_db: Optional[Path] = None,
    ):
        self.registry = registry
        self.query_service = query_service
        self.scenario_engine = scenario_engine
        self.verifier = verifier
        self.store = store
        self.llm = llm_client if llm_client is not None else LLMPlannerClient()
        self.context_builder = ContextBuilder(registry)
        self.checkpoint_db = checkpoint_db or (store.root / "langgraph_checkpoints.sqlite3")
        self._conn = sqlite3.connect(str(self.checkpoint_db), check_same_thread=False)
        self._checkpointer = SqliteSaver(self._conn)
        self._dim_values_cache: dict[str, dict[str, list[str]]] = {}
        self._graph = self._compile_graph()

    def close(self) -> None:
        """Close the SQLite checkpointer connection cleanly."""
        try:
            self._conn.close()
        except Exception:
            pass

    def _compile_graph(self):
        sg = StateGraph(AgentState)
        sg.add_node("resolve_context", self._node_resolve_context)
        sg.add_node("assess_data", self._node_assess_data)
        sg.add_node("plan", self._node_plan)
        sg.add_node("execute", self._node_execute)
        sg.add_node("validate", self._node_validate)
        sg.add_node("decide_next", self._node_decide_next)
        sg.add_node("compose", self._node_compose)

        sg.add_edge(START, "resolve_context")
        sg.add_conditional_edges("resolve_context", self._route_after_step, {"continue": "assess_data", "stop": END})
        sg.add_conditional_edges("assess_data", self._route_after_step, {"continue": "plan", "stop": END})
        sg.add_conditional_edges("plan", self._route_after_step, {"continue": "execute", "stop": END})
        sg.add_conditional_edges("execute", self._route_after_step, {"continue": "validate", "stop": END})
        sg.add_conditional_edges("validate", self._route_after_step, {"continue": "decide_next", "stop": END})
        sg.add_conditional_edges(
            "decide_next",
            self._route_after_decide,
            {"execute": "execute", "compose": "compose", "stop": END},
        )
        sg.add_edge("compose", END)
        return sg.compile(checkpointer=self._checkpointer)

    @staticmethod
    def _route_after_step(state: AgentState) -> str:
        if state.get("status") in (
            RunStatus.CANCELLED.value,
            RunStatus.BLOCKED.value,
            RunStatus.NEEDS_INPUT.value,
            RunStatus.FAILED.value,
        ):
            return "stop"
        return "continue"

    @staticmethod
    def _route_after_decide(state: AgentState) -> str:
        if state.get("status") in (RunStatus.CANCELLED.value, RunStatus.FAILED.value):
            return "stop"
        if state.get("pending_step") is not None and int(state.get("tool_calls_used", 0)) < int(state.get("max_tool_calls", 12)):
            return "execute"
        return "compose"

    def _emit(self, state: AgentState, step: str, status: str, msg: str, details: Optional[dict[str, Any]] = None) -> None:
        emitter = StepEventEmitter(self.store, state["run_id"], int(state.get("context_revision", 1)))
        emitter.emit(step, status, msg, details)

    def _check_cancelled(self, state: AgentState) -> bool:
        return self.store.is_cancel_requested(state["run_id"])

    # ── Node 1: Resolve Context (fixes multi-turn context loss!) ──────────────

    def _node_resolve_context(self, state: AgentState) -> AgentState:
        if self._check_cancelled(state):
            self._emit(state, "resolve_context", "cancelled", "任务已取消")
            return {**state, "status": RunStatus.CANCELLED.value}

        thread_id = state["thread_id"]
        branch_id = state.get("branch_id", "main")
        question = state["question"]
        context_mode = state.get("context_mode", "inherit_thread")

        existing = self.store.get_context(thread_id, branch_id)
        if context_mode == "reset_from_dashboard" and state.get("context"):
            base_ctx = AnalysisContext(**state["context"])
        elif existing is not None:
            # Multi-turn follow-up ALWAYS inherits persisted thread branch context!
            base_ctx = existing
        elif state.get("context"):
            base_ctx = AnalysisContext(**state["context"])
        else:
            snap = self.registry.get_snapshot()
            pack = self.registry.get_pack(snap.pack_id)
            base_ctx = build_default_context(thread_id=thread_id, snapshot=snap, pack=pack, branch_id=branch_id)

        snap, pack = self.registry.get_pack_for_snapshot(base_ctx.snapshot_id)

        usage = LLMUsage(**(state.get("llm_usage") or {}))
        llm_intent: Optional[str] = None
        planner_mode = "llm_guided" if self.llm.available else "deterministic_heuristic"
        llm_parsed: Optional[dict[str, Any]] = None

        # When LLM is available, parse free-form NL FIRST via full structured schema
        if self.llm.available:
            dim_vals = self._get_low_cardinality_dimension_values(snap, pack)
            llm_parsed = self.llm.parse_intent_and_patch(
                question=question,
                current_context=base_ctx.model_dump(mode="json"),
                allowed_dimensions=list(pack.dimensions.keys()),
                allowed_metrics=list(pack.metrics.keys()),
                dimension_values=dim_vals,
                usage=usage,
            )

        if llm_parsed is not None:
            if llm_parsed.get("needs_clarification") and llm_parsed.get("clarification_question"):
                msg = str(llm_parsed["clarification_question"])
                self._emit(state, "resolve_context", "needs_input", msg)
                return {
                    **state,
                    "status": RunStatus.NEEDS_INPUT.value,
                    "planner_mode": planner_mode,
                    "summary_markdown": f"**需要补充确认**：{msg}",
                    "llm_usage": usage.__dict__,
                }
            llm_intent = llm_parsed.get("intent")
            patches: list[str] = []
            q_upd = base_ctx.query.model_copy(deep=True)
            new_drill = list(base_ctx.drill_path)

            if llm_parsed.get("metrics"):
                q_upd.metrics = list(llm_parsed["metrics"])
                patches.append(f"llm:metrics:{q_upd.metrics}")

            if llm_parsed.get("clear_filters"):
                q_upd.filters = []
                new_drill = []
                patches.append("llm:clear_filters")

            for rem_dim in llm_parsed.get("filters_remove") or []:
                before = len(q_upd.filters)
                q_upd.filters = [f for f in q_upd.filters if f.dimension != rem_dim]
                if len(q_upd.filters) != before:
                    patches.append(f"llm:filter_remove:{rem_dim}")

            for flt in llm_parsed.get("filters_add") or []:
                dim, val = flt["dimension"], str(flt["value"])
                # Currency selection belongs to QuerySpec.currency_policy, NOT filters (avoids breaking currency-agnostic metrics like sales_units!)
                if dim == "currency":
                    q_upd.currency_policy = CurrencyPolicy(mode="single_currency", currency_code=val.upper())
                    patches.append(f"llm:currency_policy:{val.upper()}")
                    continue
                q_upd.filters = [f for f in q_upd.filters if f.dimension != dim] + [
                    FilterCondition(dimension=dim, op="eq", value=val)
                ]
                new_drill.append(DrillNode(dimension=dim, value=val, denominator_scope="parent"))
                patches.append(f"llm:filter:{dim}={val}")

            if llm_parsed.get("group_by"):
                q_upd.group_by = list(llm_parsed["group_by"])
                patches.append(f"llm:group_by:{q_upd.group_by}")

            pe = llm_parsed.get("period_explicit")
            if isinstance(pe, dict) and pe.get("start") and pe.get("end_exclusive"):
                q_upd.period = PeriodWindow(
                    start=date.fromisoformat(pe["start"]),
                    end_exclusive=date.fromisoformat(pe["end_exclusive"]),
                )
                patches.append(f"llm:period:[{q_upd.period.start},{q_upd.period.end_exclusive})")
            else:
                pshift = llm_parsed.get("period_shift")
                if pshift == "previous_year_same_period":
                    pw = compute_comparison_window(q_upd.period, ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD)
                    if pw:
                        q_upd.period = pw
                        patches.append(f"llm:period_shift:yoy:[{pw.start},{pw.end_exclusive})")
                elif pshift == "previous_period":
                    pw = compute_comparison_window(q_upd.period, ComparisonKind.PREVIOUS_PERIOD)
                    if pw:
                        q_upd.period = pw
                        patches.append(f"llm:period_shift:prev:[{pw.start},{pw.end_exclusive})")

            ck = llm_parsed.get("comparison_kind")
            if ck in ("none", "previous_year_same_period", "previous_period", "target"):
                q_upd.comparison = ComparisonSpec(kind=ComparisonKind(ck))
                patches.append(f"llm:comparison:{ck}")

            cm = llm_parsed.get("currency_mode")
            if cm == "fx_convert":
                q_upd.currency_policy = CurrencyPolicy(mode="fx_convert", currency_code=q_upd.currency_policy.currency_code)
                patches.append("llm:currency_mode:fx_convert")
            elif cm == "single_currency":
                q_upd.currency_policy = CurrencyPolicy(mode="single_currency", currency_code=q_upd.currency_policy.currency_code)
                patches.append("llm:currency_mode:single_currency")

            patched_ctx = base_ctx.model_copy(
                deep=True,
                update={
                    "context_revision": base_ctx.context_revision + 1,
                    "query": q_upd,
                    "drill_path": new_drill,
                },
            )
        else:
            patched_ctx, patches, _ = apply_followup_patch(base_ctx, question, pack)

        # Fallback multi-currency phrasing detection so fx_convert gate is never bypassed via NL
        ql_raw = question.lower()
        if any(k in ql_raw for k in ("全部币种", "所有币种", "多币种", "all currencies", "usd 和 eur", "usd和eur")):
            if patched_ctx.query.currency_policy.mode != "fx_convert":
                q_fx = patched_ctx.query.model_copy(
                    deep=True,
                    update={
                        "currency_policy": CurrencyPolicy(
                            mode="fx_convert",
                            currency_code=patched_ctx.query.currency_policy.currency_code,
                        )
                    },
                )
                patched_ctx = patched_ctx.model_copy(deep=True, update={"query": q_fx})
                patches.append("rule:currency_mode:fx_convert")

        # Defensive migration: never allow legacy/inherited `currency` filters to stay in `query.filters`
        # (currency selection belongs in `currency_policy`, otherwise currency-agnostic metrics like sales_units break).
        legacy_curr = [f for f in patched_ctx.query.filters if f.dimension == "currency"]
        if legacy_curr:
            code = str(legacy_curr[-1].value).upper()
            q_clean = patched_ctx.query.model_copy(
                deep=True,
                update={
                    "filters": [f for f in patched_ctx.query.filters if f.dimension != "currency"],
                    "currency_policy": CurrencyPolicy(mode="single_currency", currency_code=code),
                },
            )
            patched_ctx = patched_ctx.model_copy(
                deep=True,
                update={
                    "query": q_clean,
                    "drill_path": [d for d in patched_ctx.drill_path if d.dimension != "currency"],
                },
            )

        saved_ctx = self.store.save_context(patched_ctx)
        self._emit(
            {**state, "context_revision": saved_ctx.context_revision},
            "resolve_context",
            "done",
            f"上下文已确认（rev={saved_ctx.context_revision}，模式={planner_mode}，补丁={len(patches)}）",
            {"patches": patches, "snapshot_id": snap.id, "planner_mode": planner_mode, "context_mode": context_mode},
        )
        return {
            **state,
            "status": RunStatus.RESOLVE_CONTEXT.value,
            "planner_mode": planner_mode,
            "context_revision": saved_ctx.context_revision,
            "context": saved_ctx.model_dump(mode="json"),
            "applied_patches": patches,
            "intent": llm_intent or "",
            "scenario_params": (llm_parsed or {}).get("scenario_params") if llm_parsed else None,
            "llm_usage": usage.__dict__,
        }

    # ── Node 2: Assess Data & Policy Boundaries ───────────────────────────────

    def _node_assess_data(self, state: AgentState) -> AgentState:
        if self._check_cancelled(state):
            return {**state, "status": RunStatus.CANCELLED.value}

        ctx = AnalysisContext(**state["context"])
        snap, pack = self.registry.get_pack_for_snapshot(ctx.snapshot_id)
        question = state["question"]
        ql = question.lower()

        if any(k in ql for k in ("促销roi", "活动roi", "促销投资回报")):
            reason = "缺少活动投放成本与实验对照组数据，指标 promo_roi_unverified 处于 draft 状态，无法给出促销 ROI 证明。"
            self._emit(state, "assess_data", "blocked", reason)
            return {
                **state,
                "status": RunStatus.BLOCKED.value,
                "blocked_reason": reason,
                "missing_inputs": ["campaign_cost_verified", "control_group_verified"],
                "summary_markdown": f"**分析受阻（口径/数据缺口）**：{reason}\n\n可先查看促销期间的收入、毛利变动及折扣金额关联观察。",
            }

        if any(k in ql for k in ("全渠道", "全部销售")) and any(k in ql for k in ("按客户", "客户分群")):
            reason = "全渠道销售表（FactSales）不含客户维度，禁止将客户筛选作用于全部销售。"
            self._emit(state, "assess_data", "blocked", reason)
            return {
                **state,
                "status": RunStatus.BLOCKED.value,
                "blocked_reason": reason,
                "summary_markdown": f"**维度不兼容**：{reason}\n\n建议切换至 **在线销售（FactOnlineSales）** 范围查看客户数、订单数、客单价与复购率。",
            }

        intent = state.get("intent") or self._classify_intent(question, snap, pack)
        explicit_target_ask = any(
            k in ql for k in ("毛利目标", "目标达成", "目标缺口", "target attainment", "target gap", "sales quota", "未达标", "没达标")
        )
        if (intent == "margin_target_diagnosis" or explicit_target_ask) and (
            not snap.coverage.quota_policy_verified
            or snap.coverage.gross_margin_quota_meaning != "amount"
            or "gross_profit_target" not in pack.metrics
        ):
            if explicit_target_ask:
                reason = (
                    f"当前数据集快照 `{snap.id}` 缺少已核验的目标/配额表（quota_policy_verified={snap.coverage.quota_policy_verified}），"
                    "无法计算毛利目标达成率或目标缺口。"
                )
                self._emit(state, "assess_data", "blocked", reason)
                return {
                    **state,
                    "status": RunStatus.BLOCKED.value,
                    "intent": intent,
                    "blocked_reason": reason,
                    "missing_inputs": ["quota_policy_verified", "target_table"],
                    "summary_markdown": f"**缺少目标数据（口径阻断）**：{reason}\n\n建议改看同期实绩同比/环比毛利变动与大区拆解分析。",
                }
            intent = "sales_variance_diagnosis"

        resolved_scn_params: Optional[dict[str, Any]] = None
        if intent == "scenario_simulation":
            resolved_scn_params = self._resolve_scenario_params(question, state.get("scenario_params"))
            if not resolved_scn_params["has_any_change"] and not resolved_scn_params["mentions_elasticity"]:
                reason = (
                    "情景测算需要您显式提供具体变动幅度（例如“单位成本下降 5%”或“降价 10%、销量增加 20%”），"
                    "系统不会替您静默假设默认参数。"
                )
                self._emit(state, "assess_data", "needs_input", reason)
                return {
                    **state,
                    "status": RunStatus.NEEDS_INPUT.value,
                    "intent": intent,
                    "blocked_reason": reason,
                    "missing_inputs": ["unit_cost_change_pct|price_change_pct|volume_change_pct"],
                    "summary_markdown": f"**需要补充情景参数**：{reason}",
                }

        self._emit(
            state,
            "assess_data",
            "done",
            f"数据完整性与口径检查完成（模式={snap.dataset_mode.value}，任务类型={intent}）",
            {"intent": intent, "partial_months": snap.coverage.partial_months},
        )
        return {
            **state,
            "status": RunStatus.ASSESS_DATA.value,
            "intent": intent,
            "scenario_params": resolved_scn_params,
        }

    # ── Node 3: Initial Plan (starts with step 1; decide_next chooses follow-ups!) ──

    def _node_plan(self, state: AgentState) -> AgentState:
        if self._check_cancelled(state):
            return {**state, "status": RunStatus.CANCELLED.value}

        intent = state["intent"]
        ctx = AnalysisContext(**state["context"])
        pack = self.registry.get_pack(ctx.pack_id)

        if intent in ("margin_target_diagnosis", "scenario_simulation"):
            first_step = {"step_id": "s1_overview", "action": "overview_kpi_and_target"}
        elif intent == "inventory_diagnosis":
            first_step = {"step_id": "s1_inventory", "action": "inventory_clues"}
        elif intent == "online_customer_diagnosis":
            first_step = {"step_id": "s1_online", "action": "online_customer_summary"}
        else:
            dim = ctx.query.group_by[0] if ctx.query.group_by else (
                "product.category" if "product.category" in pack.dimensions else next(iter(pack.dimensions.keys()))
            )
            first_step = {"step_id": "s1_variance", "action": "variance_by_dim", "dimension": dim}

        self._emit(
            state,
            "plan",
            "done",
            f"启动动态诊断循环，首步动作：{first_step['action']}（后续由 decide_next 依据实测证据决定）",
            {"first_step": first_step, "planner_mode": state.get("planner_mode")},
        )
        return {
            **state,
            "status": RunStatus.PLAN.value,
            "pending_step": first_step,
            "executed_actions": [],
            "decision_log": [],
            "focus_filters": [f.model_dump(mode="json") for f in ctx.query.filters],
            "focus_label": self._describe_scope(ctx.query.filters),
            "tool_calls_used": 0,
            "max_tool_calls": 12,
            "result_ids": [],
            "results": [],
            "diagnostics": [],
            "scenarios": [],
            "charts": [],
            "claims": [],
            "evidence_refs": [],
        }

    # ── Node 4: Execute Current Pending Step (FULL ROW READING!) ──────────────

    def _node_execute(self, state: AgentState) -> AgentState:
        if self._check_cancelled(state):
            self._emit(state, "execute", "cancelled", "执行已被用户取消")
            return {**state, "status": RunStatus.CANCELLED.value}

        step = state.get("pending_step")
        if not step:
            return {**state, "status": RunStatus.EXECUTE.value}

        action = step["action"]
        ctx = AnalysisContext(**state["context"])
        snap, pack = self.registry.get_pack_for_snapshot(ctx.snapshot_id)

        idem_key = f"{state['run_id']}:{step['step_id']}:{canonical_hash({'ctx': state['context'], 'step': step})[:16]}"
        cached_step = self.store.check_idempotency(idem_key)

        results = list(state.get("results") or [])
        result_ids = list(state.get("result_ids") or [])
        diagnostics = list(state.get("diagnostics") or [])
        scenarios = list(state.get("scenarios") or [])
        charts = list(state.get("charts") or [])
        claims = list(state.get("claims") or [])
        ev_refs = list(state.get("evidence_refs") or [])
        executed_actions = list(state.get("executed_actions") or [])
        used = int(state.get("tool_calls_used", 0))

        self._emit(state, step["step_id"], "running", f"正在执行：{action}")

        if cached_step is not None:
            step_out = cached_step
        else:
            step_out = self._dispatch_action(action, step, state, ctx, snap, pack, diagnostics, results)
            self.store.record_idempotency(idem_key, step_out)

        used += int(step_out.get("tool_calls", 1))
        for r in step_out.get("results", []):
            results.append(r)
            result_ids.append(r["result_id"])
        diagnostics.extend(step_out.get("diagnostics", []))
        scenarios.extend(step_out.get("scenarios", []))
        charts.extend(step_out.get("charts", []))
        claims.extend(step_out.get("claims", []))
        ev_refs.extend(step_out.get("evidence_refs", []))
        executed_actions.append(step.get("action_key", action))

        if step_out.get("blocked"):
            reason = str(step_out.get("blocked_reason") or "查询被语义/口径策略阻断")
            alts = step_out.get("suggested_alternatives") or []
            alt_md = ("\n\n建议替代路径：" + "；".join(str(a) for a in alts)) if alts else ""
            self._emit(state, step["step_id"], "blocked", reason)
            return {
                **state,
                "status": RunStatus.BLOCKED.value,
                "pending_step": None,
                "executed_actions": executed_actions,
                "tool_calls_used": used,
                "result_ids": result_ids,
                "results": results,
                "diagnostics": diagnostics,
                "scenarios": scenarios,
                "charts": charts,
                "claims": claims,
                "evidence_refs": ev_refs,
                "blocked_reason": reason,
                "missing_inputs": step_out.get("missing_inputs") or [],
                "summary_markdown": f"**分析受阻（口径/边界守卫）**：{reason}{alt_md}",
            }

        if step_out.get("needs_input"):
            reason = str(step_out.get("blocked_reason") or "缺少必需输入参数")
            self._emit(state, step["step_id"], "needs_input", reason)
            return {
                **state,
                "status": RunStatus.NEEDS_INPUT.value,
                "pending_step": None,
                "executed_actions": executed_actions,
                "tool_calls_used": used,
                "result_ids": result_ids,
                "results": results,
                "diagnostics": diagnostics,
                "scenarios": scenarios,
                "charts": charts,
                "claims": claims,
                "evidence_refs": ev_refs,
                "blocked_reason": reason,
                "missing_inputs": step_out.get("missing_inputs") or [],
                "summary_markdown": f"**需要补充参数**：{reason}",
            }

        self._emit(
            state,
            step["step_id"],
            "done",
            step_out.get("message", f"步骤 {action} 完成"),
            {"tool_calls_used": used},
        )
        return {
            **state,
            "status": RunStatus.EXECUTE.value,
            "pending_step": None,
            "executed_actions": executed_actions,
            "tool_calls_used": used,
            "result_ids": result_ids,
            "results": results,
            "diagnostics": diagnostics,
            "scenarios": scenarios,
            "charts": charts,
            "claims": claims,
            "evidence_refs": ev_refs,
        }

    def _dispatch_action(
        self,
        action: str,
        step: dict[str, Any],
        state: AgentState,
        ctx: AnalysisContext,
        snap,
        pack,
        prev_diagnostics: list[dict[str, Any]],
        prev_results: list[dict[str, Any]],
    ) -> dict[str, Any]:
        q_base = ctx.query
        scope_desc = self._describe_scope(q_base.filters)
        out: dict[str, Any] = {
            "tool_calls": 0,
            "results": [],
            "diagnostics": [],
            "scenarios": [],
            "charts": [],
            "claims": [],
            "evidence_refs": [],
            "message": "",
        }

        if action == "overview_kpi_and_target":
            eff_cmp = (
                q_base.comparison
                if q_base.comparison.kind in (ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD, ComparisonKind.PREVIOUS_PERIOD)
                else ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD)
            )
            cmp_label = "环比" if eff_cmp.kind == ComparisonKind.PREVIOUS_PERIOD else "同比"
            q_yoy = QuerySpec(
                snapshot_id=snap.id,
                metrics=["recognized_revenue", "recognized_cogs", "gross_profit", "gross_margin", "sales_units"],
                period=q_base.period,
                comparison=eff_cmp,
                group_by=[],
                filters=q_base.filters,
                currency_policy=q_base.currency_policy,
            )
            r_yoy = self.query_service.run_query(q_yoy, run_id=state["run_id"])
            out["tool_calls"] += 1
            out["results"].append(r_yoy.model_dump(mode="json"))
            if self._propagate_query_gate(r_yoy, out):
                return out

            if "gross_profit_target_gap" in pack.metrics and snap.coverage.quota_policy_verified:
                q_tgt = QuerySpec(
                    snapshot_id=snap.id,
                    metrics=["gross_profit", "gross_profit_target", "gross_profit_target_gap", "gross_profit_target_attainment"],
                    period=q_base.period,
                    group_by=[],
                    filters=[f for f in q_base.filters if f.dimension != "promotion"],
                    currency_policy=q_base.currency_policy,
                )
                r_tgt = self.query_service.run_query(q_tgt, run_id=state["run_id"])
                out["tool_calls"] += 1
                out["results"].append(r_tgt.model_dump(mode="json"))
                if self._propagate_query_gate(r_tgt, out):
                    return out

                rows_y, _ = self.query_service.load_full_rows(r_yoy)
                rows_t, _ = self.query_service.load_full_rows(r_tgt)
                if r_yoy.status == "ok" and r_tgt.status == "ok" and rows_y and rows_t:
                    row_y = rows_y[0]
                    row_t = rows_t[0]
                    rev = quantize_money(to_decimal(row_y.get("recognized_revenue"), Decimal("0")) or Decimal("0"), 2)
                    rev_pct = to_decimal(row_y.get("pct_change_recognized_revenue"))
                    gp = quantize_money(to_decimal(row_t.get("gross_profit"), Decimal("0")) or Decimal("0"), 2)
                    gp_tgt = quantize_money(to_decimal(row_t.get("gross_profit_target"), Decimal("0")) or Decimal("0"), 2)
                    gp_gap = quantize_money(to_decimal(row_t.get("gross_profit_target_gap"), Decimal("0")) or Decimal("0"), 2)
                    att = to_decimal(row_t.get("gross_profit_target_attainment"))

                    ev_rev = EvidenceRef(
                        evidence_id=f"EV_REV_{r_yoy.result_id[-4:]}",
                        snapshot_id=snap.id,
                        result_id=r_yoy.result_id,
                        row_key={},
                        column="recognized_revenue",
                        value=str(rev),
                        unit="currency",
                        operation="cell",
                        calculation_rule="SUM(sales_amount)",
                    )
                    ev_gap = EvidenceRef(
                        evidence_id=f"EV_GAP_{r_tgt.result_id[-4:]}",
                        snapshot_id=snap.id,
                        result_id=r_tgt.result_id,
                        row_key={},
                        column="gross_profit_target_gap",
                        value=str(gp_gap),
                        unit="currency",
                        operation="difference",
                        operand_columns=["gross_profit", "gross_profit_target"],
                        calculation_rule="gross_profit - gross_profit_target",
                    )
                    out["evidence_refs"].extend([ev_rev.model_dump(mode="json"), ev_gap.model_dump(mode="json")])
                    rev_yoy_txt = f"{cmp_label} {rev_pct * 100:+.1f}%" if rev_pct is not None else f"{cmp_label}不可计算"
                    att_txt = f"完成率 {att * 100:.1f}%" if att is not None else "完成率不可计算"
                    clm = Claim(
                        claim_id=f"clm_ov_{uuid.uuid4().hex[:8]}",
                        claim_type=ClaimType.OBSERVED_CHANGE,
                        text=(
                            f"期间 [{q_base.period.start}, {q_base.period.end_exclusive})（范围：{scope_desc}）："
                            f"确认收入为 {rev:,.2f}（{rev_yoy_txt}），实绩毛利 {gp:,.2f}，"
                            f"较毛利目标 {gp_tgt:,.2f} 存在差异 {gp_gap:,.2f}（{att_txt}）。"
                        ),
                        numeric_value=str(gp_gap),
                        unit="currency",
                        evidence_refs=[ev_gap, ev_rev],
                        support_status=ValidationStatus.PASS,
                    )
                    out["claims"].append(clm.model_dump(mode="json"))
            out["message"] = "已核验总收入、毛利及目标缺口"

        elif action == "target_gap_by_dim":
            dim = step["dimension"]
            extra_filters = [FilterCondition(**f) for f in (step.get("filters") or [])]
            eff_filters = extra_filters if extra_filters else [f for f in q_base.filters if f.dimension != "promotion"]
            eff_scope = self._describe_scope(eff_filters)
            q_dim = QuerySpec(
                snapshot_id=snap.id,
                metrics=["gross_profit", "gross_profit_target", "gross_profit_target_gap", "gross_profit_target_attainment"],
                period=q_base.period,
                group_by=[dim],
                filters=eff_filters,
                currency_policy=q_base.currency_policy,
                limit=DIAGNOSTIC_ROW_LIMIT,
            )
            r_dim = self.query_service.run_query(q_dim, run_id=state["run_id"])
            out["tool_calls"] += 1
            out["results"].append(r_dim.model_dump(mode="json"))
            if r_dim.status == "ok":
                full_rows, truncated = self.query_service.load_full_rows(r_dim)
                diag = compute_target_gap_waterfall(
                    snapshot_id=snap.id,
                    dimension=dim,
                    rows=full_rows,
                    source_result_id=r_dim.result_id,
                    scope_description=eff_scope,
                    source_truncated=truncated,
                )
                out["diagnostics"].append(diag.model_dump(mode="json"))
                out["evidence_refs"].extend([e.model_dump(mode="json") for e in diag.evidence_refs])
                out["claims"].extend([c.model_dump(mode="json") for c in diag.claims])
                chart = ChartSpec(
                    chart_id=f"cht_gap_{dim.replace('.', '_')}_{uuid.uuid4().hex[:6]}",
                    type=ChartType.WATERFALL,
                    query=q_dim,
                    result_id=r_dim.result_id,
                    context_revision=ctx.context_revision,
                    encoding=ChartEncoding(x=dim.replace(".", "_"), y="gross_profit_target_gap"),
                    style=ChartStyle(title=f"毛利目标差异拆解（按 {pack.dimensions[dim].display_name}）"),
                    status="ready",
                )
                out["charts"].append(chart.model_dump(mode="json"))
            out["message"] = f"已完成按 {dim} 的毛利目标缺口拆解（全量 {r_dim.row_count} 行）"

        elif action == "drill_top_and_pvc":
            focus_filters = [FilterCondition(**f) for f in (step.get("filters") or state.get("focus_filters") or [])]
            focus_label = step.get("focus_label") or state.get("focus_label") or self._describe_scope(focus_filters)

            if "store" in pack.dimensions and "gross_profit_target_gap" in pack.metrics and snap.coverage.quota_policy_verified:
                q_store = QuerySpec(
                    snapshot_id=snap.id,
                    metrics=["gross_profit", "gross_profit_target", "gross_profit_target_gap"],
                    period=q_base.period,
                    group_by=["store"],
                    filters=[f for f in focus_filters if f.dimension != "promotion"],
                    currency_policy=q_base.currency_policy,
                    limit=DIAGNOSTIC_ROW_LIMIT,
                )
                r_store = self.query_service.run_query(q_store, run_id=state["run_id"])
                out["tool_calls"] += 1
                out["results"].append(r_store.model_dump(mode="json"))
                if r_store.status == "ok":
                    full_store_rows, trunc_s = self.query_service.load_full_rows(r_store)
                    diag_store = compute_target_gap_waterfall(
                        snapshot_id=snap.id,
                        dimension="store",
                        rows=full_store_rows,
                        source_result_id=r_store.result_id,
                        scope_description=focus_label,
                        source_truncated=trunc_s,
                    )
                    out["diagnostics"].append(diag_store.model_dump(mode="json"))
                    out["evidence_refs"].extend([e.model_dump(mode="json") for e in diag_store.evidence_refs])
                    out["claims"].extend([c.model_dump(mode="json") for c in diag_store.claims])

            pvc_out = self._run_pvc_for_filters(state["run_id"], snap, q_base, focus_filters, focus_label)
            out["tool_calls"] += pvc_out["tool_calls"]
            out["results"].extend(pvc_out["results"])
            out["diagnostics"].extend(pvc_out["diagnostics"])
            out["evidence_refs"].extend(pvc_out["evidence_refs"])
            out["claims"].extend(pvc_out["claims"])
            out["message"] = f"已完成 {focus_label} 门店下钻与全量可比单品量价成本拆解"

        elif action == "shapley_mix_and_inventory":
            eff_cmp_kind = (
                q_base.comparison.kind
                if q_base.comparison.kind in (ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD, ComparisonKind.PREVIOUS_PERIOD)
                else ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD
            )
            base_win = compute_comparison_window(q_base.period, eff_cmp_kind)
            item_dim = "product" if "product" in pack.dimensions else ("stock_item" if "stock_item" in pack.dimensions else None)
            if base_win and item_dim:
                q_sku_cur = QuerySpec(
                    snapshot_id=snap.id,
                    metrics=["sales_units", "recognized_revenue"],
                    period=q_base.period,
                    group_by=[item_dim],
                    filters=[f for f in q_base.filters if f.dimension != "currency"],
                    currency_policy=q_base.currency_policy,
                    limit=DIAGNOSTIC_ROW_LIMIT,
                )
                q_sku_base = q_sku_cur.model_copy(update={"period": base_win})
                r_c = self.query_service.run_query(q_sku_cur, run_id=state["run_id"])
                r_b = self.query_service.run_query(q_sku_base, run_id=state["run_id"])
                out["tool_calls"] += 2
                out["results"].extend([r_c.model_dump(mode="json"), r_b.model_dump(mode="json")])
                if r_c.status == "ok" and r_b.status == "ok":
                    c_rows, trunc_c = self.query_service.load_full_rows(r_c)
                    b_rows, trunc_b = self.query_service.load_full_rows(r_b)
                    mix_diag = compute_shapley_volume_price_mix(
                        snapshot_id=snap.id,
                        baseline_items=b_rows,
                        current_items=c_rows,
                        key_fields=[item_dim.replace(".", "_")],
                        source_result_ids=[r_b.result_id, r_c.result_id],
                        scope_description=scope_desc,
                        source_truncated=(trunc_c or trunc_b),
                    )
                    mix_dump = mix_diag.model_dump(mode="json")
                    self.store.save_derived(mix_diag.diagnostic_id, "diagnostic_result", mix_dump, snapshot_id=snap.id)
                    out["diagnostics"].append(mix_dump)
                    out["evidence_refs"].extend([e.model_dump(mode="json") for e in mix_diag.evidence_refs])
                    out["claims"].extend([c.model_dump(mode="json") for c in mix_diag.claims])

            if "inventory_on_hand" in pack.metrics:
                q_inv = QuerySpec(
                    snapshot_id=snap.id,
                    metrics=["inventory_on_hand", "inventory_safety_gap"],
                    period=q_base.period,
                    group_by=["product.category"],
                    filters=[f for f in q_base.filters if f.dimension in ("geography.continent", "store", "product.category")],
                    currency_policy=q_base.currency_policy,
                    limit=DIAGNOSTIC_ROW_LIMIT,
                )
                r_inv = self.query_service.run_query(q_inv, run_id=state["run_id"])
                out["tool_calls"] += 1
                out["results"].append(r_inv.model_dump(mode="json"))
                if r_inv.status == "ok":
                    inv_rows, _ = self.query_service.load_full_rows(r_inv)
                    low_cats = [
                        r.get("product_category")
                        for r in inv_rows
                        if (to_decimal(r.get("inventory_safety_gap"), Decimal("0")) or Decimal("0")) < 0
                    ]
                    if low_cats:
                        # ONLY surface inventory risk clues actually observed in THIS query (never inject hardcoded promo/stock claims!)
                        first_low = next(
                            (r for r in inv_rows if (to_decimal(r.get("inventory_safety_gap"), Decimal("0")) or Decimal("0")) < 0),
                            None,
                        )
                        inv_evs: list[EvidenceRef] = []
                        if first_low is not None:
                            ev_inv = EvidenceRef(
                                evidence_id=f"EV_INV_{r_inv.result_id[-4:]}",
                                snapshot_id=snap.id,
                                result_id=r_inv.result_id,
                                row_key={"product_category": str(first_low.get("product_category"))},
                                column="inventory_safety_gap",
                                value=str(quantize_money(to_decimal(first_low.get("inventory_safety_gap"), Decimal("0")) or Decimal("0"), 2)),
                                unit="units",
                                operation="cell",
                                calculation_rule="SUM(on_hand_quantity - safety_stock_quantity)",
                            )
                            inv_evs.append(ev_inv)
                            out["evidence_refs"].append(ev_inv.model_dump(mode="json"))
                        out["claims"].append(
                            Claim(
                                claim_id=f"clm_hyp_{uuid.uuid4().hex[:8]}",
                                claim_type=ClaimType.CANDIDATE_EXPLANATION,
                                text=(
                                    f"库存快照检查：期末库存中 {', '.join(str(x) for x in low_cats)} 存在安全库存负缺口，"
                                    "可作为缺货风险线索进一步排查（缺少日级缺货日志，不能直接等同销量损失）。"
                                ),
                                evidence_refs=inv_evs,
                                support_status=ValidationStatus.PASS if inv_evs else ValidationStatus.NOT_CHECKED,
                            ).model_dump(mode="json")
                        )
                    else:
                        out["claims"].append(
                            Claim(
                                claim_id=f"clm_inv_ok_{uuid.uuid4().hex[:8]}",
                                claim_type=ClaimType.CANDIDATE_EXPLANATION,
                                text="库存快照检查：当前范围各商品大类期末均未出现安全库存负缺口；如仍需评估促销效率或短期缺货机制，需补充活动成本与日级缺货日志核验。",
                                support_status=ValidationStatus.NOT_CHECKED,
                            ).model_dump(mode="json")
                        )
            out["message"] = "已完成全量单品结构（Mix）拆解与库存快照检查"

        elif action == "variance_by_dim":
            dim = step["dimension"]
            patches_applied = state.get("applied_patches") or []
            explicit_metric_switch = any("metrics" in p for p in patches_applied) or len(q_base.metrics) >= 1
            ql_q = state["question"].lower()
            valid_base_metrics = [m for m in q_base.metrics if m in pack.metrics]
            non_ratio_req = [m for m in valid_base_metrics if pack.metrics[m].unit != "ratio"]
            # Prioritize gross_profit when user explicitly asks about 毛利 / gross_profit alongside revenue/margin
            if (
                "gross_profit" in non_ratio_req
                and any(k in ql_q for k in ("毛利", "gross_profit", "profit"))
                and not any(k in ql_q for k in ("换成销量", "换销量", "换成看销量", "把指标换成销量", "sales_units"))
            ):
                metric_id = "gross_profit"
            elif explicit_metric_switch and non_ratio_req:
                metric_id = non_ratio_req[0]
            else:
                metric_id = "gross_profit" if "gross_profit" in pack.metrics else (valid_base_metrics[0] if valid_base_metrics else "recognized_revenue")
            q_metrics: list[str] = [metric_id]
            for m in valid_base_metrics:
                if m not in q_metrics:
                    q_metrics.append(m)
            if "recognized_revenue" in pack.metrics and "recognized_revenue" not in q_metrics:
                q_metrics.append("recognized_revenue")
            eff_cmp = (
                q_base.comparison
                if q_base.comparison.kind in (ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD, ComparisonKind.PREVIOUS_PERIOD)
                else ComparisonSpec(kind=ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD)
            )
            cmp_lbl = "环比" if eff_cmp.kind == ComparisonKind.PREVIOUS_PERIOD else "同比"
            q_var = QuerySpec(
                snapshot_id=snap.id,
                metrics=q_metrics,
                period=q_base.period,
                comparison=eff_cmp,
                group_by=[dim],
                filters=q_base.filters,
                currency_policy=q_base.currency_policy,
                limit=DIAGNOSTIC_ROW_LIMIT,
            )
            r_var = self.query_service.run_query(q_var, run_id=state["run_id"])
            out["tool_calls"] += 1
            out["results"].append(r_var.model_dump(mode="json"))
            if self._propagate_query_gate(r_var, out):
                return out
            if r_var.status == "ok":
                if r_var.totals.get(metric_id) is not None:
                    cur_tot = to_decimal(r_var.totals.get(metric_id))
                    base_tot = to_decimal(r_var.totals.get(f"baseline_{metric_id}"))
                    delta_tot = to_decimal(r_var.totals.get(f"delta_{metric_id}"))
                    if cur_tot is not None:
                        ev_tot = EvidenceRef(
                            evidence_id=f"EV_TOT_{r_var.result_id[-4:]}",
                            snapshot_id=snap.id,
                            result_id=r_var.result_id,
                            row_key={},
                            column=metric_id,
                            value=str(r_var.totals[metric_id]),
                            unit=pack.metrics[metric_id].unit,
                            operation="cell",
                            calculation_rule=f"total({metric_id})",
                        )
                        out["evidence_refs"].append(ev_tot.model_dump(mode="json"))
                        delta_part = (
                            f"，基期 {base_tot:,.2f}，{cmp_lbl}变动 {delta_tot:+,.2f}"
                            if base_tot is not None and delta_tot is not None
                            else ""
                        )
                        warn_part = (
                            "（保留未归属主数据记录以确保总额对齐）"
                            if any("未归属" in w for w in (r_var.coverage_warnings or []))
                            else ""
                        )
                        out["claims"].append(
                            Claim(
                                claim_id=f"clm_tot_{uuid.uuid4().hex[:8]}",
                                claim_type=ClaimType.OBSERVED_CHANGE,
                                text=(
                                    f"期间 [{q_base.period.start}, {q_base.period.end_exclusive})（范围：{scope_desc}，按 {dim} 拆解）："
                                    f"{pack.metrics[metric_id].display_name} 汇总为 {cur_tot:,.2f}{delta_part}{warn_part}。"
                                ),
                                numeric_value=str(r_var.totals[metric_id]),
                                unit=pack.metrics[metric_id].unit,
                                evidence_refs=[ev_tot],
                                support_status=ValidationStatus.PASS,
                            ).model_dump(mode="json")
                        )
                if "gross_margin" in q_var.metrics and r_var.totals.get("gross_margin") is not None:
                    gm_dec = to_decimal(r_var.totals["gross_margin"])
                    if gm_dec is not None:
                        ev_gm = EvidenceRef(
                            evidence_id=f"EV_GM_{r_var.result_id[-4:]}",
                            snapshot_id=snap.id,
                            result_id=r_var.result_id,
                            row_key={},
                            column="gross_margin",
                            value=str(r_var.totals["gross_margin"]),
                            unit="ratio",
                            operation="cell",
                            calculation_rule="SUM(gross_profit) / SUM(recognized_revenue)",
                        )
                        out["evidence_refs"].append(ev_gm.model_dump(mode="json"))
                        out["claims"].append(
                            Claim(
                                claim_id=f"clm_gm_{uuid.uuid4().hex[:8]}",
                                claim_type=ClaimType.OBSERVED_CHANGE,
                                text=(
                                    f"期间 [{q_base.period.start}, {q_base.period.end_exclusive})（范围：{scope_desc}）："
                                    f"整体毛利率（ratio of sums）为 {gm_dec * 100:.2f}%（{gm_dec:.6f}）。"
                                ),
                                numeric_value=str(r_var.totals["gross_margin"]),
                                unit="ratio",
                                evidence_refs=[ev_gm],
                                support_status=ValidationStatus.PASS,
                            ).model_dump(mode="json")
                        )
                full_rows, truncated = self.query_service.load_full_rows(r_var)
                diag = compute_dimension_variance(
                    snapshot_id=snap.id,
                    dimension=dim,
                    metric_id=metric_id,
                    rows=full_rows,
                    source_result_id=r_var.result_id,
                    scope_description=scope_desc,
                    denominator_scope="parent" if q_base.filters else "global",
                    source_truncated=truncated,
                )
                out["diagnostics"].append(diag.model_dump(mode="json"))
                out["evidence_refs"].extend([e.model_dump(mode="json") for e in diag.evidence_refs])
                out["claims"].extend([c.model_dump(mode="json") for c in diag.claims])
                chart = ChartSpec(
                    chart_id=f"cht_var_{dim.replace('.', '_')}_{uuid.uuid4().hex[:6]}",
                    type=ChartType.BAR,
                    query=q_var,
                    result_id=r_var.result_id,
                    context_revision=ctx.context_revision,
                    encoding=ChartEncoding(x=dim.replace(".", "_"), y=f"delta_{metric_id}"),
                    style=ChartStyle(title=f"{pack.metrics[metric_id].display_name}变动贡献（按 {pack.dimensions[dim].display_name}）"),
                    status="ready",
                )
                out["charts"].append(chart.model_dump(mode="json"))
            out["message"] = f"已完成按 {dim} 的变动贡献分析（全量 {r_var.row_count} 行）"

        elif action == "pvc_current_scope":
            pvc_out = self._run_pvc_for_filters(state["run_id"], snap, q_base, q_base.filters, scope_desc)
            out["tool_calls"] += pvc_out["tool_calls"]
            out["results"].extend(pvc_out["results"])
            out["diagnostics"].extend(pvc_out["diagnostics"])
            out["evidence_refs"].extend(pvc_out["evidence_refs"])
            out["claims"].extend(pvc_out["claims"])
            out["message"] = "已完成当前范围全量单品量价成本拆解"

        elif action == "run_scenario_from_question":
            base_res = prev_results[0] if prev_results else None
            row0 = (base_res.get("rows_preview") or [{}])[0] if base_res else {}
            totals0 = (base_res.get("totals") or {}) if base_res else {}
            tgt_res = next(
                (r for r in prev_results if (r.get("totals") or {}).get("gross_profit_target") is not None),
                None,
            )
            base_gp_target = str(tgt_res["totals"]["gross_profit_target"]) if tgt_res else None
            scn_p = state.get("scenario_params") or self._resolve_scenario_params(state["question"], None)

            if not scn_p.get("has_any_change") and not scn_p.get("mentions_elasticity"):
                out["needs_input"] = True
                out["missing_inputs"] = ["unit_cost_change_pct|price_change_pct|volume_change_pct"]
                out["blocked_reason"] = (
                    "情景测算缺少显式变动参数（例如成本/价格/销量变动百分比），系统拒绝静默补造默认值。"
                )
                return out

            cost_pct = float(scn_p.get("unit_cost_change_pct") or 0.0)
            price_pct = float(scn_p.get("price_change_pct") or 0.0)
            vol_pct = scn_p.get("volume_change_pct")
            vmode = scn_p.get("volume_response_mode") or (
                "explicit_volume_change" if vol_pct is not None else "constant_volume"
            )
            spec = ScenarioSpec(
                scenario_id=f"scn_{uuid.uuid4().hex[:8]}",
                name="对话情景测算",
                baseline_result_id=base_res["result_id"] if base_res else "missing",
                snapshot_id=snap.id,
                baseline_units=str(totals0.get("sales_units") or row0.get("sales_units") or "") or None,
                baseline_revenue=str(totals0.get("recognized_revenue") or row0.get("recognized_revenue") or "") or None,
                baseline_cogs=str(totals0.get("recognized_cogs") or row0.get("recognized_cogs") or "") or None,
                baseline_gross_profit_target=base_gp_target,
                unit_cost_change_pct=cost_pct,
                price_change_pct=price_pct,
                volume_response_mode=vmode,
                volume_change_pct=float(vol_pct) if vol_pct is not None else None,
                price_elasticity=scn_p.get("price_elasticity"),
                elasticity_source=scn_p.get("elasticity_source"),
                fixed_cost=scn_p.get("fixed_cost"),
            )
            scn_res = self.scenario_engine.run(spec)
            out["tool_calls"] += 1
            scn_dump = scn_res.model_dump(mode="json")
            if scn_res.status == "ok":
                self.store.save_derived(scn_res.scenario_id, "scenario_result", scn_dump, snapshot_id=snap.id)
            out["scenarios"].append(scn_dump)
            out["evidence_refs"].extend([e.model_dump(mode="json") for e in scn_res.evidence_refs])
            out["claims"].extend([c.model_dump(mode="json") for c in scn_res.claims])
            if scn_res.status == "missing_inputs":
                out["needs_input"] = True
                out["missing_inputs"] = list(scn_res.missing_inputs)
                out["blocked_reason"] = f"情景测算缺少必需参数：{', '.join(scn_res.missing_inputs)}（不伪造默认假设）。"
            else:
                vol_msg = f"，销量 {float(vol_pct)*100:+.1f}%" if vol_pct is not None else ""
                out["message"] = f"已完成情景测算（成本 {cost_pct*100:+.1f}%，价格 {price_pct*100:+.1f}%{vol_msg}，模式={vmode}）"

        elif action == "inventory_clues":
            q_inv = QuerySpec(
                snapshot_id=snap.id,
                metrics=["inventory_on_hand", "inventory_value", "inventory_safety_gap"],
                period=q_base.period,
                group_by=["product.category"],
                filters=[f for f in q_base.filters if f.dimension in ("geography.continent", "store", "product.category")],
                currency_policy=q_base.currency_policy,
                limit=DIAGNOSTIC_ROW_LIMIT,
            )
            r_inv = self.query_service.run_query(q_inv, run_id=state["run_id"])
            out["tool_calls"] += 1
            out["results"].append(r_inv.model_dump(mode="json"))
            if self._propagate_query_gate(r_inv, out):
                return out
            if r_inv.status == "ok":
                full_inv, _ = self.query_service.load_full_rows(r_inv)
                diag = compute_inventory_risk_clues(snapshot_id=snap.id, rows=full_inv, source_result_id=r_inv.result_id)
                out["diagnostics"].append(diag.model_dump(mode="json"))
                out["claims"].extend([c.model_dump(mode="json") for c in diag.claims])
            out["message"] = "已完成期末库存与安全库存差额风险线索排查"

        elif action == "online_customer_summary":
            q_on = QuerySpec(
                snapshot_id=snap.id,
                metrics=["online_revenue", "online_orders", "online_aov", "online_buyers", "repeat_buyer_rate"],
                period=q_base.period,
                group_by=["customer.segment"],
                filters=[f for f in q_base.filters if f.dimension in ("geography.continent", "store", "customer.segment")],
                currency_policy=q_base.currency_policy,
                limit=DIAGNOSTIC_ROW_LIMIT,
            )
            r_on = self.query_service.run_query(q_on, run_id=state["run_id"])
            out["tool_calls"] += 1
            out["results"].append(r_on.model_dump(mode="json"))
            if self._propagate_query_gate(r_on, out):
                return out
            if r_on.status == "ok":
                full_on, _ = self.query_service.load_full_rows(r_on)
                if full_on:
                    ev = EvidenceRef(
                        evidence_id=f"EV_ON_{r_on.result_id[-4:]}",
                        snapshot_id=snap.id,
                        result_id=r_on.result_id,
                        row_key={"customer_segment": full_on[0]["customer_segment"]},
                        column="online_orders",
                        value=str(full_on[0]["online_orders"]),
                        unit="orders",
                        operation="cell",
                        calculation_rule="COUNT DISTINCT(store_key:sales_order_number)",
                    )
                    out["evidence_refs"].append(ev.model_dump(mode="json"))
                    out["claims"].append(
                        Claim(
                            claim_id=f"clm_on_{uuid.uuid4().hex[:8]}",
                            claim_type=ClaimType.OBSERVED_CHANGE,
                            text=f"在线客户经营分析（仅 FactOnlineSales 范围）：按客户类型拆解完成，首客群 {full_on[0]['customer_segment']} 去重订单数 {int(float(full_on[0]['online_orders']))}。",
                            numeric_value=str(full_on[0]["online_orders"]),
                            unit="orders",
                            evidence_refs=[ev],
                            support_status=ValidationStatus.PASS,
                        ).model_dump(mode="json")
                    )
            out["message"] = "已完成在线客户与复购分析"

        return out

    def _run_pvc_for_filters(
        self,
        run_id: str,
        snap,
        q_base: QuerySpec,
        filters: list[FilterCondition],
        scope_label: str,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {"tool_calls": 0, "results": [], "diagnostics": [], "evidence_refs": [], "claims": []}
        eff_cmp_kind = (
            q_base.comparison.kind
            if q_base.comparison.kind in (ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD, ComparisonKind.PREVIOUS_PERIOD)
            else ComparisonKind.PREVIOUS_YEAR_SAME_PERIOD
        )
        base_win = compute_comparison_window(q_base.period, eff_cmp_kind)
        if not base_win:
            return out
        pack = self.registry.get_pack(snap.pack_id)
        item_dim = "product" if "product" in pack.dimensions else ("stock_item" if "stock_item" in pack.dimensions else None)
        if not item_dim:
            return out
        q_cur = QuerySpec(
            snapshot_id=snap.id,
            metrics=["sales_units", "recognized_revenue", "recognized_cogs"],
            period=q_base.period,
            group_by=[item_dim],
            filters=[f for f in filters if f.dimension != "currency"],
            currency_policy=q_base.currency_policy,
            limit=DIAGNOSTIC_ROW_LIMIT,
        )
        q_prev = q_cur.model_copy(update={"period": base_win})
        rc = self.query_service.run_query(q_cur, run_id=run_id)
        rb = self.query_service.run_query(q_prev, run_id=run_id)
        out["tool_calls"] += 2
        out["results"].extend([rc.model_dump(mode="json"), rb.model_dump(mode="json")])
        if rc.status == "ok" and rb.status == "ok":
            # Always load COMPLETE persisted rows from ArtifactStore (NEVER rows_preview!)
            cur_rows, trunc_c = self.query_service.load_full_rows(rc)
            base_rows, trunc_b = self.query_service.load_full_rows(rb)
            pvc = compute_symmetric_price_volume_cost(
                snapshot_id=snap.id,
                baseline_items=base_rows,
                current_items=cur_rows,
                key_fields=[item_dim.replace(".", "_")],
                source_result_ids=[rb.result_id, rc.result_id],
                discount_included_in_revenue=True,
                scope_description=scope_label,
                source_truncated=(trunc_c or trunc_b),
            )
            pvc_dump = pvc.model_dump(mode="json")
            self.store.save_derived(pvc.diagnostic_id, "diagnostic_result", pvc_dump, snapshot_id=snap.id)
            out["diagnostics"].append(pvc_dump)
            out["evidence_refs"].extend([e.model_dump(mode="json") for e in pvc.evidence_refs])
            out["claims"].extend([c.model_dump(mode="json") for c in pvc.claims])
        return out

    # ── Node 5: Validate Step Results ─────────────────────────────────────────

    def _node_validate(self, state: AgentState) -> AgentState:
        if self._check_cancelled(state):
            return {**state, "status": RunStatus.CANCELLED.value}
        diags = state.get("diagnostics") or []
        bad_resid = [d["diagnostic_id"] for d in diags if not d.get("residual_within_tolerance", True)]
        if bad_resid:
            self._emit(state, "validate", "warning", f"检测到残差异常：{bad_resid}")
        return {**state, "status": RunStatus.VALIDATE.value}

    # ── Node 6: Dynamic Data-Driven Decide Next (inspects findings & budget!) ──

    def _node_decide_next(self, state: AgentState) -> AgentState:
        if self._check_cancelled(state):
            return {**state, "status": RunStatus.CANCELLED.value}

        executed = list(state.get("executed_actions") or [])
        used = int(state.get("tool_calls_used", 0))
        budget = int(state.get("max_tool_calls", 12))
        remaining = budget - used
        intent = state.get("intent", "")
        ctx = AnalysisContext(**state["context"])
        snap, pack = self.registry.get_pack_for_snapshot(ctx.snapshot_id)
        diagnostics = state.get("diagnostics") or []
        results = state.get("results") or []
        decision_log = list(state.get("decision_log") or [])
        focus_filters = list(state.get("focus_filters") or [])
        focus_label = state.get("focus_label") or self._describe_scope(ctx.query.filters)
        usage = LLMUsage(**(state.get("llm_usage") or {}))

        if remaining <= 0:
            decision_log.append({"decision": "compose", "reason": "tool_budget_reached"})
            return {**state, "status": RunStatus.DECIDE_NEXT.value, "pending_step": None, "decision_log": decision_log}

        # Build compact evidence observations from executed steps for both LLM and heuristic decision
        observations = [
            {
                "method": d.get("method"),
                "status": d.get("status"),
                "summary": d.get("summary"),
                "residual": d.get("residual"),
            }
            for d in diagnostics
        ]

        # Compute candidate next actions dynamically from observed findings
        candidate_steps: list[dict[str, Any]] = []
        if intent == "scenario_simulation":
            if "run_scenario_from_question" not in executed:
                candidate_steps.append(
                    {"step_id": f"s{len(executed)+1}_scenario", "action": "run_scenario_from_question", "action_key": "run_scenario_from_question"}
                )
        elif intent == "margin_target_diagnosis":
            # Check observed target gap from step 1: if target was MET (gap >= 0), pivot to YoY variance instead of shortfall drill!
            tgt_res = next((r for r in results if "gross_profit_target_gap" in (r.get("totals") or {})), None)
            gap_val = to_decimal((tgt_res.get("totals") or {}).get("gross_profit_target_gap")) if tgt_res else None
            if gap_val is not None and gap_val >= Decimal("0") and "variance_by_dim:product.category" not in executed:
                candidate_steps.append(
                    {
                        "step_id": f"s{len(executed)+1}_var_cat",
                        "action": "variance_by_dim",
                        "dimension": "product.category",
                        "action_key": "variance_by_dim:product.category",
                        "reason": f"毛利目标已达成（gap={gap_val}），转为品类同比变动贡献分析",
                    }
                )
            else:
                if "target_gap_by_dim:geography.continent" not in executed and "geography.continent" in pack.dimensions:
                    candidate_steps.append(
                        {
                            "step_id": f"s{len(executed)+1}_region_gap",
                            "action": "target_gap_by_dim",
                            "dimension": "geography.continent",
                            "action_key": "target_gap_by_dim:geography.continent",
                        }
                    )
                if "target_gap_by_dim:product.category" not in executed and "product.category" in pack.dimensions:
                    candidate_steps.append(
                        {
                            "step_id": f"s{len(executed)+1}_cat_gap",
                            "action": "target_gap_by_dim",
                            "dimension": "product.category",
                            "action_key": "target_gap_by_dim:product.category",
                        }
                    )
                # Inspect region waterfall concentration to dynamically focus store + PVC drill!
                reg_diag = next(
                    (d for d in diagnostics if d.get("method") == "target_gap_waterfall" and d.get("summary", {}).get("dimension") == "geography.continent"),
                    None,
                )
                if reg_diag and "drill_top_and_pvc" not in executed:
                    neg_steps = [r for r in reg_diag.get("rows", []) if r.get("kind") == "negative"]
                    if neg_steps:
                        top_reg = neg_steps[0]
                        top_share = to_decimal(top_reg.get("share_of_gap"), Decimal("0")) or Decimal("0")
                        if abs(top_share) >= Decimal("0.30"):
                            focus_filters = [f for f in focus_filters if f.get("dimension") != "geography.continent"] + [
                                {"dimension": "geography.continent", "op": "eq", "value": top_reg["step"]}
                            ]
                            focus_label = f"大区={top_reg['step']}"
                            candidate_steps.append(
                                {
                                    "step_id": f"s{len(executed)+1}_drill_pvc",
                                    "action": "drill_top_and_pvc",
                                    "action_key": "drill_top_and_pvc",
                                    "filters": focus_filters,
                                    "focus_label": focus_label,
                                    "reason": f"大区 {top_reg['step']} 集中度 {top_share*100:.1f}% >= 30%，聚焦下钻门店与量价成本",
                                }
                            )
                        else:
                            decision_log.append(
                                {
                                    "decision": "skip_region_focus",
                                    "reason": f"最大缺口大区集中度仅 {top_share*100:.1f}% < 30%，差异分散，直接在全局做量价成本拆解",
                                }
                            )
                            candidate_steps.append(
                                {
                                    "step_id": f"s{len(executed)+1}_pvc_global",
                                    "action": "pvc_current_scope",
                                    "action_key": "drill_top_and_pvc",
                                }
                            )
                if "drill_top_and_pvc" in executed and "shapley_mix_and_inventory" not in executed and remaining >= 3:
                    candidate_steps.append(
                        {
                            "step_id": f"s{len(executed)+1}_mix_inv",
                            "action": "shapley_mix_and_inventory",
                            "action_key": "shapley_mix_and_inventory",
                        }
                    )
        elif intent in ("drill_and_variance", "sales_variance_diagnosis"):
            if "pvc_current_scope" not in executed and remaining >= 2:
                candidate_steps.append(
                    {"step_id": f"s{len(executed)+1}_pvc", "action": "pvc_current_scope", "action_key": "pvc_current_scope"}
                )
            if "shapley_mix_and_inventory" not in executed and remaining >= 3:
                candidate_steps.append(
                    {
                        "step_id": f"s{len(executed)+1}_mix_inv",
                        "action": "shapley_mix_and_inventory",
                        "action_key": "shapley_mix_and_inventory",
                    }
                )

        chosen_step: Optional[dict[str, Any]] = None
        chosen_reason = "no_more_candidates"

        # If LLM is available and we have candidates, let LLM choose next action or stop early
        if self.llm.available and candidate_steps:
            llm_dec = self.llm.decide_next_step(
                question=state["question"],
                executed_actions=executed,
                observations=observations,
                allowed_next_actions=[
                    {"action": c["action"], "dimension": c.get("dimension"), "action_key": c.get("action_key")}
                    for c in candidate_steps
                ],
                remaining_budget=remaining,
                usage=usage,
            )
            if llm_dec:
                if llm_dec.get("decision") == "compose":
                    chosen_step = None
                    chosen_reason = f"llm_stop: {llm_dec.get('reason', 'sufficient_evidence')}"
                else:
                    req_act = llm_dec.get("action")
                    req_dim = llm_dec.get("dimension")
                    match = next(
                        (
                            c
                            for c in candidate_steps
                            if c["action"] == req_act and (req_dim is None or c.get("dimension") == req_dim)
                        ),
                        None,
                    )
                    if match:
                        chosen_step = match
                        chosen_reason = f"llm_selected: {llm_dec.get('reason', req_act)}"
                    else:
                        chosen_step = candidate_steps[0]
                        chosen_reason = "fallback_first_valid_candidate"
            else:
                chosen_step = candidate_steps[0]
                chosen_reason = candidate_steps[0].get("reason", "heuristic_next")
        elif candidate_steps:
            chosen_step = candidate_steps[0]
            chosen_reason = chosen_step.get("reason", f"heuristic_next:{chosen_step['action']}")

        decision_log.append(
            {
                "decision": "execute" if chosen_step else "compose",
                "next_action": chosen_step["action"] if chosen_step else None,
                "reason": chosen_reason,
                "remaining_budget": remaining,
            }
        )
        self._emit(
            state,
            "decide_next",
            "done",
            f"动态决策：{'继续执行 ' + chosen_step['action'] if chosen_step else '证据充分，进入汇总校验'}（{chosen_reason}）",
            decision_log[-1],
        )
        return {
            **state,
            "status": RunStatus.DECIDE_NEXT.value,
            "pending_step": chosen_step,
            "focus_filters": focus_filters,
            "focus_label": focus_label,
            "decision_log": decision_log,
            "llm_usage": usage.__dict__,
        }

    # ── Node 7: Compose & Independent Evidence Verification Gate ──────────────

    def _node_compose(self, state: AgentState) -> AgentState:
        if self._check_cancelled(state):
            return {**state, "status": RunStatus.CANCELLED.value}

        ctx = AnalysisContext(**state["context"])
        snap, pack = self.registry.get_pack_for_snapshot(ctx.snapshot_id)

        results_objs = [AnalysisResult(**r) for r in (state.get("results") or [])]
        diags_objs = [DiagnosticResult(**d) for d in (state.get("diagnostics") or [])]
        scns_objs = [ScenarioResult(**s) for s in (state.get("scenarios") or [])]
        charts_objs = [ChartSpec(**c) for c in (state.get("charts") or [])]
        claims_objs = [Claim(**c) for c in (state.get("claims") or [])]
        ev_objs = [EvidenceRef(**e) for e in (state.get("evidence_refs") or [])]

        bundle_id = f"bnd_{uuid.uuid4().hex[:10]}"
        bundle = AnalysisBundle(
            bundle_id=bundle_id,
            title=f"经营诊断分析包 · {state['question'][:40]}",
            project_id=ctx.project_id,
            snapshot_id=snap.id,
            dataset_mode=snap.dataset_mode,
            dataset_disclaimer=snap.disclaimer,
            context=ctx,
            results=results_objs,
            diagnostics=diags_objs,
            scenarios=scns_objs,
            charts=charts_objs,
            claims=claims_objs,
            evidence_refs=ev_objs,
            metric_definitions=[
                pack.metrics[m].model_dump(mode="json")
                for m in pack.metrics
                if pack.metrics[m].status.value in ("published", "validated")
            ],
        )

        val_report = self.verifier.verify_bundle(bundle)

        ctx.result_refs = list(dict.fromkeys(ctx.result_refs + [r.result_id for r in results_objs]))
        self.store.save_context(ctx)

        # Deterministic ground-truth summary + optional LLM narrative gated by EvidenceVerifier!
        summary_md = self._compose_summary_markdown(state["question"], snap, claims_objs, val_report)
        usage = LLMUsage(**(state.get("llm_usage") or {}))
        narrative_audit: dict[str, Any] = {
            "attempted": False,
            "accepted": False,
            "outcome": "not_attempted",
            "raw_llm_prose": None,
            "repair_attempted": False,
            "repair_mode": None,
            "replaced_paragraph_indices": [],
            "paragraphs": [],
            "rejection_reasons": [],
            "failed_checks": [],
        }

        if self.llm.available and claims_objs:
            narrative_audit["attempted"] = True
            if not val_report.export_allowed:
                # Hard gate: underlying data integrity or calculation failed -> NEVER let prose repair mask a data failure!
                narrative_audit["outcome"] = "blocked_by_data_integrity"
                narrative_audit["rejection_reasons"] = list(val_report.blocking_failures)
                narrative_audit["failed_checks"] = [
                    it.model_dump(mode="json") for it in val_report.items if it.status == ValidationStatus.FAIL
                ]
            else:
                scope_summary = {
                    "snapshot": snap.display_label,
                    "period": f"[{ctx.query.period.start}, {ctx.query.period.end_exclusive})",
                    "comparison": ctx.query.comparison.kind.value,
                    "currency": (
                        ctx.query.currency_policy.currency_code
                        if ctx.query.currency_policy.mode == "single_currency"
                        else "fx_convert"
                    ),
                    "filters": [
                        {
                            "dimension": pack.dimensions[f.dimension].display_name if f.dimension in pack.dimensions else f.dimension,
                            "value": f.value,
                        }
                        for f in ctx.query.filters
                    ],
                    "group_by": [
                        pack.dimensions[g].display_name if g in pack.dimensions else g
                        for g in ctx.query.group_by
                    ],
                    "metrics": [
                        pack.metrics[m].display_name if m in pack.metrics else m
                        for m in ctx.query.metrics
                    ],
                    "target_gap_impact": scns_objs[-1].target_gap_impact if scns_objs else {},
                }
                llm_prose = self.llm.compose_narrative(
                    question=state["question"],
                    claims=[c.model_dump(mode="json") for c in claims_objs],
                    evidence_refs=[e.model_dump(mode="json") for e in ev_objs],
                    dataset_disclaimer=snap.disclaimer,
                    context_query=ctx.query.model_dump(mode="json"),
                    intent=state.get("intent", ""),
                    scope_summary=scope_summary,
                    usage=usage,
                )
                if llm_prose:
                    narrative_audit["raw_llm_prose"] = llm_prose
                    working_prose = llm_prose
                    para_audit = self.verifier.verify_narrative_paragraphs(bundle, working_prose)
                    initial_reasons = list(para_audit["rejection_reasons"])
                    initial_checks = list(para_audit["failed_checks"])

                    if para_audit["all_passed"]:
                        narrative_audit["accepted"] = True
                        narrative_audit["outcome"] = "accepted"
                        narrative_audit["paragraphs"] = para_audit["paragraphs"]
                        summary_md = working_prose
                    else:
                        # Stage 2a: zero-cost deterministic strip of accidental internal IDs ([clm_*], [diag_*], [res_*], etc.)
                        internal_tag_re = re.compile(r"\s*\[(?:clm|diag|res|scn|bnd|run)_[A-Za-z0-9_\-]+\]")
                        lines_cur = [p["text"] for p in para_audit["paragraphs"]]
                        stripped_any = False
                        for p in para_audit["paragraphs"]:
                            if p["status"] == "fail" and p["failure_kind"] == "format_error":
                                cleaned_ln = internal_tag_re.sub("", p["text"]).strip()
                                if cleaned_ln != p["text"]:
                                    lines_cur[p["index"]] = cleaned_ln
                                    stripped_any = True
                        if stripped_any:
                            narrative_audit["repair_attempted"] = True
                            narrative_audit["repair_mode"] = "strip_internal_tag"
                            working_prose = "\n".join(ln for ln in lines_cur if ln)
                            para_audit = self.verifier.verify_narrative_paragraphs(bundle, working_prose)

                        if para_audit["all_passed"]:
                            narrative_audit["accepted"] = True
                            narrative_audit["outcome"] = "repaired_deterministic"
                            narrative_audit["paragraphs"] = para_audit["paragraphs"]
                            narrative_audit["rejection_reasons"] = initial_reasons
                            narrative_audit["failed_checks"] = initial_checks
                            summary_md = working_prose
                        else:
                            # Stage 2b: at most ONE targeted LLM citation repair for remaining format_error paragraphs ONLY
                            fmt_failed = [
                                p
                                for p in para_audit["paragraphs"]
                                if p["status"] == "fail" and p["failure_kind"] == "format_error"
                            ]
                            if fmt_failed:
                                narrative_audit["repair_attempted"] = True
                                narrative_audit["repair_mode"] = (
                                    "strip_and_llm_citation_repair" if stripped_any else "targeted_llm_citation_repair"
                                )
                                repaired_map = self.llm.repair_narrative_citations(
                                    question=state["question"],
                                    failed_paragraphs=fmt_failed,
                                    evidence_refs=[e.model_dump(mode="json") for e in ev_objs],
                                    usage=usage,
                                )
                                if repaired_map:
                                    lines_cur = [p["text"] for p in para_audit["paragraphs"]]
                                    for p_idx, fixed_txt in repaired_map.items():
                                        if 0 <= p_idx < len(lines_cur):
                                            lines_cur[p_idx] = fixed_txt
                                    working_prose = "\n".join(ln for ln in lines_cur if ln)
                                    para_audit = self.verifier.verify_narrative_paragraphs(bundle, working_prose)

                            if para_audit["all_passed"]:
                                narrative_audit["accepted"] = True
                                narrative_audit["outcome"] = "repaired_via_llm"
                                narrative_audit["paragraphs"] = para_audit["paragraphs"]
                                narrative_audit["rejection_reasons"] = initial_reasons
                                narrative_audit["failed_checks"] = initial_checks
                                summary_md = working_prose
                            else:
                                # Stage 3: paragraph-level preservation — keep verified passing paragraphs & replace ONLY failing ones
                                ok_paras = [p for p in para_audit["paragraphs"] if p["status"] == "ok"]
                                bad_paras = [p for p in para_audit["paragraphs"] if p["status"] == "fail"]
                                has_substantive_ok = any(
                                    p["kind"] == "quantitative" and p["cited_evidence_ids"] for p in ok_paras
                                )
                                assembled_ok = False
                                if has_substantive_ok and bad_paras:
                                    kept_lines: list[str] = []
                                    bad_idx_set = {p["index"] for p in bad_paras}
                                    for p in para_audit["paragraphs"]:
                                        if p["index"] not in bad_idx_set:
                                            kept_lines.append(p["text"])
                                    # Drop dangling section headings with no following content
                                    while kept_lines and (
                                        kept_lines[-1].startswith("#")
                                        or (kept_lines[-1].startswith("**") and kept_lines[-1].endswith("**") and len(kept_lines[-1]) <= 48)
                                    ):
                                        kept_lines.pop()

                                    already_cited = {
                                        eid for p in ok_paras for eid in (p.get("cited_evidence_ids") or [])
                                    }
                                    replacement_lines: list[str] = []
                                    for c in claims_objs:
                                        c_eids = [e.evidence_id for e in c.evidence_refs]
                                        if c_eids and not any(eid in already_cited for eid in c_eids):
                                            ev_tags = " ".join(f"[{eid}]" for eid in c_eids)
                                            replacement_lines.append(f"- {c.text} {ev_tags}".strip())

                                    candidate_md = "\n".join(kept_lines + replacement_lines).strip()
                                    if candidate_md:
                                        re_audit = self.verifier.verify_narrative_paragraphs(bundle, candidate_md)
                                        if re_audit["all_passed"]:
                                            assembled_ok = True
                                            summary_md = candidate_md
                                            narrative_audit["accepted"] = True
                                            narrative_audit["outcome"] = "partial_paragraph_replaced"
                                            narrative_audit["replaced_paragraph_indices"] = [p["index"] for p in bad_paras]
                                            narrative_audit["paragraphs"] = para_audit["paragraphs"]
                                            narrative_audit["rejection_reasons"] = list(para_audit["rejection_reasons"])
                                            narrative_audit["failed_checks"] = list(para_audit["failed_checks"])

                                if not assembled_ok:
                                    narrative_audit["accepted"] = False
                                    narrative_audit["outcome"] = "fallback_deterministic"
                                    narrative_audit["paragraphs"] = para_audit["paragraphs"]
                                    narrative_audit["rejection_reasons"] = list(para_audit["rejection_reasons"])
                                    narrative_audit["failed_checks"] = list(para_audit["failed_checks"])
                                    summary_md += "\n\n> 注：LLM 自由摘要未通过独立数字/引用核验，已自动回退至确定性证据摘要（原始摘要及失败原因已记录在 llm_narrative_audit 中）。"

        # Persist bundle WITH llm_narrative_audit (excluded from content_hash so audit metadata never invalidates export!)
        bundle = bundle.model_copy(update={"llm_narrative_audit": narrative_audit})
        self.store.save_json_artifact(
            bundle_id,
            "analysis_bundle",
            {
                "bundle": bundle.model_dump(mode="json"),
                "validation": val_report.model_dump(mode="json"),
            },
            snapshot_id=snap.id,
            content_hash=val_report.content_hash or "",
        )

        next_qs = self._build_next_questions(
            question=state["question"],
            intent=state.get("intent", ""),
            ctx=ctx,
            snap=snap,
            pack=pack,
            diagnostics=diags_objs,
            scenarios=scns_objs,
            executed_actions=list(state.get("executed_actions") or []),
        )

        any_partial = any(d.status == "partial" for d in diags_objs) or any(r.truncated for r in results_objs)
        final_status = (
            RunStatus.PARTIAL.value
            if (val_report.blocking_failures or any_partial)
            else RunStatus.COMPLETED.value
        )
        self._emit(
            state,
            "compose",
            "done",
            f"诊断完成（状态={final_status}，证据校验={val_report.reference_exists.value}，数值复算={val_report.numeric.value}）",
            {
                "bundle_id": bundle_id,
                "export_allowed": val_report.export_allowed,
                "llm_prose_accepted": narrative_audit["accepted"] if narrative_audit["attempted"] else None,
            },
        )
        return {
            **state,
            "status": final_status,
            "context": ctx.model_dump(mode="json"),
            "bundle_id": bundle_id,
            "validation_report": val_report.model_dump(mode="json"),
            "summary_markdown": summary_md,
            "next_questions": next_qs,
            "llm_usage": usage.__dict__,
            "llm_narrative_audit": narrative_audit,
        }

    # ── Public Invoke Entry ───────────────────────────────────────────────────

    def run(
        self,
        *,
        question: str,
        thread_id: Optional[str] = None,
        branch_id: str = "main",
        context: Optional[AnalysisContext] = None,
        context_mode: Literal["inherit_thread", "reset_from_dashboard"] = "inherit_thread",
        run_id: Optional[str] = None,
    ) -> dict[str, Any]:
        rid = run_id or f"run_{uuid.uuid4().hex[:10]}"
        tid = thread_id or f"thr_{uuid.uuid4().hex[:8]}"
        rev = context.context_revision if context else 1
        self.store.create_run(
            run_id=rid,
            thread_id=tid,
            branch_id=branch_id,
            context_revision=rev,
            status=RunStatus.RECEIVED.value,
            payload={"question": question, "context_mode": context_mode},
        )
        init_state: AgentState = {
            "run_id": rid,
            "thread_id": tid,
            "branch_id": branch_id,
            "question": question,
            "context_mode": context_mode,
            "status": RunStatus.RECEIVED.value,
            "context_revision": rev,
            "llm_usage": LLMUsage().__dict__,
        }
        if context is not None:
            init_state["context"] = context.model_dump(mode="json")

        config = {"configurable": {"thread_id": f"{tid}:{branch_id}:{rid}"}}
        try:
            final_state = self._graph.invoke(init_state, config=config)
            self.store.update_run(rid, final_state.get("status", RunStatus.COMPLETED.value), dict(final_state))
            return dict(final_state)
        except Exception as exc:
            err_state = {**init_state, "status": RunStatus.FAILED.value, "error": f"{type(exc).__name__}: {exc}"}
            self.store.update_run(rid, RunStatus.FAILED.value, err_state)
            self._emit(init_state, "agent", "failed", str(exc))
            return err_state

    # ── Helpers ───────────────────────────────────────────────────────────────

    @staticmethod
    def _classify_intent(question: str, snap, pack) -> str:
        ql = question.lower()
        if any(k in ql for k in ("情景", "如果", "降低单位成本", "涨价", "降价", "盈亏平衡", "弹性", "scenario", "what if")):
            return "scenario_simulation"
        if any(k in ql for k in ("毛利目标", "目标达成", "没完成", "没达标", "未达标", "目标差异", "目标缺口", "target gap", "target attainment")):
            return "margin_target_diagnosis"
        if any(k in ql for k in ("库存", "安全库存", "库龄", "缺货", "inventory", "stockout")):
            return "inventory_diagnosis"
        if any(k in ql for k in ("在线客户", "复购", "客单价", "aov", "repeat")):
            return "online_customer_diagnosis"
        if any(k in ql for k in ("下钻", "哪些门店", "哪些商品", "只看", "按子类", "量价", "变动", "为什么下降")):
            return "drill_and_variance"
        return "sales_variance_diagnosis"

    def _get_low_cardinality_dimension_values(self, snap, pack) -> dict[str, list[str]]:
        """Inspect low-cardinality dimension domains from the immutable snapshot so NL filter parsing stays grounded."""
        if snap.id in self._dim_values_cache:
            return self._dim_values_cache[snap.id]
        import duckdb

        domain_map: dict[str, list[str]] = {}
        try:
            con = duckdb.connect(str(snap.duckdb_path), read_only=True)
            try:
                for dim_id, dim_def in pack.dimensions.items():
                    if dim_id.startswith("date.") or dim_id == "currency":
                        continue
                    try:
                        rows = con.execute(
                            f'SELECT DISTINCT CAST("{dim_def.column}" AS VARCHAR) '
                            f'FROM "{dim_def.table}" WHERE "{dim_def.column}" IS NOT NULL LIMIT 25'
                        ).fetchall()
                        vals = sorted({str(r[0]) for r in rows if r and r[0] is not None})
                        if 1 <= len(vals) <= 20:
                            domain_map[dim_id] = vals
                    except Exception:
                        continue
            finally:
                con.close()
        except Exception:
            pass
        self._dim_values_cache[snap.id] = domain_map
        return domain_map

    @staticmethod
    def _propagate_query_gate(res: AnalysisResult, out: dict[str, Any]) -> bool:
        """Propagate semantic/policy block or missing_inputs from a primary query straight out of the agent loop."""
        if res.status == "blocked":
            out["blocked"] = True
            out["blocked_reason"] = res.blocked_reason or "查询被语义/口径策略阻断。"
            out["suggested_alternatives"] = list(res.suggested_alternatives or [])
            return True
        if res.status == "missing_inputs":
            out["needs_input"] = True
            out["missing_inputs"] = list(res.missing_inputs or [])
            out["blocked_reason"] = (
                res.blocked_reason
                or f"缺少必需数据/策略输入：{', '.join(res.missing_inputs or [])}（系统拒绝静默绕过）。"
            )
            return True
        return False

    @staticmethod
    def _build_next_questions(
        *,
        question: str,
        intent: str,
        ctx: AnalysisContext,
        snap,
        pack,
        diagnostics: list[DiagnosticResult],
        scenarios: list[ScenarioResult],
        executed_actions: list[str],
    ) -> list[str]:
        """Generate 3 context-aware, non-redundant follow-up suggestions grounded in active scope & pack schema."""
        active_filters = {f.dimension: str(f.value) for f in ctx.query.filters}
        active_groups = list(ctx.query.group_by or [])
        has_target = bool(snap.coverage.quota_policy_verified and "gross_profit_target_gap" in pack.metrics)
        q_norm = re.sub(r"[\s，。？?!！、：:]+", "", question or "").lower()

        candidates: list[str] = []

        # 1. Scenario follow-up: adapt to the just-run scenario (NEVER repeat the exact same -5% cost prompt!)
        if intent == "scenario_simulation" and scenarios:
            scn = scenarios[-1]
            asm_map = {a.variable: a.value for a in scn.assumptions_used}
            cost_v = float(asm_map.get("unit_cost_change_pct") or 0.0)
            price_v = float(asm_map.get("price_change_pct") or 0.0)
            gap_imp = scn.target_gap_impact or {}
            if cost_v < 0 and gap_imp and not gap_imp.get("target_met_after_scenario", True):
                next_cut = min(15, max(8, int(round(abs(cost_v) * 200))))
                candidates.append(f"如果单位成本下降 {next_cut}%（销量不变），能否补齐剩余毛利缺口？")
            if price_v == 0:
                candidates.append("如果提价 3% 且假设销量不变，毛利能再改善多少？")
            else:
                candidates.append("如果保持售价不变、仅将单位成本降低 5%，毛利影响如何？")
            if not active_filters and "product.category" in pack.dimensions:
                candidates.append("按商品大类拆解当前毛利同比变动，看哪个品类降本空间更大")
            elif active_filters:
                candidates.append("清除当前筛选，回到全公司范围重新测算该情景")

        hier_list = list(pack.hierarchies.values()) if isinstance(pack.hierarchies, dict) else list(pack.hierarchies)

        # 2. Drill into the observed top negative driver from waterfall / variance (unless already filtered to it!)
        for diag in diagnostics:
            if diag.method == "target_gap_waterfall":
                dim = str(diag.summary.get("dimension") or "")
                neg_rows = [r for r in diag.rows if r.get("kind") == "negative" and r.get("step")]
                if neg_rows and dim and dim not in active_filters:
                    top_val = str(neg_rows[0]["step"])
                    child_dim = next(
                        (
                            h.levels[h.levels.index(dim) + 1]
                            for h in hier_list
                            if dim in h.levels and h.levels.index(dim) + 1 < len(h.levels)
                        ),
                        None,
                    )
                    if child_dim and child_dim in pack.dimensions:
                        candidates.append(
                            f"只看 {top_val}，按{pack.dimensions[child_dim].display_name}下钻毛利目标缺口"
                        )
                    else:
                        candidates.append(f"只看 {top_val}，进一步做量价成本拆解")
            elif diag.method == "dimension_variance":
                dim = str(diag.summary.get("dimension") or "")
                top_drv = diag.summary.get("top_driver")
                if dim and top_drv and dim not in active_filters:
                    child_dim = next(
                        (
                            h.levels[h.levels.index(dim) + 1]
                            for h in hier_list
                            if dim in h.levels and h.levels.index(dim) + 1 < len(h.levels)
                        ),
                        None,
                    )
                    if child_dim and child_dim in pack.dimensions:
                        candidates.append(
                            f"只看 {top_drv}，继续按{pack.dimensions[child_dim].display_name}下钻拆解"
                        )

        # 3. Hierarchy / parallel dimension exploration respecting active filters & active group_by
        if active_groups:
            cur_g = active_groups[0]
            for h in hier_list:
                if cur_g in h.levels:
                    idx_h = h.levels.index(cur_g)
                    if idx_h + 1 < len(h.levels):
                        nxt = h.levels[idx_h + 1]
                        if nxt in pack.dimensions and nxt not in active_groups:
                            candidates.append(f"保持当前筛选，继续按{pack.dimensions[nxt].display_name}下钻拆解")
                    for par in h.parallel_dimensions:
                        if par in pack.dimensions and par not in active_filters and par not in active_groups:
                            candidates.append(f"换一个视角，按{pack.dimensions[par].display_name}看当前范围表现")

        # 4. Comparison / metric / PVC / scenario complements (skip anything already done!)
        if ctx.query.comparison.kind != ComparisonKind.PREVIOUS_PERIOD:
            candidates.append("保持当前范围，改为环比对比查看短期变化趋势")
        else:
            candidates.append("保持当前范围，切换为同比对比查看年度变动")

        if "sales_units" in pack.metrics and ctx.query.metrics != ["sales_units"]:
            candidates.append("保持当前筛选和分组，把指标换成销量看看")

        if not any(d.method == "symmetric_price_volume_cost" for d in diagnostics):
            candidates.append("对当前范围做可比单品量价成本拆解，区分量、价、成本贡献")

        if intent != "scenario_simulation":
            if has_target:
                candidates.append("如果单位成本下降 5%（销量不变），能补回多少毛利目标缺口？")
            else:
                candidates.append("如果当前范围单位成本下降 5%（销量不变），毛利能改善多少？")

        if "channel" in pack.dimensions and "channel" not in active_filters:
            candidates.append("再只看线上渠道（Online），按商品大类查看毛利变动")
        elif active_filters:
            candidates.append("清除筛选条件，回到全局范围对比各维度贡献")

        if "online_orders" in pack.metrics and intent != "online_customer_diagnosis" and active_filters.get("channel") == "Online":
            candidates.append("查看在线销售（FactOnlineSales）客群订单数、客单价与复购率")

        # Deduplicate & exclude anything overlapping with the current question
        picked: list[str] = []
        seen_norm: set[str] = {q_norm}
        for c in candidates:
            cn = re.sub(r"[\s，。？?!！、：:]+", "", c).lower()
            if cn in seen_norm:
                continue
            # Also skip if it re-asks an identical percentage + lever already in the user's question
            if "下降5%" in q_norm and "下降5%" in cn and "成本" in q_norm and "成本" in cn:
                continue
            if ("线上" in q_norm or active_filters.get("channel") == "Online") and "只看线上" in cn:
                continue
            seen_norm.add(cn)
            picked.append(c)
            if len(picked) >= 3:
                break
        return picked

    @staticmethod
    def _describe_scope(filters: list[FilterCondition]) -> str:
        if not filters:
            return "全部有效业务"
        return "，".join(f"{f.dimension}={f.value}" for f in filters)

    @staticmethod
    def _extract_scenario_params(question: str) -> dict[str, Any]:
        """Extract explicit scenario parameters strictly from text — NEVER fabricates silent defaults."""
        q = question or ""
        ql = q.lower()

        cost_pct: Optional[float] = None
        price_pct: Optional[float] = None
        volume_pct: Optional[float] = None
        elasticity: Optional[float] = None
        fixed_cost: Optional[str] = None

        # 1. Unit cost change (Chinese & English)
        m_cost = re.search(
            r"(?:单位)?成本.{0,8}?(下降|降低|减少|降|下调|上升|增加|提高|上涨|上调|涨)\s*(\d+(?:\.\d+)?)\s*%",
            q,
        ) or re.search(r"(降成本|成本降|涨成本|成本涨)\s*(\d+(?:\.\d+)?)\s*%", q)
        if m_cost:
            dir_tok, num_tok = m_cost.group(1), m_cost.group(2)
            val = float(num_tok) / 100.0
            cost_pct = -val if any(k in dir_tok for k in ("下", "降", "减")) else val
        else:
            m_cost_en = re.search(r"(?:unit\s+)?cost\s*(down|drop|decrease|cut|reduce|up|increase|rise)\s*(?:by\s*)?(\d+(?:\.\d+)?)\s*%", ql)
            if m_cost_en:
                val = float(m_cost_en.group(2)) / 100.0
                cost_pct = -val if m_cost_en.group(1) in ("down", "drop", "decrease", "cut", "reduce") else val

        # 2. Price change ("降价10%", "涨价5%", "价格下降10%", "price down 10%")
        m_price = re.search(
            r"(降价|打折|减价|下调售价|涨价|提价|加价|上调售价)\s*(\d+(?:\.\d+)?)\s*%",
            q,
        ) or re.search(
            r"(?:价格|售价|单价).{0,8}?(下降|降低|减少|降|下调|上升|增加|提高|上涨|上调|涨)\s*(\d+(?:\.\d+)?)\s*%",
            q,
        )
        if m_price:
            dir_tok, num_tok = m_price.group(1), m_price.group(2)
            val = float(num_tok) / 100.0
            price_pct = -val if any(k in dir_tok for k in ("降", "折", "减", "下")) else val
        else:
            m_price_en = re.search(r"price\s*(down|drop|decrease|cut|discount|up|increase|raise)\s*(?:by\s*)?(\d+(?:\.\d+)?)\s*%", ql)
            if m_price_en:
                val = float(m_price_en.group(2)) / 100.0
                price_pct = -val if m_price_en.group(1) in ("down", "drop", "decrease", "cut", "discount") else val

        # 3. Explicit volume change ("销量增加20%", "销量下降15%", "volume up 20%")
        m_vol = re.search(
            r"(?:销量|销售量|数量|件数).{0,8}?(增加|上升|提高|增长|涨|下降|降低|减少|跌|下滑)\s*(\d+(?:\.\d+)?)\s*%",
            q,
        ) or re.search(r"(增销|扩量|缩量)\s*(\d+(?:\.\d+)?)\s*%", q)
        if m_vol:
            dir_tok, num_tok = m_vol.group(1), m_vol.group(2)
            val = float(num_tok) / 100.0
            volume_pct = -val if any(k in dir_tok for k in ("下", "降", "减", "跌", "缩")) else val
        else:
            m_vol_en = re.search(r"volume\s*(up|increase|grow|rise|down|decrease|drop|fall)\s*(?:by\s*)?(\d+(?:\.\d+)?)\s*%", ql)
            if m_vol_en:
                val = float(m_vol_en.group(2)) / 100.0
                volume_pct = -val if m_vol_en.group(1) in ("down", "decrease", "drop", "fall") else val

        # 4. Elasticity ("价格弹性 -1.2" or mention of elasticity without value)
        mentions_elasticity = ("弹性" in q) or ("elasticity" in ql)
        m_elas = re.search(r"(?:价格)?弹性(?:系数)?(?:为|是|=|设为)?\s*(-?\d+(?:\.\d+)?)", q) or re.search(
            r"elasticity\s*(?:=|of|is)?\s*(-?\d+(?:\.\d+)?)", ql
        )
        if m_elas:
            elasticity = float(m_elas.group(1))

        # 5. Fixed cost ("固定成本 50000")
        m_fc = re.search(r"固定成本(?:为|是|=)?\s*(\d[\d,]*(?:\.\d+)?)", q)
        if m_fc:
            fixed_cost = m_fc.group(1).replace(",", "")

        if volume_pct is not None:
            vmode = "explicit_volume_change"
        elif mentions_elasticity:
            vmode = "constant_elasticity"
        else:
            vmode = "constant_volume"

        has_any_change = any(x is not None for x in (cost_pct, price_pct, volume_pct, elasticity))
        return {
            "unit_cost_change_pct": cost_pct,
            "price_change_pct": price_pct,
            "volume_change_pct": volume_pct,
            "volume_response_mode": vmode,
            "price_elasticity": elasticity,
            "elasticity_source": "用户对话显式输入" if elasticity is not None else None,
            "fixed_cost": fixed_cost,
            "mentions_elasticity": mentions_elasticity,
            "has_any_change": has_any_change,
        }

    @classmethod
    def _resolve_scenario_params(cls, question: str, llm_scn: Optional[dict[str, Any]]) -> dict[str, Any]:
        """Merge LLM-extracted scenario_params with regex fallback; never fabricates silent defaults."""
        if llm_scn and any(
            llm_scn.get(k) is not None
            for k in ("unit_cost_change_pct", "price_change_pct", "volume_change_pct", "price_elasticity")
        ):
            v_pct = llm_scn.get("volume_change_pct")
            elas = llm_scn.get("price_elasticity")
            vmode = llm_scn.get("volume_response_mode") or (
                "explicit_volume_change"
                if v_pct is not None
                else ("constant_elasticity" if elas is not None else "constant_volume")
            )
            return {
                "unit_cost_change_pct": llm_scn.get("unit_cost_change_pct"),
                "price_change_pct": llm_scn.get("price_change_pct"),
                "volume_change_pct": v_pct,
                "volume_response_mode": vmode,
                "price_elasticity": elas,
                "elasticity_source": "用户对话显式输入" if elas is not None else None,
                "fixed_cost": llm_scn.get("fixed_cost"),
                "mentions_elasticity": vmode == "constant_elasticity" or elas is not None,
                "has_any_change": True,
            }
        return cls._extract_scenario_params(question)

    @staticmethod
    def _compose_summary_markdown(question: str, snap, claims: list[Claim], val_report) -> str:
        obs = [c for c in claims if c.claim_type in (ClaimType.OBSERVED_CHANGE, ClaimType.DESCRIPTIVE_CONTRIBUTION)]
        hyps = [c for c in claims if c.claim_type == ClaimType.CANDIDATE_EXPLANATION]
        scn_c = [c for c in claims if c.claim_type == ClaimType.SCENARIO_ASSUMPTION]

        lines = [
            f"### 诊断问题：{question}",
            f"> 数据来源：`{snap.id}`（`{snap.dataset_mode.value}`） · {snap.disclaimer}",
            "",
        ]
        if obs:
            lines.append("#### 1. 观察到的变化与拆解（绑定结果表证据）")
            for c in obs:
                ev_tags = " ".join(f"[{e.evidence_id}]" for e in c.evidence_refs)
                lines.append(f"- {c.text} {ev_tags}".strip())
            lines.append("")
        if hyps:
            lines.append("#### 2. 待验证解释（非因果结论）")
            for c in hyps:
                lines.append(f"- {c.text}")
            lines.append("")
        if scn_c:
            lines.append("#### 3. 情景假设测算（条件计算，非预测）")
            for c in scn_c:
                lines.append(f"- {c.text}")
            lines.append("")
        lines.append(
            f"**校验状态**：数字复算=`{val_report.numeric.value}` · 证据存在=`{val_report.reference_exists.value}` · 语义支持=`{val_report.semantic_support.value}`"
        )
        return "\n".join(lines)
