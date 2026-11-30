"""Bearer-token gate on the MCP mount (no Garmin credentials needed)."""

from __future__ import annotations

from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from garmin_multi_mcp.server import _wrap_bearer_auth

TOKEN = "t" * 64


def _client() -> TestClient:
    async def ok(_request):
        return PlainTextResponse("ok")

    inner = Starlette(routes=[Route("/mcp", ok, methods=["GET", "POST"])])
    app = Starlette(routes=[Mount("", app=_wrap_bearer_auth(inner, TOKEN))])
    return TestClient(app)


def test_missing_token_rejected():
    r = _client().post("/mcp")
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


def test_wrong_token_rejected():
    assert _client().post("/mcp", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_wrong_scheme_rejected():
    assert _client().post("/mcp", headers={"Authorization": f"Basic {TOKEN}"}).status_code == 401


def test_correct_token_passes():
    r = _client().post("/mcp", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.text == "ok"


def test_other_paths_also_gated():
    assert _client().get("/anything").status_code == 401
