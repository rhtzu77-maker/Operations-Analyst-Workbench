"""Pytest configuration: disable outbound telemetry/tracing SDKs during automated tests."""
from __future__ import annotations

import os

for _k, _v in (
    ("LANGCHAIN_TRACING_V2", "false"),
    ("LANGSMITH_TRACING", "false"),
    ("OTEL_SDK_DISABLED", "true"),
    ("DO_NOT_TRACK", "1"),
    ("POWERSHELL_TELEMETRY_OPTOUT", "1"),
    ("DOTNET_CLI_TELEMETRY_OPTOUT", "1"),
):
    os.environ.setdefault(_k, _v)
