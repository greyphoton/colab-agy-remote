"""Fast local-staging <-> Google Drive synchronization, locking, and snapshots."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .config import SessionConfig, update_status

try:
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover (Windows)
    fcntl = None


# Volatile files under $HOME that should never be copied across sessions
HOME_SYNC_EXCLUDES = [
    "*.sock",
    "*.lock",
    "*.pid",
    "SingletonLock",
    "SingletonSocket",
    "SingletonCookie",
    "*.log.*",
    "Cache/",
    "Code Cache/",
    "GPUCache/",
    "tmp/",
]


@contextlib.contextmanager
def sync_lock(lock_file: Path, timeout_seconds: float = 30.0) -> Iterator[None]:
    """Acquire an exclusive advisory lock so manual sync and daemon never race."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_file.open("a+", encoding="utf-8")
    try:
        if fcntl is not None:
            deadline = time.monotonic() + timeout_seconds
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for sync lock: {lock_file}")
                    time.sleep(0.2)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def drive_is_available(cfg: SessionConfig) -> bool:
    """Return True if the Google Drive mount or configured drive root exists."""
    return cfg.paths.drive_mount.exists() or cfg.paths.drive_root.exists()


def _has_rsync() -> bool:
    return shutil.which("rsync") is not None


def _rsync_dir(
    src: Path,
    dst: Path,
    *,
    delete: bool = False,
    exclude_file: Path | None = None,
    excludes: list[str] | None = None,
) -> None:
    """Synchronize directory src -> dst using rsync (or Python shutil fallback)."""
    dst.mkdir(parents=True, exist_ok=True)
    if _has_rsync():
        cmd = ["rsync", "-a", "--no-specials", "--no-devices"]
        if delete:
            cmd.append("--delete")
        if exclude_file and exclude_file.exists():
            cmd.extend(["--exclude-from", str(exclude_file)])
        for pattern in excludes or []:
            cmd.extend(["--exclude", pattern])
        cmd.extend([f"{str(src).rstrip(os.sep)}/", f"{str(dst).rstrip(os.sep)}/"])
        # rsync exit code 24 = vanished source files (harmless during live session)
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode not in (0, 24):
            raise RuntimeError(f"rsync failed ({proc.returncode}): {proc.stderr.strip()}")
        return

    # Pure-Python fallback (used on Windows unit tests or minimal systems)
    ignore_patterns = set(excludes or [])
    if exclude_file and exclude_file.exists():
        for line in exclude_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                ignore_patterns.add(stripped.rstrip("/"))

    for root, dirs, files in os.walk(src):
        rel_root = Path(root).relative_to(src)
        dirs[:] = [d for d in dirs if d not in ignore_patterns]
        target_root = dst / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for fname in files:
            if fname in ignore_patterns or any(
                pat.startswith("*.") and fname.endswith(pat[1:])
                for pat in ignore_patterns
            ):
                continue
            src_file = Path(root) / fname
            dst_file = target_root / fname
            if src_file.is_symlink():
                continue
            if (
                not dst_file.exists()
                or src_file.stat().st_mtime > dst_file.stat().st_mtime
                or src_file.stat().st_size != dst_file.stat().st_size
            ):
                shutil.copy2(src_file, dst_file)


def _sync_single_path(src: Path, dst: Path, *, delete: bool = False) -> bool:
    """Copy a file or directory from src to dst safely. Returns True if anything copied."""
    if not src.exists():
        return False

    if src.is_dir():
        _rsync_dir(src, dst, delete=delete, excludes=HOME_SYNC_EXCLUDES)
        return True

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return True


def repair_permissions(home_dir: Path) -> None:
    """Restore strict POSIX permissions lost on Google Drive FUSE storage."""
    if os.name != "posix":
        return

    ssh_dir = home_dir / ".ssh"
    if ssh_dir.is_dir():
        try:
            os.chmod(ssh_dir, 0o700)
            for item in ssh_dir.iterdir():
                if item.is_file():
                    if item.name.endswith(".pub") or item.name in ("known_hosts", "config"):
                        os.chmod(item, 0o644)
                    else:
                        os.chmod(item, 0o600)
        except OSError:
            pass

    keyrings_dir = home_dir / ".local" / "share" / "keyrings"
    if keyrings_dir.is_dir():
        try:
            os.chmod(keyrings_dir, 0o700)
            for item in keyrings_dir.iterdir():
                if item.is_file():
                    os.chmod(item, 0o600)
        except OSError:
            pass


def restore_from_drive(cfg: SessionConfig) -> dict[str, object]:
    """Restore persisted $HOME state, SSH host keys, Tailscale state, and /workspace."""
    if not drive_is_available(cfg):
        return {"ok": False, "reason": "Google Drive is not mounted", "restored": []}

    cfg.paths.ensure_runtime_dirs()
    cfg.paths.ensure_drive_dirs()
    restored: list[str] = []

    with sync_lock(cfg.paths.sync_lock_file):
        # 1. Restore $HOME tracked paths
        for rel in cfg.raw["sync"].get("persist_home_paths", []):
            src = cfg.paths.drive_state_home / rel
            dst = cfg.paths.home_dir / rel
            if src.exists():
                if _sync_single_path(src, dst, delete=False):
                    restored.append(f"~/{rel}")

        repair_permissions(cfg.paths.home_dir)

        # 2. Restore /workspace if Drive has content
        if cfg.raw["sync"].get("sync_workspace", True) and cfg.paths.drive_workspace.exists():
            has_items = any(cfg.paths.drive_workspace.iterdir())
            if has_items:
                syncignore = cfg.paths.repo_root / ".syncignore"
                _rsync_dir(
                    cfg.paths.drive_workspace,
                    cfg.paths.workspace_dir,
                    delete=False,
                    exclude_file=syncignore,
                )
                restored.append(str(cfg.paths.workspace_dir))

        # 3. Restore SSH host keys (avoids MITM host-key warning across Colab sessions)
        if (
            cfg.raw["remote"]["ssh"].get("persist_host_keys", True)
            and cfg.paths.drive_ssh_host_keys.exists()
        ):
            etc_ssh = Path("/etc/ssh")
            if etc_ssh.is_dir() and os.access(etc_ssh, os.W_OK):
                copied_keys = 0
                for key_file in cfg.paths.drive_ssh_host_keys.glob("ssh_host_*"):
                    if key_file.is_file():
                        target = etc_ssh / key_file.name
                        shutil.copy2(key_file, target)
                        os.chmod(target, 0o644 if key_file.name.endswith(".pub") else 0o600)
                        copied_keys += 1
                if copied_keys:
                    restored.append(f"/etc/ssh ({copied_keys} host keys)")

        # 4. Restore Tailscale state so the exact same node identity returns online
        if (
            cfg.raw["remote"]["tailscale"].get("persist_state", True)
            and cfg.paths.drive_tailscale_state.exists()
        ):
            ts_state_src = cfg.paths.drive_tailscale_state / "tailscaled.state"
            if ts_state_src.is_file():
                ts_var = Path("/var/lib/tailscale")
                try:
                    ts_var.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ts_state_src, ts_var / "tailscaled.state")
                    if os.name == "posix":
                        os.chmod(ts_var / "tailscaled.state", 0o600)
                    restored.append("tailscaled.state")
                except OSError:
                    pass

    now_iso = datetime.now(timezone.utc).isoformat()
    result = {
        "ok": True,
        "restored_at": now_iso,
        "restored": restored,
        "drive_root": str(cfg.paths.drive_root),
    }
    update_status(cfg.paths, {"restore": result})
    return result


def backup_to_drive(cfg: SessionConfig, *, reason: str = "periodic") -> dict[str, object]:
    """Sync local $HOME state, SSH host keys, Tailscale state, and /workspace to Drive."""
    if not drive_is_available(cfg):
        return {"ok": False, "reason": "Google Drive is not mounted", "synced": []}

    cfg.paths.ensure_runtime_dirs()
    cfg.paths.ensure_drive_dirs()
    synced: list[str] = []

    with sync_lock(cfg.paths.sync_lock_file):
        # 1. Sync $HOME tracked paths
        for rel in cfg.raw["sync"].get("persist_home_paths", []):
            src = cfg.paths.home_dir / rel
            dst = cfg.paths.drive_state_home / rel
            if src.exists():
                if _sync_single_path(src, dst, delete=False):
                    synced.append(f"~/{rel}")

        # 2. Sync /workspace -> Drive (respecting .syncignore)
        if cfg.raw["sync"].get("sync_workspace", True) and cfg.paths.workspace_dir.exists():
            syncignore = cfg.paths.repo_root / ".syncignore"
            _rsync_dir(
                cfg.paths.workspace_dir,
                cfg.paths.drive_workspace,
                delete=True,
                exclude_file=syncignore,
            )
            synced.append(str(cfg.paths.workspace_dir))

        # 3. Backup SSH host keys
        if cfg.raw["remote"]["ssh"].get("persist_host_keys", True):
            etc_ssh = Path("/etc/ssh")
            if etc_ssh.is_dir():
                keys = list(etc_ssh.glob("ssh_host_*"))
                if keys:
                    for key_file in keys:
                        if key_file.is_file():
                            try:
                                shutil.copy2(key_file, cfg.paths.drive_ssh_host_keys / key_file.name)
                            except OSError:
                                pass
                    synced.append("ssh_host_keys")

        # 4. Backup Tailscale state
        if cfg.raw["remote"]["tailscale"].get("persist_state", True):
            ts_state = Path("/var/lib/tailscale/tailscaled.state")
            if ts_state.is_file():
                try:
                    shutil.copy2(ts_state, cfg.paths.drive_tailscale_state / "tailscaled.state")
                    synced.append("tailscaled.state")
                except OSError:
                    pass

        # 5. Record session metadata on Drive
        now_iso = datetime.now(timezone.utc).isoformat()
        meta_file = cfg.paths.drive_metadata / "last_session.json"
        prev_count = 0
        if meta_file.exists():
            try:
                prev_count = int(json.loads(meta_file.read_text(encoding="utf-8")).get("sync_count", 0))
            except Exception:
                prev_count = 0

        meta = {
            "session_name": cfg.session_name,
            "hostname": socket.gethostname(),
            "last_sync_at": now_iso,
            "reason": reason,
            "sync_count": prev_count + 1,
            "synced_items": synced,
        }
        meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    result = {
        "ok": True,
        "last_sync_at": now_iso,
        "reason": reason,
        "synced": synced,
    }
    update_status(cfg.paths, {"sync": result})
    return result


def create_snapshot(cfg: SessionConfig, label: str = "manual") -> Path:
    """Create a rolling compressed archive of critical state (~/.gemini, keyrings, config)."""
    if not drive_is_available(cfg):
        raise RuntimeError("Google Drive is not mounted; cannot create snapshot.")

    cfg.paths.ensure_drive_dirs()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_label = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)[:24]
    archive_path = cfg.paths.drive_snapshots / f"state-{stamp}-{safe_label}.tar.gz"
    counter = 1
    while archive_path.exists():
        archive_path = cfg.paths.drive_snapshots / f"state-{stamp}-{counter:02d}-{safe_label}.tar.gz"
        counter += 1

    with sync_lock(cfg.paths.sync_lock_file):
        with tarfile.open(archive_path, "w:gz") as tar:
            for rel in cfg.raw["sync"].get("persist_home_paths", []):
                src = cfg.paths.home_dir / rel
                if src.exists():
                    tar.add(src, arcname=f"home/{rel}")
            if cfg.config_path.exists():
                tar.add(cfg.config_path, arcname="session.yaml")

        # Prune oldest snapshots beyond max_snapshots
        max_keep = max(1, int(cfg.raw["sync"].get("max_snapshots", 5)))
        existing = sorted(cfg.paths.drive_snapshots.glob("state-*.tar.gz"))
        for old in existing[:-max_keep]:
            try:
                old.unlink()
            except OSError:
                pass

    return archive_path


def list_snapshots(cfg: SessionConfig) -> list[Path]:
    """Return available snapshots sorted newest first."""
    if not cfg.paths.drive_snapshots.exists():
        return []
    return sorted(cfg.paths.drive_snapshots.glob("state-*.tar.gz"), reverse=True)


def restore_snapshot(cfg: SessionConfig, archive_path: Path) -> list[str]:
    """Restore home state files safely from a snapshot archive."""
    if not archive_path.is_file():
        raise FileNotFoundError(f"Snapshot not found: {archive_path}")

    restored: list[str] = []
    home_resolved = cfg.paths.home_dir.resolve()

    with sync_lock(cfg.paths.sync_lock_file):
        with tarfile.open(archive_path, "r:gz") as tar:
            for member in tar.getmembers():
                if not member.name.startswith("home/"):
                    continue
                rel = member.name[len("home/") :]
                if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                    continue
                target = (home_resolved / rel).resolve()
                if home_resolved not in target.parents and target != home_resolved:
                    continue
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = tar.extractfile(member)
                    if extracted is not None:
                        target.write_bytes(extracted.read())
                        restored.append(f"~/{rel}")

        repair_permissions(cfg.paths.home_dir)

    return restored
