"""Tests for Antigravity sidecar config generators and install-sidecar CLI."""

import json
from unittest.mock import patch
import pytest

from librus_collector.cli import main
from librus_collector.scheduler import (
    generate_daily_monitor_sidecar_config,
    generate_hourly_sidecar_config,
)


def test_generate_hourly_sidecar_config(tmp_path):
    cfg = generate_hourly_sidecar_config(tmp_path, tz="Europe/Warsaw")
    assert cfg["builtin"] == "schedule"
    assert cfg["restart_policy"] == "always"
    assert cfg["display_name"] == "Librus Hourly Sync"
    assert cfg["args"][0] == "CRON_TZ=Europe/Warsaw 0 * * * *"
    assert cfg["args"][1] == "/bin/sh"
    assert cfg["args"][2] == "-c"
    assert f"cd {tmp_path.resolve()}" in cfg["args"][3]
    assert "sync.log" in cfg["args"][3]


def test_generate_daily_monitor_with_conversation_id(tmp_path):
    cfg = generate_daily_monitor_sidecar_config(
        tmp_path,
        conversation_id="abc-123",
        tz="Europe/Warsaw",
        monitor_time="19:00",
    )
    assert cfg["builtin"] == "schedule"
    assert cfg["restart_policy"] == "always"
    assert cfg["display_name"] == "Librus Daily Monitor"
    assert cfg["args"][0] == "CRON_TZ=Europe/Warsaw 0 19 * * *"
    assert cfg["args"][1:5] == ["agentapi", "send-message", "--as-user", "abc-123"]
    assert "sync.log" in cfg["args"][5]
    assert cfg["agent_permissions"]["workspace_uris"] == [f"file://{tmp_path.resolve()}"]


def test_generate_daily_monitor_without_conversation_id(tmp_path):
    cfg = generate_daily_monitor_sidecar_config(
        tmp_path,
        conversation_id=None,
        tz="UTC",
        monitor_time="08:30",
    )
    assert cfg["args"][0] == "CRON_TZ=UTC 30 8 * * *"
    assert cfg["args"][1:5] == ["--reuse-conversation", "agentapi", "new-conversation", "--"]
    assert "sync.log" in cfg["args"][5]


def test_generate_daily_monitor_without_reuse(tmp_path):
    cfg = generate_daily_monitor_sidecar_config(
        tmp_path,
        conversation_id=None,
        tz="UTC",
        monitor_time="08:30",
        reuse_conversation=False,
    )
    assert cfg["args"][0] == "CRON_TZ=UTC 30 8 * * *"
    assert cfg["args"][1:4] == ["agentapi", "new-conversation", "--"]


def test_generate_daily_monitor_invalid_time(tmp_path):
    with pytest.raises(ValueError, match="Invalid monitor_time"):
        generate_daily_monitor_sidecar_config(tmp_path, monitor_time="25:99")


def test_cli_install_sidecar_write(tmp_path, capsys):
    config_dir = tmp_path / "agy_config"
    with patch(
        "sys.argv",
        [
            "librus-sync",
            "install-sidecar",
            "--write",
            "--tz",
            "Europe/Warsaw",
            "--monitor-time",
            "19:00",
            "--config-dir",
            str(config_dir),
        ],
    ):
        main()

    hourly_file = config_dir / "sidecars" / "librus-hourly-sync" / "sidecar.json"
    monitor_file = config_dir / "sidecars" / "librus-daily-monitor" / "sidecar.json"
    assert hourly_file.exists()
    assert monitor_file.exists()

    hourly = json.loads(hourly_file.read_text(encoding="utf-8"))
    monitor = json.loads(monitor_file.read_text(encoding="utf-8"))
    assert hourly["display_name"] == "Librus Hourly Sync"
    assert monitor["args"][1:5] == ["--reuse-conversation", "agentapi", "new-conversation", "--"]

    out = capsys.readouterr().out
    assert "Librus Hourly Sync" in out
    assert "Librus Daily Monitor" in out
