"""Pluggable remote access & SSH tunnel providers for Google Colab."""

from __future__ import annotations

import json
import os
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

from .config import SessionConfig, get_secret, update_status

TRYCLOUDFLARE_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def _arch_slug() -> str:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "amd64"
    if machine in ("aarch64", "arm64"):
        return "arm64"
    return machine


def _download_cached_binary(
    cfg: SessionConfig,
    name: str,
    url: str,
    install_dir: Path = Path("/usr/local/bin"),
) -> Path | None:
    """Restore binary from Drive cache or download directly and cache on Drive."""
    target = install_dir / name
    if target.is_file():
        return target

    cached = cfg.paths.drive_cache_bin / name
    if cached.is_file():
        try:
            shutil.copy2(cached, target)
            if os.name == "posix":
                os.chmod(target, 0o755)
            return target
        except OSError:
            pass

    try:
        tmp = cfg.paths.runtime_dir / f"{name}.dl"
        proc = subprocess.run(
            ["curl", "-fsSL", "-o", str(tmp), url],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0 or not tmp.is_file():
            return None
        shutil.move(str(tmp), str(target))
        if os.name == "posix":
            os.chmod(target, 0o755)
        if cfg.paths.drive_cache_bin.exists():
            try:
                shutil.copy2(target, cached)
            except OSError:
                pass
        return target
    except Exception:
        return None


def setup_sshd(cfg: SessionConfig) -> dict[str, object]:
    """Configure and start OpenSSH server with persistent host keys and secure auth."""
    ssh_cfg = cfg.raw["remote"]["ssh"]
    if not ssh_cfg.get("enabled", True):
        return {"enabled": False, "running": False}

    if not shutil.which("sshd"):
        return {"enabled": True, "running": False, "reason": "openssh-server not installed"}

    port = int(ssh_cfg.get("port", 22))
    Path("/run/sshd").mkdir(parents=True, exist_ok=True)
    Path("/etc/ssh/sshd_config.d").mkdir(parents=True, exist_ok=True)

    # Generate host keys only if none were restored from Drive
    etc_ssh = Path("/etc/ssh")
    if not list(etc_ssh.glob("ssh_host_*_key")):
        subprocess.run(["ssh-keygen", "-A"], capture_output=True, check=False)

    # Install authorized_keys from Colab Secret (SSH_PUBLIC_KEY)
    pub_key = get_secret("SSH_PUBLIC_KEY", "").strip()
    has_pubkey = False
    ssh_dir = cfg.paths.home_dir / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(ssh_dir, 0o700)
    auth_keys_path = ssh_dir / "authorized_keys"
    existing_keys = auth_keys_path.read_text(encoding="utf-8") if auth_keys_path.exists() else ""
    if pub_key:
        if pub_key not in existing_keys:
            sep = "\n" if existing_keys and not existing_keys.endswith("\n") else ""
            auth_keys_path.write_text(existing_keys + sep + pub_key + "\n", encoding="utf-8")
        has_pubkey = True
    elif existing_keys.strip():
        has_pubkey = True

    if auth_keys_path.exists() and os.name == "posix":
        os.chmod(auth_keys_path, 0o600)

    # Determine password policy:
    # - If SSH_PASSWORD is set -> apply it
    # - Else if NO public key exists -> generate strong one-time session password
    # - Else (public key present & no explicit password) -> disable password auth for safety
    secret_pw = get_secret("SSH_PASSWORD", "").strip()
    allow_pw = bool(ssh_cfg.get("allow_password_auth", True))
    generated_pw = ""
    password_auth_enabled = False

    if allow_pw and (secret_pw or not has_pubkey):
        active_pw = secret_pw or secrets.token_urlsafe(15)
        if not secret_pw:
            generated_pw = active_pw
        subprocess.run(
            ["chpasswd"],
            input=f"root:{active_pw}\n",
            text=True,
            capture_output=True,
            check=False,
        )
        password_auth_enabled = True

    # Write hardened sshd config drop-in
    tmpl = cfg.paths.repo_root / "templates" / "sshd_config_snippet"
    base_snippet = tmpl.read_text(encoding="utf-8") if tmpl.is_file() else ""
    override = (
        f"{base_snippet.rstrip()}\n"
        f"Port {port}\n"
        f"PasswordAuthentication {'yes' if password_auth_enabled else 'no'}\n"
    )
    Path("/etc/ssh/sshd_config.d/99-colab-agy.conf").write_text(override, encoding="utf-8")

    # Restart sshd cleanly
    subprocess.run(["pkill", "-x", "sshd"], capture_output=True)
    proc = subprocess.run(["/usr/sbin/sshd"], capture_output=True, text=True)
    running = proc.returncode == 0

    res: dict[str, object] = {
        "enabled": True,
        "running": running,
        "port": port,
        "pubkey_configured": has_pubkey,
        "password_auth": password_auth_enabled,
        "generated_password": generated_pw,
    }
    if not running:
        res["stderr"] = proc.stderr.strip()[:300]

    update_status(cfg.paths, {"remote": {"ssh": res}})
    return res


def start_tailscale(cfg: SessionConfig) -> dict[str, object]:
    """Start userspace Tailscale + Tailscale SSH for a permanent hostname across sessions."""
    ts_cfg = cfg.raw["remote"]["tailscale"]
    if not ts_cfg.get("enabled", True):
        return {"enabled": False, "connected": False}

    auth_key = get_secret("TAILSCALE_AUTHKEY", "").strip()
    state_file = Path("/var/lib/tailscale/tailscaled.state")
    if not auth_key and not state_file.is_file():
        res = {
            "enabled": True,
            "connected": False,
            "reason": "TAILSCALE_AUTHKEY secret not set (optional — add it in Colab Secrets for permanent hostname)",
        }
        update_status(cfg.paths, {"remote": {"tailscale": res}})
        return res

    # Install Tailscale if missing
    if not shutil.which("tailscaled") or not shutil.which("tailscale"):
        proc = subprocess.run(
            ["bash", "-lc", "curl -fsSL https://tailscale.com/install.sh | sh"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            res = {"enabled": True, "connected": False, "reason": "tailscale install failed"}
            update_status(cfg.paths, {"remote": {"tailscale": res}})
            return res

    Path("/var/lib/tailscale").mkdir(parents=True, exist_ok=True)
    Path("/run/tailscale").mkdir(parents=True, exist_ok=True)
    ts_sock = Path("/run/tailscale/tailscaled.sock")
    ts_log = cfg.paths.logs_dir / "tailscaled.log"

    subprocess.run(["pkill", "-x", "tailscaled"], capture_output=True)
    with ts_log.open("ab") as log_fh:
        subprocess.Popen(
            [
                "tailscaled",
                "--tun=userspace-networking",
                f"--state={state_file}",
                f"--socket={ts_sock}",
                "--socks5-server=localhost:1055",
            ],
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
        )

    # Wait up to 15s for tailscaled socket
    for _ in range(30):
        if ts_sock.exists():
            break
        time.sleep(0.5)

    hostname = str(ts_cfg.get("hostname") or cfg.session_name)
    up_cmd = [
        "tailscale",
        f"--socket={ts_sock}",
        "up",
        f"--hostname={hostname}",
        "--accept-dns=false",
    ]
    if ts_cfg.get("enable_tailscale_ssh", True):
        up_cmd.append("--ssh")
    if auth_key:
        up_cmd.append(f"--auth-key={auth_key}")

    up_proc = subprocess.run(up_cmd, capture_output=True, text=True, timeout=45)
    if up_proc.returncode != 0:
        res = {
            "enabled": True,
            "connected": False,
            "reason": up_proc.stderr.strip()[:300] or "tailscale up failed",
        }
        update_status(cfg.paths, {"remote": {"tailscale": res}})
        return res

    ts_ip = ""
    dns_name = hostname
    st_proc = subprocess.run(
        ["tailscale", f"--socket={ts_sock}", "status", "--json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if st_proc.returncode == 0:
        try:
            data = json.loads(st_proc.stdout)
            ips = data.get("TailscaleIPs") or []
            if ips:
                ts_ip = str(ips[0])
            self_dns = str((data.get("Self") or {}).get("DNSName") or "").rstrip(".")
            if self_dns:
                dns_name = self_dns
        except Exception:
            pass

    res = {
        "enabled": True,
        "connected": True,
        "hostname": hostname,
        "dns_name": dns_name,
        "ip": ts_ip,
        "ssh_command": f"ssh root@{hostname}",
        "tailscale_ssh_command": f"tailscale ssh root@{hostname}",
    }
    update_status(cfg.paths, {"remote": {"tailscale": res}})
    return res


def _ensure_cloudflared(cfg: SessionConfig) -> Path | None:
    existing = shutil.which("cloudflared")
    if existing:
        return Path(existing)
    arch = _arch_slug()
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}"
    return _download_cached_binary(cfg, "cloudflared", url)


def _start_quick_tunnel(
    cloudflared: Path,
    target_url: str,
    log_path: Path,
    timeout_seconds: float = 25.0,
) -> str:
    """Start a Cloudflare Quick Tunnel and parse the generated trycloudflare.com URL."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("", encoding="utf-8")
    with log_path.open("ab") as log_fh:
        subprocess.Popen(
            [str(cloudflared), "tunnel", "--no-autoupdate", "--url", target_url],
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
        )

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if log_path.exists():
            text = log_path.read_text(encoding="utf-8", errors="ignore")
            match = TRYCLOUDFLARE_RE.search(text)
            if match:
                return match.group(0)
        time.sleep(0.5)
    return ""


def start_cloudflare_tunnel(cfg: SessionConfig) -> dict[str, object]:
    """Start a Cloudflare Named Tunnel (permanent) or Quick Tunnel (zero-account)."""
    cf_cfg = cfg.raw["remote"]["cloudflare"]
    if not cf_cfg.get("enabled", True):
        return {"enabled": False, "connected": False}

    cloudflared = _ensure_cloudflared(cfg)
    if not cloudflared:
        res = {"enabled": True, "connected": False, "reason": "failed to install cloudflared"}
        update_status(cfg.paths, {"remote": {"cloudflare": res}})
        return res

    token = get_secret("CLOUDFLARE_TUNNEL_TOKEN", "").strip()
    if token:
        log_path = cfg.paths.logs_dir / "cloudflared-named.log"
        with log_path.open("ab") as log_fh:
            subprocess.Popen(
                [str(cloudflared), "tunnel", "--no-autoupdate", "run", "--token", token],
                stdout=log_fh,
                stderr=log_fh,
                start_new_session=True,
            )
        time.sleep(2.0)
        custom_host = str(cf_cfg.get("named_tunnel_hostname") or "").strip()
        ssh_cmd = (
            f'ssh -o ProxyCommand="cloudflared access ssh --hostname %h" root@{custom_host}'
            if custom_host
            else "Connected to your Cloudflare Named Tunnel (use your configured hostname)"
        )
        res = {
            "enabled": True,
            "connected": True,
            "mode": "named",
            "hostname": custom_host,
            "ssh_command": ssh_cmd,
            "log_file": str(log_path),
        }
        update_status(cfg.paths, {"remote": {"cloudflare": res}})
        return res

    ssh_port = int(cfg.raw["remote"]["ssh"].get("port", 22))
    url = _start_quick_tunnel(
        cloudflared,
        f"ssh://localhost:{ssh_port}",
        cfg.paths.logs_dir / "cloudflared-ssh.log",
    )
    if not url:
        res = {"enabled": True, "connected": False, "reason": "quick tunnel URL timed out"}
        update_status(cfg.paths, {"remote": {"cloudflare": res}})
        return res

    host = url.replace("https://", "")
    res = {
        "enabled": True,
        "connected": True,
        "mode": "quick",
        "hostname": host,
        "ssh_command": f'ssh -o ProxyCommand="cloudflared access ssh --hostname %h" root@{host}',
        "log_file": str(cfg.paths.logs_dir / "cloudflared-ssh.log"),
    }
    update_status(cfg.paths, {"remote": {"cloudflare": res}})
    return res


def start_ngrok(cfg: SessionConfig) -> dict[str, object]:
    """Start an optional ngrok TCP tunnel to port 22."""
    ng_cfg = cfg.raw["remote"]["ngrok"]
    if not ng_cfg.get("enabled", False):
        return {"enabled": False, "connected": False}

    token = get_secret("NGROK_AUTHTOKEN", "").strip()
    if not token:
        res = {"enabled": True, "connected": False, "reason": "NGROK_AUTHTOKEN secret not set"}
        update_status(cfg.paths, {"remote": {"ngrok": res}})
        return res

    ngrok_bin = shutil.which("ngrok")
    if not ngrok_bin:
        arch = _arch_slug()
        tar_url = f"https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-{arch}.tgz"
        proc = subprocess.run(
            ["bash", "-lc", f"curl -fsSL {shlex.quote(tar_url)} | tar -xz -C /usr/local/bin"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode == 0:
            ngrok_bin = shutil.which("ngrok")

    if not ngrok_bin:
        res = {"enabled": True, "connected": False, "reason": "failed to install ngrok"}
        update_status(cfg.paths, {"remote": {"ngrok": res}})
        return res

    subprocess.run([ngrok_bin, "config", "add-authtoken", token], capture_output=True, check=False)
    ssh_port = int(cfg.raw["remote"]["ssh"].get("port", 22))
    region = str(ng_cfg.get("region") or "us")
    log_path = cfg.paths.logs_dir / "ngrok.log"

    subprocess.run(["pkill", "-x", "ngrok"], capture_output=True)
    with log_path.open("ab") as log_fh:
        subprocess.Popen(
            [ngrok_bin, "tcp", str(ssh_port), "--region", region],
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
        )

    public_url = ""
    for _ in range(25):
        time.sleep(0.5)
        try:
            with urllib.request.urlopen("http://127.0.0.1:4040/api/tunnels", timeout=2) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                tunnels = payload.get("tunnels") or []
                if tunnels:
                    public_url = str(tunnels[0].get("public_url") or "")
                    if public_url:
                        break
        except Exception:
            pass

    if not public_url:
        res = {"enabled": True, "connected": False, "reason": "ngrok tunnel did not publish"}
        update_status(cfg.paths, {"remote": {"ngrok": res}})
        return res

    # tcp://0.tcp.ngrok.io:12345
    host_port = public_url.replace("tcp://", "")
    host, _, port = host_port.partition(":")
    res = {
        "enabled": True,
        "connected": True,
        "public_url": public_url,
        "host": host,
        "port": port,
        "ssh_command": f"ssh -p {port} root@{host}",
    }
    update_status(cfg.paths, {"remote": {"ngrok": res}})
    return res


def start_web_terminal(cfg: SessionConfig) -> dict[str, object]:
    """Start password-protected `ttyd` browser terminal attached to tmux (`agy-remote`)."""
    wt_cfg = cfg.raw["remote"]["web_terminal"]
    if not wt_cfg.get("enabled", True):
        return {"enabled": False, "running": False}

    arch = "x86_64" if _arch_slug() == "amd64" else "aarch64"
    ttyd_url = f"https://github.com/tsl0922/ttyd/releases/latest/download/ttyd.{arch}"
    ttyd_bin = _download_cached_binary(cfg, "ttyd", ttyd_url)
    if not ttyd_bin:
        res = {"enabled": True, "running": False, "reason": "failed to install ttyd"}
        update_status(cfg.paths, {"remote": {"web_terminal": res}})
        return res

    port = int(wt_cfg.get("port", 7681))
    username = str(wt_cfg.get("username") or "colab")
    secret_pw = get_secret("TTYD_PASSWORD", "").strip()
    password = secret_pw or secrets.token_urlsafe(12)

    shell_cmd = (
        f'source {shlex.quote(str(cfg.paths.env_file))} 2>/dev/null || true; '
        f'cd {shlex.quote(str(cfg.paths.workspace_dir))}; '
        f'exec tmux new-session -As agy-remote'
    )
    log_path = cfg.paths.logs_dir / "ttyd.log"
    subprocess.run(["pkill", "-x", "ttyd"], capture_output=True)
    with log_path.open("ab") as log_fh:
        subprocess.Popen(
            [
                str(ttyd_bin),
                "-W",
                "-p",
                str(port),
                "-c",
                f"{username}:{password}",
                "bash",
                "-lc",
                shell_cmd,
            ],
            stdout=log_fh,
            stderr=log_fh,
            start_new_session=True,
        )

    time.sleep(1.0)
    public_url = ""
    if wt_cfg.get("expose_via_cloudflare", True):
        cloudflared = _ensure_cloudflared(cfg)
        if cloudflared:
            public_url = _start_quick_tunnel(
                cloudflared,
                f"http://127.0.0.1:{port}",
                cfg.paths.logs_dir / "cloudflared-ttyd.log",
            )

    res = {
        "enabled": True,
        "running": True,
        "port": port,
        "username": username,
        "password": password if not secret_pw else "(from Colab Secret TTYD_PASSWORD)",
        "url": public_url or f"http://localhost:{port}",
    }
    update_status(cfg.paths, {"remote": {"web_terminal": res}})
    return res


def start_all_remote_providers(cfg: SessionConfig) -> dict[str, object]:
    """Start SSH and all configured remote tunnel providers."""
    return {
        "ssh": setup_sshd(cfg),
        "tailscale": start_tailscale(cfg),
        "cloudflare": start_cloudflare_tunnel(cfg),
        "ngrok": start_ngrok(cfg),
        "web_terminal": start_web_terminal(cfg),
    }
