"""Lightweight `.env` loader and first-run synthetic demo snapshot bootstrapper."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


def load_dotenv_if_present(app_root: Optional[Path] = None) -> Optional[Path]:
    """Load key=value pairs from `.env` without overriding existing environment variables.

    Search order:
    1. Current working directory `.env`
    2. `<app_root>/.env`
    3. `<app_root.parent>/.env` (repository root)

    Never logs or echoes secret values.
    """
    resolved_app = Path(app_root or Path(__file__).resolve().parents[2]).resolve()
    candidates = [
        Path.cwd() / ".env",
        resolved_app / ".env",
        resolved_app.parent / ".env",
    ]
    seen: set[Path] = set()
    for path in candidates:
        try:
            rp = path.resolve()
        except OSError:
            continue
        if rp in seen or not rp.is_file():
            continue
        seen.add(rp)
        for raw_line in rp.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.lower().startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if val:
                os.environ.setdefault(key, val)
        return rp
    return None


def ensure_demo_snapshots(app_root: Optional[Path] = None, *, quiet: bool = False) -> bool:
    """Auto-generate the default synthetic demo snapshots if none exist yet.

    Returns True if snapshots were generated on this call, False if already present.
    """
    resolved_app = Path(app_root or Path(__file__).resolve().parents[2]).resolve()
    snapshots_root = resolved_app / "data" / "snapshots"
    if snapshots_root.exists() and any(snapshots_root.glob("*/snapshot_manifest.json")):
        return False

    from opsagent.data.demo_builder import build_contoso_annotated_demo, build_wwi_demo

    data_root = resolved_app / "data"
    if not quiet:
        print("[opsagent] No local snapshots found; generating synthetic demo snapshots...", flush=True)
    s1 = build_contoso_annotated_demo(data_root)
    s2 = build_wwi_demo(data_root)
    if not quiet:
        print(
            f"[opsagent] Ready: {s1.id} ({sum(s1.row_counts.values())} rows), "
            f"{s2.id} ({sum(s2.row_counts.values())} rows)",
            flush=True,
        )
    return True
