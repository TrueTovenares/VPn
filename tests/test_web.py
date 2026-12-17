"""HTTP-тесты панели через Flask test client."""

from __future__ import annotations

from awgweb.services import logs, peers, system
from awgweb.web.app import csrf_token


def test_healthz_without_auth(client) -> None:
    anon = client.application.test_client()
    response = anon.get("/healthz")
    assert response.status_code == 200
    assert response.get_data(as_text=True) == "ok\n"


def test_index_requires_auth(client) -> None:
    anon = client.application.test_client()
    assert anon.get("/").status_code == 401
    response = anon.get("/", headers={"Authorization": "Basic d3Jvbmc6d3Jvbmc="})
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"].startswith("Basic")


def test_favicon_public(client) -> None:
    anon = client.application.test_client()
    assert anon.get("/favicon.ico").status_code == 204


def test_security_headers(client) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]


def test_rate_limit(client, cfg) -> None:
    anon = client.application.test_client()
    wrong = {"Authorization": "Basic d3Jvbmc6d3Jvbmc="}
    for _ in range(cfg.fail_max):
        assert anon.get("/", headers=wrong).status_code == 401
    assert anon.get("/", headers=wrong).status_code == 429


def test_index_content(client, peer_samples, monkeypatch) -> None:
    monkeypatch.setattr(logs, "failed_units", lambda: [])
    response = client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Журнал и проблемы" in html
    assert 'href="/peer/peer_abc"' in html
    assert "traffic-periods" in html
    assert "traffic-chart" in html
    assert "История скорости" in html


def test_api_endpoints(client, peer_samples, monkeypatch) -> None:
    monkeypatch.setattr(logs, "failed_units", lambda: [])
    status = client.get("/api/status")
    assert status.status_code == 200
    data = status.get_json()
    assert "awg0" in data and data["awg0"]["state"] == "active"

    ru = client.get("/api/ru")
    assert ru.status_code == 200
    assert "count" in ru.get_json()

    log_data = client.get("/api/logs")
    assert log_data.status_code == 200
    assert log_data.get_json()["badge_cls"] == "ok"

    traffic = client.get("/api/traffic?period=all")
    assert traffic.status_code == 200
    traffic_data = traffic.get_json()
    assert traffic_data["period"] == "all"
    assert traffic_data["peers"][0]["name"] == "peer_abc"

    api_peers = client.get("/api/peers")
    assert api_peers.status_code == 200
    assert "PUB1" in api_peers.get_json()


def test_peer_page(client, peer_samples) -> None:
    response = client.get("/peer/peer_abc?period=all")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    for marker in (
        "История скорости",
        "polyline",
        "За период",
        "peer_abc.conf",
        "8.6 MiB",
        "Удалить пира",
        "PUB1",
        "всё время",
        "btn-active",
        "Размер базы",
        "Первая выборка",
    ):
        assert marker in page, f"missing in peer page: {marker}"
    assert client.get("/peer/missing").status_code == 404
    assert client.get("/peer/bad!name").status_code == 400


def test_csrf_protection(client, monkeypatch) -> None:
    monkeypatch.setattr(peers, "create_peer", lambda: (True, "", 200))
    assert client.post("/create").status_code == 400
    response = client.post("/create", data={"csrf": csrf_token()})
    assert response.status_code == 302


def test_create_error_redirect(client, monkeypatch) -> None:
    monkeypatch.setattr(peers, "create_peer", lambda: (False, "нет IP", 400))
    response = client.post("/create", data={"csrf": csrf_token()})
    assert response.status_code == 400
    assert "нет IP" in response.get_data(as_text=True)


def test_rename_validation(client, monkeypatch) -> None:
    response = client.post(
        "/rename/peer_abc", data={"csrf": csrf_token(), "name": "bad name!"}
    )
    assert response.status_code == 302
    assert "ok=0" in response.headers["Location"]
    monkeypatch.setattr(
        peers, "rename_peer", lambda old, new: (True, f"{old}->{new}")
    )
    response = client.post(
        "/rename/peer_abc", data={"csrf": csrf_token(), "name": "valid"}
    )
    assert response.status_code == 302
    assert "ok=1" in response.headers["Location"]


def test_upstream_page(client) -> None:
    response = client.get("/upstream")
    assert response.status_code == 200
    assert "awg1.conf" in response.get_data(as_text=True)
    response = client.post(
        "/upstream", data={"csrf": csrf_token(), "config": "bad"}
    )
    assert response.status_code == 200
    assert "Не сохранено" in response.get_data(as_text=True)


def test_restart_unknown_iface(client) -> None:
    response = client.post(
        "/restart/awg9", data={"csrf": csrf_token()}
    )
    assert response.status_code == 404


def test_restart_interface(client, monkeypatch) -> None:
    monkeypatch.setattr(
        system, "restart_interface", lambda iface: (True, f"{iface} ok")
    )
    response = client.post(
        "/restart/awg0", data={"csrf": csrf_token()}
    )
    assert response.status_code == 302
    assert "ok=1" in response.headers["Location"]
