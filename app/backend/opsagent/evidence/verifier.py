"""Independent Evidence Resolution & Strict Numeric Recomputation Engine.

Zero bypasses:
- Removes string-matching shortcuts (never trusts text inside `calculation_rule`!).
- Independently recomputes `cell`, `difference` (col_a - col_b), and `ratio` (col_a / col_b)
  directly from persisted rows/totals on disk via exact Decimal arithmetic.
- Verifies EVERY claim's `numeric_value` AND every business numeric literal inside quantitative
  claim text (including small numbers < 10 and percentages!) against independently verified values.
- Binds `content_hash` across the entire AnalysisBundle so any post-audit edit invalidates export.
"""
from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from opsagent import EXECUTION_VERSION
from opsagent.artifacts import ArtifactStore
from opsagent.catalog.normalization import safe_divide, to_decimal
from opsagent.contracts import (
    AnalysisBundle,
    ChartSpec,
    Claim,
    ClaimType,
    EvidenceRef,
    ValidationItem,
    ValidationReport,
    ValidationStatus,
)

# Detect inline citation tags like [D999] or [EV_001]
_INLINE_TAG_RE = re.compile(r"\[([A-Za-z][A-Za-z0-9_\-]{1,32})\]")
# Strip date/period tokens & bracketed IDs before extracting business numbers from claim text
# Use ASCII-only boundaries so Chinese-adjacent dates like "绑定2009-Q4结果" are recognized cleanly.
_DATE_OR_QUARTER_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:19|20)\d{2}(?:-\d{2}(?:-\d{2})?|-Q[1-4]|年Q[1-4]|年\d{1,2}月?)?(?![A-Za-z0-9_])"
)
_ID_TOKEN_RE = re.compile(r"\[[^\]]+\]|\b(?:res|bnd|diag|scn|clm|EV|thr|run)_[A-Za-z0-9_]+\b")
_NUM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])-?\d[\d,]*(?:\.\d+)?(?:\s*%|(?:\s*pp\b))?")
_NEG_CUE_RE = re.compile(
    r"(?:下降|降低|减少|降价|缺口|仍差|还差|差额|亏损|下滑|拖累|压缩|收窄|低于|拉低|缩减|降本|降幅|跌幅|负|drop|down|decrease|shortfall|gap|below|decline|cut|reduce)\s*[约近达为是]?\s*$",
    re.IGNORECASE,
)


class EvidenceVerifier:
    """Deterministically resolves EvidenceRefs and independently recomputes all values."""

    def __init__(self, store: ArtifactStore):
        self.store = store

    def _flatten_derived_artifact(
        self,
        kind: str,
        data: dict[str, Any],
        expected_snapshot_id: str,
    ) -> tuple[bool, Optional[dict[str, Any]], str]:
        if data.get("snapshot_id") != expected_snapshot_id:
            return False, None, f"Snapshot mismatch for derived artifact: expected '{expected_snapshot_id}', got '{data.get('snapshot_id')}'."
        if kind == "diagnostic_result":
            if not data.get("residual_within_tolerance", True):
                return False, None, f"Diagnostic '{data.get('diagnostic_id')}' failed residual tolerance check."
            src_ids = data.get("source_result_ids") or []
            if not src_ids:
                return False, None, f"Diagnostic '{data.get('diagnostic_id')}' has no source_result_ids."
            for sid in src_ids:
                loaded = self.store.load_result(sid)
                if loaded is None or (loaded.get("result") or {}).get("snapshot_id") != expected_snapshot_id:
                    return False, None, f"Diagnostic source result '{sid}' missing or snapshot mismatch."
            rec = {k: str(v) for k, v in self._flatten_dict_nums(data.get("summary") or {}).items()}
            return True, rec, "ok_derived_diagnostic"
        if kind == "scenario_result":
            if data.get("status") != "ok":
                return False, None, f"Scenario '{data.get('scenario_id')}' status is '{data.get('status')}'."
            base_rid = str(data.get("baseline_result_id") or "")
            if base_rid.startswith("res_"):
                loaded = self.store.load_result(base_rid)
                if loaded is None or (loaded.get("result") or {}).get("snapshot_id") != expected_snapshot_id:
                    return False, None, f"Scenario baseline result '{base_rid}' missing or snapshot mismatch."
            flat: dict[str, Any] = {}
            for sec in ("baseline_metrics", "scenario_metrics", "deltas", "target_gap_impact"):
                sub = data.get(sec)
                if isinstance(sub, dict):
                    for k, v in self._flatten_dict_nums(sub).items():
                        flat[f"{sec}.{k}"] = str(v)
            for asm in data.get("assumptions_used") or []:
                if isinstance(asm, dict) and asm.get("variable") and asm.get("value") is not None:
                    d_asm = to_decimal(asm.get("value"))
                    if d_asm is not None:
                        flat[f"assumptions.{asm['variable']}"] = str(d_asm)
            return True, flat, "ok_derived_scenario"
        return False, None, f"Unsupported derived artifact kind '{kind}'."

    def _locate_record(
        self,
        ref: EvidenceRef,
        bundle_derived: Optional[dict[str, tuple[str, dict[str, Any]]]] = None,
    ) -> tuple[bool, Optional[dict[str, Any]], str]:
        loaded = self.store.load_result(ref.result_id)
        if not loaded:
            # Check persisted derived diagnostic/scenario artifacts on disk first, then bundle-scoped derived objects
            derived = self.store.load_derived(ref.result_id)
            if derived and isinstance(derived.get("data"), dict):
                return self._flatten_derived_artifact(str(derived.get("kind") or ""), derived["data"], ref.snapshot_id)
            if bundle_derived and ref.result_id in bundle_derived:
                dkind, ddata = bundle_derived[ref.result_id]
                return self._flatten_derived_artifact(dkind, ddata, ref.snapshot_id)
            return False, None, f"Result artifact '{ref.result_id}' does not exist."

        res_meta = loaded.get("result") or {}
        if res_meta.get("snapshot_id") != ref.snapshot_id:
            return (
                False,
                None,
                f"Snapshot mismatch for {ref.result_id}: expected '{ref.snapshot_id}', stored '{res_meta.get('snapshot_id')}'.",
            )

        rows: list[dict[str, Any]] = loaded.get("rows") or []
        totals: dict[str, Any] = res_meta.get("totals") or {}

        if not ref.row_key or ref.row_key == {"_scope": "total"}:
            merged: dict[str, Any] = {}
            if len(rows) == 1:
                merged.update(rows[0])
            merged.update(totals)
            if not merged:
                return False, None, f"Result '{ref.result_id}' has no rows or totals."
            return True, merged, "ok_totals"

        for row in rows:
            if all(str(row.get(k)) == str(v) for k, v in ref.row_key.items()):
                return True, row, "ok_row"

        return False, None, f"Row matching key {ref.row_key} not found in result '{ref.result_id}'."

    def recompute_evidence_value(
        self,
        ref: EvidenceRef,
        bundle_derived: Optional[dict[str, tuple[str, dict[str, Any]]]] = None,
    ) -> tuple[bool, Optional[Decimal], dict[str, Decimal], str]:
        """Independently compute the true Decimal value of an EvidenceRef from persisted artifact data."""
        found, rec, detail = self._locate_record(ref, bundle_derived=bundle_derived)
        if not found or rec is None:
            return False, None, {}, detail

        # Collect all numeric values present in this verified record (for secondary text cross-checks)
        record_nums: dict[str, Decimal] = {}
        for k, v in rec.items():
            d = to_decimal(v)
            if d is not None:
                record_nums[k] = d

        if ref.operation == "difference":
            if len(ref.operand_columns) != 2:
                return False, None, record_nums, "operation='difference' requires exactly 2 operand_columns."
            c_a, c_b = ref.operand_columns
            if c_a not in rec or c_b not in rec:
                return False, None, record_nums, f"Operand columns {ref.operand_columns} missing from record."
            raw_a, raw_b = rec[c_a], rec[c_b]
            # In FULL OUTER JOIN comparisons (e.g. closed stores / new SKUs), one period may be SQL NULL (= 0).
            if raw_a is None and raw_b is None:
                return False, None, record_nums, f"Both operands are NULL in {ref.operand_columns}."
            va = Decimal("0") if raw_a is None else to_decimal(raw_a)
            vb = Decimal("0") if raw_b is None else to_decimal(raw_b)
            if va is None or vb is None:
                return False, None, record_nums, f"Non-numeric operands in {ref.operand_columns}."
            return True, va - vb, record_nums, "ok_recomputed_difference"

        if ref.operation == "ratio":
            if len(ref.operand_columns) != 2:
                return False, None, record_nums, "operation='ratio' requires exactly 2 operand_columns."
            c_n, c_d = ref.operand_columns
            if c_n not in rec or c_d not in rec:
                return False, None, record_nums, f"Operand columns {ref.operand_columns} missing from record."
            vn = to_decimal(rec[c_n])
            vd = to_decimal(rec[c_d])
            if vn is None or vd is None or vd == 0:
                return False, None, record_nums, f"Invalid ratio operands in {ref.operand_columns}."
            return True, safe_divide(vn, vd, scale=6), record_nums, "ok_recomputed_ratio"

        # Default: direct cell lookup
        if ref.column not in rec:
            return False, None, record_nums, f"Column '{ref.column}' not found in matched record of '{ref.result_id}'."
        return True, to_decimal(rec[ref.column]), record_nums, detail

    # Keep backwards-compatible alias
    def resolve_evidence_cell(self, ref: EvidenceRef) -> tuple[bool, Optional[Decimal], str]:
        ok, val, _, detail = self.recompute_evidence_value(ref)
        return ok, val, detail

    @staticmethod
    def _extract_text_numbers(text: str) -> list[tuple[Decimal, bool, str, bool]]:
        """Extract all numeric literals from claim prose, returning (Decimal, is_percent_or_pp, raw_str, neg_cue)."""
        cleaned = _ID_TOKEN_RE.sub(" ", text or "")
        cleaned = _DATE_OR_QUARTER_RE.sub(" ", cleaned)
        out: list[tuple[Decimal, bool, str, bool]] = []
        for m in _NUM_TOKEN_RE.finditer(cleaned):
            raw = m.group(0).strip()
            is_pct = raw.endswith("%") or raw.lower().endswith("pp")
            num_part = re.sub(r"(?:%|pp)$", "", raw, flags=re.IGNORECASE).strip().replace(",", "")
            dec = to_decimal(num_part)
            if dec is not None:
                prefix = cleaned[max(0, m.start() - 16) : m.start()]
                neg_cue = bool(_NEG_CUE_RE.search(prefix))
                out.append((dec, is_pct, raw, neg_cue))
        return out

    @staticmethod
    def _infer_unit(col_name: str, explicit_unit: Optional[str] = None) -> str:
        """Classify column unit strictly into ratio (0-1), percent (0-100), or scalar (currency/units)."""
        if explicit_unit:
            u = explicit_unit.strip().lower()
            if u in ("ratio", "percent", "percentage_points", "currency", "units", "orders", "customers", "days"):
                return u
        low = (col_name or "").lower()
        if low.endswith("_pp") or low.endswith("delta_pp"):
            return "percentage_points"
        if any(tok in low for tok in ("margin", "attainment", "pct", "rate", "share", "ratio")):
            return "ratio"
        return "currency"

    @staticmethod
    def _value_matches_pool(
        val: Decimal,
        is_pct: bool,
        pool: list[tuple[Decimal, str]],
        money_tol: Decimal,
        ratio_tol: Decimal,
        neg_cue: bool = False,
    ) -> bool:
        """Check whether a number extracted from text matches any independently verified value.

        Strict unit separation:
        - When text token has `%` or `pp` (`is_pct=True`):
          * `ratio` (0-1 stored form, e.g. 0.40) ONLY matches `val / 100 ≈ ref_val` (so 40% passes, 0.4% FAILS!).
          * `percent` / `percentage_points` (explicitly pre-scaled 0-100 form) ONLY matches `val ≈ ref_val`.
          * Non-percentage units (`currency`, `units`, `orders`, etc.) NEVER match a `%`/`pp` token.
        - When text token has NO `%` or `pp` (`is_pct=False`):
          * `percent` / `percentage_points` refs are skipped (must carry `%`/`pp` in prose).
          * `ratio` refs match only raw decimal form within `ratio_tol` (never 100x scaled without `%`).
          * Scalar refs (`currency`, `units`, etc.) match within `money_tol` (or ±1.0 for rounded display of |ref| >= 100).
        - Natural Chinese negative phrasing (e.g. "下降 5%", "仍差 80,576.05", "缺口 303,450"):
          * ONLY when `neg_cue=True` and `val > 0` and `ref_val < 0`, allows matching against `abs(ref_val)`
            under the exact same strict unit and tolerance rules.
        """
        for ref_val, ref_unit in pool:
            if is_pct:
                if ref_unit == "ratio":
                    if abs(val / Decimal("100") - ref_val) <= Decimal("0.002"):
                        return True
                    if neg_cue and val > 0 and ref_val < 0 and abs(val / Decimal("100") - abs(ref_val)) <= Decimal("0.002"):
                        return True
                elif ref_unit in ("percent", "percentage_points"):
                    if abs(val - ref_val) <= Decimal("0.2"):
                        return True
                    if neg_cue and val > 0 and ref_val < 0 and abs(val - abs(ref_val)) <= Decimal("0.2"):
                        return True
                continue
            if ref_unit in ("percent", "percentage_points"):
                continue
            tol = ratio_tol if ref_unit == "ratio" else max(money_tol, Decimal("0.05"))
            if abs(val - ref_val) <= tol:
                return True
            if ref_unit != "ratio" and abs(ref_val) >= Decimal("100") and abs(val - ref_val) <= Decimal("1.0"):
                return True
            if neg_cue and val > 0 and ref_val < 0:
                if abs(val - abs(ref_val)) <= tol:
                    return True
                if ref_unit != "ratio" and abs(ref_val) >= Decimal("100") and abs(val - abs(ref_val)) <= Decimal("1.0"):
                    return True
        return False

    def verify_chart_binding(self, chart: ChartSpec, expected_snapshot_id: str) -> tuple[bool, str]:
        """Independently verify that a ChartSpec's bound result_id was actually computed from chart.query."""
        if not chart.result_id:
            return False, f"图表 '{chart.chart_id}' 未绑定有效的 result_id。"
        loaded = self.store.load_result(chart.result_id)
        if not loaded or not loaded.get("result"):
            return False, f"图表 '{chart.chart_id}' 绑定的结果 '{chart.result_id}' 在 ArtifactStore 中不存在。"
        res_meta = loaded["result"]
        stored_snap = res_meta.get("snapshot_id")
        if chart.query.snapshot_id != expected_snapshot_id or stored_snap != expected_snapshot_id:
            return (
                False,
                f"图表 '{chart.chart_id}' 快照不一致：bundle={expected_snapshot_id}, "
                f"chart.query={chart.query.snapshot_id}, result({chart.result_id})={stored_snap}。",
            )

        stored_mv: dict[str, str] = res_meta.get("metric_versions") or {}
        if stored_mv:
            if set(chart.query.metrics) != set(stored_mv.keys()):
                return (
                    False,
                    f"图表 '{chart.chart_id}' 声明指标 {chart.query.metrics} 与结果 '{chart.result_id}' 实际指标 {list(stored_mv.keys())} 不匹配。",
                )
            eff_mv = chart.query.metric_versions or {m: stored_mv[m] for m in chart.query.metrics}
        else:
            eff_mv = chart.query.metric_versions

        exec_ver = res_meta.get("execution_version") or EXECUTION_VERSION
        expected_hash = chart.query.model_copy(update={"metric_versions": eff_mv}).compute_hash(exec_ver)
        stored_hash = res_meta.get("query_hash")
        if stored_hash and expected_hash != stored_hash:
            stored_q = loaded.get("query") or {}
            stored_period = stored_q.get("period")
            detail_extra = (
                f"（chart.period=[{chart.query.period.start},{chart.query.period.end_exclusive}), "
                f"result.period={stored_period}）"
                if stored_period
                else ""
            )
            return (
                False,
                f"图表 '{chart.chart_id}' 声明的查询范围与绑定结果 '{chart.result_id}' 不匹配"
                f"（expected_hash={expected_hash[:12]}, result_hash={stored_hash[:12]}）{detail_extra}，禁止错配导出。",
            )
        return True, "ok_chart_binding"

    def verify_bundle(
        self,
        bundle: AnalysisBundle,
        *,
        expected_content_hash: Optional[str] = None,
        money_tolerance: Decimal = Decimal("0.05"),
        ratio_tolerance: Decimal = Decimal("0.001"),
    ) -> ValidationReport:
        items: list[ValidationItem] = []
        blocking: list[str] = []

        actual_hash = bundle.compute_content_hash()
        if expected_content_hash is not None and expected_content_hash != actual_hash:
            msg = (
                f"内容哈希不匹配（expected={expected_content_hash[:12]}, actual={actual_hash[:12]}）："
                "正文或结果在审计后被修改，旧校验结果已失效，必须重新校验。"
            )
            items.append(
                ValidationItem(
                    check_name="content_hash_binding",
                    category="delivery_quality",
                    status=ValidationStatus.FAIL,
                    blocking=True,
                    message=msg,
                )
            )
            blocking.append(msg)

        registered_ev_ids: set[str] = {ev.evidence_id for ev in bundle.evidence_refs}
        for clm in bundle.claims:
            for ev in clm.evidence_refs:
                registered_ev_ids.add(ev.evidence_id)

        ref_failures = 0
        num_failures = 0
        semantic_failures = 0
        checked_refs = 0
        checked_nums = 0

        # 1. Independently verify every EvidenceRef against persisted ArtifactStore rows
        all_refs: list[tuple[str, EvidenceRef]] = [("bundle", ev) for ev in bundle.evidence_refs]
        for clm in bundle.claims:
            for ev in clm.evidence_refs:
                all_refs.append((clm.claim_id, ev))

        def _ev_cache_key(e: EvidenceRef) -> tuple[str, str, str, str]:
            rk = "|".join(f"{k}={v}" for k, v in sorted((e.row_key or {}).items()))
            return (e.evidence_id, e.result_id, rk, e.column)

        bundle_derived: dict[str, tuple[str, dict[str, Any]]] = {}
        for diag in bundle.diagnostics:
            bundle_derived[diag.diagnostic_id] = ("diagnostic_result", diag.model_dump(mode="json"))
        for scn in bundle.scenarios:
            bundle_derived[scn.scenario_id] = ("scenario_result", scn.model_dump(mode="json"))

        recomputed_cache: dict[tuple[str, str, str, str], tuple[Optional[Decimal], dict[str, Decimal], str, str]] = {}
        for owner, ev in all_refs:
            checked_refs += 1
            exists, stored_val, rec_nums, detail = self.recompute_evidence_value(ev, bundle_derived=bundle_derived)
            recomputed_cache[_ev_cache_key(ev)] = (stored_val, rec_nums, ev.unit, detail)
            if not exists:
                ref_failures += 1
                msg = f"[{owner}] 证据引用 '{ev.evidence_id}' 无法定位真实数据：{detail}"
                items.append(
                    ValidationItem(
                        check_name=f"evidence_ref:{ev.evidence_id}",
                        category="reference_exists",
                        status=ValidationStatus.FAIL,
                        blocking=True,
                        message=msg,
                    )
                )
                blocking.append(msg)
                continue

            if ev.value is not None and stored_val is not None:
                checked_nums += 1
                claimed_val = to_decimal(ev.value)
                tol = ratio_tolerance if ev.unit == "ratio" else money_tolerance
                if claimed_val is None or abs(claimed_val - stored_val) > tol:
                    num_failures += 1
                    msg = (
                        f"[{owner}] 证据 '{ev.evidence_id}' 独立复算不一致（op={ev.operation}）："
                        f"声明值={ev.value}, 独立复算实值={stored_val} (容差={tol})。"
                    )
                    items.append(
                        ValidationItem(
                            check_name=f"numeric_recompute:{ev.evidence_id}",
                            category="numeric",
                            status=ValidationStatus.FAIL,
                            blocking=True,
                            message=msg,
                        )
                    )
                    blocking.append(msg)

        # 2. Build audited per-diagnostic claim pools (ONLY for claims originating from verified Diagnostics
        # whose source_result_ids exist on disk and pass residual checks — never a global grab-bag!)
        diag_claim_pools: dict[str, list[tuple[Decimal, str]]] = {}
        for diag in bundle.diagnostics:
            sources_ok = bool(diag.source_result_ids) and all(
                (loaded := self.store.load_result(src_id)) is not None
                and (loaded.get("result") or {}).get("snapshot_id") == bundle.snapshot_id
                for src_id in diag.source_result_ids
            )
            if sources_ok and diag.residual_within_tolerance:
                d_pool: list[tuple[Decimal, str]] = [
                    (v, self._infer_unit(k)) for k, v in self._flatten_dict_nums(diag.summary).items()
                ]
                for dc in diag.claims:
                    diag_claim_pools[dc.claim_id] = d_pool

        for clm in bundle.claims:
            if clm.stale or clm.needs_review:
                msg = f"论断 '{clm.claim_id}' 已过期或经人工修改待复核，禁止沿用旧校验通过导出。"
                items.append(
                    ValidationItem(
                        check_name=f"claim_freshness:{clm.claim_id}",
                        category="delivery_quality",
                        status=ValidationStatus.FAIL,
                        blocking=True,
                        message=msg,
                    )
                )
                blocking.append(msg)

            tags = _INLINE_TAG_RE.findall(clm.text or "")
            for tag in tags:
                if tag not in registered_ev_ids:
                    ref_failures += 1
                    msg = f"论断 '{clm.claim_id}' 包含未注册的伪引用标记 '[{tag}]'。"
                    items.append(
                        ValidationItem(
                            check_name=f"inline_tag:{tag}",
                            category="reference_exists",
                            status=ValidationStatus.FAIL,
                            blocking=True,
                            message=msg,
                        )
                    )
                    blocking.append(msg)

            if clm.claim_type in (ClaimType.OBSERVED_CHANGE, ClaimType.DESCRIPTIVE_CONTRIBUTION):
                # HARD GATE: Every quantitative factual claim MUST bind to explicit EvidenceRef(s)
                # OR originate directly from an audited DiagnosticResult with persisted source_result_ids!
                if not clm.evidence_refs and clm.claim_id not in diag_claim_pools:
                    ref_failures += 1
                    num_failures += 1
                    msg = (
                        f"论断 '{clm.claim_id}' 为定量实绩论断但未绑定任何有效证据引用（evidence_refs 为空），"
                        "禁止输出无证据支撑的数字或结论。"
                    )
                    items.append(
                        ValidationItem(
                            check_name=f"claim_missing_evidence:{clm.claim_id}",
                            category="reference_exists",
                            status=ValidationStatus.FAIL,
                            blocking=True,
                            message=msg,
                        )
                    )
                    blocking.append(msg)
                    continue

                # Build STRICTLY scoped verified pool bound ONLY to each ev's exact (row_key, column, operands, comparison siblings)
                # NEVER dumps other rows from the table or unrelated metric columns from the same row!
                claim_pool: list[tuple[Decimal, str]] = []
                clm_text_low = (clm.text or "").lower()
                for ev in clm.evidence_refs:
                    rv, rec_nums, u, ev_detail = recomputed_cache.get(_ev_cache_key(ev), (None, {}, ev.unit, ""))
                    if rv is not None:
                        claim_pool.append((rv, self._infer_unit(ev.column, u)))

                    # For persisted derived artifacts (PVC / Shapley / Scenario), expose ONLY that exact artifact's verified summary/metric fields
                    if ev_detail in ("ok_derived_diagnostic", "ok_derived_scenario"):
                        for dk, dv in rec_nums.items():
                            claim_pool.append((dv, self._infer_unit(dk)))
                        continue

                    # Allow explicit operand columns of this EvidenceRef on the SAME matched row
                    for op_col in ev.operand_columns:
                        if op_col in rec_nums:
                            claim_pool.append((rec_nums[op_col], self._infer_unit(op_col)))
                    # Allow ratio of operands (e.g. gross_profit / gross_profit_target attainment) when difference of 2 cols
                    if ev.operation == "difference" and len(ev.operand_columns) == 2:
                        op_a = rec_nums.get(ev.operand_columns[0])
                        op_b = rec_nums.get(ev.operand_columns[1])
                        if op_a is not None and op_b is not None and op_b > 0:
                            op_ratio = safe_divide(op_a, op_b, scale=6)
                            if op_ratio is not None:
                                claim_pool.append((op_ratio, "ratio"))

                    # Allow comparison siblings ONLY for this exact ev.column on the SAME matched row
                    base_col = ev.column
                    for pref in ("delta_", "baseline_", "pct_change_"):
                        if base_col.startswith(pref):
                            base_col = base_col[len(pref) :]
                            break
                    for sib_col in (base_col, f"baseline_{base_col}", f"delta_{base_col}", f"pct_change_{base_col}"):
                        if sib_col in rec_nums:
                            claim_pool.append((rec_nums[sib_col], self._infer_unit(sib_col)))

                    loaded = self.store.load_result(ev.result_id)
                    loaded_rows = (loaded.get("rows") or []) if loaded else []

                    # Row-specific contribution share (ONLY for this specific ev's own row, never other rows!)
                    if ev.row_key and ev.row_key != {"_scope": "total"} and rv is not None and loaded_rows:
                        if ev.column.startswith("delta_") or ev.column.endswith("_gap"):
                            col_vals = [to_decimal(rr.get(ev.column), Decimal("0")) or Decimal("0") for rr in loaded_rows]
                            tot_v = sum(col_vals, Decimal("0"))
                            if tot_v != 0:
                                sh = safe_divide(rv, tot_v, scale=4)
                                if sh is not None:
                                    claim_pool.append((sh, "ratio"))

                    # Row-label spoofing guard: if ev points to row_key={dim: A} and prose omits A while naming a different row B!
                    if ev.row_key and ev.row_key != {"_scope": "total"} and loaded_rows and clm.text:
                        for dim_col, dim_val in ev.row_key.items():
                            expected_lbl = str(dim_val).strip()
                            if expected_lbl and expected_lbl.lower() not in clm_text_low:
                                other_vals = {
                                    str(rr.get(dim_col)).strip()
                                    for rr in loaded_rows
                                    if rr.get(dim_col) is not None and str(rr.get(dim_col)).strip() != expected_lbl
                                }
                                spoofed = next(
                                    (ov for ov in sorted(other_vals, key=len, reverse=True) if len(ov) >= 2 and ov.lower() in clm_text_low),
                                    None,
                                )
                                if spoofed:
                                    semantic_failures += 1
                                    num_failures += 1
                                    msg = (
                                        f"论断 '{clm.claim_id}' 正文提及 '{spoofed}'，但绑定证据 '{ev.evidence_id}' "
                                        f"实际指向 {dim_col}='{expected_lbl}'，实体与证据行不匹配（禁止跨行张冠李戴）。"
                                    )
                                    items.append(
                                        ValidationItem(
                                            check_name=f"claim_row_entity_mismatch:{clm.claim_id}:{ev.evidence_id}",
                                            category="semantic_support",
                                            status=ValidationStatus.FAIL,
                                            blocking=True,
                                            message=msg,
                                        )
                                    )
                                    blocking.append(msg)

                # Strictly verify clm.numeric_value against ev0's INDEPENDENTLY RECOMPUTED value (ZERO string bypass!)
                if clm.numeric_value is not None and clm.evidence_refs:
                    ev0 = clm.evidence_refs[0]
                    stored_val, _, _, _ = recomputed_cache.get(_ev_cache_key(ev0), (None, {}, ev0.unit, ""))
                    if stored_val is not None:
                        checked_nums += 1
                        clm_dec = to_decimal(clm.numeric_value)
                        tol = ratio_tolerance if clm.unit == "ratio" else money_tolerance
                        if clm_dec is None or abs(clm_dec - stored_val) > tol:
                            num_failures += 1
                            msg = (
                                f"论断 '{clm.claim_id}' 声明数值 ({clm.numeric_value}) 与关联证据 "
                                f"'{ev0.evidence_id}' 独立复算值 ({stored_val}) 不一致（禁止字符串匹配绕过）。"
                            )
                            items.append(
                                ValidationItem(
                                    check_name=f"claim_numeric:{clm.claim_id}",
                                    category="numeric",
                                    status=ValidationStatus.FAIL,
                                    blocking=True,
                                    message=msg,
                                )
                            )
                            blocking.append(msg)

                # Verify EVERY number inside claim prose against ONLY this claim's strictly bound pool (never skipped!)
                effective_pool = claim_pool if clm.evidence_refs else diag_claim_pools.get(clm.claim_id, [])
                if clm.text:
                    extracted = self._extract_text_numbers(clm.text)
                    for num_val, is_pct, raw_str, neg_cue in extracted:
                        checked_nums += 1
                        if not self._value_matches_pool(num_val, is_pct, effective_pool, money_tolerance, ratio_tolerance, neg_cue=neg_cue):
                            num_failures += 1
                            msg = (
                                f"论断 '{clm.claim_id}' 正文中的数值 '{raw_str}' 与其绑定证据的具体指标/行独立复算值不匹配（疑似跨行引用、篡改或幻觉）。"
                            )
                            items.append(
                                ValidationItem(
                                    check_name=f"claim_prose_number:{clm.claim_id}:{raw_str}",
                                    category="numeric",
                                    status=ValidationStatus.FAIL,
                                    blocking=True,
                                    message=msg,
                                )
                            )
                            blocking.append(msg)

        # 3. Check diagnostic residuals & truncation integrity
        for diag in bundle.diagnostics:
            if not diag.residual_within_tolerance:
                num_failures += 1
                msg = f"诊断 '{diag.diagnostic_id}' ({diag.method}) 残差 ({diag.residual}) 超出容差。"
                items.append(
                    ValidationItem(
                        check_name=f"diagnostic_residual:{diag.diagnostic_id}",
                        category="numeric",
                        status=ValidationStatus.FAIL,
                        blocking=True,
                        message=msg,
                    )
                )
                blocking.append(msg)
            if diag.status == "partial":
                msg = f"诊断 '{diag.diagnostic_id}' 处于 partial 状态（存在源结果截断或输入缺失），禁止作为完整正式报告导出。"
                items.append(
                    ValidationItem(
                        check_name=f"diagnostic_coverage:{diag.diagnostic_id}",
                        category="data_integrity",
                        status=ValidationStatus.FAIL,
                        blocking=True,
                        message=msg,
                    )
                )
                blocking.append(msg)

        # 4. Verify every chart's result_id actually matches its declared QuerySpec (prevents cross-period/filter mismatch!)
        chart_binding_failures = 0
        for ch in bundle.charts:
            ok_ch, ch_msg = self.verify_chart_binding(ch, bundle.snapshot_id)
            if not ok_ch:
                chart_binding_failures += 1
                items.append(
                    ValidationItem(
                        check_name=f"chart_query_binding:{ch.chart_id}",
                        category="data_integrity",
                        status=ValidationStatus.FAIL,
                        blocking=True,
                        message=ch_msg,
                    )
                )
                blocking.append(ch_msg)

        # 5. Check result status, truncation, partial diagnostics & chart binding integrity (blocking for formal export!)
        for r in bundle.results:
            if r.truncated:
                msg = f"查询结果 '{r.result_id}' 触达行上限被截断（row_count={r.row_count}），不完整数据禁止作为正式报告导出。"
                items.append(
                    ValidationItem(
                        check_name=f"result_truncated:{r.result_id}",
                        category="data_integrity",
                        status=ValidationStatus.FAIL,
                        blocking=True,
                        message=msg,
                    )
                )
                blocking.append(msg)
            elif r.status != "ok":
                msg = f"查询结果 '{r.result_id}' 状态为 '{r.status}'（非 ok），禁止作为正式报告导出。"
                items.append(
                    ValidationItem(
                        check_name=f"result_status:{r.result_id}",
                        category="data_integrity",
                        status=ValidationStatus.FAIL,
                        blocking=True,
                        message=msg,
                    )
                )
                blocking.append(msg)

        any_truncated = any(r.truncated for r in bundle.results)
        any_partial_diag = any(d.status == "partial" for d in bundle.diagnostics)
        data_ok = (
            all(r.status == "ok" for r in bundle.results)
            and not any_truncated
            and not any_partial_diag
            and chart_binding_failures == 0
        )

        ref_status = (
            ValidationStatus.FAIL
            if ref_failures > 0
            else (ValidationStatus.PASS if checked_refs > 0 else ValidationStatus.NOT_CHECKED)
        )
        num_status = (
            ValidationStatus.FAIL
            if num_failures > 0
            else (ValidationStatus.PASS if checked_nums > 0 else ValidationStatus.NOT_CHECKED)
        )
        dq_status = (
            ValidationStatus.FAIL
            if any(i.category == "delivery_quality" and i.status == ValidationStatus.FAIL for i in items)
            else ValidationStatus.PASS
        )

        if not blocking:
            items.append(
                ValidationItem(
                    check_name="bundle_verification_summary",
                    category="numeric",
                    status=ValidationStatus.PASS,
                    message=f"Independently verified {checked_refs} evidence refs and {checked_nums} numeric assertions against persisted artifacts.",
                )
            )

        return ValidationReport(
            items=items,
            numeric=num_status,
            reference_exists=ref_status,
            semantic_support=ValidationStatus.FAIL if semantic_failures > 0 else ValidationStatus.NOT_CHECKED,
            data_integrity=ValidationStatus.PASS if data_ok else ValidationStatus.FAIL,
            task_completeness=ValidationStatus.PASS if bundle.results else ValidationStatus.NOT_CHECKED,
            delivery_quality=dq_status,
            blocking_failures=blocking,
            content_hash=actual_hash,
        )

    @staticmethod
    def _flatten_dict_nums(d: dict[str, Any]) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for k, v in d.items():
            if isinstance(v, dict):
                for sk, sv in EvidenceVerifier._flatten_dict_nums(v).items():
                    out[f"{k}.{sk}"] = sv
            else:
                dec = to_decimal(v)
                if dec is not None:
                    out[k] = dec
        return out

    def verify_narrative_paragraphs(
        self,
        bundle: AnalysisBundle,
        narrative_text: str,
        *,
        money_tolerance: Decimal = Decimal("0.05"),
        ratio_tolerance: Decimal = Decimal("0.001"),
    ) -> dict[str, Any]:
        """Audit free-form LLM narrative paragraph-by-paragraph against ONLY the EvidenceRefs cited in each paragraph.

        Fixes whole-document over-binding false positives (e.g. focusing on Europe while omitting North America/Asia)
        and cleanly separates:
        - `data_integrity_error`: underlying bundle has truncated/failed data or broken residuals (HARD BLOCK, never repairable)
        - `format_error`: unregistered/internal tag (e.g. [clm_*]) or omitted [EV_*] tag when all numbers actually match verified evidence
        - `numeric_or_entity_error`: unverified/tampered number, unit confusion, or row-entity spoofing
        """
        ev_by_id: dict[str, EvidenceRef] = {e.evidence_id: e for e in bundle.evidence_refs}
        for clm in bundle.claims:
            for e in clm.evidence_refs:
                ev_by_id.setdefault(e.evidence_id, e)

        # 1. Hard gate: inspect underlying data/calculation integrity independently of prose
        base_val = self.verify_bundle(bundle, money_tolerance=money_tolerance, ratio_tolerance=ratio_tolerance)
        bundle_integrity_ok = (
            base_val.data_integrity != ValidationStatus.FAIL
            and base_val.numeric != ValidationStatus.FAIL
            and base_val.reference_exists != ValidationStatus.FAIL
            and not base_val.blocking_failures
        )

        # Build a verified value lookup across all bundle EvidenceRefs ONLY to distinguish
        # "missing citation tag on real verified number (format_error)" from "hallucinated number (numeric_or_entity_error)".
        bundle_derived: dict[str, tuple[str, dict[str, Any]]] = {}
        for diag in bundle.diagnostics:
            bundle_derived[diag.diagnostic_id] = ("diagnostic_result", diag.model_dump(mode="json"))
        for scn in bundle.scenarios:
            bundle_derived[scn.scenario_id] = ("scenario_result", scn.model_dump(mode="json"))

        all_verified_pool: list[tuple[Decimal, str]] = []
        for ev in ev_by_id.values():
            ok_e, rv, rec_nums, detail = self.recompute_evidence_value(ev, bundle_derived=bundle_derived)
            if not ok_e:
                continue
            if rv is not None:
                all_verified_pool.append((rv, self._infer_unit(ev.column, ev.unit)))
            if detail in ("ok_derived_diagnostic", "ok_derived_scenario"):
                for dk, dv in rec_nums.items():
                    all_verified_pool.append((dv, self._infer_unit(dk)))
            else:
                for op_col in ev.operand_columns:
                    if op_col in rec_nums:
                        all_verified_pool.append((rec_nums[op_col], self._infer_unit(op_col)))
                if ev.operation == "difference" and len(ev.operand_columns) == 2:
                    op_a = rec_nums.get(ev.operand_columns[0])
                    op_b = rec_nums.get(ev.operand_columns[1])
                    if op_a is not None and op_b is not None and op_b > 0:
                        op_ratio = safe_divide(op_a, op_b, scale=6)
                        if op_ratio is not None:
                            all_verified_pool.append((op_ratio, "ratio"))
                base_col = ev.column
                for pref in ("delta_", "baseline_", "pct_change_"):
                    if base_col.startswith(pref):
                        base_col = base_col[len(pref) :]
                        break
                for sib_col in (base_col, f"baseline_{base_col}", f"delta_{base_col}", f"pct_change_{base_col}"):
                    if sib_col in rec_nums:
                        all_verified_pool.append((rec_nums[sib_col], self._infer_unit(sib_col)))

        raw_lines = [ln.strip() for ln in (narrative_text or "").splitlines() if ln.strip()]
        para_reports: list[dict[str, Any]] = []
        all_reasons: list[str] = []
        all_failed_checks: list[dict[str, Any]] = []

        if not bundle_integrity_ok:
            all_reasons.extend(base_val.blocking_failures)
            all_failed_checks.extend(
                it.model_dump(mode="json") for it in base_val.items if it.status == ValidationStatus.FAIL
            )

        for idx, para in enumerate(raw_lines):
            cited_tags = list(dict.fromkeys(_INLINE_TAG_RE.findall(para)))
            valid_tags = [t for t in cited_tags if t in ev_by_id]
            invalid_tags = [t for t in cited_tags if t not in ev_by_id]
            extracted_nums = self._extract_text_numbers(para)
            is_heading = (not extracted_nums and not cited_tags) and (
                para.startswith("#") or (para.startswith("**") and para.endswith("**") and len(para) <= 48)
            )

            # Pure qualitative paragraph or section heading (no numbers, no bracket tags)
            if not extracted_nums and not cited_tags:
                para_reports.append(
                    {
                        "index": idx,
                        "text": para,
                        "status": "ok",
                        "kind": "heading" if is_heading else "qualitative",
                        "cited_evidence_ids": [],
                        "invalid_tags": [],
                        "failure_kind": None,
                        "reasons": [],
                        "failed_checks": [],
                    }
                )
                continue

            # Paragraph with NO valid EV tags
            if not valid_tags:
                reasons: list[str] = []
                f_checks: list[dict[str, Any]] = []
                has_numeric_hallucination = False

                for bad_tag in invalid_tags:
                    msg = f"第 {idx + 1} 段引用了无效/非白名单编号 '[{bad_tag}]'（仅允许引用 [EV_...] 证据编号）。"
                    reasons.append(msg)
                    f_checks.append(
                        {
                            "check_name": f"inline_tag:{bad_tag}",
                            "category": "reference_exists",
                            "status": "fail",
                            "blocking": True,
                            "message": msg,
                            "details": {"paragraph_index": idx, "failure_kind": "format_error"},
                        }
                    )

                if extracted_nums:
                    bad_nums = [
                        raw_s
                        for (nv, is_p, raw_s, nc) in extracted_nums
                        if not self._value_matches_pool(nv, is_p, all_verified_pool, money_tolerance, ratio_tolerance, neg_cue=nc)
                    ]
                    if bad_nums:
                        has_numeric_hallucination = True
                        for bn in bad_nums:
                            msg = f"第 {idx + 1} 段数值 '{bn}' 无法在任何已核验产物中复算匹配（疑似幻觉或篡改）。"
                            reasons.append(msg)
                            f_checks.append(
                                {
                                    "check_name": f"claim_prose_number:llm_para_{idx}:{bn}",
                                    "category": "numeric",
                                    "status": "fail",
                                    "blocking": True,
                                    "message": msg,
                                    "details": {"paragraph_index": idx, "failure_kind": "numeric_or_entity_error"},
                                }
                            )
                    else:
                        msg = f"第 {idx + 1} 段包含定量数值但缺少对应 [EV_...] 证据编号引用。"
                        reasons.append(msg)
                        f_checks.append(
                            {
                                "check_name": f"claim_missing_evidence:llm_para_{idx}",
                                "category": "reference_exists",
                                "status": "fail",
                                "blocking": True,
                                "message": msg,
                                "details": {"paragraph_index": idx, "failure_kind": "format_error"},
                            }
                        )

                f_kind = "numeric_or_entity_error" if has_numeric_hallucination else "format_error"
                all_reasons.extend(reasons)
                all_failed_checks.extend(f_checks)
                para_reports.append(
                    {
                        "index": idx,
                        "text": para,
                        "status": "fail",
                        "kind": "quantitative" if extracted_nums else "qualitative",
                        "cited_evidence_ids": [],
                        "invalid_tags": invalid_tags,
                        "failure_kind": f_kind,
                        "reasons": reasons,
                        "failed_checks": f_checks,
                    }
                )
                continue

            # Paragraph WITH valid [EV_...] tags -> bind ONLY the exact EvidenceRefs cited in THIS paragraph!
            para_evs = [ev_by_id[t] for t in valid_tags]
            para_claim = Claim(
                claim_id=f"llm_para_{idx}",
                claim_type=ClaimType.OBSERVED_CHANGE,
                text=para,
                evidence_refs=para_evs,
            )
            para_bundle = bundle.model_copy(
                deep=True,
                update={"claims": [para_claim], "evidence_refs": para_evs},
            )
            p_val = self.verify_bundle(para_bundle, money_tolerance=money_tolerance, ratio_tolerance=ratio_tolerance)

            # Separate prose-level failures from underlying bundle-level data_integrity items
            p_fail_items = [
                it for it in p_val.items if it.status == ValidationStatus.FAIL and it.category != "data_integrity"
            ]
            if not p_fail_items:
                para_reports.append(
                    {
                        "index": idx,
                        "text": para,
                        "status": "ok",
                        "kind": "quantitative" if extracted_nums else "qualitative",
                        "cited_evidence_ids": valid_tags,
                        "invalid_tags": [],
                        "failure_kind": None,
                        "reasons": [],
                        "failed_checks": [],
                    }
                )
            else:
                has_num_or_sem = any(
                    it.category in ("numeric", "semantic_support") or it.check_name.startswith("claim_prose_number:")
                    for it in p_fail_items
                )
                only_inline_tags = all(it.check_name.startswith("inline_tag:") for it in p_fail_items)
                # Also check if a cited number exists in OTHER valid bundle evidence (wrong tag chosen -> format_error vs fabricated number -> numeric_or_entity_error)
                if has_num_or_sem and not any(it.category == "semantic_support" for it in p_fail_items):
                    prose_num_fails = [it for it in p_fail_items if it.check_name.startswith("claim_prose_number:")]
                    if prose_num_fails and len(prose_num_fails) == len(p_fail_items):
                        all_exist_elsewhere = True
                        for it in prose_num_fails:
                            tok = it.check_name.split(":")[-1]
                            parsed_tok = self._extract_text_numbers(tok)
                            if not parsed_tok:
                                all_exist_elsewhere = False
                                break
                            nv, is_p, _, _ = parsed_tok[0]
                            # Match sign-aware OR negative-cue from original paragraph
                            matching_in_para = [nc for (pnv, pis_p, praw, nc) in extracted_nums if praw == tok]
                            nc = matching_in_para[0] if matching_in_para else False
                            if not self._value_matches_pool(nv, is_p, all_verified_pool, money_tolerance, ratio_tolerance, neg_cue=nc):
                                all_exist_elsewhere = False
                                break
                        f_kind = "format_error" if all_exist_elsewhere else "numeric_or_entity_error"
                    else:
                        f_kind = "numeric_or_entity_error"
                elif only_inline_tags:
                    f_kind = "format_error"
                else:
                    f_kind = "numeric_or_entity_error"

                p_reasons = [it.message for it in p_fail_items]
                p_checks = [it.model_dump(mode="json") for it in p_fail_items]
                all_reasons.extend(p_reasons)
                all_failed_checks.extend(p_checks)
                para_reports.append(
                    {
                        "index": idx,
                        "text": para,
                        "status": "fail",
                        "kind": "quantitative" if extracted_nums else "qualitative",
                        "cited_evidence_ids": valid_tags,
                        "invalid_tags": invalid_tags,
                        "failure_kind": f_kind,
                        "reasons": p_reasons,
                        "failed_checks": p_checks,
                    }
                )

        failed_paras = [p for p in para_reports if p["status"] == "fail"]
        all_passed = bundle_integrity_ok and len(failed_paras) == 0
        return {
            "all_passed": all_passed,
            "bundle_integrity_ok": bundle_integrity_ok,
            "paragraphs": para_reports,
            "passed_count": sum(1 for p in para_reports if p["status"] == "ok"),
            "failed_count": len(failed_paras),
            "format_error_count": sum(1 for p in failed_paras if p["failure_kind"] == "format_error"),
            "numeric_or_entity_error_count": sum(1 for p in failed_paras if p["failure_kind"] == "numeric_or_entity_error"),
            "rejection_reasons": all_reasons,
            "failed_checks": all_failed_checks,
        }
