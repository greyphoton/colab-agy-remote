"""Fast local-staging <-> Google Drive synchronization (drive_mount & rclone backends)."""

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

from .config import SessionConfig, resolve_storage_backend, update_status
from .rclone_storage import (
    ensure_rclone_installed,
    rclone_copy_down,
    rclone_delete_file,
    rclone_list_files,
    rclone_path_exists,
    rclone_remote_root,
    rclone_sync_up,
    write_rclone_config,
)

try:
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover (Windows)
    fcntl = None


# Volatile / rebuildable files under $HOME that should never be synced across sessions.
# NOTE: Do NOT exclude lowercase `cache/` — Antigravity CLI stores
# `last_conversations.json` and resume DBs in `~/.gemini/antigravity-cli/cache/`.
HOME_SYNC_EXCLUDES = [
    "*.sock",
    "*.lock",
    "*.pid",
    "SingletonLock",
    "SingletonSocket",
    "SingletonCookie",
    "*.log.*",
    "Code Cache/",
    "GPUCache/",
    "crashes/",
    "tmp/",
    "bin/",
    "builtin/",
    "plugin_bin/",
    "daemon/",
    "presence/",
    "log/",
    "logs/",
]

# Directory names skipped when packing the fast single-file home bundle
_HOME_BUNDLE_SKIP_DIRS = {
    "Code Cache",
    "GPUCache",
    "crashes",
    "tmp",
    "bin",
    "builtin",
    "plugin_bin",
    "daemon",
    "presence",
    "log",
    "logs",
    "__pycache__",
    "node_modules",
}

HOME_BUNDLE_NAME = "home_bundle.tar.gz"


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


def _prepare_rclone(cfg: SessionConfig) -> bool:
    """Ensure rclone config exists and binary is available."""
    rc_info = write_rclone_config(cfg)
    if not rc_info.get("ready"):
        return False
    return bool(ensure_rclone_installed())


def storage_is_available(cfg: SessionConfig) -> bool:
    """Return True if the active storage backend (drive_mount or rclone) is ready."""
    backend = resolve_storage_backend(cfg)
    if backend == "rclone":
        return _prepare_rclone(cfg)
    return cfg.paths.drive_mount.exists() or cfg.paths.drive_root.exists()


def drive_is_available(cfg: SessionConfig) -> bool:
    """Backward-compatible alias for storage_is_available."""
    return storage_is_available(cfg)


def fetch_cached_binary(cfg: SessionConfig, name: str, dest: Path) -> bool:
    """Restore a cached Linux binary from Drive (supports both drive_mount & rclone)."""
    backend = resolve_storage_backend(cfg)
    if backend == "rclone":
        if not cfg.paths.rclone_config_file.is_file() or not shutil.which("rclone"):
            return False
        ok = rclone_copy_down(cfg, f"cache/bin/{name}", dest, is_file=True)
        if ok and dest.is_file() and os.name == "posix":
            os.chmod(dest, 0o755)
        return ok and dest.is_file()

    cached = cfg.paths.drive_cache_bin / name
    if cached.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cached, dest)
        if os.name == "posix":
            os.chmod(dest, 0o755)
        return True
    return False


def store_cached_binary(cfg: SessionConfig, name: str, src: Path) -> bool:
    """Cache a binary to Drive (supports both drive_mount & rclone)."""
    if not src.is_file():
        return False
    backend = resolve_storage_backend(cfg)
    if backend == "rclone":
        if not cfg.paths.rclone_config_file.is_file() or not shutil.which("rclone"):
            return False
        return rclone_sync_up(cfg, src, f"cache/bin/{name}")

    if cfg.paths.drive_cache_bin.exists():
        try:
            shutil.copy2(src, cfg.paths.drive_cache_bin / name)
            return True
        except OSError:
            return False
    return False


def _has_rsync() -> bool:
    return shutil.which("rsync") is not None


def _rsync_dir(
    src: Path,
    dst: Path,
    *,
    delete: bool = False,
    exclude_file: Path | None = None,
    excludes: list[str] | None = None,
    timeout_seconds: int = 120,
) -> None:
    """Synchronize directory src -> dst using rsync (or Python shutil fallback)."""
    dst.mkdir(parents=True, exist_ok=True)
    if _has_rsync():
        # Avoid -a (-pgoD) and -l (symlinks) because Google Drive FUSE stalls or errors on them
        cmd = [
            "rsync",
            "-rt",
            "--no-links",
            "--no-perms",
            "--no-owner",
            "--no-group",
            "--no-specials",
            "--no-devices",
            "--ignore-errors",
        ]
        if delete:
            cmd.append("--delete")
        if exclude_file and exclude_file.exists():
            cmd.extend(["--exclude-from", str(exclude_file)])
        for pattern in excludes or []:
            cmd.extend(["--exclude", pattern])
        cmd.extend([f"{str(src).rstrip(os.sep)}/", f"{str(dst).rstrip(os.sep)}/"])
        # rsync exit codes: 0=ok, 23=partial transfer (e.g. Drive FUSE glitch), 24=vanished files
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_seconds)
        if proc.returncode not in (0, 23, 24):
            raise RuntimeError(f"rsync failed ({proc.returncode}): {proc.stderr.strip()}")
        if proc.returncode == 23:
            print(f"      [warn] partial rsync on {src.name} (Drive FUSE glitch); continuing...", flush=True)
        return

    # Pure-Python fallback (used on Windows unit tests or minimal systems)
    ignore_patterns = {p.rstrip("/") for p in (excludes or [])}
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
    """Restore strict POSIX permissions lost on Google Drive FUSE or API transfers."""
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


def _bundle_filter(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo | None:
    """Exclude volatile sockets/locks and rebuildable caches when packing home_bundle.tar.gz."""
    if tarinfo.issym() or tarinfo.islnk() or tarinfo.isfifo() or tarinfo.isdev():
        return None
    parts = Path(tarinfo.name).parts
    if any(part in _HOME_BUNDLE_SKIP_DIRS for part in parts):
        return None
    fname = Path(tarinfo.name).name
    if fname in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        return None
    if fname.endswith((".sock", ".lock", ".pid")) or ".log." in fname:
        return None
    return tarinfo


def _pack_home_bundle(cfg: SessionConfig, dest_archive: Path) -> list[str]:
    """Pack persisted $HOME paths into a single fast-gzip tar archive (10x faster on Drive FUSE)."""
    dest_archive.parent.mkdir(parents=True, exist_ok=True)
    tmp_archive = dest_archive.with_suffix(".gz.tmp")
    included: list[str] = []
    # compresslevel=1 is near-instant on Colab CPU while still cutting transfer size 3-4x
    with tarfile.open(tmp_archive, "w:gz", compresslevel=1) as tar:
        for rel in cfg.raw["sync"].get("persist_home_paths", []):
            src = cfg.paths.home_dir / rel
            if src.exists():
                tar.add(src, arcname=f"home/{rel}", filter=_bundle_filter)
                included.append(f"~/{rel}")
    tmp_archive.replace(dest_archive)
    return included


def _extract_home_archive(archive_path: Path, home_dir: Path) -> list[str]:
    """Safely extract `home/...` members from a tar.gz archive into home_dir."""
    restored: list[str] = []
    home_resolved = home_dir.resolve()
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
    return restored


def _apply_pending_seeds(cfg: SessionConfig, *, backend: str) -> list[str]:
    """One-time unpack of any seed/*.tar.gz bundles placed in Google Drive.

    Records applied seed filenames in ~/.gemini/.applied_seeds.json so newer
    session edits are never overwritten by older seed archives on later boots.
    """
    marker_path = cfg.paths.home_dir / ".gemini" / ".applied_seeds.json"
    applied: set[str] = set()
    if marker_path.is_file():
        try:
            loaded = json.loads(marker_path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                applied = {str(x) for x in loaded}
        except Exception:
            applied = set()

    newly_applied: list[str] = []
    if backend == "rclone":
        seed_names = sorted(
            f for f in rclone_list_files(cfg, "seed") if f.endswith(".tar.gz")
        )
        for name in seed_names:
            if name in applied:
                continue
            tmp_arc = cfg.paths.runtime_dir / "seed_tmp" / name
            if rclone_copy_down(cfg, f"seed/{name}", tmp_arc, is_file=True) and tmp_arc.is_file():
                _extract_home_archive(tmp_arc, cfg.paths.home_dir)
                applied.add(name)
                newly_applied.append(f"seed:{name}")
                try:
                    tmp_arc.unlink()
                except OSError:
                    pass
    else:
        if cfg.paths.drive_seed.is_dir():
            for arc in sorted(cfg.paths.drive_seed.glob("*.tar.gz")):
                if arc.name in applied:
                    continue
                _extract_home_archive(arc, cfg.paths.home_dir)
                applied.add(arc.name)
                newly_applied.append(f"seed:{arc.name}")

    if newly_applied:
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        marker_path.write_text(json.dumps(sorted(applied), indent=2) + "\n", encoding="utf-8")
        repair_permissions(cfg.paths.home_dir)

    return newly_applied


def _restore_via_rclone(cfg: SessionConfig) -> dict[str, object]:
    if not _prepare_rclone(cfg):
        return {
            "ok": False,
            "backend": "rclone",
            "reason": "rclone binary or RCLONE_CONFIG_B64 secret unavailable",
            "restored": [],
        }

    cfg.paths.ensure_runtime_dirs()
    restored: list[str] = []

    with sync_lock(cfg.paths.sync_lock_file):
        # 1. Restore $HOME tracked state (prefer fast single-file bundle, fallback to legacy loose files)
        tmp_bundle = cfg.paths.runtime_dir / HOME_BUNDLE_NAME
        if rclone_copy_down(cfg, f"state/{HOME_BUNDLE_NAME}", tmp_bundle, is_file=True) and tmp_bundle.is_file():
            print("      -> unpacking fast home bundle (rclone)...", flush=True)
            _extract_home_archive(tmp_bundle, cfg.paths.home_dir)
            restored.append("~/ (home_bundle.tar.gz)")
            try:
                tmp_bundle.unlink()
            except OSError:
                pass
        elif rclone_path_exists(cfg, "state/home"):
            print("      -> restoring legacy state/home (rclone)...", flush=True)
            if rclone_copy_down(
                cfg,
                "state/home",
                cfg.paths.home_dir,
                excludes=HOME_SYNC_EXCLUDES,
            ):
                restored.append("~/ (rclone state/home)")

        repair_permissions(cfg.paths.home_dir)

        # 1b. Apply any pending one-time seed/*.tar.gz bundles (e.g. imported conversations)
        restored.extend(_apply_pending_seeds(cfg, backend="rclone"))

        # 2. Restore /workspace
        if cfg.raw["sync"].get("sync_workspace", True) and rclone_path_exists(cfg, "workspace"):
            print("      -> restoring /workspace (rclone)...", flush=True)
            syncignore = cfg.paths.repo_root / ".syncignore"
            if rclone_copy_down(
                cfg,
                "workspace",
                cfg.paths.workspace_dir,
                exclude_file=syncignore,
            ):
                restored.append(str(cfg.paths.workspace_dir))

        # 3. Restore SSH host keys
        if cfg.raw["remote"]["ssh"].get("persist_host_keys", True) and rclone_path_exists(
            cfg, "state/ssh_host_keys"
        ):
            etc_ssh = Path("/etc/ssh")
            if etc_ssh.is_dir() and os.access(etc_ssh, os.W_OK):
                staging = cfg.paths.runtime_dir / "ssh_host_keys_tmp"
                if staging.exists():
                    shutil.rmtree(staging)
                if rclone_copy_down(cfg, "state/ssh_host_keys", staging):
                    copied = 0
                    for key_file in staging.glob("ssh_host_*"):
                        if key_file.is_file():
                            target = etc_ssh / key_file.name
                            shutil.copy2(key_file, target)
                            os.chmod(target, 0o644 if key_file.name.endswith(".pub") else 0o600)
                            copied += 1
                    if copied:
                        restored.append(f"/etc/ssh ({copied} host keys)")
                shutil.rmtree(staging, ignore_errors=True)

        # 4. Restore Tailscale state
        if cfg.raw["remote"]["tailscale"].get("persist_state", True):
            ts_target = Path("/var/lib/tailscale/tailscaled.state")
            try:
                ts_target.parent.mkdir(parents=True, exist_ok=True)
                if rclone_copy_down(
                    cfg, "state/tailscale/tailscaled.state", ts_target, is_file=True
                ) and ts_target.is_file():
                    if os.name == "posix":
                        os.chmod(ts_target, 0o600)
                    restored.append("tailscaled.state")
            except OSError:
                pass

    now_iso = datetime.now(timezone.utc).isoformat()
    result = {
        "ok": True,
        "backend": "rclone",
        "restored_at": now_iso,
        "restored": restored,
        "remote_root": rclone_remote_root(cfg),
    }
    update_status(cfg.paths, {"restore": result, "storage": {"backend": "rclone", "root": rclone_remote_root(cfg)}})
    return result


def _backup_via_rclone(cfg: SessionConfig, *, reason: str) -> dict[str, object]:
    if not _prepare_rclone(cfg):
        return {
            "ok": False,
            "backend": "rclone",
            "reason": "rclone binary or RCLONE_CONFIG_B64 secret unavailable",
            "synced": [],
        }

    cfg.paths.ensure_runtime_dirs()
    synced: list[str] = []

    with sync_lock(cfg.paths.sync_lock_file):
        # 1. Sync $HOME tracked paths as a single fast bundle (avoids 100s of API calls)
        local_bundle = cfg.paths.runtime_dir / HOME_BUNDLE_NAME
        included = _pack_home_bundle(cfg, local_bundle)
        if included and rclone_sync_up(cfg, local_bundle, f"state/{HOME_BUNDLE_NAME}"):
            synced.extend(included)
        try:
            if local_bundle.exists():
                local_bundle.unlink()
        except OSError:
            pass

        # 2. Sync /workspace -> personal Drive (respecting .syncignore)
        if cfg.raw["sync"].get("sync_workspace", True) and cfg.paths.workspace_dir.exists():
            syncignore = cfg.paths.repo_root / ".syncignore"
            if rclone_sync_up(
                cfg,
                cfg.paths.workspace_dir,
                "workspace",
                delete=True,
                exclude_file=syncignore,
            ):
                synced.append(str(cfg.paths.workspace_dir))

        # 3. Backup SSH host keys
        if cfg.raw["remote"]["ssh"].get("persist_host_keys", True):
            etc_ssh = Path("/etc/ssh")
            if etc_ssh.is_dir():
                keys = [k for k in etc_ssh.glob("ssh_host_*") if k.is_file()]
                if keys:
                    staging = cfg.paths.runtime_dir / "ssh_host_keys_up"
                    shutil.rmtree(staging, ignore_errors=True)
                    staging.mkdir(parents=True, exist_ok=True)
                    for k in keys:
                        try:
                            shutil.copy2(k, staging / k.name)
                        except OSError:
                            pass
                    if rclone_sync_up(cfg, staging, "state/ssh_host_keys"):
                        synced.append("ssh_host_keys")
                    shutil.rmtree(staging, ignore_errors=True)

        # 4. Backup Tailscale state
        if cfg.raw["remote"]["tailscale"].get("persist_state", True):
            ts_state = Path("/var/lib/tailscale/tailscaled.state")
            if ts_state.is_file():
                if rclone_sync_up(cfg, ts_state, "state/tailscale/tailscaled.state"):
                    synced.append("tailscaled.state")

        # 5. Upload metadata file
        now_iso = datetime.now(timezone.utc).isoformat()
        meta_local = cfg.paths.runtime_dir / "last_session.json"
        meta = {
            "session_name": cfg.session_name,
            "hostname": socket.gethostname(),
            "backend": "rclone",
            "last_sync_at": now_iso,
            "reason": reason,
            "synced_items": synced,
        }
        meta_local.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        rclone_sync_up(cfg, meta_local, "metadata/last_session.json")

    result = {
        "ok": True,
        "backend": "rclone",
        "last_sync_at": now_iso,
        "reason": reason,
        "synced": synced,
        "remote_root": rclone_remote_root(cfg),
    }
    update_status(cfg.paths, {"sync": result})
    return result


def restore_from_drive(cfg: SessionConfig) -> dict[str, object]:
    """Restore persisted $HOME state, SSH host keys, Tailscale state, and /workspace."""
    if resolve_storage_backend(cfg) == "rclone":
        return _restore_via_rclone(cfg)

    if not storage_is_available(cfg):
        return {
            "ok": False,
            "backend": "drive_mount",
            "reason": "Google Drive is not mounted",
            "restored": [],
        }

    cfg.paths.ensure_runtime_dirs()
    cfg.paths.ensure_drive_dirs()
    restored: list[str] = []

    skipped_items: list[str] = []
    with sync_lock(cfg.paths.sync_lock_file):
        # 1. Restore $HOME tracked paths
        # Prefer single-file bundle (2-4s on Drive FUSE vs minutes for 1000+ loose files)
        drive_bundle = cfg.paths.drive_root / "state" / HOME_BUNDLE_NAME
        if drive_bundle.is_file():
            t_b = time.monotonic()
            print(f"      -> restoring fast bundle ({HOME_BUNDLE_NAME})...", flush=True)
            local_bundle = cfg.paths.runtime_dir / HOME_BUNDLE_NAME
            shutil.copy2(drive_bundle, local_bundle)
            _extract_home_archive(local_bundle, cfg.paths.home_dir)
            try:
                local_bundle.unlink()
            except OSError:
                pass
            restored.append(f"~/ ({HOME_BUNDLE_NAME} in {time.monotonic() - t_b:.1f}s)")
        else:
            for rel in cfg.raw["sync"].get("persist_home_paths", []):
                src = cfg.paths.drive_state_home / rel
                dst = cfg.paths.home_dir / rel
                if src.exists():
                    t_item = time.monotonic()
                    print(f"      -> restoring ~/{rel} (legacy Drive folder)...", flush=True)
                    try:
                        if _sync_single_path(src, dst, delete=False):
                            restored.append(f"~/{rel} ({time.monotonic() - t_item:.1f}s)")
                    except Exception as exc:
                        skipped_items.append(rel)
                        print(
                            f"      [warn] skipped legacy ~/{rel} after {time.monotonic() - t_item:.1f}s ({exc}); "
                            "refusing to overwrite home_bundle.tar.gz until restore succeeds.",
                            flush=True,
                        )

        repair_permissions(cfg.paths.home_dir)

        # 1b. Apply any pending one-time seed/*.tar.gz bundles (e.g. imported conversations)
        seeds = _apply_pending_seeds(cfg, backend="drive_mount")
        if seeds:
            print(f"      -> applied seed bundles: {seeds}", flush=True)
        restored.extend(seeds)

        # 2. Restore /workspace if Drive has content
        if cfg.raw["sync"].get("sync_workspace", True) and cfg.paths.drive_workspace.exists():
            has_items = any(cfg.paths.drive_workspace.iterdir())
            if has_items:
                print(f"      -> restoring {cfg.paths.workspace_dir}...", flush=True)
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
        "backend": "drive_mount",
        "restored_at": now_iso,
        "restored": restored,
        "skipped": skipped_items,
        "drive_root": str(cfg.paths.drive_root),
    }
    update_status(cfg.paths, {"restore": result, "storage": {"backend": "drive_mount", "root": str(cfg.paths.drive_root)}})
    return result


def backup_to_drive(cfg: SessionConfig, *, reason: str = "periodic") -> dict[str, object]:
    """Sync local $HOME state, SSH host keys, Tailscale state, and /workspace to Drive."""
    if resolve_storage_backend(cfg) == "rclone":
        return _backup_via_rclone(cfg, reason=reason)

    if not storage_is_available(cfg):
        return {
            "ok": False,
            "backend": "drive_mount",
            "reason": "Google Drive is not mounted",
            "synced": [],
        }

    cfg.paths.ensure_runtime_dirs()
    cfg.paths.ensure_drive_dirs()
    synced: list[str] = []

    with sync_lock(cfg.paths.sync_lock_file):
        # 1. Sync $HOME tracked paths as a single fast bundle (avoids slow FUSE metadata storms)
        local_bundle = cfg.paths.runtime_dir / HOME_BUNDLE_NAME
        included = _pack_home_bundle(cfg, local_bundle)
        if included:
            drive_bundle = cfg.paths.drive_root / "state" / HOME_BUNDLE_NAME
            drive_bundle.parent.mkdir(parents=True, exist_ok=True)
            drive_tmp = drive_bundle.with_suffix(".gz.tmp")
            shutil.copy2(local_bundle, drive_tmp)
            drive_tmp.replace(drive_bundle)
            synced.extend(included)
        try:
            if local_bundle.exists():
                local_bundle.unlink()
        except OSError:
            pass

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
            "backend": "drive_mount",
            "last_sync_at": now_iso,
            "reason": reason,
            "sync_count": prev_count + 1,
            "synced_items": synced,
        }
        meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    result = {
        "ok": True,
        "backend": "drive_mount",
        "last_sync_at": now_iso,
        "reason": reason,
        "synced": synced,
    }
    update_status(cfg.paths, {"sync": result})
    return result


def _build_snapshot_tar(cfg: SessionConfig, target_dir: Path, label: str) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    safe_label = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)[:24]
    archive_path = target_dir / f"state-{stamp}-{safe_label}.tar.gz"
    counter = 1
    while archive_path.exists():
        archive_path = target_dir / f"state-{stamp}-{counter:02d}-{safe_label}.tar.gz"
        counter += 1

    with tarfile.open(archive_path, "w:gz") as tar:
        for rel in cfg.raw["sync"].get("persist_home_paths", []):
            src = cfg.paths.home_dir / rel
            if src.exists():
                tar.add(src, arcname=f"home/{rel}")
        if cfg.config_path.exists():
            tar.add(cfg.config_path, arcname="session.yaml")
    return archive_path


def create_snapshot(cfg: SessionConfig, label: str = "manual") -> Path:
    """Create a rolling compressed archive of critical state (~/.gemini, keyrings, config)."""
    if not storage_is_available(cfg):
        raise RuntimeError("Persistent storage is not available; cannot create snapshot.")

    max_keep = max(1, int(cfg.raw["sync"].get("max_snapshots", 5)))
    backend = resolve_storage_backend(cfg)

    if backend == "rclone":
        local_dir = cfg.paths.runtime_dir / "snapshots"
        with sync_lock(cfg.paths.sync_lock_file):
            archive_path = _build_snapshot_tar(cfg, local_dir, label)
            ok = rclone_sync_up(cfg, archive_path, f"snapshots/{archive_path.name}")
            if not ok:
                raise RuntimeError("Failed to upload snapshot via rclone.")
            remote_snaps = sorted(
                f for f in rclone_list_files(cfg, "snapshots") if f.startswith("state-") and f.endswith(".tar.gz")
            )
            for old in remote_snaps[:-max_keep]:
                rclone_delete_file(cfg, f"snapshots/{old}")
        return archive_path

    cfg.paths.ensure_drive_dirs()
    with sync_lock(cfg.paths.sync_lock_file):
        archive_path = _build_snapshot_tar(cfg, cfg.paths.drive_snapshots, label)
        existing = sorted(cfg.paths.drive_snapshots.glob("state-*.tar.gz"))
        for old in existing[:-max_keep]:
            try:
                old.unlink()
            except OSError:
                pass

    return archive_path


def list_snapshots(cfg: SessionConfig) -> list[Path]:
    """Return available snapshots sorted newest first."""
    if resolve_storage_backend(cfg) == "rclone":
        if not _prepare_rclone(cfg):
            return []
        names = sorted(
            (f for f in rclone_list_files(cfg, "snapshots") if f.startswith("state-") and f.endswith(".tar.gz")),
            reverse=True,
        )
        return [Path(n) for n in names]

    if not cfg.paths.drive_snapshots.exists():
        return []
    return sorted(cfg.paths.drive_snapshots.glob("state-*.tar.gz"), reverse=True)


def restore_snapshot(cfg: SessionConfig, archive_path: Path) -> list[str]:
    """Restore home state files safely from a local or rclone snapshot archive."""
    resolved_archive = archive_path
    temp_downloaded: Path | None = None

    if not resolved_archive.is_file() and resolve_storage_backend(cfg) == "rclone":
        if _prepare_rclone(cfg):
            temp_downloaded = cfg.paths.runtime_dir / "snapshots" / archive_path.name
            if rclone_copy_down(cfg, f"snapshots/{archive_path.name}", temp_downloaded, is_file=True):
                resolved_archive = temp_downloaded

    if not resolved_archive.is_file():
        raise FileNotFoundError(f"Snapshot not found: {archive_path}")

    with sync_lock(cfg.paths.sync_lock_file):
        restored = _extract_home_archive(resolved_archive, cfg.paths.home_dir)
        repair_permissions(cfg.paths.home_dir)

    if temp_downloaded and temp_downloaded.is_file():
        try:
            temp_downloaded.unlink()
        except OSError:
            pass

    return restored
