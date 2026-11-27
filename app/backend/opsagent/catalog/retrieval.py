"""On-demand semantic retrieval for diagnostic agent context (adapted from D02)."""
from __future__ import annotations

from typing import Any, Optional

from opsagent.catalog.registry import CatalogRegistry


class SemanticRetriever:
    """Retrieves only relevant tables, metrics, relationships, and context within token budget."""

    def __init__(self, registry: CatalogRegistry):
        self.registry = registry

    def retrieve(
        self,
        question: str,
        snapshot_id: Optional[str] = None,
        max_chars: int = 6000,
    ) -> dict[str, Any]:
        snap, pack = self.registry.get_pack_for_snapshot(snapshot_id)
        metric_res = self.registry.resolve_metrics(query_text=question, snapshot_id=snap.id)
        matched_metrics = metric_res["candidates"]

        relevant_facts = {m["fact"] for m in matched_metrics} or {"sales"}
        relevant_tables: set[str] = {pack.date_table}
        for fact_name in relevant_facts:
            fcfg = pack.facts.get(fact_name)
            if fcfg:
                relevant_tables.add(fcfg["table"])
                for j in (fcfg.get("joins") or {}).values():
                    relevant_tables.add(j["table"])
        if "sales_vs_target" in relevant_facts:
            for fn in ("sales", "sales_target"):
                if fn in pack.facts:
                    relevant_tables.add(pack.facts[fn]["table"])

        schemas = {}
        for tname in sorted(relevant_tables):
            ta = snap.table_audits.get(tname)
            if ta:
                schemas[tname] = [
                    {"name": c.name, "dtype": c.dtype}
                    for c in ta.columns
                ]

        context_text = pack.business_context_body
        if len(context_text) > max_chars // 2:
            context_text = context_text[: max_chars // 2] + "\n...[trimmed for budget]"

        return {
            "snapshot_id": snap.id,
            "dataset_mode": snap.dataset_mode.value,
            "disclaimer": snap.disclaimer,
            "coverage": snap.coverage.model_dump(mode="json"),
            "matched_metrics": matched_metrics,
            "ambiguities": metric_res["ambiguities"],
            "schemas": schemas,
            "hierarchies": [h.model_dump(mode="json") for h in pack.hierarchies.values()],
            "relationships": [r.model_dump(mode="json") for r in pack.relationships],
            "business_context": context_text,
        }
