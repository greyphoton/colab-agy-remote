#!/usr/bin/env python3
"""Background auto-sync daemon: periodically syncs local state & workspace to Drive."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Allow running directly as a script (`python3 scripts/lib/sync_daemon.py`)
SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.config import load_config, update_status  # noqa: E402
from lib.state_sync import backup_to_drive  # noqa: E402


_STOP_REQUESTED = False


def _handle_signal(signum: int, _frame: object) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def _log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{ts}] [sync-daemon] {msg}", flush=True)


def run_daemon(config_path: str | None) -> int:
    cfg = load_config(config_path=config_path)
    cfg.paths.ensure_runtime_dirs()

    interval = max(30, int(cfg.raw["sync"].get("interval_seconds", 180)))
    cfg.paths.sync_pid_file.write_text(str(os.getpid()), encoding="utf-8")

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    _log(f"Started (pid={os.getpid()}, interval={interval}s, drive={cfg.paths.drive_root})")
    update_status(
        cfg.paths,
        {"sync_daemon": {"running": True, "pid": os.getpid(), "interval_seconds": interval}},
    )

    try:
        while not _STOP_REQUESTED:
            # Sleep in 1-second chunks so SIGTERM triggers immediate final sync
            for _ in range(interval):
                if _STOP_REQUESTED:
                    break
                time.sleep(1)

            if _STOP_REQUESTED:
                break

            try:
                res = backup_to_drive(cfg, reason="periodic")
                if res.get("ok"):
                    _log(f"Synced {len(res.get('synced', []))} targets to Drive.")
                else:
                    _log(f"Sync skipped: {res.get('reason')}")
            except Exception as exc:
                _log(f"Sync error: {exc}")

        _log("Shutdown signal received; performing final backup to Drive...")
        try:
            res = backup_to_drive(cfg, reason="shutdown")
            _log(f"Final sync complete: ok={res.get('ok')}")
        except Exception as exc:
            _log(f"Final sync error: {exc}")
    finally:
        update_status(cfg.paths, {"sync_daemon": {"running": False, "pid": None}})
        try:
            if cfg.paths.sync_pid_file.exists():
                cfg.paths.sync_pid_file.unlink()
        except OSError:
            pass

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="colab-agy-remote background Drive sync daemon")
    parser.add_argument("--config", default=None, help="Path to session.yaml")
    args = parser.parse_args()
    return run_daemon(args.config)


if __name__ == "__main__":
    raise SystemExit(main())
