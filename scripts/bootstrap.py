#!/usr/bin/env python3
"""Main orchestrator for colab-agy-remote persistent Google Colab sessions."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib.agy_manager import (  # noqa: E402
    configure_api_keys,
    install_or_restore_agy,
    merge_agy_settings,
    start_agy_remote_session,
)
from lib.config import SessionConfig, load_config, resolve_storage_backend, update_status  # noqa: E402
from lib.env_setup import (  # noqa: E402
    install_apt_packages,
    run_hook,
    setup_caches_and_uv,
    setup_dotfiles_and_cli_helpers,
    setup_git_and_repos,
)
from lib.keyring_dbus import setup_headless_keyring  # noqa: E402
from lib.rclone_storage import mount_personal_drive_if_enabled, rclone_remote_root  # noqa: E402
from lib.remote_tunnel import start_all_remote_providers  # noqa: E402
from lib.state_sync import backup_to_drive, restore_from_drive, storage_is_available  # noqa: E402


def _banner(title: str) -> None:
    print(f"\n{'=' * 72}\n  {title}\n{'=' * 72}", flush=True)


def _step(num: int, total: int, label: str) -> None:
    print(f"[{num}/{total}] {label}...", flush=True)


def _detect_gpu() -> str:
    if not shutil.which("nvidia-smi"):
        return "CPU only (no NVIDIA GPU detected)"
    proc = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip().splitlines()[0]
    return "CPU only"


def _start_sync_daemon(cfg: SessionConfig) -> dict[str, object]:
    if not cfg.raw["sync"].get("enabled", True):
        return {"started": False, "reason": "disabled in config"}
    if not storage_is_available(cfg):
        return {"started": False, "reason": "Persistent storage not available"}

    # Stop any previous daemon started in the same Colab runtime
    if cfg.paths.sync_pid_file.is_file():
        try:
            old_pid = int(cfg.paths.sync_pid_file.read_text(encoding="utf-8").strip())
            os.kill(old_pid, 15)
            time.sleep(0.5)
        except Exception:
            pass

    daemon_script = cfg.paths.repo_root / "scripts" / "lib" / "sync_daemon.py"
    log_file = cfg.paths.logs_dir / "sync_daemon.log"
    with log_file.open("ab") as log_fh:
        proc = subprocess.Popen(
            [sys.executable, str(daemon_script), "--config", str(cfg.config_path)],
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
        )
    return {
        "started": True,
        "pid": proc.pid,
        "interval_seconds": cfg.raw["sync"].get("interval_seconds", 180),
        "log_file": str(log_file),
    }


def _print_dashboard(
    cfg: SessionConfig,
    gpu_info: str,
    restore_res: dict[str, object],
    keyring_res: dict[str, object],
    agy_install: dict[str, object],
    agy_remote: dict[str, object],
    tunnels: dict[str, object],
    elapsed_sec: float,
) -> None:
    _banner(f"COLAB ANTIGRAVITY SESSION READY  ({elapsed_sec:.1f}s)")
    print(f"  Session Name   : {cfg.session_name}")
    print(f"  Device Name    : {cfg.device_name}")
    print(f"  Hardware       : {gpu_info}")
    print(f"  Workspace      : {cfg.paths.workspace_dir}")
    backend = resolve_storage_backend(cfg)
    storage_target = rclone_remote_root(cfg) if backend == "rclone" else str(cfg.paths.drive_root)
    print(f"  Storage Backend: {backend} -> {storage_target} ({'connected' if restore_res.get('ok') else 'NOT connected'})")
    print(f"  Keyring Persist: {'ACTIVE (OAuth auto-restores)' if keyring_res.get('ready') else 'inactive (use API key or re-login)'}")

    print("\n--- 1. Antigravity CLI (`agy`) & Remote Control ---")
    if agy_install.get("installed"):
        print(f"  Binary         : {agy_install.get('binary')} ({agy_install.get('source')}) {agy_install.get('version', '')}")
        if agy_remote.get("started"):
            print(f"  Remote Control : https://antigravity.google  -> select device '{cfg.device_name}'")
            print(f"  tmux Session   : tmux attach -t {agy_remote.get('tmux_session')}  (or run `agy-attach`)")
            if agy_remote.get("needs_first_time_login"):
                print("  [!] First-time Google sign-in required for `agy`:")
                if agy_remote.get("auth_url"):
                    print(f"      Open URL : {agy_remote.get('auth_url')}")
                print("      Connect via Web Terminal or SSH below, then run `agy-login` once.")
                print("      After login, credentials auto-sync to Google Drive for future sessions!")
    else:
        print(f"  Status         : Not installed ({agy_install.get('stderr', 'check logs')})")

    print("\n--- 2. Remote Terminal / SSH Access ---")
    ssh_info = tunnels.get("ssh", {}) if isinstance(tunnels, dict) else {}
    if isinstance(ssh_info, dict) and ssh_info.get("running"):
        if ssh_info.get("generated_password"):
            print(f"  One-Time SSH PW: {ssh_info['generated_password']}  (Tip: add SSH_PUBLIC_KEY to Colab Secrets)")
        elif ssh_info.get("pubkey_configured"):
            print("  SSH Auth       : Public Key (~/.ssh/authorized_keys)")

    ts = tunnels.get("tailscale", {}) if isinstance(tunnels, dict) else {}
    if isinstance(ts, dict) and ts.get("connected"):
        print(f"  [Tailscale]    : {ts.get('ssh_command')}   (or: {ts.get('tailscale_ssh_command')})")
        print(f"                   IP: {ts.get('ip')}  |  DNS: {ts.get('dns_name')}")
    elif isinstance(ts, dict) and ts.get("enabled"):
        print(f"  [Tailscale]    : skipped ({ts.get('reason')})")

    cf = tunnels.get("cloudflare", {}) if isinstance(tunnels, dict) else {}
    if isinstance(cf, dict) and cf.get("connected"):
        print(f"  [Cloudflare]   : {cf.get('ssh_command')}")
    elif isinstance(cf, dict) and cf.get("enabled"):
        print(f"  [Cloudflare]   : unavailable ({cf.get('reason')})")

    ng = tunnels.get("ngrok", {}) if isinstance(tunnels, dict) else {}
    if isinstance(ng, dict) and ng.get("connected"):
        print(f"  [ngrok]        : {ng.get('ssh_command')}")

    wt = tunnels.get("web_terminal", {}) if isinstance(tunnels, dict) else {}
    if isinstance(wt, dict) and wt.get("running"):
        print(f"  [Web Terminal] : {wt.get('url')}")
        print(f"                   User: {wt.get('username')}  |  Pass: {wt.get('password')}")

    print("\n--- 3. Useful Commands Inside Colab / SSH ---")
    print("  agy-attach         Attach directly to the live `agy` tmux session")
    print("  agy-login          Run headless OAuth sign-in & immediately sync credentials to Drive")
    print("  colab-sync now     Force immediate sync of workspace + ~/.gemini + keyrings to Drive")
    print("  colab-sync snap    Save a compressed rollback snapshot to Google Drive")
    print("  session-status     Show live GPU, sync status, tunnels, and active processes")
    print("=" * 72, flush=True)


def run_bootstrap(
    config_path: str | None = None,
    *,
    dry_run: bool = False,
    skip_apt: bool = False,
    no_tunnels: bool = False,
) -> int:
    t0 = time.monotonic()
    cfg = load_config(config_path=config_path)
    cfg.paths.ensure_runtime_dirs()

    tz = str(cfg.raw["session"].get("timezone") or "UTC")
    cfg.add_env_export("TZ", tz)

    if dry_run:
        backend = resolve_storage_backend(cfg)
        print(f"[dry-run] Config loaded: {cfg.config_path}")
        print(f"[dry-run] Session: {cfg.session_name} | Device: {cfg.device_name}")
        print(f"[dry-run] Workspace: {cfg.paths.workspace_dir}")
        print(f"[dry-run] Storage backend: {backend} | Drive root: {cfg.paths.drive_root}")
        cfg.write_env_file()
        update_status(cfg.paths, {"dry_run": True, "session_name": cfg.session_name, "storage": {"backend": backend}})
        return 0

    total_steps = 9
    _banner(f"Bootstrapping Persistent Colab Session: {cfg.session_name}")

    # 1. Hardware info
    _step(1, total_steps, "Detecting runtime hardware and storage")
    gpu_info = _detect_gpu()
    update_status(
        cfg.paths,
        {
            "session_name": cfg.session_name,
            "device_name": cfg.device_name,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "gpu": gpu_info,
        },
    )

    # 2. Restore state from Google Drive (via rclone personal Drive or Colab drive_mount)
    backend = resolve_storage_backend(cfg)
    _step(2, total_steps, f"Restoring persisted state & workspace ({backend})")
    restore_res = restore_from_drive(cfg)
    if backend == "rclone":
        mount_personal_drive_if_enabled(cfg)
    print(f"      Restored: {restore_res.get('restored') or 'fresh session'}", flush=True)

    # 3. System packages, uv, Python deps, Git repos, CLI helpers
    _step(3, total_steps, "Ensuring system packages, CLI helpers, Python caches & Git repos")
    install_apt_packages(cfg, skip=skip_apt)
    setup_dotfiles_and_cli_helpers(cfg)
    setup_caches_and_uv(cfg)
    setup_git_and_repos(cfg)

    # 4. Headless D-Bus + GNOME Keyring for persistent `agy` OAuth
    _step(4, total_steps, "Initializing headless D-Bus & GNOME Keyring")
    keyring_res = setup_headless_keyring(cfg)
    configure_api_keys(cfg)

    # 5. Write deterministic runtime env & wire shell profiles
    _step(5, total_steps, "Writing shared runtime environment (/run/colab-agy/env.sh)")
    cfg.write_env_file()
    cfg.install_shell_hooks()
    run_hook(cfg, "pre_start")

    # 6. Install/restore Antigravity CLI (`agy`) & merge settings
    _step(6, total_steps, "Installing / restoring Antigravity CLI (`agy`) & settings")
    agy_install = install_or_restore_agy(cfg)
    merge_agy_settings(cfg)
    agy_remote = start_agy_remote_session(cfg)

    # 7. Start SSH & Remote Tunnel providers
    _step(7, total_steps, "Starting SSH server and remote tunnel providers")
    tunnels = {} if no_tunnels else start_all_remote_providers(cfg)

    # 8. Start background Auto-Sync daemon & perform initial state sync
    _step(8, total_steps, "Starting Google Drive auto-sync daemon")
    skipped = restore_res.get("skipped") or []
    if ".gemini" in skipped:
        print(
            "      [warn] Skipping bootstrap-initial sync and sync_daemon because restoring ~/.gemini failed "
            "(prevents overwriting Drive state with an empty ~/.gemini). "
            "Once resolved, run `colab-sync restore && colab-sync now`.",
            flush=True,
        )
    else:
        _start_sync_daemon(cfg)
        backup_to_drive(cfg, reason="bootstrap-initial")

    # 9. Post-start hook & summary dashboard
    _step(9, total_steps, "Running post-start hook & printing connection dashboard")
    run_hook(cfg, "post_start")

    _print_dashboard(
        cfg=cfg,
        gpu_info=gpu_info,
        restore_res=restore_res,
        keyring_res=keyring_res,
        agy_install=agy_install,
        agy_remote=agy_remote,
        tunnels=tunnels,
        elapsed_sec=time.monotonic() - t0,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Bootstrap a persistent Colab + Antigravity CLI session")
    parser.add_argument("--config", default=None, help="Path to session.yaml")
    parser.add_argument("--dry-run", action="store_true", help="Validate config & write env without launching services")
    parser.add_argument("--skip-apt", action="store_true", help="Skip apt-get installs")
    parser.add_argument("--no-tunnels", action="store_true", help="Do not start SSH or remote tunnels")
    args = parser.parse_args()
    return run_bootstrap(
        config_path=args.config,
        dry_run=args.dry_run,
        skip_apt=args.skip_apt,
        no_tunnels=args.no_tunnels,
    )


if __name__ == "__main__":
    raise SystemExit(main())
