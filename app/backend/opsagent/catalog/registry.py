"""Catalog Registry: manages DatasetSnapshots, BusinessPacks, and Metric resolution."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from opsagent.catalog.business_packs import BusinessPack, BusinessPackLoader
from opsagent.contracts import DatasetSnapshot, MetricSpec


class CatalogRegistry:
    """Single source of truth for snapshots, business packs, metrics, and schemas."""

    def __init__(self, app_root: Path):
        self.app_root = Path(app_root).resolve()
        self.snapshots_root = self.app_root / "data" / "snapshots"
        self.pack_loader = BusinessPackLoader(self.app_root / "business_packs")
        self._snapshots: dict[str, DatasetSnapshot] = {}
        self.refresh()

    def refresh(self) -> None:
        self._snapshots.clear()
        if not self.snapshots_root.exists():
            return
        for manifest_file in sorted(self.snapshots_root.glob("*/snapshot_manifest.json")):
            try:
                raw = json.loads(manifest_file.read_text(encoding="utf-8"))
                snap = DatasetSnapshot(**raw)
                self._snapshots[snap.id] = snap
            except Exception:
                continue

    def register_snapshot(self, snapshot: DatasetSnapshot) -> None:
        """Register a snapshot dynamically (used by tests and newly published snapshots)."""
        self._snapshots[snapshot.id] = snapshot

    def list_snapshots(self) -> list[DatasetSnapshot]:
        return list(self._snapshots.values())

    def get_snapshot(self, snapshot_id: Optional[str] = None) -> DatasetSnapshot:
        if not self._snapshots:
            self.refresh()
        if snapshot_id:
            if snapshot_id not in self._snapshots:
                raise KeyError(f"DatasetSnapshot not found: {snapshot_id}")
            return self._snapshots[snapshot_id]
        # Default to contoso_annotated_demo_v1 if present, else first snapshot
        if "contoso_annotated_demo_v1" in self._snapshots:
            return self._snapshots["contoso_annotated_demo_v1"]
        if not self._snapshots:
            raise FileNotFoundError(f"No snapshots found under {self.snapshots_root}")
        return next(iter(self._snapshots.values()))

    def get_pack(self, pack_id: str) -> BusinessPack:
        return self.pack_loader.load(pack_id)

    def get_pack_for_snapshot(self, snapshot_id: Optional[str] = None) -> tuple[DatasetSnapshot, BusinessPack]:
        snap = self.get_snapshot(snapshot_id)
        pack = self.get_pack(snap.pack_id)
        return snap, pack

    def describe_catalog(self, snapshot_id: Optional[str] = None, entity_scope: Optional[str] = None) -> dict[str, Any]:
        snap, pack = self.get_pack_for_snapshot(snapshot_id)
        audits = snap.table_audits
        if entity_scope:
            audits = {
                k: v
                for k, v in audits.items()
                if entity_scope.lower() in k.lower() or entity_scope.lower() == v.logical_name.lower()
            }
        # Evaluate which capabilities are enabled based on verified policies
        cov = snap.coverage
        capabilities = {
            "overview_kpi": cov.revenue_policy_verified and cov.cogs_policy_verified,
            "target_gap": cov.quota_policy_verified and cov.gross_margin_quota_meaning == "amount",
            "product_and_store_drill": True,
            "inventory_analysis": "fact_inventory" in snap.row_counts and snap.row_counts["fact_inventory"] > 0,
            "online_customer_analysis": "fact_online_sales" in snap.row_counts and snap.row_counts["fact_online_sales"] > 0,
            "multi_currency_fx": cov.fx_validated,
        }
        return {
            "snapshot": snap.model_dump(mode="json"),
            "pack": {
                "id": pack.id,
                "name": pack.name,
                "version": pack.version,
                "description": pack.description,
                "default_currency": pack.default_currency,
            },
            "capabilities": capabilities,
            "hierarchies": [h.model_dump(mode="json") for h in pack.hierarchies.values()],
            "dimensions": [d.model_dump(mode="json") for d in pack.dimensions.values()],
            "relationships": [r.model_dump(mode="json") for r in pack.relationships],
            "tables": {k: v.model_dump(mode="json") for k, v in audits.items()},
            "business_context": pack.business_context_body,
        }

    def resolve_metrics(
        self,
        query_text: Optional[str] = None,
        metric_ids: Optional[list[str]] = None,
        snapshot_id: Optional[str] = None,
    ) -> dict[str, Any]:
        snap, pack = self.get_pack_for_snapshot(snapshot_id)
        candidates: list[dict[str, Any]] = []
        ambiguities: list[str] = []

        if metric_ids:
            for mid in metric_ids:
                spec = pack.get_metric(mid)
                if spec:
                    candidates.append(self._annotate_metric_readiness(spec, snap))
                else:
                    ambiguities.append(f"未注册指标 ID: {mid}")
            return {
                "snapshot_id": snap.id,
                "pack_id": pack.id,
                "candidates": candidates,
                "ambiguities": ambiguities,
            }

        if not query_text or not query_text.strip():
            return {
                "snapshot_id": snap.id,
                "pack_id": pack.id,
                "candidates": [self._annotate_metric_readiness(m, snap) for m in pack.metrics.values()],
                "ambiguities": [],
            }

        q = query_text.lower()
        keyword_hints: dict[str, list[str]] = {
            "recognized_revenue": ["收入", "营收", "销售额", "revenue", "sales"],
            "gross_profit": ["毛利", "gross profit", "利润"],
            "gross_margin": ["毛利率", "margin"],
            "recognized_cogs": ["成本", "cogs", "cost"],
            "gross_profit_target": ["毛利目标", "margin target", "margin quota"],
            "gross_profit_target_gap": ["毛利目标差异", "目标没完成", "目标缺口", "target gap", "未达标", "没达标"],
            "gross_profit_target_attainment": ["完成率", "达成率", "attainment"],
            "sales_target_amount": ["销售目标", "sales target", "sales quota"],
            "sales_units": ["销量", "数量", "units", "volume"],
            "discount_amount": ["折扣", "discount"],
            "return_amount": ["退货", "return"],
            "online_orders": ["在线订单", "订单数", "orders"],
            "online_aov": ["客单价", "aov"],
            "online_buyers": ["客户数", "买家", "buyers", "customers"],
            "repeat_buyer_rate": ["复购", "repeat"],
            "inventory_on_hand": ["库存", "现货", "inventory", "on hand"],
            "inventory_safety_gap": ["安全库存", "缺货", "safety stock"],
            "promo_roi_unverified": ["促销roi", "活动roi", "roi"],
        }
        scored: list[tuple[int, MetricSpec]] = []
        for mid, spec in pack.metrics.items():
            score = 0
            if mid.lower() in q or spec.display_name.lower() in q:
                score += 5
            for kw in keyword_hints.get(mid, []):
                if kw in q:
                    score += 3
            for tok in re.split(r"[\s,，；;？?]+", q):
                if len(tok) >= 2 and (tok in spec.definition.lower() or tok in spec.display_name.lower()):
                    score += 1
            if score > 0:
                scored.append((score, spec))

        scored.sort(key=lambda x: x[0], reverse=True)
        for score, spec in scored[:8]:
            item = self._annotate_metric_readiness(spec, snap)
            item["match_score"] = score
            candidates.append(item)

        if "利润" in q and "毛利" not in q:
            ambiguities.append("“利润”存在口径歧义：当前仅支持毛利（gross_profit），不含经营费用后的净利润。")
        if "新客" in q:
            ambiguities.append("“新客”需区分观察期内首次购买客户与企业历史首次购买客户。")

        return {
            "snapshot_id": snap.id,
            "pack_id": pack.id,
            "candidates": candidates,
            "ambiguities": ambiguities,
        }

    @staticmethod
    def _annotate_metric_readiness(spec: MetricSpec, snap: DatasetSnapshot) -> dict[str, Any]:
        missing_reqs: list[str] = []
        cov = snap.coverage
        for req in spec.requires:
            if req == "revenue_policy_verified" and not cov.revenue_policy_verified:
                missing_reqs.append(req)
            elif req == "cogs_policy_verified" and not cov.cogs_policy_verified:
                missing_reqs.append(req)
            elif req == "quota_policy_verified" and not cov.quota_policy_verified:
                missing_reqs.append(req)
            elif req == "gross_margin_quota_is_amount" and cov.gross_margin_quota_meaning != "amount":
                missing_reqs.append(req)
            elif req not in {
                "revenue_policy_verified",
                "cogs_policy_verified",
                "quota_policy_verified",
                "gross_margin_quota_is_amount",
            }:
                missing_reqs.append(req)

        executable = spec.status.value in ("published", "validated") and len(missing_reqs) == 0
        data = spec.model_dump(mode="json")
        data["executable"] = executable
        data["missing_requirements"] = missing_reqs
        return data
