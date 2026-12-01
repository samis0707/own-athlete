"""End-to-end test: OAuth dynamic registration + PKCE login + MCP calls, like Claude does it.

Run with:  python -m pytest tests/  (or: python tests/test_e2e.py)
Garmin itself is not contacted: without tokens the tools must answer "not connected".
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "test-password-123456"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_server() -> tuple[subprocess.Popen, str]:
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "ADMIN_PASSWORD": PASSWORD,
        "DATA_DIR": tempfile.mkdtemp(),
        "PORT": str(port),
        "PUBLIC_URL": base,
    }
    env.pop("GARMIN_EMAIL", None)
    env.pop("GARMIN_PASSWORD", None)
    env.pop("GARMIN_TOKENS", None)
    proc = subprocess.Popen([sys.executable, "-m", "own_athlete.server"], cwd=ROOT, env=env)
    for _ in range(100):
        try:
            if requests.get(f"{base}/health", timeout=1).ok:
                return proc, base
        except requests.ConnectionError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("server did not start")


def _mcp(base: str, token: str, method: str, params: dict | None = None, id_: int = 1) -> dict:
    r = requests.post(
        f"{base}/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-06-18",
        },
        json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}},
        timeout=10,
    )
    assert r.status_code == 200, (r.status_code, r.text)
    return r.json()


def test_full_flow() -> None:
    proc, base = _start_server()
    try:
        # 1. Unauthenticated MCP request -> 401 with resource metadata pointer
        r = requests.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert r.status_code == 401
        assert "resource_metadata" in r.headers.get("WWW-Authenticate", "")

        prm = requests.get(f"{base}/.well-known/oauth-protected-resource/mcp").json()
        assert prm["resource"] == f"{base}/mcp"
        meta = requests.get(f"{base}/.well-known/oauth-authorization-server").json()
        assert meta["issuer"].rstrip("/") == base
        assert "S256" in meta["code_challenge_methods_supported"]

        # 2. Dynamic client registration (Claude requests scope 'claudeai')
        redirect_uri = "https://claude.ai/api/mcp/auth_callback"
        reg = requests.post(meta["registration_endpoint"], json={
            "client_name": "Claude", "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": "none", "scope": "claudeai",
        })
        assert reg.status_code == 201, reg.text
        client_id = reg.json()["client_id"]

        # 3. Authorization with PKCE
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        r = requests.get(meta["authorization_endpoint"], params={
            "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
            "scope": "claudeai", "resource": f"{base}/mcp",
        }, allow_redirects=False)
        assert r.status_code == 302, r.text
        login_url = r.headers["Location"]
        assert login_url.startswith(f"{base}/login?request=")
        request_id = parse_qs(urlparse(login_url).query)["request"][0]

        page = requests.get(login_url)
        assert page.status_code == 200 and "Claude" in page.text

        # wrong password stays on the page
        r = requests.post(f"{base}/login", data={"request": request_id, "password": "nope", "action": "allow"},
                          allow_redirects=False)
        assert r.status_code == 200 and "Falsches Passwort" in r.text

        r = requests.post(f"{base}/login", data={"request": request_id, "password": PASSWORD, "action": "allow"},
                          allow_redirects=False)
        assert r.status_code == 302, r.text
        cb = urlparse(r.headers["Location"])
        assert f"{cb.scheme}://{cb.netloc}{cb.path}" == redirect_uri
        q = parse_qs(cb.query)
        assert q["state"] == ["xyz"]
        code = q["code"][0]

        # 4. Token exchange
        tok = requests.post(meta["token_endpoint"], data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": client_id, "code_verifier": verifier, "resource": f"{base}/mcp",
        })
        assert tok.status_code == 200, tok.text
        tokens = tok.json()
        access, refresh = tokens["access_token"], tokens["refresh_token"]

        # code can't be reused
        again = requests.post(meta["token_endpoint"], data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
            "client_id": client_id, "code_verifier": verifier,
        })
        assert again.status_code == 400

        # 5. MCP calls
        init = _mcp(base, access, "initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        })
        assert init["result"]["serverInfo"]["name"] == "own-athlete", init
        tools = _mcp(base, access, "tools/list", id_=2)["result"]["tools"]
        names = {t["name"] for t in tools}
        expected = {
            "get_athlete_profile", "get_daily_overview", "get_sleep", "get_hrv", "get_heart_rate",
            "get_stress_and_body_battery", "get_training_readiness", "get_training_status",
            "get_training_load_history", "get_performance_metrics", "get_personal_records",
            "list_activities", "get_activity", "get_wellness_trends", "get_body_composition",
            "get_training_calendar", "list_garmin_methods", "call_garmin_method",
        }
        assert expected <= names, names
        print(json.dumps(sorted(names)))

        res = _mcp(base, access, "tools/call", {"name": "get_daily_overview", "arguments": {}}, id_=3)["result"]
        assert res["isError"] is True and "/setup" in res["content"][0]["text"], res

        res = _mcp(base, access, "tools/call", {"name": "list_garmin_methods", "arguments": {"search": "power"}}, id_=4)
        assert "get_power_curve" in res["result"]["content"][0]["text"]

        res = _mcp(base, access, "tools/call",
                   {"name": "call_garmin_method", "arguments": {"method": "delete_workout"}}, id_=5)["result"]
        assert res["isError"] is True

        # 6. Refresh token
        ref = requests.post(meta["token_endpoint"], data={
            "grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id,
        })
        assert ref.status_code == 200, ref.text
        _mcp(base, ref.json()["access_token"], "tools/list", id_=6)

        # 7. Tampered token is rejected
        bad = requests.post(f"{base}/mcp", headers={"Authorization": f"Bearer {access[:-2]}xx"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert bad.status_code == 401

        # 8. Setup page renders and rejects a wrong admin password
        assert requests.get(f"{base}/setup").status_code == 200
        r = requests.post(f"{base}/setup", data={"action": "status", "admin_password": "wrong"})
        assert "Falsches Server-Passwort" in r.text
    finally:
        proc.terminate()
        proc.wait(timeout=10)


if __name__ == "__main__":
    test_full_flow()
    print("OK")
