"""Daemon scheduler and cron / launchd configuration generator for hourly execution."""

from datetime import datetime, timezone, timedelta
import json
import logging
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any, Dict, Optional

from librus_collector.sync_engine import LibrusSyncEngine

import shutil

logger = logging.getLogger(__name__)


def get_uv_path() -> str:
    """Find absolute path to uv binary, taking macOS Homebrew and standard paths into account."""
    found = shutil.which("uv")
    if found:
        return found
    common_paths = [
        "/opt/homebrew/bin/uv",
        "/usr/local/bin/uv",
        str(Path.home() / ".cargo/bin/uv"),
        str(Path.home() / ".local/bin/uv"),
    ]
    for p in common_paths:
        if Path(p).exists():
            return p
    return "uv"


class DaemonScheduler:
    """Manages continuous hourly sync cycles with graceful termination."""

    def __init__(self, engine: Optional[LibrusSyncEngine] = None, interval_seconds: int = 3600):
        self.engine = engine or LibrusSyncEngine()
        self.interval_seconds = interval_seconds
        self.is_running = False
        self._setup_signals()

    def _setup_signals(self) -> None:
        """Register signal handlers for clean exit (safe in worker threads)."""
        try:
            signal.signal(signal.SIGINT, self._handle_exit)
            signal.signal(signal.SIGTERM, self._handle_exit)
        except (ValueError, AttributeError):
            pass

    def _handle_exit(self, signum, frame) -> None:
        logger.info("Received termination signal (%d). Shutting down scheduler gracefully...", signum)
        self.is_running = False

    def start(self) -> None:
        """Start daemon loop running sync every interval_seconds."""
        self.is_running = True
        logger.info(
            "Librus Collector daemon started. Syncing every %d seconds (%0.1f hours). Press Ctrl+C to stop.",
            self.interval_seconds,
            self.interval_seconds / 3600,
        )

        while self.is_running:
            try:
                res = self.engine.run_sync()
                if res.success:
                    logger.info(
                        "Sync completed: %d new items synced to %s.",
                        res.items_synced,
                        res.target_type,
                    )
                else:
                    logger.warning("Sync run reported failure: %s", res.error_message)

            except Exception as e:
                logger.error("Unexpected error in sync daemon cycle: %s", e)

            # Sleep in small increments to respond promptly to termination signals
            next_run = datetime.now(timezone.utc) + timedelta(seconds=self.interval_seconds)
            logger.info("Next sync scheduled for: %s", next_run.strftime("%Y-%m-%d %H:%M:%S UTC"))

            elapsed = 0
            while self.is_running and elapsed < self.interval_seconds:
                sleep_chunk = min(1.0, self.interval_seconds - elapsed)
                time.sleep(sleep_chunk)
                elapsed += sleep_chunk

        logger.info("Librus Collector daemon stopped.")


def generate_crontab_line(project_dir: Path) -> str:
    """Generate crontab line for hourly execution with explicit PATH."""
    abs_dir = project_dir.resolve()
    uv_bin = get_uv_path()
    return f"0 * * * * cd {abs_dir} && PATH=/opt/homebrew/bin:/usr/local/bin:$PATH {uv_bin} run librus-sync run >> {abs_dir}/sync.log 2>&1"


def get_librus_sync_command(project_dir: Path) -> str:
    """Return the preferred command string to invoke librus-sync inside project_dir."""
    abs_dir = project_dir.resolve()
    venv_bin = abs_dir / ".venv" / "bin" / "librus-sync"
    if venv_bin.exists():
        return str(venv_bin)
    return f"{get_uv_path()} run librus-sync"


def detect_local_timezone() -> str:
    """Detect the host's IANA timezone name (e.g. 'Europe/Warsaw'), falling back to 'UTC'."""
    tz_env = os.getenv("TZ")
    if tz_env and "/" in tz_env:
        return tz_env.strip()
    localtime = Path("/etc/localtime")
    try:
        if localtime.is_symlink():
            target = str(localtime.resolve())
            if "/zoneinfo/" in target:
                return target.split("/zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


def generate_hourly_sidecar_config(
    project_dir: Path,
    tz: Optional[str] = None,
    cron: str = "0 * * * *",
) -> Dict[str, Any]:
    """Generate Antigravity sidecar.json config for hourly Librus sync."""
    abs_dir = project_dir.resolve()
    iana_tz = tz or detect_local_timezone()
    sync_cmd = get_librus_sync_command(abs_dir)
    log_path = abs_dir / "sync.log"
    shell_cmd = (
        f"cd {abs_dir} && "
        f"PATH=/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH "
        f"{sync_cmd} run >> {log_path} 2>&1"
    )
    return {
        "builtin": "schedule",
        "args": [
            f"CRON_TZ={iana_tz} {cron}",
            "/bin/sh",
            "-c",
            shell_cmd,
        ],
        "restart_policy": "always",
        "display_name": "Librus Hourly Sync",
        "description": (
            f"Runs Librus Collector on schedule ({cron}, {iana_tz}), syncing new items "
            "to Google Docs, data/items/, and Telegram, and logging to sync.log."
        ),
    }


def generate_daily_monitor_sidecar_config(
    project_dir: Path,
    conversation_id: Optional[str] = None,
    tz: Optional[str] = None,
    monitor_time: str = "19:00",
    reuse_conversation: bool = True,
) -> Dict[str, Any]:
    """
    Generate Antigravity sidecar.json config for the daily Librus error monitor.
    By default, uses `--reuse-conversation` with `agentapi new-conversation` so
    every daily run continues a single conversation inside the automation's own
    project while keeping editable Instructions in the Automations dashboard.
    When conversation_id is explicitly provided, posts into that conversation via
    `agentapi send-message --as-user`.
    """
    abs_dir = project_dir.resolve()
    iana_tz = tz or detect_local_timezone()
    parts = monitor_time.strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"Invalid monitor_time '{monitor_time}'. Expected HH:MM (24-hour), e.g. '19:00'.")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid monitor_time '{monitor_time}'. Hour must be 00-23 and minute 00-59.")

    cron_expr = f"CRON_TZ={iana_tz} {minute} {hour} * * *"
    log_path = abs_dir / "sync.log"
    state_path = abs_dir / ".librus_state.json"
    sync_cmd = get_librus_sync_command(abs_dir)

    prompt = (
        f"Daily Librus sync health check for {abs_dir}: "
        f"1) Inspect {log_path} (last 200 lines) for any [ERROR], [WARNING], Traceback, or FAILED entries from the last 24 hours, "
        f"and confirm the latest sync cycle timestamp in {log_path} is within the last 2 hours. "
        f"2) Read {state_path} (or run `{sync_cmd} status`) to check total synced items and when the last new item was synced. "
        "3) Reply with a concise status report: a 2-line OK summary if healthy, or a clear summary of any errors/stale sync and suggested fix."
    )

    if conversation_id:
        args = [
            cron_expr,
            "agentapi",
            "send-message",
            "--as-user",
            conversation_id,
            prompt,
        ]
        target_desc = f"into conversation {conversation_id}"
    elif reuse_conversation:
        args = [
            cron_expr,
            "--reuse-conversation",
            "agentapi",
            "new-conversation",
            "--",
            prompt,
        ]
        target_desc = "in a single reused conversation"
    else:
        args = [
            cron_expr,
            "agentapi",
            "new-conversation",
            "--",
            prompt,
        ]
        target_desc = "in a new conversation"

    return {
        "builtin": "schedule",
        "args": args,
        "restart_policy": "always",
        "display_name": "Librus Daily Monitor",
        "description": (
            f"Every day at {hour:02d}:{minute:02d} ({iana_tz}), checks Librus sync logs and state "
            f"for errors or stale runs and posts a concise health report {target_desc}."
        ),
        "agent_permissions": {
            "workspace_uris": [f"file://{abs_dir}"],
            "access_grants": [
                f"read_file({log_path})",
                f"read_file({state_path})",
                f"command({sync_cmd} status)",
            ],
        },
    }


def generate_launchd_plist(project_dir: Path, label: str = "com.librus.collector") -> str:
    """Generate macOS launchd plist for hourly execution with verified uv path and environment."""
    abs_dir = project_dir.resolve()
    uv_bin = get_uv_path()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>WorkingDirectory</key>
    <string>{abs_dir}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
    <key>ProgramArguments</key>
    <array>
        <string>{uv_bin}</string>
        <string>run</string>
        <string>librus-sync</string>
        <string>run</string>
    </array>
    <key>StartInterval</key>
    <integer>3600</integer>
    <key>StandardOutPath</key>
    <string>{abs_dir}/sync.log</string>
    <key>StandardErrorPath</key>
    <string>{abs_dir}/sync.log</string>
    <key>RunAtLoad</key>
    <true/>
</dict>
</plist>
"""
