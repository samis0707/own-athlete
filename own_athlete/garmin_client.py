"""Holds one logged-in Garmin Connect client and keeps its tokens on disk."""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectTooManyRequestsError,
)

from .config import Settings

log = logging.getLogger(__name__)
T = TypeVar("T")

MFA_TTL = 10 * 60


class GarminNotConnected(RuntimeError):
    """No usable Garmin session; the user must log in on the setup page."""


@dataclass
class _MfaFlow:
    client_state: dict[str, Any]
    email: str
    created: float = field(default_factory=time.time)


class GarminManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: Garmin | None = None
        self._lock = threading.RLock()
        self._mfa: dict[str, _MfaFlow] = {}
        self._last_error: str | None = None
        self._bootstrap_env_tokens()

    # --- token store -----------------------------------------------------------
    @property
    def token_path(self) -> str:
        return str(self.settings.garmin_token_file)

    def _bootstrap_env_tokens(self) -> None:
        """Copy GARMIN_TOKENS (inline JSON) into the token file once, if no file exists yet."""
        raw = self.settings.garmin_tokens
        if not raw or self.settings.garmin_token_file.exists():
            return
        try:
            data = json.loads(raw)
            assert data.get("di_token") and data.get("di_refresh_token")
        except Exception:
            log.error("GARMIN_TOKENS is set but is not a valid garmin_tokens.json payload; ignoring it")
            return
        tmp = Garmin()
        tmp.client.loads(raw)
        tmp.client.dump(self.token_path)
        log.info("Imported Garmin tokens from GARMIN_TOKENS into %s", self.token_path)

    def has_tokens(self) -> bool:
        return self.settings.garmin_token_file.exists()

    # --- session ---------------------------------------------------------------
    def _login_locked(self) -> Garmin:
        if self.has_tokens():
            garmin = Garmin(self.settings.garmin_email, self.settings.garmin_password)
            garmin.login(self.token_path)
            return garmin
        if self.settings.garmin_email and self.settings.garmin_password:
            garmin = Garmin(self.settings.garmin_email, self.settings.garmin_password)
            garmin.login(self.token_path)  # logs in with credentials and saves the tokens there
            return garmin
        raise GarminNotConnected(
            "Garmin Connect is not connected yet. Open "
            f"{self.settings.public_url}/setup and log in with your Garmin account."
        )

    def client(self) -> Garmin:
        with self._lock:
            if self._client is None:
                try:
                    self._client = self._login_locked()
                    self._last_error = None
                    log.info("Garmin session ready for %s", self._client.get_full_name())
                except GarminNotConnected:
                    raise
                except GarminConnectTooManyRequestsError as e:
                    self._last_error = str(e)
                    raise
                except Exception as e:
                    self._last_error = f"{type(e).__name__}: {e}"
                    raise
            return self._client

    def call(self, fn: Callable[[Garmin], T]) -> T:
        """Run fn with the client; on an auth failure, rebuild the session once and retry."""
        garmin = self.client()
        try:
            return fn(garmin)
        except GarminConnectAuthenticationError:
            log.warning("Garmin rejected the session, re-logging in")
            with self._lock:
                self._client = None
            return fn(self.client())

    def status(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "token_file_present": self.has_tokens(),
            "env_credentials": bool(self.settings.garmin_email and self.settings.garmin_password),
            "connected": False,
        }
        try:
            garmin = self.client()
            info["connected"] = True
            info["full_name"] = garmin.get_full_name()
            info["unit_system"] = garmin.get_unit_system()
        except GarminNotConnected:
            pass
        except Exception as e:  # noqa: BLE001
            info["error"] = f"{type(e).__name__}: {e}"
        if self._last_error and "error" not in info:
            info["last_error"] = self._last_error
        return info

    # --- interactive login (setup page) ----------------------------------------
    def start_login(self, email: str, password: str) -> tuple[str, str | None]:
        """Returns ("ok", None) or ("needs_mfa", flow_id)."""
        self._gc_mfa()
        garmin = Garmin(email, password, return_on_mfa=True)
        status, state = garmin.login()
        if status == "needs_mfa":
            flow_id = secrets.token_urlsafe(24)
            self._mfa[flow_id] = _MfaFlow(client_state=state, email=email)
            return "needs_mfa", flow_id
        self._adopt(garmin)
        return "ok", None

    def finish_mfa(self, flow_id: str, code: str) -> None:
        self._gc_mfa()
        flow = self._mfa.pop(flow_id, None)
        if flow is None:
            raise ValueError("The MFA step expired. Please start the login again.")
        garmin = Garmin(flow.email)
        garmin.resume_login(flow.client_state, code.strip())
        self._adopt(garmin)

    def _adopt(self, garmin: Garmin) -> None:
        garmin.client.dump(self.token_path)
        # Keep refreshed tokens persisted automatically.
        garmin.client._tokenstore_path = self.token_path
        with self._lock:
            self._client = garmin
            self._last_error = None
        log.info("Garmin login stored for %s", garmin.get_full_name())

    def logout(self) -> None:
        with self._lock:
            self._client = None
            try:
                self.settings.garmin_token_file.unlink()
            except FileNotFoundError:
                pass

    def _gc_mfa(self) -> None:
        now = time.time()
        for key in [k for k, f in self._mfa.items() if now - f.created > MFA_TTL]:
            del self._mfa[key]
