"""HTML pages: the OAuth login page Claude sends you to, and the Garmin setup page."""

from __future__ import annotations

import asyncio
import html
import logging

import anyio
from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .config import Settings
from .garmin_client import GarminManager
from .oauth import SingleUserOAuthProvider

log = logging.getLogger(__name__)

SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https: http://localhost:* http://127.0.0.1:*; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#14171a;--muted:#5b6570;--accent:#0b6bcb;--border:#dde2e7;--err:#b42318;--ok:#067647}
@media (prefers-color-scheme:dark){:root{--bg:#0f1214;--card:#181c20;--fg:#e8ebee;--muted:#9aa5b1;--accent:#4ea1ff;--border:#2a3036;--err:#f97066;--ok:#47cd89}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:440px;margin:48px auto;padding:0 16px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:24px;margin-bottom:16px}
h1{font-size:20px;margin:0 0 4px}p{margin:8px 0;color:var(--muted)}
label{display:block;font-size:14px;margin:14px 0 4px}
input{width:100%;padding:10px 12px;border:1px solid var(--border);border-radius:8px;background:transparent;color:var(--fg);font-size:16px}
button{margin-top:18px;width:100%;padding:11px;border:0;border-radius:8px;background:var(--accent);color:#fff;font-size:16px;cursor:pointer}
button.secondary{background:transparent;color:var(--muted);border:1px solid var(--border)}
.err{color:var(--err)}.ok{color:var(--ok)}code{font-size:13px;word-break:break-all}
dl{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;margin:12px 0 0}dt{color:var(--muted)}dd{margin:0}
"""


def page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = (
        f"<!doctype html><html lang='de'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{CSS}</style></head>"
        f"<body><main>{body}</main></body></html>"
    )
    return HTMLResponse(doc, status_code=status, headers=SECURITY_HEADERS)


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def register_routes(mcp, settings: Settings, provider: SingleUserOAuthProvider, garmin: GarminManager) -> None:
    # ------------------------------------------------------------- health
    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> Response:
        return JSONResponse({"status": "ok", "garmin_tokens": garmin.has_tokens()})

    @mcp.custom_route("/", methods=["GET"])
    async def index(request: Request) -> Response:
        return page("own-athlete", f"""
          <div class='card'><h1>own-athlete</h1>
          <p>Garmin Connect MCP server für Claude.</p>
          <dl><dt>MCP URL</dt><dd><code>{esc(settings.mcp_url)}</code></dd></dl>
          <p>In Claude: <em>Einstellungen → Konnektoren → Benutzerdefinierten Konnektor hinzufügen</em>
          und diese URL eintragen.</p>
          <p><a href='/setup'>Garmin-Verbindung einrichten →</a></p></div>""")

    # ------------------------------------------------------------- OAuth login
    @mcp.custom_route("/login", methods=["GET"])
    async def login_form(request: Request) -> Response:
        request_id = request.query_params.get("request", "")
        pending = provider.get_pending(request_id)
        if not pending:
            return page("Anmeldung abgelaufen", "<div class='card'><h1>Anmeldung abgelaufen</h1>"
                        "<p>Bitte starte die Verbindung in Claude erneut.</p></div>", 400)
        return _login_page(request_id, pending.client_name, "")

    @mcp.custom_route("/login", methods=["POST"])
    async def login_submit(request: Request) -> Response:
        form = await request.form()
        request_id = str(form.get("request", ""))
        pending = provider.get_pending(request_id)
        if not pending:
            return page("Anmeldung abgelaufen", "<div class='card'><h1>Anmeldung abgelaufen</h1>"
                        "<p>Bitte starte die Verbindung in Claude erneut.</p></div>", 400)
        if form.get("action") == "deny":
            url = provider.deny(request_id)
            return RedirectResponse(url or "/", status_code=302)
        if provider.guard.blocked():
            return _login_page(request_id, pending.client_name, "Zu viele Fehlversuche. Bitte warte 15 Minuten.")
        if not provider.guard.check(str(form.get("password", "")), settings.admin_password):
            await asyncio.sleep(1)
            return _login_page(request_id, pending.client_name, "Falsches Passwort.")
        log.info("OAuth access granted to client %s", pending.client_id)
        return RedirectResponse(provider.approve(request_id), status_code=302)

    def _login_page(request_id: str, client_name: str, error: str) -> HTMLResponse:
        err = f"<p class='err'>{esc(error)}</p>" if error else ""
        return page("Zugriff erlauben", f"""
          <div class='card'><h1>Zugriff auf deine Garmin-Daten</h1>
          <p><strong>{esc(client_name)}</strong> möchte über diesen MCP-Server auf deine Garmin-Connect-Daten zugreifen.</p>
          {err}
          <form method='post' action='/login'>
            <input type='hidden' name='request' value='{esc(request_id)}'>
            <label for='pw'>Server-Passwort (ADMIN_PASSWORD)</label>
            <input id='pw' name='password' type='password' autocomplete='current-password' autofocus required>
            <button name='action' value='allow' type='submit'>Erlauben</button>
          </form>
          <form method='post' action='/login'>
            <input type='hidden' name='request' value='{esc(request_id)}'>
            <button class='secondary' name='action' value='deny' type='submit'>Ablehnen</button>
          </form></div>""")

    # ------------------------------------------------------------- Garmin setup
    @mcp.custom_route("/setup", methods=["GET"])
    async def setup_form(request: Request) -> Response:
        return _setup_page("", "")

    @mcp.custom_route("/setup", methods=["POST"])
    async def setup_submit(request: Request) -> Response:
        form = await request.form()
        action = str(form.get("action", "login"))

        if action == "mfa":
            flow_id = str(form.get("flow", ""))
            code = str(form.get("code", ""))
            try:
                await anyio.to_thread.run_sync(garmin.finish_mfa, flow_id, code)
            except Exception as e:  # noqa: BLE001
                log.warning("Garmin MFA failed: %s", e)
                return _setup_page(f"MFA fehlgeschlagen: {e}", "")
            return _setup_page("", "Garmin verbunden ✓")

        if provider.guard.blocked():
            return _setup_page("Zu viele Fehlversuche. Bitte warte 15 Minuten.", "")
        if not provider.guard.check(str(form.get("admin_password", "")), settings.admin_password):
            await asyncio.sleep(1)
            return _setup_page("Falsches Server-Passwort.", "")

        if action == "status":
            status = await anyio.to_thread.run_sync(garmin.status)
            return _setup_page("", "", status=status)

        if action == "logout":
            garmin.logout()
            return _setup_page("", "Garmin-Tokens gelöscht.")

        email = str(form.get("email", "")).strip()
        password = str(form.get("garmin_password", ""))
        if not email or not password:
            return _setup_page("Bitte Garmin-E-Mail und -Passwort angeben.", "")
        try:
            result, flow_id = await anyio.to_thread.run_sync(garmin.start_login, email, password)
        except GarminConnectTooManyRequestsError:
            return _setup_page("Garmin meldet zu viele Login-Versuche. Bitte einige Minuten warten.", "")
        except GarminConnectAuthenticationError as e:
            return _setup_page(f"Garmin-Login fehlgeschlagen: {str(e).splitlines()[0]}", "")
        except Exception as e:  # noqa: BLE001
            log.exception("Garmin login failed")
            return _setup_page(f"Garmin-Login fehlgeschlagen: {type(e).__name__}: {e}", "")
        if result == "needs_mfa":
            return page("Garmin MFA", f"""
              <div class='card'><h1>Bestätigungscode</h1>
              <p>Garmin hat dir einen Code geschickt (E-Mail oder Authenticator-App).</p>
              <form method='post' action='/setup'>
                <input type='hidden' name='action' value='mfa'>
                <input type='hidden' name='flow' value='{esc(flow_id)}'>
                <label for='code'>Code</label>
                <input id='code' name='code' inputmode='numeric' autocomplete='one-time-code' autofocus required>
                <button type='submit'>Bestätigen</button>
              </form></div>""")
        return _setup_page("", "Garmin verbunden ✓")

    def _setup_page(error: str, success: str, status: dict | None = None) -> HTMLResponse:
        msg = ""
        if error:
            msg = f"<p class='err'>{esc(error)}</p>"
        elif success:
            msg = f"<p class='ok'>{esc(success)}</p>"
        status_html = ""
        if status is not None:
            rows = "".join(f"<dt>{esc(k)}</dt><dd>{esc(v)}</dd>" for k, v in status.items())
            status_html = f"<div class='card'><h1>Status</h1><dl>{rows}</dl></div>"
        token_state = "vorhanden" if garmin.has_tokens() else "noch nicht eingerichtet"
        return page("Garmin einrichten", f"""
          <div class='card'><h1>Garmin Connect verbinden</h1>
          <p>Garmin-Tokens: <strong>{token_state}</strong>. Dein Garmin-Passwort wird nicht gespeichert,
          nur die Tokens (auf dem Railway-Volume).</p>{msg}
          <form method='post' action='/setup'>
            <input type='hidden' name='action' value='login'>
            <label for='ap'>Server-Passwort (ADMIN_PASSWORD)</label>
            <input id='ap' name='admin_password' type='password' required>
            <label for='em'>Garmin-E-Mail</label>
            <input id='em' name='email' type='email' autocomplete='username' required>
            <label for='gp'>Garmin-Passwort</label>
            <input id='gp' name='garmin_password' type='password' autocomplete='current-password' required>
            <button type='submit'>Mit Garmin verbinden</button>
          </form></div>
          {status_html}
          <div class='card'><h1>Verwaltung</h1>
          <form method='post' action='/setup'>
            <label for='ap2'>Server-Passwort</label>
            <input id='ap2' name='admin_password' type='password' required>
            <button name='action' value='status' type='submit'>Verbindung prüfen</button>
            <button class='secondary' name='action' value='logout' type='submit'>Garmin-Tokens löschen</button>
          </form></div>""")
