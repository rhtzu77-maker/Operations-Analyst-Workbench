"""Tests for `.env` bootstrap loading and first-run synthetic demo snapshot auto-generation."""
from __future__ import annotations

import os
from pathlib import Path

from opsagent.env_bootstrap import ensure_demo_snapshots, load_dotenv_if_present


def test_load_dotenv_reads_values_without_overriding_existing_env(tmp_path: Path, monkeypatch):
    app_root = tmp_path / "app"
    app_root.mkdir()
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Comment line\n"
        "OPSAGENT_TEST_NEW_VAR='hello_world'\n"
        "export OPSAGENT_TEST_EXPORTED=\"quoted_val\"\n"
        "OPSAGENT_TEST_EXISTING=from_file\n"
        "OPSAGENT_TEST_EMPTY=\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPSAGENT_TEST_NEW_VAR", raising=False)
    monkeypatch.delenv("OPSAGENT_TEST_EXPORTED", raising=False)
    monkeypatch.delenv("OPSAGENT_TEST_EMPTY", raising=False)
    monkeypatch.setenv("OPSAGENT_TEST_EXISTING", "from_shell")

    loaded = load_dotenv_if_present(app_root)
    assert loaded == env_file.resolve()
    assert os.environ["OPSAGENT_TEST_NEW_VAR"] == "hello_world"
    assert os.environ["OPSAGENT_TEST_EXPORTED"] == "quoted_val"
    assert os.environ["OPSAGENT_TEST_EXISTING"] == "from_shell"
    assert "OPSAGENT_TEST_EMPTY" not in os.environ


def test_ensure_demo_snapshots_bootstraps_empty_app_root(tmp_path: Path):
    app_root = tmp_path / "app"
    app_root.mkdir()

    created_first = ensure_demo_snapshots(app_root, quiet=True)
    assert created_first is True
    assert (app_root / "data" / "snapshots" / "contoso_annotated_demo_v1" / "snapshot_manifest.json").is_file()
    assert (app_root / "data" / "snapshots" / "wwi_demo_v1" / "snapshot_manifest.json").is_file()

    created_second = ensure_demo_snapshots(app_root, quiet=True)
    assert created_second is False
