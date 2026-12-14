import pytest
import requests

from app.routers import server_status


class _Response:
    def __init__(self, code):
        self.status_code = code

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.fixture(autouse=True)
def _clean_cache():
    server_status._cache.update(at=0.0, value=None)
    yield
    server_status._cache.update(at=0.0, value=None)


@pytest.mark.parametrize("code,online", [(200, True), (403, True), (503, False)])
def test_status_follows_http_answer(monkeypatch, code, online):
    monkeypatch.setattr(server_status.requests, "get", lambda *a, **k: _Response(code))
    assert server_status.ibge_status()["online"] is online


def test_timeout_is_offline_and_result_is_cached(monkeypatch):
    calls = []

    def fail(*args, **kwargs):
        calls.append(kwargs["timeout"])
        raise requests.ConnectTimeout()

    monkeypatch.setattr(server_status.requests, "get", fail)
    assert server_status.ibge_status()["online"] is False
    assert server_status.ibge_status()["online"] is False
    assert calls == [server_status.TIMEOUT]


def test_endpoint_requires_login():
    from fastapi.testclient import TestClient
    from app.main import app

    assert TestClient(app).get("/server-status/ibge").status_code in (401, 403)
