"""Direct Google Drive API sync backend via rclone (ideal for cross-account Drive)."""

from __future__ import annotations

import base64
import configparser
import os
import re
import shutil
import subprocess
from pathlib import Path

from .config import SessionConfig, get_secret, update_status

SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$", re.MULTILINE)


def decode_rclone_config(raw_secret: str) -> str:
    """Decode either base64-encoded or plaintext rclone.conf content."""
    cleaned = raw_secret.strip()
    if not cleaned:
        return ""
    # Plaintext INI starts with [section]
    if cleaned.startswith("[") and "]" in cleaned.splitlines()[0]:
        return cleaned + "\n"
    try:
        decoded = base64.b64decode(cleaned).decode("utf-8").strip()
        if "[" in decoded and "]" in decoded:
            return decoded + "\n"
    except Exception:
        pass
    return cleaned + "\n"


def detect_remote_name(config_text: str, preferred: str = "gdrive") -> str:
    """Pick preferred remote if present, else first section in rclone.conf."""
    sections = [m.group(1).strip() for m in SECTION_RE.finditer(config_text)]
    if not sections:
        return preferred
    if preferred in sections:
        return preferred
    return sections[0]


def write_rclone_config(cfg: SessionConfig) -> dict[str, object]:
    """Materialize RCLONE_CONFIG_B64 secret to runtime_dir/rclone.conf with chmod 600."""
    cfg.paths.ensure_runtime_dirs()
    raw_secret = get_secret("RCLONE_CONFIG_B64", "").strip()
    conf_path = cfg.paths.rclone_config_file

    if raw_secret:
        conf_text = decode_rclone_config(raw_secret)
        conf_path.write_text(conf_text, encoding="utf-8", newline="\n")
        if os.name == "posix":
            try:
                os.chmod(conf_path, 0o600)
            except OSError:
                pass
    elif conf_path.is_file():
        conf_text = conf_path.read_text(encoding="utf-8")
    else:
        return {"ready": False, "reason": "RCLONE_CONFIG_B64 secret is not set"}

    preferred = str(cfg.raw["storage"]["rclone"].get("remote_name") or "gdrive")
    remote_name = detect_remote_name(conf_text, preferred=preferred)
    cfg.raw["storage"]["rclone"]["remote_name"] = remote_name
    cfg.add_env_export("RCLONE_CONFIG", str(conf_path))

    # Validate INI parses cleanly (without logging secrets)
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(conf_text)
        remote_type = parser.get(remote_name, "type", fallback="unknown")
    except Exception:
        remote_type = "unknown"

    res = {
        "ready": True,
        "config_file": str(conf_path),
        "remote_name": remote_name,
        "remote_type": remote_type,
        "remote_root": rclone_remote_root(cfg),
    }
    update_status(cfg.paths, {"storage": {"backend": "rclone", "rclone": res}})
    return res


def ensure_rclone_installed() -> str | None:
    """Return path to `rclone` binary, installing via apt or official script if absent."""
    found = shutil.which("rclone")
    if found:
        return found

    if shutil.which("apt-get"):
        env = os.environ.copy()
        env["DEBIAN_FRONTEND"] = "noninteractive"
        subprocess.run(["apt-get", "update", "-qq"], env=env, check=False)
        proc = subprocess.run(
            ["apt-get", "install", "-y", "-qq", "rclone"],
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and shutil.which("rclone"):
            return shutil.which("rclone")

    if shutil.which("curl"):
        subprocess.run(
            ["bash", "-lc", "curl -fsSL https://rclone.org/install.sh | bash"],
            capture_output=True,
            text=True,
            timeout=180,
        )
    return shutil.which("rclone")


def rclone_remote_root(cfg: SessionConfig) -> str:
    """Return remote root URI like `gdrive:colab-agy-session`."""
    rc = cfg.raw["storage"]["rclone"]
    remote_name = str(rc.get("remote_name") or "gdrive").rstrip(":")
    folder = str(rc.get("remote_folder") or cfg.raw["session"]["drive_folder"]).strip("/")
    return f"{remote_name}:{folder}"


def build_exclude_args(
    *,
    exclude_file: Path | None = None,
    excludes: list[str] | None = None,
) -> list[str]:
    """Translate .syncignore and glob excludes to rclone --exclude arguments."""
    patterns: list[str] = []
    if exclude_file and exclude_file.is_file():
        for line in exclude_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.endswith("/"):
                patterns.append(f"{stripped}**")
                patterns.append(f"**/{stripped}**")
            else:
                patterns.append(stripped)
                patterns.append(f"**/{stripped}")

    for pat in excludes or []:
        if pat.endswith("/"):
            patterns.append(f"{pat}**")
            patterns.append(f"**/{pat}**")
        else:
            patterns.append(pat)
            patterns.append(f"**/{pat}")

    args: list[str] = []
    seen: set[str] = set()
    for p in patterns:
        if p not in seen:
            seen.add(p)
            args.extend(["--exclude", p])
    return args


def _base_cmd(cfg: SessionConfig) -> list[str]:
    rclone_bin = shutil.which("rclone") or "rclone"
    transfers = int(cfg.raw["storage"]["rclone"].get("transfers", 8))
    return [
        rclone_bin,
        "--config",
        str(cfg.paths.rclone_config_file),
        "--transfers",
        str(max(1, transfers)),
        "--checkers",
        "8",
        "--fast-list",
        "--copy-links",
    ]


def rclone_path_exists(cfg: SessionConfig, remote_subpath: str) -> bool:
    """Return True if remote_subpath exists inside remote root."""
    target = f"{rclone_remote_root(cfg)}/{remote_subpath.strip('/')}"
    proc = subprocess.run(
        [*_base_cmd(cfg), "lsf", "--max-depth", "1", target],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode == 0


def rclone_copy_down(
    cfg: SessionConfig,
    remote_subpath: str,
    local_dest: Path,
    *,
    is_file: bool = False,
    exclude_file: Path | None = None,
    excludes: list[str] | None = None,
) -> bool:
    """Download a file or directory from remote_subpath -> local_dest."""
    remote_uri = f"{rclone_remote_root(cfg)}/{remote_subpath.strip('/')}"
    if is_file:
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        cmd = [*_base_cmd(cfg), "copyto", remote_uri, str(local_dest)]
    else:
        local_dest.mkdir(parents=True, exist_ok=True)
        cmd = [
            *_base_cmd(cfg),
            "copy",
            remote_uri,
            str(local_dest),
            *build_exclude_args(exclude_file=exclude_file, excludes=excludes),
        ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    return proc.returncode == 0


def rclone_sync_up(
    cfg: SessionConfig,
    local_src: Path,
    remote_subpath: str,
    *,
    delete: bool = False,
    exclude_file: Path | None = None,
    excludes: list[str] | None = None,
) -> bool:
    """Upload a file or directory from local_src -> remote_subpath."""
    if not local_src.exists():
        return False
    remote_uri = f"{rclone_remote_root(cfg)}/{remote_subpath.strip('/')}"
    if local_src.is_file():
        cmd = [*_base_cmd(cfg), "copyto", str(local_src), remote_uri]
    else:
        subcmd = "sync" if delete else "copy"
        cmd = [
            *_base_cmd(cfg),
            subcmd,
            str(local_src),
            remote_uri,
            *build_exclude_args(exclude_file=exclude_file, excludes=excludes),
        ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    return proc.returncode == 0


def rclone_list_files(cfg: SessionConfig, remote_subpath: str) -> list[str]:
    """List filenames in a remote folder."""
    remote_uri = f"{rclone_remote_root(cfg)}/{remote_subpath.strip('/')}"
    proc = subprocess.run(
        [*_base_cmd(cfg), "lsf", "--files-only", remote_uri],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def rclone_delete_file(cfg: SessionConfig, remote_subpath: str) -> bool:
    """Delete a single file on the remote."""
    remote_uri = f"{rclone_remote_root(cfg)}/{remote_subpath.strip('/')}"
    proc = subprocess.run(
        [*_base_cmd(cfg), "deletefile", remote_uri],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode == 0


def mount_personal_drive_if_enabled(cfg: SessionConfig) -> dict[str, object]:
    """Optionally FUSE-mount the entire personal Drive (e.g. /content/my_drive)."""
    rc = cfg.raw["storage"]["rclone"]
    if not rc.get("mount_personal_drive", False):
        return {"mounted": False, "reason": "disabled in config"}

    if not Path("/dev/fuse").exists():
        return {"mounted": False, "reason": "/dev/fuse unavailable (API sync still works)"}

    mount_point = Path(str(rc.get("mount_point") or "/content/my_drive"))
    mount_point.mkdir(parents=True, exist_ok=True)
    remote_name = str(rc.get("remote_name") or "gdrive").rstrip(":")
    log_path = cfg.paths.logs_dir / "rclone-mount.log"

    with log_path.open("ab") as log_fh:
        proc = subprocess.run(
            [
                shutil.which("rclone") or "rclone",
                "--config",
                str(cfg.paths.rclone_config_file),
                "mount",
                f"{remote_name}:",
                str(mount_point),
                "--vfs-cache-mode",
                "writes",
                "--daemon",
            ],
            stdout=log_fh,
            stderr=log_fh,
            timeout=20,
        )
    res = {
        "mounted": proc.returncode == 0,
        "mount_point": str(mount_point),
        "remote": f"{remote_name}:",
    }
    update_status(cfg.paths, {"storage": {"personal_mount": res}})
    return res
