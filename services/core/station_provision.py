"""SSH key helpers and remote provisioning for generic stations."""

from __future__ import annotations

import os
import pty
import re
import select
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

_TARGET_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]{0,63}@[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")
_SSH_DIR = Path.home() / ".ssh"


class ProvisionError(RuntimeError):
    """Raised when remote station provisioning cannot complete."""

    def __init__(self, message: str, *, output: str = "", status_code: int = 400) -> None:
        super().__init__(message)
        self.output = output
        self.status_code = status_code


def validate_ssh_target(target: str) -> str:
    cleaned = str(target or "").strip()
    if not _TARGET_RE.match(cleaned):
        raise ProvisionError("SSH target must look like user@host (e.g. pi@192.168.1.42)")
    return cleaned


def find_hub_ssh_pubkey() -> tuple[Path, str] | None:
    for name in ("id_ed25519.pub", "id_rsa.pub"):
        path = _SSH_DIR / name
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return path, text.splitlines()[0].strip()
    return None


def ensure_hub_ssh_pubkey() -> tuple[Path, str]:
    found = find_hub_ssh_pubkey()
    if found:
        return found
    _SSH_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    key_path = _SSH_DIR / "id_ed25519"
    pub_path = _SSH_DIR / "id_ed25519.pub"
    res = subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key_path), "-C", "rmlab-hub"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode != 0 or not pub_path.is_file():
        raise ProvisionError(
            "Failed to generate hub SSH key",
            output=(res.stderr or res.stdout or "").strip(),
            status_code=500,
        )
    return pub_path, pub_path.read_text(encoding="utf-8").strip().splitlines()[0].strip()


def _test_batch_ssh(target: str) -> bool:
    res = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ConnectTimeout=6",
            "--",
            target,
            "true",
        ],
        capture_output=True,
        text=True,
        timeout=12,
    )
    return res.returncode == 0


def _copy_ssh_key_with_password(target: str, pub_path: Path, password: str) -> tuple[bool, str]:
    exe = shutil.which("ssh-copy-id")
    if not exe:
        raise ProvisionError("ssh-copy-id is not installed on the hub", status_code=500)
    cmd = [
        exe,
        "-i",
        str(pub_path),
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "NumberOfPasswordPrompts=1",
        "--",
        target,
    ]
    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        cmd,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
    )
    os.close(slave_fd)
    chunks: list[bytes] = []
    sent_pw = False
    deadline = time.monotonic() + 25.0
    try:
        while time.monotonic() < deadline:
            rlist, _, _ = select.select([master_fd], [], [], 0.25)
            if rlist:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
                tail = b"".join(chunks)[-512:].decode("utf-8", "replace").lower()
                if not sent_pw and ("password:" in tail or "passphrase" in tail):
                    os.write(master_fd, (password + "\n").encode("utf-8"))
                    sent_pw = True
            elif proc.poll() is not None:
                break
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
            return False, "ssh-copy-id timed out"
        rc = proc.wait(timeout=5)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
    out = b"".join(chunks).decode("utf-8", "replace")
    if password:
        out = out.replace(password, "***")
    return rc == 0, out.strip()


def provision_station(
    *,
    root: Path,
    target: str,
    station_id: str,
    hub_url: str,
    token: str,
    password: str | None = None,
    copy_ssh_key: bool = True,
) -> dict[str, Any]:
    target = validate_ssh_target(target)
    pub_path, _ = ensure_hub_ssh_pubkey()
    logs: list[str] = []
    ssh_key_installed = False

    if not _test_batch_ssh(target):
        if not copy_ssh_key:
            raise ProvisionError(
                f"Passwordless SSH to {target} is not configured. Enable 'Install hub SSH key' or run the one-shot install command on the device."
            )
        if not password:
            raise ProvisionError(
                f"Passwordless SSH to {target} is not configured yet. Enter a one-time SSH password to install the hub's key, or run the one-shot install command on the device."
            )
        ok, out = _copy_ssh_key_with_password(target, pub_path, password)
        if out:
            logs.append(out)
        if not ok or not _test_batch_ssh(target):
            raise ProvisionError(
                f"Could not install SSH key on {target} (check hostname, username, and password).",
                output="\n".join(logs),
            )
        ssh_key_installed = True
        logs.append(f"Installed hub SSH public key ({pub_path.name}) on {target}.")
    else:
        logs.append(f"Passwordless SSH to {target} verified.")

    deploy_script = root / "scripts" / "deploy-station.sh"
    if not deploy_script.is_file():
        raise ProvisionError("deploy-station.sh not found on hub", status_code=500)

    env = os.environ.copy()
    env["RMLAB_STATION_TOKEN"] = token
    env["RMLAB_SSH_BATCH"] = "1"
    env["RMLAB_COPY_SSH_KEY"] = "0"

    res = subprocess.run(
        ["bash", str(deploy_script), target, station_id, hub_url],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    combined = "\n".join(p.strip() for p in (res.stdout, res.stderr) if p and p.strip())
    if token:
        combined = combined.replace(token, "***")
    if password:
        combined = combined.replace(password, "***")
    if combined:
        logs.append(combined)

    if res.returncode != 0:
        raise ProvisionError(
            f"Agent deployment to {target} failed (exit {res.returncode}).",
            output="\n".join(logs),
        )

    return {
        "target": target,
        "ssh_key_installed": ssh_key_installed,
        "output": "\n".join(logs),
    }
