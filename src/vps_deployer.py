from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

from src.config import BASE_DIR, SETTINGS_FILE, load_settings


def _ensure_paramiko():
    try:
        import paramiko  # type: ignore
        return paramiko
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "paramiko"])
        import paramiko  # type: ignore
        return paramiko


def build_deploy_tarball(hub_auth_token: str = "") -> bytes:
    """Package AITradeHub into an in-memory .tar.gz for VPS upload (with VPS_HEADLESS mode)."""
    buf = io.BytesIO()
    skip_dirs = {"__pycache__", ".pytest_cache"}
    skip_files = {".hub.pid", "fsm_state.json", "journal_cache.json"}

    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for p in sorted(BASE_DIR.rglob("*")):
            rel = p.relative_to(BASE_DIR)
            if any(part in skip_dirs for part in rel.parts):
                continue
            if p.name in skip_files or p.suffix == ".pyc":
                continue
            if "uploads" in rel.parts:
                continue
            if p.is_file():
                if rel.as_posix() == "data/settings.json":
                    # Upload settings with deployment_mode switched to VPS_HEADLESS
                    s = load_settings().model_dump()
                    s["deployment_mode"] = "VPS_HEADLESS"
                    if hub_auth_token:
                        s["hub_auth_token"] = hub_auth_token
                    raw = json.dumps(s, indent=2).encode("utf-8")
                    ti = tarfile.TarInfo(name=rel.as_posix())
                    ti.size = len(raw)
                    tf.addfile(ti, io.BytesIO(raw))
                else:
                    tf.add(p, arcname=rel.as_posix())

        # Ensure data/settings.json exists in tarball even if user hasn't saved settings yet
        if not SETTINGS_FILE.exists():
            s = load_settings().model_dump()
            s["deployment_mode"] = "VPS_HEADLESS"
            if hub_auth_token:
                s["hub_auth_token"] = hub_auth_token
            raw = json.dumps(s, indent=2).encode("utf-8")
            ti = tarfile.TarInfo(name="data/settings.json")
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))

    return buf.getvalue()


def deploy_to_vps_sync(
    host: str,
    port: int = 22,
    username: str = "ubuntu",
    password: str = "",
    ssh_key_pem: str = "",
    remote_dir: str = "/opt/AITradeHub",
) -> dict[str, Any]:
    host = host.strip()
    if not host:
        raise ValueError("VPS IP / Host is required.")

    paramiko = _ensure_paramiko()
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())

    connect_kwargs: dict[str, Any] = {
        "hostname": host,
        "port": int(port or 22),
        "username": username.strip() or "ubuntu",
        "timeout": 20,
    }
    if ssh_key_pem.strip():
        key_obj = None
        for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
            try:
                key_obj = cls.from_private_key(io.StringIO(ssh_key_pem.strip()))
                break
            except Exception:
                continue
        if key_obj is None:
            raise ValueError("Could not parse SSH Private Key (PEM/OpenSSH).")
        connect_kwargs["pkey"] = key_obj
    elif password:
        connect_kwargs["password"] = password
    else:
        raise ValueError("Provide either SSH Password or SSH Private Key.")

    import secrets
    settings = load_settings()
    hub_token = settings.hub_auth_token.strip() or secrets.token_urlsafe(24)
    tar_bytes = build_deploy_tarball(hub_auth_token=hub_token)
    try:
        try:
            client.connect(**connect_kwargs)
        except paramiko.SSHException as exc:
            if "not found in known_hosts" in str(exc).lower() or "unknown" in str(exc).lower():
                raise ValueError(
                    f"Host '{host}' not in ~/.ssh/known_hosts. Run 'ssh-keyscan -H {host} >> ~/.ssh/known_hosts' first."
                ) from exc
            raise
        sftp = client.open_sftp()
        with sftp.file("/tmp/aitradehub_deploy.tar.gz", "wb") as rf:
            rf.write(tar_bytes)
        sftp.close()

        sudo = "" if (username.strip() == "root") else "sudo "
        cmd = (
            f"set -e; "
            f"{sudo}mkdir -p {remote_dir}; "
            f"{sudo}tar -xzf /tmp/aitradehub_deploy.tar.gz -C {remote_dir}; "
            f"{sudo}touch {remote_dir}/.env; "
            f"if ! command -v curl >/dev/null 2>&1; then "
            f"  (command -v apt-get >/dev/null 2>&1 && {sudo}apt-get update -qq && {sudo}apt-get install -y -qq curl) || "
            f"  (command -v dnf >/dev/null 2>&1 && {sudo}dnf install -y -q curl) || "
            f"  (command -v yum >/dev/null 2>&1 && {sudo}yum install -y -q curl) || true; "
            f"fi; "
            f"if ! command -v docker >/dev/null 2>&1; then "
            f"  curl -fsSL https://get.docker.com | {sudo}sh; "
            f"fi; "
            f"cd {remote_dir}/vps && "
            f"({sudo}docker compose up -d --build || {sudo}docker-compose up -d --build)"
        )
        _, stdout, stderr = client.exec_command(cmd, timeout=300)
        exit_code = stdout.channel.recv_exit_status()
        out_txt = stdout.read().decode("utf-8", errors="ignore")
        err_txt = stderr.read().decode("utf-8", errors="ignore")
        if exit_code != 0:
            raise RuntimeError(f"VPS setup exited with {exit_code}: {err_txt[-500:] or out_txt[-500:]}")

        return {
            "status": "deployed",
            "ssh_tunnel_cmd": f"ssh -L 8765:127.0.0.1:8765 {username}@{host}",
            "hub_auth_token": hub_token,
            "url": f"http://{host}:8765",
            "remote_dir": remote_dir,
            "logs": (out_txt + "\n" + err_txt).strip()[-1000:],
        }
    finally:
        client.close()
