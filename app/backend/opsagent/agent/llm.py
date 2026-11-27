"""Pluggable OpenAI-compatible LLM adapter for structured intent parsing, dynamic step planning, and prose composition.

Design boundaries (per 02_技术架构与接口.md & 01_产品与交互设计.md):
- Never calculates metrics itself; only outputs validated JSON intents/patches, next-step choices
  from a closed whitelist of registered deterministic tools, or narrative summaries grounded strictly
  in persisted EvidenceRefs (which are then independently verified by EvidenceVerifier).
- Honest mode reporting: when no API key / injected client is configured, `available` is False
  and callers explicitly report `planner_mode="deterministic_heuristic"`.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Optional


@dataclass
class LLMUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_ms: float = 0.0
    model: str = ""
    errors: list[str] = field(default_factory=list)


class LLMPlannerClient:
    """Thin, schema-constrained wrapper over OpenAI-compatible chat completions."""

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        completion_fn: Optional[Callable[[list[dict[str, str]], bool], str]] = None,
    ):
        self.api_key = api_key or os.environ.get("OPSAGENT_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
        self.base_url = base_url or os.environ.get("OPSAGENT_LLM_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
        self.model = model or os.environ.get("OPSAGENT_LLM_MODEL") or "gpt-4o-mini"
        self._completion_fn = completion_fn
        self._sdk_client = None
        if self._completion_fn is None and self.api_key:
            try:
                from openai import OpenAI

                kwargs: dict[str, Any] = {"api_key": self.api_key}
                if self.base_url:
                    kwargs["base_url"] = self.base_url
                self._sdk_client = OpenAI(**kwargs)
            except Exception:
                self._sdk_client = None

    @property
    def available(self) -> bool:
        return self._completion_fn is not None or self._sdk_client is not None

    def _call(self, messages: list[dict[str, str]], *, json_mode: bool = True, usage: Optional[LLMUsage] = None) -> Optional[str]:
        if not self.available:
            return None
        t0 = time.perf_counter()
        try:
            if self._completion_fn is not None:
                text = self._completion_fn(messages, json_mode)
                if usage is not None:
                    usage.calls += 1
                    usage.model = self.model
                    usage.total_ms += (time.perf_counter() - t0) * 1000
                return text

            kwargs: dict[str, Any] = {
                "model": self.model,
                "messages": messages,
                "temperature": 0.0,
            }
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            resp = self._sdk_client.chat.completions.create(**kwargs)
            text = (resp.choices[0].message.content or "").strip()
            if usage is not None:
                usage.calls += 1
                usage.model = self.model
                usage.total_ms += (time.perf_counter() - t0) * 1000
                if getattr(resp, "usage", None):
                    usage.prompt_tokens += int(resp.usage.prompt_tokens or 0)
                    usage.completion_tokens += int(resp.usage.completion_tokens or 0)
            return text
        except Exception as exc:
            if usage is not None:
                usage.errors.append(f"{type(exc).__name__}: {exc}")
            return None

    def parse_intent_and_patch(
        self,
        *,
        question: str,
        current_context: dict[str, Any],
        allowed_dimensions: list[str],
        allowed_metrics: list[str],
        dimension_values: Optional[dict[str, list[str]]] = None,
        usage: Optional[LLMUsage] = None,
    ) -> Optional[dict[str, Any]]:
        """Parse free-form user question into validated intent & context patch JSON."""
        sys_prompt = (
            "你是经营分析诊断工作台的语义解析器。只输出合法 JSON 对象，字段如下：\n"
            '{"intent": "margin_target_diagnosis|sales_variance_diagnosis|drill_and_variance|scenario_simulation|inventory_diagnosis|online_customer_diagnosis", '
            '"metrics": ["<registered_metric_id>"] | null, '
            '"filters_add": [{"dimension": "<registered_dim>", "value": "<val>"}], '
            '"filters_remove": ["<registered_dim>"], '
            '"clear_filters": false, '
            '"group_by": ["<registered_dim>"] | null, '
            '"period_explicit": {"start": "YYYY-MM-DD", "end_exclusive": "YYYY-MM-DD"} | null, '
            '"period_shift": "none|previous_year_same_period|previous_period", '
            '"comparison_kind": "none|previous_year_same_period|previous_period|target" | null, '
            '"currency_mode": "single_currency|fx_convert" | null, '
            '"scenario_params": {"unit_cost_change_pct": float|null, "price_change_pct": float|null, '
            '"volume_change_pct": float|null, "volume_response_mode": "constant_volume|explicit_volume_change|constant_elasticity"|null, '
            '"price_elasticity": float|null, "fixed_cost": string|null} | null, '
            '"needs_clarification": false, "clarification_question": null}\n'
            f"允许维度白名单：{allowed_dimensions}\n允许指标白名单：{allowed_metrics}\n"
            "规则：\n"
            "1. 当用户表达切换指标（如“换成看收入”“只看销量”“看毛利率”）时，填入 metrics 白名单 ID；未提及则置 null。\n"
            "2. 当用户表达“换成去年同期/切到上一期”时，填入 period_shift；当表达“换成环比/同比对比”时，填入 comparison_kind。\n"
            "3. 当用户给出明确时间窗（如“2009年Q3”“2009年11月”“2009年10月15日到11月15日”）时，填入左闭右开 period_explicit。\n"
            "4. 若用户明确要求汇总多个币种/全部币种（如“全部币种”“包含 USD 和 EUR”），设 currency_mode=\"fx_convert\"；若指定单一币种如 USD，设 currency_mode=\"single_currency\"。\n"
            "5. 若为情景测算（intent=scenario_simulation），只提取用户明确给出的变动比例（如降价10%=-0.10、销量增加20%=0.20）；"
            "严禁替用户臆造默认百分比——若用户未给具体变动幅度，设置 needs_clarification=true 并追问。\n"
            "6. filters_add 的 value 必须严格来自输入 known_dimension_values 中该维度的实际取值；严禁把“批发”“零售”“全渠道”等业务背景词臆造为不存在的筛选条件。\n"
            "7. 只输出白名单内维度与指标，禁止臆造字段或计算任何数字。"
        )
        user_payload: dict[str, Any] = {"question": question, "current_query": current_context.get("query")}
        if dimension_values:
            user_payload["known_dimension_values"] = dimension_values
        user_prompt = json.dumps(user_payload, ensure_ascii=False)
        raw = self._call(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            json_mode=True,
            usage=usage,
        )
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict):
            return None

        # Strict whitelist sanitization across ALL fields
        dim_set = set(allowed_dimensions)
        metric_set = set(allowed_metrics)
        valid_intents = {
            "margin_target_diagnosis",
            "sales_variance_diagnosis",
            "drill_and_variance",
            "scenario_simulation",
            "inventory_diagnosis",
            "online_customer_diagnosis",
        }
        if parsed.get("intent") not in valid_intents:
            parsed["intent"] = None

        if isinstance(parsed.get("metrics"), list):
            dedup_m: list[str] = []
            for m in parsed["metrics"]:
                if isinstance(m, str) and m in metric_set and m not in dedup_m:
                    dedup_m.append(m)
            parsed["metrics"] = dedup_m or None
        else:
            parsed["metrics"] = None

        sanitized_filters: list[dict[str, str]] = []
        for f in parsed.get("filters_add") or []:
            if not (isinstance(f, dict) and f.get("dimension") in dim_set and f.get("value") is not None):
                continue
            dim_name = str(f["dimension"])
            raw_val = str(f["value"]).strip()
            if dimension_values and dim_name in dimension_values and dim_name != "currency":
                allowed_vals = dimension_values[dim_name]
                ci_map = {v.lower(): v for v in allowed_vals}
                if raw_val.lower() in ci_map:
                    sanitized_filters.append({"dimension": dim_name, "value": ci_map[raw_val.lower()]})
                # Drop hallucinated non-existent filter values (e.g. customer_group="Wholesale")
                continue
            sanitized_filters.append({"dimension": dim_name, "value": raw_val})
        parsed["filters_add"] = sanitized_filters
        parsed["filters_remove"] = [
            d for d in (parsed.get("filters_remove") or []) if isinstance(d, str) and d in dim_set
        ]
        parsed["clear_filters"] = bool(parsed.get("clear_filters", False))

        if isinstance(parsed.get("group_by"), list):
            parsed["group_by"] = [d for d in parsed["group_by"] if isinstance(d, str) and d in dim_set] or None
        else:
            parsed["group_by"] = None

        pe = parsed.get("period_explicit")
        if isinstance(pe, dict) and pe.get("start") and pe.get("end_exclusive"):
            try:
                ds = date.fromisoformat(str(pe["start"]))
                de = date.fromisoformat(str(pe["end_exclusive"]))
                parsed["period_explicit"] = {"start": ds.isoformat(), "end_exclusive": de.isoformat()} if ds < de else None
            except ValueError:
                parsed["period_explicit"] = None
        else:
            parsed["period_explicit"] = None

        if parsed.get("period_shift") not in ("none", "previous_year_same_period", "previous_period"):
            parsed["period_shift"] = "none"

        if parsed.get("comparison_kind") not in ("none", "previous_year_same_period", "previous_period", "target"):
            parsed["comparison_kind"] = None

        if parsed.get("currency_mode") not in ("single_currency", "fx_convert"):
            parsed["currency_mode"] = None

        sp = parsed.get("scenario_params")
        if isinstance(sp, dict):
            def _opt_float(v: Any) -> Optional[float]:
                if v is None:
                    return None
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None

            vmode = sp.get("volume_response_mode")
            if vmode not in ("constant_volume", "explicit_volume_change", "constant_elasticity"):
                vmode = None
            parsed["scenario_params"] = {
                "unit_cost_change_pct": _opt_float(sp.get("unit_cost_change_pct")),
                "price_change_pct": _opt_float(sp.get("price_change_pct")),
                "volume_change_pct": _opt_float(sp.get("volume_change_pct")),
                "volume_response_mode": vmode,
                "price_elasticity": _opt_float(sp.get("price_elasticity")),
                "fixed_cost": str(sp["fixed_cost"]) if sp.get("fixed_cost") is not None else None,
            }
        else:
            parsed["scenario_params"] = None

        return parsed

    def decide_next_step(
        self,
        *,
        question: str,
        executed_actions: list[str],
        observations: list[dict[str, Any]],
        allowed_next_actions: list[dict[str, Any]],
        remaining_budget: int,
        usage: Optional[LLMUsage] = None,
    ) -> Optional[dict[str, Any]]:
        """Choose the next deterministic diagnostic step (or stop) based on observed intermediate evidence."""
        sys_prompt = (
            "你是经营诊断执行规划器。根据当前已经执行的步骤和真实观察到的统计摘要，决定下一步动作。\n"
            '只输出 JSON：{"decision": "execute"|"compose", "action": "<allowed_action_name>"|null, '
            '"dimension": "<dim>"|null, "focus_filter": {"dimension": "...", "value": "..."}|null, "reason": "<一句简短理由>"}\n'
            "原则：\n"
            "1. 若用户问题明确要求拆解原因、大区/门店、量价成本（PVC）、产品结构（Mix）或排查库存风险线索，且候选动作列表中仍有尚未执行的相关步骤，必须继续选择 execute 覆盖这些关键分析，不要过早停止。\n"
            "2. 聚焦贡献最集中的 1-2 个分支，禁止穷举所有维度组合；若用户只问单一指标汇总或所有相关步骤均已完成、或预算不足，再选择 compose。"
        )
        user_prompt = json.dumps(
            {
                "question": question,
                "executed_actions": executed_actions,
                "observations": observations,
                "allowed_next_actions": allowed_next_actions,
                "remaining_budget": remaining_budget,
            },
            ensure_ascii=False,
            default=str,
        )
        raw = self._call(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            json_mode=True,
            usage=usage,
        )
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def compose_narrative(
        self,
        *,
        question: str,
        claims: list[dict[str, Any]],
        evidence_refs: list[dict[str, Any]],
        dataset_disclaimer: str,
        context_query: Optional[dict[str, Any]] = None,
        intent: str = "",
        scope_summary: Optional[dict[str, Any]] = None,
        usage: Optional[LLMUsage] = None,
    ) -> Optional[str]:
        """Generate direct, task-adapted executive prose grounded strictly in verified claims & EvidenceRefs."""
        task_guidance = {
            "scenario_simulation": (
                "任务类型=情景测算：首句必须直接回答用户最关心的结论——毛利可改善/变动多少、"
                "若输入包含目标缺口影响(target_gap_impact)必须明确给出填补缺口比例、剩余缺口金额及能否完成目标；"
                "随后简洁交代测算后毛利率与关键前提假设（销量/价格/成本变动）。不要照念无关历史数据。"
            ),
            "margin_target_diagnosis": (
                "任务类型=毛利目标诊断：首句直接概括核心结论（总收入/毛利与目标缺口及最主要拖累维度）。"
                "随后清晰分开两个不同比较口径：\n"
                "  - 目标缺口口径（实绩 vs 目标）：指出拖累最集中的品类、大区或门店及其缺口金额；\n"
                "  - 同比变动口径（本期 vs 去年同期）：直接用清晰的经营语言说明量价成本（PVC）与产品结构（Shapley Mix/Price）的账面描述性贡献，不要把同比拆解混同为目标缺口拆解。\n"
                "不要把所有“为什么”都退回“待验证问题”，也不要把补数据建议写进情景假设。"
            ),
            "drill_and_variance": (
                "任务类型=单查或追问拆解：首句直接给出当前范围、期间、比较基准下的核心指标结果与主要贡献项；"
                "结构简明直接，不需要凑齐多段完整报告结构。"
            ),
            "sales_variance_diagnosis": (
                "任务类型=业绩变动拆解：首句直接回答变动总额与主要驱动项；如有量价成本或结构拆解，直接说明账面贡献结构。"
            ),
            "inventory_diagnosis": (
                "任务类型=库存排查：直接汇报期末库存与安全库存风险线索，并说明库存快照不能直接等同因果销量损失。"
            ),
            "online_customer_diagnosis": (
                "任务类型=在线客户分析：明确限定为在线销售（FactOnlineSales）范围，直接汇报核心客群指标结果。"
            ),
        }.get(intent, "首句直接回答用户问题，给出核心结果与主要驱动项，结构简洁清晰。")

        # Sanitize inputs: NEVER leak internal IDs (claim_id / result_id / snapshot_id) into the narrative prompt!
        citable_ids = list(
            dict.fromkeys(
                str(e.get("evidence_id"))
                for e in evidence_refs
                if isinstance(e, dict) and e.get("evidence_id")
            )
        )
        sanitized_claims = [
            {
                "kind": c.get("claim_type"),
                "text": c.get("text"),
                "citable_ids": [
                    e.get("evidence_id")
                    for e in (c.get("evidence_refs") or [])
                    if isinstance(e, dict) and e.get("evidence_id")
                ],
            }
            for c in claims
            if isinstance(c, dict)
        ]
        sanitized_evs = [
            {
                "evidence_id": e.get("evidence_id"),
                "column": e.get("column"),
                "row_key": e.get("row_key") or {},
                "value": e.get("value"),
                "unit": e.get("unit"),
                "calculation_rule": e.get("calculation_rule"),
            }
            for e in evidence_refs
            if isinstance(e, dict) and e.get("evidence_id")
        ]

        sys_prompt = (
            "你是资深经营分析助手，请严格依据提供的已验证事实（verified_claims）、可引用证据白名单（citable_evidence_ids / evidence_refs）与查询上下文撰写简洁、直接的中文结论：\n"
            "1. 【首句直答】第一句话必须直接回答用户问的核心问题，明确口径（指标中文名、分析范围、期间与比较基准），禁止泛泛开场或照念工具日志。\n"
            f"2. 【按任务组织】{task_guidance}\n"
            "3. 【只选相关证据、不硬凑栏目】只引用与本轮问题直接相关的论断与证据，不要为了格式硬凑“观察/解释/情景”三段；没有情景测算就不要写情景段。\n"
            "4. 【讲清经营解释、集中提示边界】量价成本（PVC）与 Shapley 结构拆解能够清楚解释账面变动由哪几项驱动，请明确表述其描述性贡献；"
            "仅对未经数据验证的业务机制（如促销效率、真实缺货损失）保留不确定性。边界说明在文末集中用一句简短提示交代即可，不要每条机械重复“不构成因果”。\n"
            "5. 【错误前提纠偏】仅当实测数据与用户前提明显矛盾（如声称毛利目标已超额完成而实绩未达标，或要求用库存/促销快照证明具体金额因果损失）时，"
            "在首句直接纠正前提并给出实测数据；正常查询与追问不要无端否定上下文。\n"
            "6. 【逐段精准引用、严禁编造编号】\n"
            "   - 方括号引用只允许使用 citable_evidence_ids 白名单中的 [EV_...] 编号；严禁引用任何不在白名单中的编号；\n"
            "   - 没有对应证据编号的定性提示（如“当前未见安全库存负缺口”）直接自然陈述即可，不要加任何方括号编号；\n"
            "   - 每一段/每一条中的每个数字都必须在**同一段**附上它实际对应的 [EV_...] 编号（允许在“下降/缺口/仍差”等负向语境下写正数幅值，但严禁自行换算成万元/百万或编造新数字）；使用无序项目符号（-）而非 1./2./3. 编号。"
        )
        user_prompt = json.dumps(
            {
                "question": question,
                "intent": intent or "general",
                "scope_summary": scope_summary,
                "verified_context_query": context_query,
                "citable_evidence_ids": citable_ids,
                "verified_claims": sanitized_claims,
                "evidence_refs": sanitized_evs,
                "dataset_disclaimer": dataset_disclaimer,
            },
            ensure_ascii=False,
            default=str,
        )
        return self._call(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            json_mode=False,
            usage=usage,
        )

    def repair_narrative_citations(
        self,
        *,
        question: str,
        failed_paragraphs: list[dict[str, Any]],
        evidence_refs: list[dict[str, Any]],
        usage: Optional[LLMUsage] = None,
    ) -> Optional[dict[int, str]]:
        """Targeted one-shot citation/format repair for ONLY failed paragraphs (returns {index: fixed_text})."""
        citable_ids = [e.get("evidence_id") for e in evidence_refs if isinstance(e, dict) and e.get("evidence_id")]
        sanitized_evs = [
            {
                "evidence_id": e.get("evidence_id"),
                "column": e.get("column"),
                "row_key": e.get("row_key") or {},
                "value": e.get("value"),
                "unit": e.get("unit"),
            }
            for e in evidence_refs
            if isinstance(e, dict) and e.get("evidence_id")
        ]
        sys_prompt = (
            "你是经营分析摘要的引用格式修复器。只修复下方校验失败的段落，保持原意简洁准确。\n"
            '严格输出合法 JSON 对象：{"repairs": [{"index": <int>, "text": "<修复后的单行段落>"}]}\n'
            "规则：\n"
            "1. 方括号引用只能使用 citable_evidence_ids 白名单内的 [EV_...] 编号，严禁使用任何其他编号。\n"
            "2. 若段落不含数字（纯定性说明），直接去掉无效方括号编号即可。\n"
            "3. 若段落包含数字，必须确保该段内的每个数字都与本段所引用的 [EV_...] 原值及实体一致，不得新增或篡改数字。"
        )
        user_prompt = json.dumps(
            {
                "question": question,
                "citable_evidence_ids": citable_ids,
                "evidence_refs": sanitized_evs,
                "failed_paragraphs": [
                    {
                        "index": p["index"],
                        "text": p["text"],
                        "reasons": p["reasons"],
                    }
                    for p in failed_paragraphs
                ],
            },
            ensure_ascii=False,
            default=str,
        )
        raw = self._call(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            json_mode=True,
            usage=usage,
        )
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        repairs = parsed.get("repairs") if isinstance(parsed, dict) else None
        if not isinstance(repairs, list):
            return None
        out: dict[int, str] = {}
        for item in repairs:
            if isinstance(item, dict) and isinstance(item.get("index"), int) and isinstance(item.get("text"), str):
                cleaned = item["text"].strip()
                if cleaned:
                    out[item["index"]] = cleaned
        return out or None
