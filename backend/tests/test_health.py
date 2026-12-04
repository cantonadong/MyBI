from fastapi.testclient import TestClient
import os
from ipaddress import ip_network
from pathlib import Path

from app import main
from app.main import app


def test_health_reports_ready():
    response = TestClient(app).get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "pid": os.getpid(), "project_root": str(Path(__file__).resolve().parents[2])}


def test_company_network_access(monkeypatch):
    monkeypatch.setattr(main, 'company_network', ip_network('192.168.10.0/24'))
    inside = TestClient(app, client=('192.168.10.42', 50000))
    outside = TestClient(app, client=('192.168.11.42', 50000))
    local = TestClient(app, client=('127.0.0.1', 50000))

    assert inside.get('/api/health').status_code == 200
    assert local.get('/api/health').status_code == 200
    assert local.get('/').status_code == 403
    response = outside.get('/', headers={'X-Forwarded-For': '192.168.10.42'})
    assert response.status_code == 403
    assert 'www-authenticate' not in response.headers

