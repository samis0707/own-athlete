"""A small single-user OAuth 2.1 authorization server for the MCP endpoint.

Claude (claude.ai, Desktop, Claude Code) registers itself via dynamic client
registration, sends the user to /authorize, and we show a password page. After the
correct ADMIN_PASSWORD is entered, Claude receives tokens.

* Registered clients are persisted to DATA_DIR/oauth_clients.json.
* Access and refresh tokens are stateless, HMAC-signed with SECRET_KEY, so they
  survive restarts. Rotate SECRET_KEY (or ADMIN_PASSWORD, if SECRET_KEY is not set)
  to invalidate every issued token.
* Authorization codes and pending login requests live in memory for a few minutes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .config import Settings

log = logging.getLogger(__name__)

SCOPE = "garmin"
CODE_TTL = 5 * 60
PENDING_TTL = 15 * 60


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64d(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


class TokenSigner:
    """Compact HMAC-SHA256 signed tokens: base64url(json).base64url(mac)."""

    def __init__(self, key: bytes):
        self._key = key

    def sign(self, payload: dict[str, Any]) -> str:
        body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        mac = hmac.new(self._key, body.encode(), hashlib.sha256).digest()
        return f"{body}.{_b64e(mac)}"

    def verify(self, token: str, typ: str) -> dict[str, Any] | None:
        try:
            body, mac = token.split(".", 1)
            expected = hmac.new(self._key, body.encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(expected, _b64d(mac)):
                return None
            payload = json.loads(_b64d(body))
        except Exception:
            return None
        if payload.get("typ") != typ:
            return None
        exp = payload.get("exp")
        if exp is not None and exp < time.time():
            return None
        return payload


class LoginGuard:
    """Naive in-memory brute-force protection for password forms."""

    def __init__(self, max_failures: int = 5, window: int = 15 * 60):
        self.max_failures = max_failures
        self.window = window
        self._failures: list[float] = []
        self._lock = threading.Lock()

    def blocked(self) -> bool:
        with self._lock:
            now = time.time()
            self._failures = [t for t in self._failures if now - t < self.window]
            return len(self._failures) >= self.max_failures

    def check(self, given: str, expected: str) -> bool:
        """Constant-time compare; failures count towards the lockout."""
        if self.blocked():
            return False
        ok = hmac.compare_digest(given.encode(), expected.encode())
        if not ok:
            with self._lock:
                self._failures.append(time.time())
        return ok


@dataclass
class PendingAuthorization:
    client_id: str
    client_name: str
    params: AuthorizationParams
    created: float = field(default_factory=time.time)


class ClientStore:
    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._clients: dict[str, dict[str, Any]] = {}
        if path.exists():
            try:
                self._clients = json.loads(path.read_text())
            except Exception:
                log.warning("Could not read %s, starting with no registered clients", path)

    def get(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self._clients.get(client_id)
        return OAuthClientInformationFull.model_validate(data) if data else None

    def put(self, client: OAuthClientInformationFull) -> None:
        with self._lock:
            assert client.client_id
            self._clients[client.client_id] = client.model_dump(mode="json", exclude_none=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._clients, indent=1))
            tmp.replace(self._path)


class SingleUserOAuthProvider:
    """Implements mcp.server.auth.provider.OAuthAuthorizationServerProvider."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.signer = TokenSigner(settings.secret_key)
        self.clients = ClientStore(settings.oauth_clients_file)
        self.guard = LoginGuard()
        self._pending: dict[str, PendingAuthorization] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._lock = threading.Lock()

    # --- client registration -------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        log.info("Registered OAuth client %s (%s)", client_info.client_id, client_info.client_name)
        self.clients.put(client_info)

    # --- authorization ---------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self._gc()
        request_id = secrets.token_urlsafe(24)
        with self._lock:
            self._pending[request_id] = PendingAuthorization(
                client_id=client.client_id or "",
                client_name=client.client_name or "MCP client",
                params=params,
            )
        return f"{self.settings.public_url}/login?request={request_id}"

    def get_pending(self, request_id: str) -> PendingAuthorization | None:
        self._gc()
        return self._pending.get(request_id)

    def approve(self, request_id: str) -> str:
        """Called by the login page after a correct password. Returns the redirect URL."""
        with self._lock:
            pending = self._pending.pop(request_id)
            code = secrets.token_urlsafe(32)
            self._codes[code] = AuthorizationCode(
                code=code,
                scopes=pending.params.scopes or [SCOPE],
                expires_at=time.time() + CODE_TTL,
                client_id=pending.client_id,
                code_challenge=pending.params.code_challenge,
                redirect_uri=pending.params.redirect_uri,
                redirect_uri_provided_explicitly=pending.params.redirect_uri_provided_explicitly,
                resource=pending.params.resource,
                subject="owner",
            )
        return construct_redirect_uri(
            str(pending.params.redirect_uri),
            code=code,
            state=pending.params.state,
        )

    def deny(self, request_id: str) -> str | None:
        with self._lock:
            pending = self._pending.pop(request_id, None)
        if not pending:
            return None
        return construct_redirect_uri(
            str(pending.params.redirect_uri),
            error="access_denied",
            error_description="The user denied access",
            state=pending.params.state,
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        self._gc()
        code = self._codes.get(authorization_code)
        if code and code.client_id == client.client_id:
            return code
        return None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._lock:
            if self._codes.pop(authorization_code.code, None) is None:
                raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(client.client_id or "", authorization_code.scopes, authorization_code.resource)

    # --- tokens ----------------------------------------------------------------
    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        common = {"cid": client_id, "scp": scopes, "res": resource, "sub": "owner"}
        access = self.signer.sign(
            {**common, "typ": "access", "iat": now, "exp": now + self.settings.access_token_ttl,
             "jti": secrets.token_hex(8)}
        )
        refresh = self.signer.sign(
            {**common, "typ": "refresh", "iat": now, "exp": now + self.settings.refresh_token_ttl,
             "jti": secrets.token_hex(8)}
        )
        return OAuthToken(
            access_token=access,
            expires_in=self.settings.access_token_ttl,
            scope=" ".join(scopes),
            refresh_token=refresh,
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        payload = self.signer.verify(refresh_token, "refresh")
        if not payload or payload.get("cid") != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=payload["cid"],
            scopes=payload.get("scp") or [SCOPE],
            expires_at=payload.get("exp"),
            resource=payload.get("res"),
            subject=payload.get("sub"),
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        return self._issue(client.client_id or "", scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        payload = self.signer.verify(token, "access")
        if not payload:
            return None
        return AccessToken(
            token=token,
            client_id=payload["cid"],
            scopes=payload.get("scp") or [SCOPE],
            expires_at=payload.get("exp"),
            resource=payload.get("res"),
            subject=payload.get("sub"),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        # Stateless tokens: rotate SECRET_KEY to revoke everything.
        return None

    # --- housekeeping --------------------------------------------------------
    def _gc(self) -> None:
        now = time.time()
        with self._lock:
            for key in [k for k, p in self._pending.items() if now - p.created > PENDING_TTL]:
                del self._pending[key]
            for key in [k for k, c in self._codes.items() if c.expires_at < now]:
                del self._codes[key]
