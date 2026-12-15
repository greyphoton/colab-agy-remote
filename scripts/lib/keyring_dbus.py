"""Headless D-Bus and GNOME Keyring bootstrap for persistent `agy` OAuth tokens."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from .config import SessionConfig, get_secret, update_status


def parse_keyring_output(stdout: str) -> dict[str, str]:
    """Parse KEY=VALUE lines emitted by gnome-keyring-daemon."""
    parsed: dict[str, str] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip(";").strip('"').strip("'")
        if key in {"GNOME_KEYRING_CONTROL", "SSH_AUTH_SOCK", "GNOME_KEYRING_PID"}:
            parsed[key] = value
    return parsed


def _ensure_default_keyring_pointer(keyrings_dir: Path) -> None:
    """Ensure ~/.local/share/keyrings/default points to 'login' if a keyring exists."""
    keyrings_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(keyrings_dir, 0o700)
        except OSError:
            pass
    default_file = keyrings_dir / "default"
    if not default_file.exists():
        default_file.write_text("login", encoding="utf-8")


def _dbus_is_responsive(address: str) -> bool:
    """Check if the D-Bus session bus at address responds."""
    if not shutil.which("dbus-send"):
        return False
    env = os.environ.copy()
    env["DBUS_SESSION_BUS_ADDRESS"] = address
    proc = subprocess.run(
        [
            "dbus-send",
            "--session",
            "--dest=org.freedesktop.DBus",
            "--type=method_call",
            "--print-reply",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus.ListNames",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return proc.returncode == 0


def start_session_dbus(cfg: SessionConfig) -> str | None:
    """Start a deterministic headless D-Bus session daemon without requiring X11."""
    cfg.paths.ensure_runtime_dirs()
    dbus_addr = f"unix:path={cfg.paths.dbus_socket}"

    if cfg.paths.dbus_socket.exists() and _dbus_is_responsive(dbus_addr):
        cfg.add_env_export("DBUS_SESSION_BUS_ADDRESS", dbus_addr)
        return dbus_addr

    if cfg.paths.dbus_socket.exists():
        try:
            cfg.paths.dbus_socket.unlink()
        except OSError:
            pass

    if not shutil.which("dbus-daemon"):
        return None

    proc = subprocess.run(
        [
            "dbus-daemon",
            "--session",
            "--fork",
            f"--address={dbus_addr}",
            "--print-address",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        return None

    resolved_addr = proc.stdout.strip() or dbus_addr
    cfg.add_env_export("DBUS_SESSION_BUS_ADDRESS", resolved_addr)
    return resolved_addr


def _probe_secret_service(env: dict[str, str]) -> bool:
    """Verify org.freedesktop.secrets works by storing and reading a probe key."""
    if not shutil.which("secret-tool"):
        return False
    try:
        store = subprocess.run(
            [
                "secret-tool",
                "store",
                "--label=colab-agy-healthcheck",
                "service",
                "colab-agy-healthcheck",
                "account",
                "probe",
            ],
            input="ok",
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if store.returncode != 0:
            return False
        lookup = subprocess.run(
            [
                "secret-tool",
                "lookup",
                "service",
                "colab-agy-healthcheck",
                "account",
                "probe",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return lookup.returncode == 0 and lookup.stdout.strip() == "ok"
    except Exception:
        return False


def setup_headless_keyring(cfg: SessionConfig) -> dict[str, object]:
    """Start D-Bus + unlocked GNOME Keyring so `agy` persists OAuth across sessions."""
    if not cfg.raw["antigravity"].get("persist_keyring", True):
        status = {"enabled": False, "ready": False, "reason": "disabled in config"}
        update_status(cfg.paths, {"keyring": status})
        return status

    if os.name != "posix":
        status = {"enabled": True, "ready": False, "reason": "non-posix host"}
        update_status(cfg.paths, {"keyring": status})
        return status

    dbus_addr = start_session_dbus(cfg)
    if not dbus_addr:
        status = {
            "enabled": True,
            "ready": False,
            "reason": "dbus-daemon not available",
        }
        update_status(cfg.paths, {"keyring": status})
        return status

    keyrings_dir = cfg.paths.home_dir / ".local" / "share" / "keyrings"
    _ensure_default_keyring_pointer(keyrings_dir)

    if not shutil.which("gnome-keyring-daemon"):
        status = {
            "enabled": True,
            "ready": False,
            "dbus": dbus_addr,
            "reason": "gnome-keyring-daemon not installed",
        }
        update_status(cfg.paths, {"keyring": status})
        return status

    # Password from Colab Secrets (empty password = seamless automatic headless unlock)
    password = get_secret("KEYRING_PASSWORD", "")
    env = os.environ.copy()
    env["DBUS_SESSION_BUS_ADDRESS"] = dbus_addr

    # Ensure XDG_RUNTIME_DIR exists (gnome-keyring puts its control socket here)
    xdg_runtime = Path(env.get("XDG_RUNTIME_DIR") or str(cfg.paths.runtime_dir / "xdg"))
    xdg_runtime.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(xdg_runtime, 0o700)
    except OSError:
        pass
    env["XDG_RUNTIME_DIR"] = str(xdg_runtime)
    cfg.add_env_export("XDG_RUNTIME_DIR", str(xdg_runtime))

    proc = subprocess.run(
        [
            "gnome-keyring-daemon",
            "--replace",
            "--daemonize",
            "--components=secrets",
            "--unlock",
        ],
        input=f"{password}\n",
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )

    parsed = parse_keyring_output(proc.stdout)
    for k, v in parsed.items():
        if k != "SSH_AUTH_SOCK":  # Don't hijack user's forwarded SSH agent
            cfg.add_env_export(k, v)
            env[k] = v

    # Give daemon a brief moment to register org.freedesktop.secrets on D-Bus
    time.sleep(0.4)
    verified = _probe_secret_service(env)

    status = {
        "enabled": True,
        "ready": proc.returncode == 0 and verified,
        "dbus": dbus_addr,
        "keyring_control": parsed.get("GNOME_KEYRING_CONTROL", ""),
        "verified_secret_service": verified,
        "keyrings_dir": str(keyrings_dir),
    }
    if proc.returncode != 0:
        status["stderr"] = proc.stderr.strip()[:400]

    update_status(cfg.paths, {"keyring": status})
    return status
