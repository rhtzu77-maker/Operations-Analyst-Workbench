"""Business Pack manifest loader (adapted from R06 utils/skill_loader.py).

Loads versioned business packs from `app/business_packs/<pack_id>/`:
- `pack.yaml` (facts, joins, dimensions, hierarchies, relationships)
- `metrics.yaml` (structured MetricSpec registry)
- `business_context.md` (narrative business notes; NEVER overrides structured YAML specs)

Zero industry-specific branches in core code.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml

from opsagent.contracts import (
    DimensionDef,
    DimensionHierarchy,
    MetricSpec,
    RelationshipSpec,
)

_FRONTMATTER_RE = re.compile(r"\A\s*---\s*\n(.*?)\n---\s*\n(.*)\Z", re.DOTALL)


def parse_markdown_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta = yaml.safe_load(match.group(1)) or {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, match.group(2).strip()


@dataclass
class BusinessPack:
    id: str
    name: str
    version: str
    description: str
    default_currency: str
    date_table: str
    facts: dict[str, dict[str, Any]]
    hierarchies: dict[str, DimensionHierarchy]
    dimensions: dict[str, DimensionDef]
    relationships: list[RelationshipSpec]
    metrics: dict[str, MetricSpec]
    business_context_meta: dict[str, Any] = field(default_factory=dict)
    business_context_body: str = ""
    pack_dir: Path = Path(".")

    def allowed_tables(self) -> set[str]:
        tables: set[str] = {self.date_table}
        for fcfg in self.facts.values():
            if fcfg.get("table"):
                tables.add(str(fcfg["table"]))
            for jcfg in (fcfg.get("joins") or {}).values():
                if jcfg.get("table"):
                    tables.add(str(jcfg["table"]))
        for d in self.dimensions.values():
            tables.add(d.table)
        return tables

    def get_metric(self, metric_id: str) -> Optional[MetricSpec]:
        return self.metrics.get(metric_id)

    def get_dimension(self, dim_id: str) -> Optional[DimensionDef]:
        return self.dimensions.get(dim_id)


class BusinessPackLoader:
    """Discovers and loads versioned business packs cleanly."""

    def __init__(self, packs_root: Path):
        self.packs_root = Path(packs_root).resolve()
        self._cache: dict[str, BusinessPack] = {}

    def list_pack_ids(self) -> list[str]:
        if not self.packs_root.exists():
            return []
        ids = []
        for entry in sorted(self.packs_root.iterdir()):
            if entry.is_dir() and (entry / "pack.yaml").is_file():
                ids.append(entry.name)
        return ids

    def load(self, pack_id: str, reload: bool = False) -> BusinessPack:
        if not reload and pack_id in self._cache:
            return self._cache[pack_id]
        pack_dir = self.packs_root / pack_id
        pack_yaml = pack_dir / "pack.yaml"
        metrics_yaml = pack_dir / "metrics.yaml"
        if not pack_yaml.is_file():
            raise FileNotFoundError(f"Business pack manifest not found: {pack_yaml}")

        raw_pack = yaml.safe_load(pack_yaml.read_text(encoding="utf-8")) or {}
        raw_metrics = (
            yaml.safe_load(metrics_yaml.read_text(encoding="utf-8")) or {}
            if metrics_yaml.is_file()
            else {}
        )

        hierarchies = {
            h["id"]: DimensionHierarchy(**h) for h in raw_pack.get("hierarchies", [])
        }
        dimensions = {
            d["id"]: DimensionDef(**d) for d in raw_pack.get("dimensions", [])
        }
        relationships = [
            RelationshipSpec(**r) for r in raw_pack.get("relationships", [])
        ]
        metrics = {
            m["id"]: MetricSpec(**m) for m in raw_metrics.get("metrics", [])
        }

        ctx_meta: dict[str, Any] = {}
        ctx_body = ""
        ctx_path = pack_dir / "business_context.md"
        if ctx_path.is_file():
            ctx_meta, ctx_body = parse_markdown_frontmatter(ctx_path.read_text(encoding="utf-8"))

        pack = BusinessPack(
            id=str(raw_pack["id"]),
            name=str(raw_pack.get("name", pack_id)),
            version=str(raw_pack.get("version", "0.1.0")),
            description=str(raw_pack.get("description", "")),
            default_currency=str(raw_pack.get("default_currency", "USD")),
            date_table=str(raw_pack.get("date_table", "dim_date")),
            facts=dict(raw_pack.get("facts", {})),
            hierarchies=hierarchies,
            dimensions=dimensions,
            relationships=relationships,
            metrics=metrics,
            business_context_meta=ctx_meta,
            business_context_body=ctx_body,
            pack_dir=pack_dir,
        )
        self._cache[pack_id] = pack
        return pack
