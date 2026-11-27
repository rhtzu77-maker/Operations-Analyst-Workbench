"""JSON-in / JSON-out CLI for the unified tool service (adapted from R02 sdk/domain_cli.py).

Usage:
    python -m opsagent.adapters.cli list
    python -m opsagent.adapters.cli invoke catalog.describe '{}'
    python -m opsagent.adapters.cli invoke query.run --file query.json
    python -m opsagent.adapters.cli diagnose "本季度收入增长，为什么毛利目标没完成？"
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path
from typing import Any, Optional

from opsagent.tools import OpsAgentRuntime


def _load_payload(inline: Optional[str], payload_file: Optional[str]) -> dict[str, Any]:
    if payload_file:
        text = Path(payload_file).read_text(encoding="utf-8")
    elif inline:
        text = inline
    elif sys.stdin.isatty():
        return {}
    else:
        text = sys.stdin.read().strip()
        if not text:
            return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Invalid JSON payload: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit("Payload must be a JSON object")
    return data


def _print_json(payload: dict[str, Any]) -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2, default=str)
    sys.stdout.write("\n")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Operations Analyst Workbench JSON CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List available analysis tools")

    inv = sub.add_parser("invoke", help="Invoke one analysis tool")
    inv.add_argument("tool", help="Tool name (e.g. query.run, diagnostics.run)")
    inv.add_argument("payload", nargs="?", help="Inline JSON object payload")
    inv.add_argument("--file", dest="payload_file", help="Path to JSON payload file")

    diag = sub.add_parser("diagnose", help="Run the built-in LangGraph diagnostic agent")
    diag.add_argument("question", help="Diagnostic question")
    diag.add_argument("--thread-id", default=None)
    diag.add_argument("--branch-id", default="main")

    args = parser.parse_args(argv)
    from opsagent.env_bootstrap import ensure_demo_snapshots, load_dotenv_if_present

    load_dotenv_if_present()
    ensure_demo_snapshots(quiet=True)
    rt = OpsAgentRuntime()

    if args.command == "list":
        _print_json({"ok": True, "tools": rt.tools.list_tools()})
        return 0

    if args.command == "diagnose":
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            res = rt.agent.run(
                question=args.question,
                thread_id=args.thread_id,
                branch_id=args.branch_id,
            )
        if buf.getvalue():
            sys.stderr.write(buf.getvalue())
        ok = res.get("status") in ("completed", "partial")
        _print_json({"ok": ok, "run": res})
        return 0 if ok else 2

    payload = _load_payload(args.payload, args.payload_file)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = rt.tools.invoke(args.tool, payload)
    if buf.getvalue():
        sys.stderr.write(buf.getvalue())
    _print_json(result)
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
