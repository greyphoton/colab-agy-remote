"""Configuration, paths, secrets, and runtime environment management."""

from __future__ import annotations

import copy
import json
import os
import shlex
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None


DEFAULT_CONFIG: dict[str, Any] = {
    "session": {
        "name": "colab-agy-main",
        "workspace_dir": "/workspace",
        "drive_folder": "colab-agy-session",
        "timezone": "UTC",
    },
    "storage": {
        "backend": "auto",
        "rclone": {
            "remote_name": "gdrive",
            "remote_folder": "",
            "mount_personal_drive": False,
            "mount_point": "/content/my_drive",
            "transfers": 8,
        },
    },
    "antigravity": {
        "enabled": True,
        "install_url": "https://antigravity.google/cli/install.sh",
        "cache_binary_on_drive": True,
        "auto_update": False,
        "remote_control": {
            "enabled": True,
            "device_name": "colab-agy-main",
        },
        "default_settings": {
            "allowNonWorkspaceAccess": True,
            "trustedWorkspaces": ["/workspace"],
        },
        "persist_keyring": True,
    },
    "remote": {
        "ssh": {
            "enabled": True,
            "port": 22,
            "persist_host_keys": True,
            "allow_password_auth": True,
        },
        "tailscale": {
            "enabled": True,
            "hostname": "colab-agy",
            "enable_tailscale_ssh": True,
            "persist_state": True,
        },
        "cloudflare": {
            "enabled": True,
            "quick_tunnel_target": "ssh",
            "named_tunnel_hostname": "",
        },
        "ngrok": {
            "enabled": False,
            "region": "us",
        },
        "web_terminal": {
            "enabled": True,
            "port": 7681,
            "username": "colab",
            "expose_via_cloudflare": True,
        },
    },
    "sync": {
        "enabled": True,
        "interval_seconds": 180,
        "max_snapshots": 5,
        "sync_workspace": True,
        "persist_home_paths": [
            ".gemini",
            ".local/share/keyrings",
            ".config/antigravity",
            ".config/agy",
            ".ssh",
            ".gitconfig",
            ".bash_history",
            ".tmux.conf",
        ],
    },
    "environment": {
        "apt_packages": [
            "tmux",
            "rsync",
            "openssh-server",
            "dbus",
            "gnome-keyring",
            "libsecret-1-0",
            "libsecret-tools",
            "jq",
            "ripgrep",
            "fd-find",
            "htop",
            "git-lfs",
        ],
        "python": {
            "use_uv": True,
            "cache_uv_on_drive": True,
            "cache_hf_on_drive": True,
            "packages": [],
            "requirements_file": "",
        },
        "git": {
            "user_name": "",
            "user_email": "",
            "repos": [],
        },
        "hooks": {
            "pre_start": "",
            "post_start": "",
        },
    },
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override into a copy of base."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def get_secret(name: str, default: str = "") -> str:
    """Retrieve a secret from environment variables or Google Colab userdata."""
    env_val = os.environ.get(name)
    if env_val is not None and env_val != "":
        return env_val

    try:
        from google.colab import userdata  # type: ignore

        val = userdata.get(name)
        if val:
            return str(val)
    except Exception:
        pass

    return default


@dataclass
class RuntimePaths:
    """Resolved filesystem paths for the current session."""

    repo_root: Path
    home_dir: Path
    workspace_dir: Path
    drive_mount: Path
    drive_root: Path
    runtime_dir: Path
    logs_dir: Path
    env_file: Path
    status_file: Path
    sync_lock_file: Path
    sync_pid_file: Path
    dbus_socket: Path
    rclone_config_file: Path

    @property
    def drive_state_home(self) -> Path:
        return self.drive_root / "state" / "home"

    @property
    def drive_ssh_host_keys(self) -> Path:
        return self.drive_root / "state" / "ssh_host_keys"

    @property
    def drive_tailscale_state(self) -> Path:
        return self.drive_root / "state" / "tailscale"

    @property
    def drive_workspace(self) -> Path:
        return self.drive_root / "workspace"

    @property
    def drive_cache_bin(self) -> Path:
        return self.drive_root / "cache" / "bin"

    @property
    def drive_cache_uv(self) -> Path:
        return self.drive_root / "cache" / "uv"

    @property
    def drive_cache_hf(self) -> Path:
        return self.drive_root / "cache" / "huggingface"

    @property
    def drive_snapshots(self) -> Path:
        return self.drive_root / "snapshots"

    @property
    def drive_seed(self) -> Path:
        return self.drive_root / "seed"

    @property
    def drive_metadata(self) -> Path:
        return self.drive_root / "metadata"

    def ensure_runtime_dirs(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)

    def ensure_drive_dirs(self) -> None:
        for d in [
            self.drive_root,
            self.drive_state_home,
            self.drive_ssh_host_keys,
            self.drive_tailscale_state,
            self.drive_workspace,
            self.drive_cache_bin,
            self.drive_cache_uv,
            self.drive_cache_hf,
            self.drive_snapshots,
            self.drive_seed,
            self.drive_metadata,
        ]:
            d.mkdir(parents=True, exist_ok=True)


@dataclass
class SessionConfig:
    """Loaded session configuration and resolved runtime paths."""

    raw: dict[str, Any]
    paths: RuntimePaths
    config_path: Path
    env_exports: dict[str, str] = field(default_factory=dict)

    @property
    def session_name(self) -> str:
        return str(self.raw["session"]["name"])

    @property
    def device_name(self) -> str:
        return str(
            self.raw["antigravity"]["remote_control"].get("device_name")
            or self.session_name
        )

    def add_env_export(self, key: str, value: str) -> None:
        self.env_exports[key] = value
        os.environ[key] = value

    def write_env_file(self) -> None:
        """Write deterministic shell exports sourced by SSH, tmux, and Colab cells."""
        self.paths.ensure_runtime_dirs()
        lines = [
            "# Auto-generated by colab-agy-remote. Do not edit manually.",
            f'export COLAB_AGY_REPO={shlex.quote(str(self.paths.repo_root))}',
            f'export COLAB_AGY_CONFIG={shlex.quote(str(self.config_path))}',
            f'export COLAB_AGY_WORKSPACE={shlex.quote(str(self.paths.workspace_dir))}',
            f'export COLAB_AGY_DRIVE_ROOT={shlex.quote(str(self.paths.drive_root))}',
            f'export COLAB_AGY_RUNTIME_DIR={shlex.quote(str(self.paths.runtime_dir))}',
            f'export COLAB_AGY_SESSION_NAME={shlex.quote(self.session_name)}',
            'export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"',
        ]
        for key, value in sorted(self.env_exports.items()):
            lines.append(f"export {key}={shlex.quote(value)}")

        self.paths.env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            os.chmod(self.paths.env_file, 0o644)
        except OSError:
            pass

    def install_shell_hooks(self) -> None:
        """Ensure ~/.bashrc, ~/.profile, and /etc/profile.d source the runtime env file."""
        marker = "# colab-agy-remote runtime env"
        snippet = (
            f"\n{marker}\n"
            f'if [ -f "{self.paths.env_file}" ]; then\n'
            f'  . "{self.paths.env_file}"\n'
            f"fi\n"
        )
        for rc_name in [".bashrc", ".profile"]:
            rc_path = self.paths.home_dir / rc_name
            existing = rc_path.read_text(encoding="utf-8") if rc_path.exists() else ""
            if marker not in existing:
                rc_path.write_text(existing + snippet, encoding="utf-8")

        profile_d = Path("/etc/profile.d")
        if profile_d.is_dir() and os.access(profile_d, os.W_OK):
            target = profile_d / "colab_agy.sh"
            target.write_text(snippet.lstrip(), encoding="utf-8")
            try:
                os.chmod(target, 0o644)
            except OSError:
                pass


def load_config(
    config_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> SessionConfig:
    """Load session.yaml, apply defaults and env overrides, and build RuntimePaths."""
    resolved_repo = (
        Path(repo_root).resolve()
        if repo_root
        else Path(__file__).resolve().parents[2]
    )
    resolved_cfg_path = (
        Path(config_path).resolve()
        if config_path
        else resolved_repo / "session.yaml"
    )

    user_data: dict[str, Any] = {}
    if resolved_cfg_path.exists():
        text = resolved_cfg_path.read_text(encoding="utf-8")
        if yaml is not None:
            loaded = yaml.safe_load(text)
            if isinstance(loaded, dict):
                user_data = loaded
        else:
            # Minimal fallback if PyYAML is absent in a stripped environment
            user_data = json.loads(text) if text.lstrip().startswith("{") else {}

    merged = deep_merge(DEFAULT_CONFIG, user_data)

    # Allow clean environment variable overrides (handy in Colab form fields / tests)
    if os.environ.get("COLAB_AGY_SESSION_NAME"):
        merged["session"]["name"] = os.environ["COLAB_AGY_SESSION_NAME"]
    if os.environ.get("COLAB_AGY_DEVICE_NAME"):
        merged["antigravity"]["remote_control"]["device_name"] = os.environ[
            "COLAB_AGY_DEVICE_NAME"
        ]
    if os.environ.get("COLAB_AGY_DRIVE_FOLDER"):
        merged["session"]["drive_folder"] = os.environ["COLAB_AGY_DRIVE_FOLDER"]
    if os.environ.get("COLAB_AGY_WORKSPACE"):
        merged["session"]["workspace_dir"] = os.environ["COLAB_AGY_WORKSPACE"]
    if os.environ.get("COLAB_AGY_STORAGE_BACKEND"):
        merged["storage"]["backend"] = os.environ["COLAB_AGY_STORAGE_BACKEND"]
    if os.environ.get("COLAB_AGY_RCLONE_REMOTE"):
        merged["storage"]["rclone"]["remote_name"] = os.environ["COLAB_AGY_RCLONE_REMOTE"]

    home_dir = Path(os.environ.get("COLAB_AGY_HOME", str(Path.home()))).resolve()
    workspace_dir = Path(merged["session"]["workspace_dir"])
    drive_mount = Path(
        os.environ.get("COLAB_AGY_DRIVE_MOUNT", "/content/drive/MyDrive")
    )
    drive_root = Path(
        os.environ.get(
            "COLAB_AGY_DRIVE_ROOT",
            str(drive_mount / merged["session"]["drive_folder"]),
        )
    )
    runtime_dir = Path(
        os.environ.get("COLAB_AGY_RUNTIME_DIR", "/run/colab-agy")
    )

    paths = RuntimePaths(
        repo_root=resolved_repo,
        home_dir=home_dir,
        workspace_dir=workspace_dir,
        drive_mount=drive_mount,
        drive_root=drive_root,
        runtime_dir=runtime_dir,
        logs_dir=runtime_dir / "logs",
        env_file=runtime_dir / "env.sh",
        status_file=runtime_dir / "status.json",
        sync_lock_file=runtime_dir / "sync.lock",
        sync_pid_file=runtime_dir / "sync_daemon.pid",
        dbus_socket=runtime_dir / "dbus.sock",
        rclone_config_file=runtime_dir / "rclone.conf",
    )

    return SessionConfig(raw=merged, paths=paths, config_path=resolved_cfg_path)


def resolve_storage_backend(cfg: SessionConfig) -> str:
    """Resolve active storage backend: 'rclone' or 'drive_mount'."""
    configured = str(cfg.raw.get("storage", {}).get("backend", "auto")).strip().lower()
    if configured == "rclone":
        return "rclone"
    if configured == "drive_mount":
        return "drive_mount"
    # Auto mode: prefer rclone whenever RCLONE_CONFIG_B64 or runtime rclone.conf is present
    if get_secret("RCLONE_CONFIG_B64", "").strip() or cfg.paths.rclone_config_file.is_file():
        return "rclone"
    return "drive_mount"


def update_status(paths: RuntimePaths, patch: dict[str, Any]) -> dict[str, Any]:
    """Atomically merge fields into status.json."""
    paths.ensure_runtime_dirs()
    current: dict[str, Any] = {}
    if paths.status_file.exists():
        try:
            current = json.loads(paths.status_file.read_text(encoding="utf-8"))
        except Exception:
            current = {}

    merged = deep_merge(current, patch)
    merged.setdefault("hostname", socket.gethostname())
    tmp_file = paths.status_file.with_suffix(".json.tmp")
    tmp_file.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_file.replace(paths.status_file)
    return merged
