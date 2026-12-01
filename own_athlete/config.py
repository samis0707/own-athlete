"""Runtime configuration, read from environment variables."""

from __future__ import annotations

import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path


def _public_url() -> str:
    url = os.getenv("PUBLIC_URL", "").strip()
    if not url:
        # Railway injects the generated domain of the service.
        domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
        if domain:
            url = f"https://{domain}"
    if not url:
        url = f"http://localhost:{os.getenv('PORT', '8000')}"
    return url.rstrip("/")


@dataclass(frozen=True)
class Settings:
    public_url: str
    port: int
    admin_password: str
    secret_key: bytes
    data_dir: Path
    garmin_email: str | None
    garmin_password: str | None
    garmin_tokens: str | None
    access_token_ttl: int
    refresh_token_ttl: int
    max_response_chars: int

    @property
    def mcp_url(self) -> str:
        return f"{self.public_url}/mcp"

    @property
    def garmin_token_file(self) -> Path:
        return self.data_dir / "garmin_tokens.json"

    @property
    def oauth_clients_file(self) -> Path:
        return self.data_dir / "oauth_clients.json"


def load_settings() -> Settings:
    admin_password = os.getenv("ADMIN_PASSWORD", "")
    if len(admin_password) < 12:
        sys.exit(
            "ADMIN_PASSWORD must be set and at least 12 characters long. "
            "It protects the Claude login and the Garmin setup page."
        )
    secret = os.getenv("SECRET_KEY", "")
    if secret:
        secret_key = hashlib.sha256(secret.encode()).digest()
    else:
        # Derived from the admin password: changing the password logs Claude out.
        secret_key = hashlib.sha256(b"own-athlete-token-key:" + admin_password.encode()).digest()

    data_dir = Path(os.getenv("DATA_DIR", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)

    return Settings(
        public_url=_public_url(),
        port=int(os.getenv("PORT", "8000")),
        admin_password=admin_password,
        secret_key=secret_key,
        data_dir=data_dir,
        garmin_email=os.getenv("GARMIN_EMAIL") or None,
        garmin_password=os.getenv("GARMIN_PASSWORD") or None,
        garmin_tokens=os.getenv("GARMIN_TOKENS") or None,
        access_token_ttl=int(os.getenv("ACCESS_TOKEN_TTL", str(60 * 60))),
        refresh_token_ttl=int(os.getenv("REFRESH_TOKEN_TTL", str(90 * 24 * 60 * 60))),
        max_response_chars=int(os.getenv("MAX_RESPONSE_CHARS", "60000")),
    )
