"""Antigravity CLI (`agy`) installer, Drive binary cache, settings merge, and tmux runner."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import SessionConfig, get_secret, update_status

AUTH_URL_RE = re.compile(r"https://accounts\.google\.com/\S+|https://antigravity\.google/\S+")
TMUX_SESSION_NAME = "agy-remote"


def find_agy_binary(home_dir: Path) -> Path | None:
    """Locate the `agy` binary on PATH or in ~/.local/bin."""
    found = shutil.which("agy")
    if found:
        return Path(found)
    candidate = home_dir / ".local" / "bin" / "agy"
    if candidate.is_file():
        return candidate
    return None


def install_or_restore_agy(cfg: SessionConfig) -> dict[str, object]:
    """Restore cached `agy` binary from Drive or install via official script."""
    agy_cfg = cfg.raw["antigravity"]
    if not agy_cfg.get("enabled", True):
        return {"enabled": False, "installed": False}

    local_bin = cfg.paths.home_dir / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    target_bin = local_bin / "agy"
    cached_bin = cfg.paths.drive_cache_bin / "agy"

    source = "existing"
    if not agy_cfg.get("auto_update", False):
        if target_bin.is_file():
            source = "local"
        elif agy_cfg.get("cache_binary_on_drive", True) and cached_bin.is_file():
            shutil.copy2(cached_bin, target_bin)
            if os.name == "posix":
                os.chmod(target_bin, 0o755)
            source = "drive-cache"

    if not target_bin.is_file() or agy_cfg.get("auto_update", False):
        install_url = str(agy_cfg.get("install_url") or "https://antigravity.google/cli/install.sh")
        proc = subprocess.run(
            ["bash", "-lc", f"curl -fsSL {shlex.quote(install_url)} | bash"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            res = {
                "enabled": True,
                "installed": False,
                "source": "installer-failed",
                "stderr": proc.stderr.strip()[:500],
            }
            update_status(cfg.paths, {"antigravity": res})
            return res
        source = "official-installer"

    resolved = find_agy_binary(cfg.paths.home_dir)
    if resolved and agy_cfg.get("cache_binary_on_drive", True) and cfg.paths.drive_cache_bin.exists():
        try:
            if not cached_bin.exists() or source == "official-installer":
                shutil.copy2(resolved, cached_bin)
        except OSError:
            pass

    version = ""
    if resolved:
        v_proc = subprocess.run([str(resolved), "--version"], capture_output=True, text=True)
        if v_proc.returncode == 0:
            version = v_proc.stdout.strip().splitlines()[0] if v_proc.stdout.strip() else ""

    res = {
        "enabled": True,
        "installed": resolved is not None,
        "binary": str(resolved) if resolved else "",
        "source": source,
        "version": version,
    }
    update_status(cfg.paths, {"antigravity": res})
    return res


def merge_agy_settings(cfg: SessionConfig) -> Path:
    """Merge default settings into ~/.gemini/antigravity-cli/settings.json without clobbering user edits."""
    settings_dir = cfg.paths.home_dir / ".gemini" / "antigravity-cli"
    settings_dir.mkdir(parents=True, exist_ok=True)
    settings_path = settings_dir / "settings.json"

    existing: dict[str, Any] = {}
    if settings_path.is_file():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    defaults: dict[str, Any] = {}
    tmpl_path = cfg.paths.repo_root / "templates" / "agy_settings.json"
    if tmpl_path.is_file():
        try:
            defaults.update(json.loads(tmpl_path.read_text(encoding="utf-8")))
        except Exception:
            pass

    user_defaults = cfg.raw["antigravity"].get("default_settings", {})
    if isinstance(user_defaults, dict):
        defaults.update(user_defaults)

    # Preserve existing user-edited keys; only fill missing keys
    merged = dict(existing)
    for k, v in defaults.items():
        if k not in merged:
            merged[k] = v

    # Always ensure configured workspace_dir is in trustedWorkspaces
    trusted = list(merged.get("trustedWorkspaces") or [])
    ws_str = str(cfg.paths.workspace_dir)
    if ws_str not in trusted:
        trusted.append(ws_str)
    merged["trustedWorkspaces"] = trusted

    # Ensure remote-control hostname matches device_name if not customized
    if cfg.device_name and "cliRemoteControlHostname" not in merged:
        merged["cliRemoteControlHostname"] = cfg.device_name

    settings_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return settings_path


def configure_api_keys(cfg: SessionConfig) -> list[str]:
    """Export optional API key secrets for headless / BYOK usage."""
    exported: list[str] = []
    for key_name in ("ANTIGRAVITY_API_KEY", "GEMINI_API_KEY"):
        val = get_secret(key_name, "")
        if val:
            cfg.add_env_export(key_name, val)
            exported.append(key_name)
    return exported


def detect_remote_control_command(agy_bin: str, device_name: str) -> list[str]:
    """Inspect installed `agy` CLI help text to pick the best non-systemd remote-control invocation."""
    try:
        rc_help = subprocess.run(
            [agy_bin, "remote-control", "--help"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        combined = f"{rc_help.stdout}\n{rc_help.stderr}".lower()
        if rc_help.returncode == 0 and "serve" in combined:
            return [agy_bin, "remote-control", "serve", "--name", device_name]
    except Exception:
        pass

    try:
        top_help = subprocess.run(
            [agy_bin, "--help"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        combined = f"{top_help.stdout}\n{top_help.stderr}".lower()
        if "--remote-control" in combined:
            return [agy_bin, "--remote-control"]
    except Exception:
        pass

    return [agy_bin]


def start_agy_remote_session(cfg: SessionConfig) -> dict[str, object]:
    """Start Antigravity CLI Remote Control inside a persistent tmux session."""
    rc_cfg = cfg.raw["antigravity"]["remote_control"]
    if not cfg.raw["antigravity"].get("enabled", True) or not rc_cfg.get("enabled", True):
        return {"started": False, "reason": "disabled in config"}

    agy_bin = find_agy_binary(cfg.paths.home_dir)
    if not agy_bin:
        return {"started": False, "reason": "agy binary not installed"}

    if not shutil.which("tmux"):
        return {"started": False, "reason": "tmux not installed"}

    cmd_parts = detect_remote_control_command(str(agy_bin), cfg.device_name)
    cmd_str = " ".join(shlex.quote(p) for p in cmd_parts)
    log_file = cfg.paths.logs_dir / "agy-remote.log"

    # Restart cleanly if tmux session already exists
    subprocess.run(["tmux", "kill-session", "-t", TMUX_SESSION_NAME], capture_output=True)

    # Set SSH_CONNECTION so headless OAuth automatically uses copy/paste URL mode if login is needed
    launch_shell = (
        f'source {shlex.quote(str(cfg.paths.env_file))} 2>/dev/null || true; '
        f'export SSH_CONNECTION="127.0.0.1 1 127.0.0.1 22"; '
        f'cd {shlex.quote(str(cfg.paths.workspace_dir))}; '
        f'echo "[colab-agy] Starting: {cmd_str}"; '
        f'{cmd_str}; '
        f'echo "[colab-agy] Process exited. Dropping to interactive shell..."; '
        f'exec bash -l'
    )

    proc = subprocess.run(
        [
            "tmux",
            "new-session",
            "-d",
            "-s",
            TMUX_SESSION_NAME,
            "-c",
            str(cfg.paths.workspace_dir),
            "bash",
            "-lc",
            launch_shell,
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        res = {"started": False, "reason": proc.stderr.strip()[:300]}
        update_status(cfg.paths, {"antigravity": {"remote_control": res}})
        return res

    # Pipe pane output to log file for diagnostics & OAuth URL detection
    log_file.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "tmux",
            "pipe-pane",
            "-o",
            "-t",
            TMUX_SESSION_NAME,
            f"cat >> {shlex.quote(str(log_file))}",
        ],
        capture_output=True,
    )

    # Wait briefly and inspect initial pane content to see if OAuth sign-in is required
    time.sleep(2.5)
    capture = subprocess.run(
        ["tmux", "capture-pane", "-p", "-t", TMUX_SESSION_NAME, "-S", "-40"],
        capture_output=True,
        text=True,
    )
    pane_text = capture.stdout or ""
    auth_urls = AUTH_URL_RE.findall(pane_text)
    needs_auth = bool(auth_urls) or any(
        hint in pane_text.lower()
        for hint in ("continue with google", "sign in", "authenticate", "authorization url")
    )

    res: dict[str, object] = {
        "started": True,
        "tmux_session": TMUX_SESSION_NAME,
        "device_name": cfg.device_name,
        "command": cmd_str,
        "dashboard_url": "https://antigravity.google",
        "needs_first_time_login": needs_auth,
        "auth_url": auth_urls[0] if auth_urls else "",
        "log_file": str(log_file),
    }
    update_status(cfg.paths, {"antigravity": {"remote_control": res}})
    return res
