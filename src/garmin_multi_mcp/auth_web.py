"""Web UI for interactive Garmin account authentication.

Cloudflare Access authenticates the owner of each configured Garmin profile.

Two-step flow (for accounts with MFA enabled):
  Step 1: POST email + password → if MFA required, return MFA form with session_token
  Step 2: POST session_token + mfa_code → complete login and save tokens
"""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass
from html import escape
from tempfile import NamedTemporaryFile

import jwt
from pathlib import Path
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectTooManyRequestsError,
)
from starlette.requests import Request
from starlette.responses import HTMLResponse

from garmin_multi_mcp.config import GarminAccount
from garmin_multi_mcp.garmin_api import resolve_value

class AccessIdentity:
    def __init__(self, issuer: str, audience: str):
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.keys = (
            jwt.PyJWKClient(f"{self.issuer}/cdn-cgi/access/certs", timeout=5)
            if self.issuer.startswith("https://") and audience else None
        )

    def email(self, assertion: str) -> str:
        if self.keys is None:
            raise RuntimeError("Access identity verification is not configured")
        key = self.keys.get_signing_key_from_jwt(assertion)
        claims = jwt.decode(
            assertion, key.key, algorithms=["RS256"], issuer=self.issuer,
            audience=self.audience, options={"require": ["exp", "iss", "aud", "email"]},
        )
        email = claims["email"]
        if not isinstance(email, str) or not email.strip():
            raise jwt.InvalidTokenError("Invalid identity")
        return email.strip().casefold()


@dataclass
class PendingMFA:
    client: Garmin
    client_state: Any
    account_id: str
    owner: str
    expires: float


_mfa_sessions: dict[str, PendingMFA] = {}

_CSS = """
body { font-family: system-ui, sans-serif; max-width: 480px; margin: 60px auto; padding: 0 20px; color: #222; }
h1 { font-size: 1.3rem; margin-bottom: 4px; }
p.sub { color: #666; font-size: 0.9rem; margin-top: 0; }
label { display: block; margin-top: 16px; font-size: 0.9rem; font-weight: 600; }
input, select { width: 100%; padding: 8px 10px; margin-top: 4px; border: 1px solid #ccc;
  border-radius: 6px; font-size: 1rem; box-sizing: border-box; }
button { margin-top: 24px; width: 100%; padding: 10px; background: #2563eb; color: #fff;
  border: none; border-radius: 6px; font-size: 1rem; cursor: pointer; transition: background 0.2s; }
button:hover:not(:disabled) { background: #1d4ed8; }
button:disabled { background: #93c5fd; cursor: not-allowed; }
.msg { margin-top: 20px; padding: 12px 14px; border-radius: 6px; font-size: 0.95rem; }
.ok  { background: #dcfce7; color: #166534; }
.err { background: #fee2e2; color: #991b1b; }
.warn { background: #fef9c3; color: #854d0e; font-size: 0.85rem; margin-top: 8px; }
.spinner { display: inline-block; width: 16px; height: 16px; border: 2px solid #fff;
  border-top-color: transparent; border-radius: 50%; animation: spin 0.7s linear infinite;
  vertical-align: middle; margin-right: 8px; }
@keyframes spin { to { transform: rotate(360deg); } }
"""

_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Garmin Auth</title>
<style>{css}</style></head>
<body>
<h1>Garmin Account Auth</h1>
<p class="sub">Authenticate a Garmin account and save tokens to the server.</p>
{body}
</body></html>"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(css=_CSS, body=body), status_code=status,
                        headers={"Cache-Control": "no-store"})


def _login_form(account_id: str, message: str = "") -> str:
    msg_html = f'<div class="msg err">{escape(message)}</div>' if message else ""
    return f"""
{msg_html}
<form method="post">
  <p>Garmin profile: <strong>{escape(account_id)}</strong></p>
  <label>Password
    <input type="password" name="password" autocomplete="current-password" required>
  </label>
  <button type="submit" id="btn">Authenticate</button>
</form>
<p class="warn">⚠️ Only use on a trusted network. Credentials are sent to this server.</p>
<script>
document.querySelector('form').addEventListener('submit', function() {{
  var btn = document.getElementById('btn');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>Authenticating\u2026 (may take 10\u201330s)';
}});
</script>
"""


def _mfa_form(session_token: str, account_id: str) -> str:
    return f"""
<div class="msg warn">MFA required for <strong>{escape(account_id)}</strong>. Check your email or authenticator app.</div>
<form method="post">
  <input type="hidden" name="session_token" value="{session_token}">
  <label>MFA Code
    <input type="text" name="mfa_code" inputmode="numeric" pattern="[0-9]{{6}}"
      autocomplete="one-time-code" placeholder="6-digit code" required autofocus>
  </label>
  <button type="submit" id="btn">Verify</button>
</form>
<script>
document.querySelector('form').addEventListener('submit', function() {{
  var btn = document.getElementById('btn');
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>Verifying\u2026';
}});
</script>
"""


def _success(account_id: str) -> str:
    return f'<div class="msg ok">✅ <strong>{escape(account_id)}</strong> authenticated and tokens saved.</div>'


def _save_tokens(client: Garmin, account: GarminAccount) -> None:
    token_dir = Path(account.expanded_token_path)
    token_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    client.client.dump(str(token_dir))
    target = Path(account.expanded_token_base64_path)
    with NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(client.client.dumps())
            tmp.flush()
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)


async def auth_endpoint(request: Request) -> HTMLResponse:
    assertion = request.headers.get("Cf-Access-Jwt-Assertion")
    if not assertion:
        return _page("Sign in through Cloudflare Access to continue.", 401)
    try:
        owner = await asyncio.to_thread(request.app.state.access_identity.email, assertion)
    except (jwt.PyJWKClientConnectionError, RuntimeError):
        return _page("Identity verification temporarily unavailable.", 503)
    except jwt.PyJWTError:
        return _page("Access session is invalid. Sign in again.", 401)

    matches = [a for a in request.app.state.garmin_accounts.values() if owner in a.reauth_emails]
    if len(matches) != 1:
        return _page("No unique Garmin profile configured for this identity.", 403)
    account = matches[0]
    now = time.monotonic()
    for token in [key for key, entry in _mfa_sessions.items() if entry.expires <= now]:
        del _mfa_sessions[token]

    if request.method == "GET":
        return _page(_login_form(account.account_id))

    form = await request.form()
    if form.get("account_id", account.account_id) != account.account_id:
        return _page("This identity cannot update the selected profile.", 403)
    email = resolve_value(account.email, account.email_file, account.email_env)
    if not email:
        return _page("Garmin email is not configured for this profile.", 503)
    if str(form.get("email", email)).strip().casefold() != email.strip().casefold():
        return _page("The Garmin email does not match this profile.", 403)
    pending_token = str(form.get("session_token", ""))
    try:
        if pending_token:
            entry = _mfa_sessions.get(pending_token)
            if not entry or entry.owner != owner or entry.account_id != account.account_id:
                return _page(_login_form(account.account_id, "MFA session unavailable. Start again."), 403)
            code = str(form.get("mfa_code", "")).strip()
            if not code:
                return _page(_mfa_form(pending_token, account.account_id), 400)
            del _mfa_sessions[pending_token]
            client = entry.client
            await asyncio.to_thread(client.resume_login, entry.client_state, code)
        else:
            password = str(form.get("password", ""))
            if not password:
                return _page(_login_form(account.account_id, "Password required."), 400)
            client = Garmin(email=email, password=password, is_cn=account.is_cn, return_on_mfa=True)
            status, state = await asyncio.to_thread(client.login)
            if status == "needs_mfa":
                token = secrets.token_urlsafe(24)
                _mfa_sessions[token] = PendingMFA(client, state, account.account_id, owner, time.monotonic() + 600)
                return _page(_mfa_form(token, account.account_id))
            if status is not None:
                return _page(_login_form(account.account_id, "Unexpected Garmin login status."), 502)
        _save_tokens(client, account)
        return _page(_success(account.account_id))
    except GarminConnectTooManyRequestsError:
        return _page(_login_form(account.account_id, "Garmin rate limit reached. Try again later."), 429)
    except GarminConnectAuthenticationError:
        return _page(_login_form(account.account_id, "Garmin authentication failed."), 401)
    except Exception:
        return _page(_login_form(account.account_id, "Login could not be completed. Try again later."), 502)
