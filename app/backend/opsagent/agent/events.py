"""Structured non-CoT progress events for the diagnostic agent (adapted from R08)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from opsagent.artifacts import ArtifactStore


@dataclass
class StepEventEmitter:
    """Persists and broadcasts short step status events (never raw LLM chain-of-thought)."""

    store: ArtifactStore
    run_id: str
    context_revision: int
    callback: Optional[Callable[[dict[str, Any]], None]] = None

    def emit(self, step: str, status: str, message: str, details: Optional[dict[str, Any]] = None) -> None:
        payload = {
            "step": step,
            "status": status,
            "message": message,
            "details": details or {},
        }
        self.store.append_event(self.run_id, f"step.{status}", self.context_revision, payload)
        if self.callback is not None:
            try:
                self.callback({"run_id": self.run_id, "context_revision": self.context_revision, **payload})
            except Exception:
                pass
