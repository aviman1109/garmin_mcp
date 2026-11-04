"""Web UI for interactive Garmin account authentication.

Provides a simple HTML form at /auth that lets anyone with LAN access
authenticate a Garmin account without needing docker exec.

Two-step flow (for accounts with MFA enabled):
  Step 1: POST email + password → if MFA required, return MFA form with session_token
  Step 2: POST session_token + mfa_code → complete login and save tokens
"""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from starlette.requests import Request
from starlette.responses import HTMLResponse

from garmin_multi_mcp.config import GarminAccount
from garmin_multi_mcp.garmin_api import resolve_value

# In-memory MFA session state: {session_token: (client, account)}
# Cleared after use or on server restart.
_mfa_sessions: dict[str, tuple[Garmin, GarminAccount]] = {}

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


def _page(body: str) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(css=_CSS, body=body))


def _login_form(accounts: list[str], account_id: str = "", message: str = "") -> str:
    options = "".join(
        f'<option value="{a}" {"selected" if a == account_id else ""}>{a}</option>'
        for a in accounts
    )
    msg_html = f'<div class="msg err">{message}</div>' if message else ""
    return f"""
{msg_html}
<form method="post">
  <label>Account
    <select name="account_id">{options}</select>
  </label>
  <label>Garmin Email
    <input type="email" name="email" autocomplete="username" required>
  </label>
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
<div class="msg warn">MFA required for <strong>{account_id}</strong>. Check your email or authenticator app.</div>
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
    return f'<div class="msg ok">✅ <strong>{account_id}</strong> authenticated and tokens saved.</div>'


async def _run_login(client: Garmin, **kwargs: Any) -> tuple[str | None, Any]:
    """Run garminconnect login in a thread (it may do blocking I/O)."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, lambda: client.login(**kwargs))


async def auth_endpoint(request: Request) -> HTMLResponse:
    accounts: dict[str, GarminAccount] = request.app.state.garmin_accounts
    account_ids = sorted(accounts)

    if request.method == "GET":
        return _page(_login_form(account_ids))

    form = await request.form()
    session_token = str(form.get("session_token", "")).strip()
    mfa_code = str(form.get("mfa_code", "")).strip()

    # ── Step 2: complete MFA ──────────────────────────────────────────────
    if session_token and mfa_code:
        entry = _mfa_sessions.pop(session_token, None)
        if entry is None:
            return _page(_login_form(account_ids, message="Session expired. Please start over."))

        client, account = entry
        try:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(
                None, lambda: client.client.resume_login(mfa_code)
            )
            token_dir = Path(account.expanded_token_path)
            token_dir.mkdir(parents=True, exist_ok=True)
            client.client.dump(str(token_dir))
            Path(account.expanded_token_base64_path).write_text(client.client.dumps())
        except Exception as err:
            return _page(
                _login_form(account_ids, account.account_id, message=f"MFA failed: {err}")
            )
        return _page(_success(account.account_id))

    # ── Step 1: email + password ──────────────────────────────────────────
    account_id = str(form.get("account_id", "")).strip()
    email = str(form.get("email", "")).strip()
    password = str(form.get("password", "")).strip()

    account = accounts.get(account_id)
    if not account:
        return _page(_login_form(account_ids, message=f"Unknown account: {account_id}"))
    if not email or not password:
        return _page(_login_form(account_ids, account_id, message="Email and password are required."))

    client = Garmin(email=email, password=password, is_cn=account.is_cn, return_on_mfa=True)
    try:
        result = await _run_login(client)
        mfa_status = result[0] if isinstance(result, tuple) else result
    except GarminConnectTooManyRequestsError:
        return _page(
            _login_form(
                account_ids,
                account_id,
                message="429 Too Many Requests — this IP is rate-limited by Garmin. "
                        "Try again in a few minutes or use a different network.",
            )
        )
    except GarminConnectAuthenticationError as err:
        return _page(_login_form(account_ids, account_id, message=f"Auth failed: {err}"))
    except (GarminConnectConnectionError, Exception) as err:
        return _page(_login_form(account_ids, account_id, message=f"Error: {err}"))

    # MFA required — park the client and show MFA form
    if mfa_status:
        token = secrets.token_urlsafe(24)
        _mfa_sessions[token] = (client, account)
        return _page(_mfa_form(token, account_id))

    # No MFA — save tokens directly
    token_dir = Path(account.expanded_token_path)
    token_dir.mkdir(parents=True, exist_ok=True)
    client.client.dump(str(token_dir))
    Path(account.expanded_token_base64_path).write_text(client.client.dumps())
    return _page(_success(account_id))
