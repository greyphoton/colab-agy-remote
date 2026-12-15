"""System packages, uv/Python caches, Git repos, CLI helpers, and lifecycle hooks."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from pathlib import Path

from .config import SessionConfig, get_secret, update_status


def _is_apt_installed(pkg: str) -> bool:
    proc = subprocess.run(
        ["dpkg", "-s", pkg],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def install_apt_packages(cfg: SessionConfig, *, skip: bool = False) -> dict[str, object]:
    """Install required apt packages, skipping anything already present."""
    packages: list[str] = list(cfg.raw["environment"].get("apt_packages", []))
    if skip or not packages or not shutil.which("apt-get"):
        return {"skipped": True, "installed": []}

    missing = [pkg for pkg in packages if not _is_apt_installed(pkg)]
    if not missing:
        return {"skipped": False, "installed": [], "already_present": len(packages)}

    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"

    subprocess.run(["apt-get", "update", "-qq"], env=env, check=False)
    proc = subprocess.run(
        ["apt-get", "install", "-y", "-qq", "--no-install-recommends", *missing],
        env=env,
        capture_output=True,
        text=True,
    )
    return {
        "skipped": False,
        "installed": missing if proc.returncode == 0 else [],
        "ok": proc.returncode == 0,
        "stderr": proc.stderr.strip()[:400] if proc.returncode != 0 else "",
    }


def setup_caches_and_uv(cfg: SessionConfig) -> dict[str, object]:
    """Configure Drive-backed UV/HF caches and install configured Python packages."""
    py_cfg = cfg.raw["environment"]["python"]
    result: dict[str, object] = {"uv_installed": False, "packages_installed": []}

    if py_cfg.get("cache_uv_on_drive", True) and cfg.paths.drive_cache_uv.exists():
        cfg.add_env_export("UV_CACHE_DIR", str(cfg.paths.drive_cache_uv))
    if py_cfg.get("cache_hf_on_drive", True) and cfg.paths.drive_cache_hf.exists():
        cfg.add_env_export("HF_HOME", str(cfg.paths.drive_cache_hf))

    local_bin = cfg.paths.home_dir / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)

    uv_path = shutil.which("uv")
    if py_cfg.get("use_uv", True) and not uv_path:
        cached_uv = cfg.paths.drive_cache_bin / "uv"
        target_uv = local_bin / "uv"
        if cached_uv.is_file():
            shutil.copy2(cached_uv, target_uv)
            if os.name == "posix":
                os.chmod(target_uv, 0o755)
            uv_path = str(target_uv)
        elif shutil.which("curl"):
            proc = subprocess.run(
                ["bash", "-lc", "curl -LsSf https://astral.sh/uv/install.sh | sh"],
                capture_output=True,
                text=True,
            )
            if proc.returncode == 0 and target_uv.is_file():
                uv_path = str(target_uv)
                if cfg.paths.drive_cache_bin.exists():
                    try:
                        shutil.copy2(target_uv, cached_uv)
                    except OSError:
                        pass

    result["uv_installed"] = bool(uv_path)

    packages: list[str] = list(py_cfg.get("packages", []))
    req_file = str(py_cfg.get("requirements_file") or "").strip()

    installer = [uv_path, "pip", "install", "--system", "-q"] if uv_path else ["pip", "install", "-q"]
    if packages:
        proc = subprocess.run([*installer, *packages], capture_output=True, text=True)
        result["packages_ok"] = proc.returncode == 0
        if proc.returncode == 0:
            result["packages_installed"] = packages

    if req_file:
        req_path = Path(req_file)
        if not req_path.is_absolute():
            for base in (cfg.paths.workspace_dir, cfg.paths.repo_root):
                candidate = base / req_file
                if candidate.is_file():
                    req_path = candidate
                    break
        if req_path.is_file():
            proc = subprocess.run([*installer, "-r", str(req_path)], capture_output=True, text=True)
            result["requirements_ok"] = proc.returncode == 0

    return result


def setup_dotfiles_and_cli_helpers(cfg: SessionConfig) -> dict[str, object]:
    """Install default tmux.conf (if absent) and place helper commands on PATH."""
    installed_bins: list[str] = []

    tmux_conf = cfg.paths.home_dir / ".tmux.conf"
    tmpl_tmux = cfg.paths.repo_root / "templates" / "tmux.conf"
    if not tmux_conf.exists() and tmpl_tmux.is_file():
        shutil.copy2(tmpl_tmux, tmux_conf)

    # Install CLI helper scripts into /usr/local/bin (or ~/.local/bin if non-root)
    bin_src_dir = cfg.paths.repo_root / "scripts" / "bin"
    target_bin_dir = (
        Path("/usr/local/bin")
        if Path("/usr/local/bin").is_dir() and os.access("/usr/local/bin", os.W_OK)
        else cfg.paths.home_dir / ".local" / "bin"
    )
    target_bin_dir.mkdir(parents=True, exist_ok=True)

    if bin_src_dir.is_dir():
        for script in bin_src_dir.iterdir():
            if script.is_file():
                dst = target_bin_dir / script.name
                # Normalize CRLF -> LF so scripts authored on Windows run cleanly on Linux
                content = script.read_text(encoding="utf-8").replace("\r\n", "\n")
                dst.write_text(content, encoding="utf-8", newline="\n")
                if os.name == "posix":
                    os.chmod(dst, 0o755)
                installed_bins.append(script.name)

    return {"bin_dir": str(target_bin_dir), "helpers": installed_bins}


def _github_auth_git_args(url: str) -> list[str]:
    """Build ephemeral git -c header args for private GitHub repos without saving tokens."""
    token = get_secret("GITHUB_TOKEN", "")
    if not token or "github.com" not in url.lower():
        return []
    encoded = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    return ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {encoded}"]


def setup_git_and_repos(cfg: SessionConfig) -> dict[str, object]:
    """Apply default git user identity (if unset) and clone/pull declared repos."""
    git_cfg = cfg.raw["environment"]["git"]
    if not shutil.which("git"):
        return {"skipped": True}

    user_name = str(git_cfg.get("user_name") or "").strip()
    user_email = str(git_cfg.get("user_email") or "").strip()

    if user_name:
        existing = subprocess.run(
            ["git", "config", "--global", "--get", "user.name"],
            capture_output=True,
            text=True,
        )
        if not existing.stdout.strip():
            subprocess.run(["git", "config", "--global", "user.name", user_name], check=False)

    if user_email:
        existing = subprocess.run(
            ["git", "config", "--global", "--get", "user.email"],
            capture_output=True,
            text=True,
        )
        if not existing.stdout.strip():
            subprocess.run(["git", "config", "--global", "user.email", user_email], check=False)

    repo_results: list[dict[str, object]] = []
    for entry in git_cfg.get("repos", []):
        if not isinstance(entry, dict) or not entry.get("url"):
            continue
        url = str(entry["url"])
        folder = str(entry.get("dir") or Path(url.rstrip("/")).stem.removesuffix(".git"))
        branch = str(entry.get("branch") or "")
        auto_pull = bool(entry.get("auto_pull", False))
        dest = cfg.paths.workspace_dir / folder
        auth_args = _github_auth_git_args(url)

        if not dest.exists():
            cmd = ["git", *auth_args, "clone"]
            if branch:
                cmd.extend(["-b", branch])
            cmd.extend([url, str(dest)])
            proc = subprocess.run(cmd, capture_output=True, text=True)
            repo_results.append(
                {"dir": folder, "action": "clone", "ok": proc.returncode == 0}
            )
        elif auto_pull and (dest / ".git").exists():
            proc = subprocess.run(
                ["git", *auth_args, "-C", str(dest), "pull", "--ff-only"],
                capture_output=True,
                text=True,
            )
            repo_results.append(
                {"dir": folder, "action": "pull", "ok": proc.returncode == 0}
            )
        else:
            repo_results.append({"dir": folder, "action": "kept", "ok": True})

    result = {"repos": repo_results}
    update_status(cfg.paths, {"git": result})
    return result


def run_hook(cfg: SessionConfig, hook_name: str) -> dict[str, object]:
    """Execute an optional user shell hook (pre_start or post_start)."""
    rel_path = str(cfg.raw["environment"]["hooks"].get(hook_name) or "").strip()
    if not rel_path:
        return {"ran": False}

    hook_path = Path(rel_path)
    if not hook_path.is_absolute():
        hook_path = cfg.paths.repo_root / rel_path

    if not hook_path.is_file():
        return {"ran": False, "warning": f"Hook file not found: {hook_path}"}

    cmd = ["bash", "-lc", f'source "{cfg.paths.env_file}" 2>/dev/null || true; bash "{hook_path}"']
    proc = subprocess.run(cmd, cwd=str(cfg.paths.workspace_dir), capture_output=True, text=True)
    return {
        "ran": True,
        "path": str(hook_path),
        "ok": proc.returncode == 0,
        "stdout": proc.stdout[-1000:],
        "stderr": proc.stderr[-1000:],
    }
