"""Tests for with_auth_retry — re-login on 401 then retry once."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import requests
from garminconnect import GarminConnectAuthenticationError

from garmin_multi_mcp.garmin_api import _is_auth_failure, with_auth_retry


def _http_err(status: int, msg: str) -> requests.exceptions.HTTPError:
    resp = requests.Response()
    resp.status_code = status
    return requests.exceptions.HTTPError(msg, response=resp)


def _http_401() -> requests.exceptions.HTTPError:
    return _http_err(401, "401 unauthorized")


def _http_500() -> requests.exceptions.HTTPError:
    return _http_err(500, "500 boom")


def test_is_auth_failure_classifier():
    assert _is_auth_failure(_http_401())
    assert _is_auth_failure(GarminConnectAuthenticationError("bad creds"))
    assert not _is_auth_failure(_http_500())
    assert not _is_auth_failure(ValueError("random"))


def test_with_auth_retry_passthrough_on_success():
    manager = MagicMock()
    manager.get_client.return_value = "client-v1"
    fn = MagicMock(return_value="ok")

    assert with_auth_retry(manager, "acc", fn) == "ok"
    fn.assert_called_once_with("client-v1")
    manager.get_client.assert_called_once_with("acc")


def test_with_auth_retry_retries_once_on_401():
    manager = MagicMock()
    manager.get_client.side_effect = ["client-v1", "client-v2"]

    calls = {"n": 0}

    def fn(client):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _http_401()
        return f"ok-from-{client}"

    assert with_auth_retry(manager, "acc", fn) == "ok-from-client-v2"
    assert calls["n"] == 2
    # second get_client must force refresh
    assert manager.get_client.call_args_list[1].kwargs == {"refresh": True}


def test_with_auth_retry_propagates_non_auth_errors():
    manager = MagicMock()
    manager.get_client.return_value = "client-v1"

    def fn(_):
        raise _http_500()

    with pytest.raises(requests.exceptions.HTTPError):
        with_auth_retry(manager, "acc", fn)
    # should NOT attempt a refresh on non-auth errors
    manager.get_client.assert_called_once_with("acc")


def test_with_auth_retry_fails_on_second_attempt():
    manager = MagicMock()
    manager.get_client.side_effect = ["c1", "c2"]

    def fn(_):
        raise _http_401()

    with pytest.raises(requests.exceptions.HTTPError):
        with_auth_retry(manager, "acc", fn)
    assert manager.get_client.call_count == 2
