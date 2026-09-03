import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_root(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.json() == {"app": "grabitAI", "status": "running"}


def test_health(client: TestClient) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] in {"ok", "degraded"}
    assert set(body["components"]) == {"database", "redis"}


def test_static_files_and_console(client: TestClient) -> None:
    resp_index = client.get("/static/index.html")
    assert resp_index.status_code == 200
    assert "AgentCommerce" in resp_index.text
    assert "AP2 Mandate" in resp_index.text
    assert "Ed25519" in resp_index.text
    assert "Schema Inspector" in resp_index.text

    resp_audit = client.get("/static/audit.html")
    assert resp_audit.status_code == 200
    assert "AgentCommerce" in resp_audit.text

    resp_console = client.get("/console")
    assert resp_console.status_code == 200
    assert "AgentCommerce" in resp_console.text

    resp_demo = client.get("/demo")
    assert resp_demo.status_code == 200
    assert "AgentCommerce" in resp_demo.text

