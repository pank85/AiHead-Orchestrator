"""Persistent device authentication for the cockpit."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode

from .fs_lock import file_lock


class AuthError(ValueError):
    """Invalid authentication credentials."""


class RateLimitError(AuthError):
    """Too many authentication failures."""


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp_code(
    secret: str, *, for_time: float | None = None, step: int = 30, digits: int = 6
) -> str:
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    counter = int((time.time() if for_time is None else for_time) // step)
    digest = hmac.new(key, counter.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 15
    value = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return str(value % (10**digits)).zfill(digits)


def verify_totp(
    secret: str, code: str, *, window: int = 1, last_step: int | None = None
) -> int | None:
    if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    current = int(time.time() // 30)
    for step in range(max(0, current - window), current + window + 1):
        if (last_step is None or step > last_step) and hmac.compare_digest(
            totp_code(secret, for_time=step * 30), code
        ):
            return step
    return None


def build_otpauth_uri(secret: str, *, account: str, issuer: str = "AiHead Cockpit") -> str:
    return f"otpauth://totp/{quote(issuer, safe='')}:{quote(account, safe='')}?" + urlencode(
        {"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": 6, "period": 30}
    )


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class CockpitAuthStore:
    def __init__(self, auth_dir: Path | None = None):
        self.auth_dir = (
            Path(auth_dir) if auth_dir is not None else Path.home() / ".config/aihead-cockpit"
        )
        self._failures: dict[str, list[float]] = {}

    @contextmanager
    def _locked(self):
        self.auth_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self.auth_dir, 0o700)
        with file_lock(self.auth_dir / ".lock"):
            path = self.auth_dir / "auth.json"
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            data.setdefault("devices", [])
            data.setdefault("pairing_codes", [])
            yield data
            fd_tmp, name = tempfile.mkstemp(dir=self.auth_dir, prefix=".auth-")
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd_tmp, 0o600)
                with os.fdopen(fd_tmp, "w", encoding="utf-8") as stream:
                    json.dump(data, stream)
                os.replace(name, path)
            finally:
                if os.path.exists(name):
                    os.unlink(name)

    def setup_totp(self, account: str) -> dict:
        secret = generate_totp_secret()
        with self._locked() as data:
            data["totp_secret"] = secret
            data["totp_last_step"] = None
        issuer = "AiHead Cockpit"
        return {
            "secret": secret,
            "otpauth_uri": build_otpauth_uri(secret, account=account, issuer=issuer),
            "account": account,
            "issuer": issuer,
        }

    def totp_enabled(self) -> bool:
        with self._locked() as data:
            return bool(data.get("totp_secret"))

    def _check_rate(self, ip):
        now = time.monotonic()
        self._failures[ip] = [t for t in self._failures.get(ip, []) if now - t < 300]
        if len(self._failures[ip]) >= 5:
            raise RateLimitError("Too many authentication attempts")

    def _fail(self, ip):
        self._failures[ip].append(time.monotonic())
        raise AuthError("Invalid credentials")

    @staticmethod
    def _public(device):
        return {k: v for k, v in device.items() if k != "token_hash"}

    def _issue(self, data, name, agent):
        now = int(time.time() * 1000)
        token = secrets.token_urlsafe(32)
        device = {
            "id": secrets.token_hex(16),
            "name": name,
            "token_hash": _hash(token),
            "created_ms": now,
            "last_used_ms": now,
            "expires_ms": now + 90 * 86400 * 1000,
            "user_agent": agent,
        }
        data["devices"].append(device)
        return {"device": self._public(device), "session_token": token}

    def verify_totp_and_issue_device(
        self, code: str, *, device_name: str, user_agent: str = "", client_ip: str = ""
    ) -> dict:
        self._check_rate(client_ip)
        with self._locked() as data:
            secret = data.get("totp_secret")
            step = (
                verify_totp(secret, code, last_step=data.get("totp_last_step")) if secret else None
            )
            if step is None:
                self._fail(client_ip)
            data["totp_last_step"] = step
            result = self._issue(data, device_name, user_agent)
        self._failures.pop(client_ip, None)
        return result

    def create_pairing_code(self, *, label: str = "", ttl_seconds: int = 300) -> dict:
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        raw = "".join(secrets.choice(alphabet) for _ in range(8))
        code = raw[:4] + "-" + raw[4:]
        now = int(time.time() * 1000)
        entry = {
            "id": secrets.token_hex(16),
            "code_hash": _hash(raw),
            "label": label,
            "created_ms": now,
            "expires_ms": now + ttl_seconds * 1000,
            "used": False,
        }
        with self._locked() as data:
            data["pairing_codes"].append(entry)
        return {"id": entry["id"], "code": code, "expires_ms": entry["expires_ms"]}

    def redeem_pairing_code(
        self, code: str, *, device_name: str, user_agent: str = "", client_ip: str = ""
    ) -> dict:
        self._check_rate(client_ip)
        hashed = _hash(code.replace("-", "").upper()) if isinstance(code, str) else ""
        with self._locked() as data:
            for entry in data["pairing_codes"]:
                if (
                    not entry["used"]
                    and entry["expires_ms"] > time.time() * 1000
                    and hmac.compare_digest(entry["code_hash"], hashed)
                ):
                    entry["used"] = True
                    result = self._issue(data, device_name, user_agent)
                    break
            else:
                self._fail(client_ip)
        self._failures.pop(client_ip, None)
        return result

    def validate_device_token(self, raw_token: str) -> dict | None:
        if not isinstance(raw_token, str) or not raw_token:
            return None
        hashed = _hash(raw_token)
        with self._locked() as data:
            for device in data["devices"]:
                if (
                    hmac.compare_digest(device["token_hash"], hashed)
                    and device["expires_ms"] > time.time() * 1000
                ):
                    device["last_used_ms"] = int(time.time() * 1000)
                    return self._public(device)
        return None

    def list_devices(self) -> list[dict]:
        with self._locked() as data:
            return [self._public(device) for device in data["devices"]]

    def revoke_device(self, device_id: str) -> bool:
        with self._locked() as data:
            before = len(data["devices"])
            data["devices"] = [d for d in data["devices"] if d["id"] != device_id]
            return len(data["devices"]) != before


def render_systemd_unit(*, executable: str, env_file: Path, working_dir: Path) -> str:
    import shlex

    return (
        "[Unit]\nDescription=AiHead Web Cockpit\nAfter=network.target\n\n[Service]\n"
        f"WorkingDirectory={shlex.quote(str(working_dir))}\nEnvironmentFile={shlex.quote(str(env_file))}\n"
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin\n"
        f"ExecStart={shlex.quote(executable)} cockpit --behind-proxy --no-open\n"
        "Restart=on-failure\nRestartSec=3\n\n[Install]\nWantedBy=default.target\n"
    )


def render_nginx_config(
    *, server_name: str, upstream_host: str = "127.0.0.1", upstream_port: int = 7420
) -> str:
    if any(
        c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-"
        for c in server_name + upstream_host
    ):
        raise ValueError("Invalid nginx host")
    return f"""server {{
    listen 80;
    server_name {server_name};
    return 301 https://$host$request_uri;
}}
server {{
    listen 443 ssl;
    server_name {server_name};
    ssl_certificate /etc/letsencrypt/live/{server_name}/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/{server_name}/privkey.pem;
    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options DENY always;
    add_header Referrer-Policy same-origin always;
    location / {{
        proxy_pass http://{upstream_host}:{upstream_port};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }}
}}
"""
