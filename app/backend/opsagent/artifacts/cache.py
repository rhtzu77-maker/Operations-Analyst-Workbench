"""Version-bound L1/L2 CacheStore (rewritten from R07 agents/planner/cache_store.py).

Key differences from legacy cache_store:
- Cache key incorporates snapshot_id, snapshot content_hash, metric_versions,
  normalized query/parameters, currency_policy, method_version, and execution_version.
- Result cache and explanation cache are stored in separate namespaces so numbers can
  be reused while explanations stay strictly bound to context & evidence versions.
- Any snapshot or metric version change automatically misses cache (T20).
"""
from __future__ import annotations

import json
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Literal, Optional

from opsagent.contracts import canonical_hash


class VersionedCache:
    """Two-level LRU + disk JSON cache with semantic/snapshot version keys."""

    def __init__(self, cache_dir: Path, max_memory_items: int = 256):
        self.cache_dir = Path(cache_dir).resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._max_memory = max_memory_items
        self._memory: OrderedDict[str, dict[str, Any]] = OrderedDict()

    @staticmethod
    def build_key(
        *,
        namespace: Literal["result", "explanation", "diagnostic"],
        snapshot_id: str,
        snapshot_content_hash: str,
        metric_versions: dict[str, str],
        payload: dict[str, Any],
        execution_version: str,
    ) -> str:
        digest = canonical_hash(
            {
                "namespace": namespace,
                "snapshot_id": snapshot_id,
                "snapshot_content_hash": snapshot_content_hash,
                "metric_versions": metric_versions,
                "payload": payload,
                "execution_version": execution_version,
            }
        )
        return f"{namespace}_{digest[:32]}"

    def get(self, key: str, ttl_seconds: int = 0) -> Optional[dict[str, Any]]:
        entry = self._memory.get(key)
        if entry is None:
            path = self._path(key)
            if not path.is_file():
                return None
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return None
            self._memory[key] = entry
            self._evict_if_needed()
        else:
            self._memory.move_to_end(key)

        if ttl_seconds > 0 and (time.time() - float(entry.get("stored_at", 0))) > ttl_seconds:
            self.invalidate(key)
            return None
        return entry.get("value")

    def set(self, key: str, value: dict[str, Any]) -> None:
        entry = {"stored_at": time.time(), "value": value}
        self._memory[key] = entry
        self._evict_if_needed()
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entry, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    def invalidate(self, key: str) -> None:
        self._memory.pop(key, None)
        path = self._path(key)
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass

    def clear_namespace(self, namespace: str) -> int:
        removed = 0
        prefix = f"{namespace}_"
        for k in [k for k in self._memory if k.startswith(prefix)]:
            self._memory.pop(k, None)
            removed += 1
        for p in self.cache_dir.glob(f"{prefix}*.json"):
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def _path(self, key: str) -> Path:
        safe = key.replace("/", "_").replace(":", "_")
        return self.cache_dir / f"{safe}.json"

    def _evict_if_needed(self) -> None:
        while len(self._memory) > self._max_memory:
            self._memory.popitem(last=False)
