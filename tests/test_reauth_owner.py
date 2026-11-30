from types import SimpleNamespace
from unittest.mock import patch
import re
from time import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from garmin_multi_mcp import auth_web
from garmin_multi_mcp.config import GarminAccount


@pytest.fixture
def page(tmp_path):
    issuer = "https://team.example.org"
    audience = "test-app"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    app = Starlette(routes=[Route("/auth", auth_web.auth_endpoint, methods=["GET", "POST"])])
    verifier = auth_web.AccessIdentity(issuer, audience)
    app.state.access_identity = verifier
    app.state.garmin_accounts = {
        name: GarminAccount(
            name, name, str(tmp_path / name), str(tmp_path / (name + ".b64")),
            email=name + "@fitness.example", reauth_emails=(name + "@access.example",),
        ) for name in ("first", "second")
    }

    def headers(owner, aud=audience):
        claims = {"iss": issuer, "aud": aud, "exp": int(time()) + 60, "email": owner + "@access.example"}
        return {"Cf-Access-Jwt-Assertion": jwt.encode(claims, key, algorithm="RS256")}

    with patch.object(verifier.keys, "get_signing_key_from_jwt", return_value=SimpleNamespace(key=key.public_key())):
        yield TestClient(app), headers


def test_profile_is_selected_by_the_signed_identity(page):
    client, headers = page
    assert client.get("/auth").status_code == 401
    assert client.get("/auth", headers=headers("first", "other-app")).status_code == 401
    assert client.get("/auth", headers=headers("third")).status_code == 403
    response = client.get("/auth", headers=headers("first"))
    assert response.status_code == 200 and "<strong>first</strong>" in response.text
    assert "second" not in response.text
    with patch.object(auth_web, "Garmin") as sdk:
        assert client.post("/auth", headers=headers("first"), data={"account_id": "second"}).status_code == 403
        assert client.post("/auth", headers=headers("first"), data={"email": "second@fitness.example"}).status_code == 403
        sdk.assert_not_called()


def test_mfa_uses_original_state_and_profile(page,tmp_path):
    client, headers = page
    state = {"state": "mock-sdk-session"}
    with patch.object(auth_web, "Garmin") as sdk:
        session = sdk.return_value
        session.login.return_value = ("needs_mfa", state)
        session.client.dumps.return_value = "mock-tokens"
        first = client.post("/auth", headers=headers("first"), data={"password":"mock"})
        token = re.search('name="session_token" value="([^"]+)"', first.text).group(1)
        form = {"session_token": token, "mfa_code": "123456"}
        assert client.post("/auth",headers=headers("second"),data=form).status_code == 403
        assert client.post("/auth",headers=headers("first"),data=form).status_code == 200
        session.resume_login.assert_called_once_with(state, "123456")
        sdk.assert_called_once_with(email="first@fitness.example", password="mock", is_cn=False, return_on_mfa=True)
        assert (tmp_path/"first.b64").read_text() == "mock-tokens"
        assert not (tmp_path/"second.b64").exists()
        assert client.post("/auth",headers=headers("first"),data=form).status_code == 403
