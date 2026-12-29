import socket

import pytest

from open_webui_prometheus_exporter.client import ApiError, OpenWebUIClient


def test_sends_api_key_and_parses_json(seeded, client):
    assert client.get("/api/v1/analytics/summary")["total_chats"] == 3


def test_query_parameters(seeded, client):
    page = client.get("/api/v1/analytics/users", {"limit": 1, "metric": "tokens"})
    assert len(page["users"]) == 1
    assert page["total"] == 3


@pytest.mark.parametrize(
    ("status", "hint"),
    [(401, "not an admin"), (403, "must belong to an admin"), (404, "not found"), (500, "HTTP 500")],
)
def test_http_errors_explained(fake, client, status, hint):
    fake.status = status
    with pytest.raises(ApiError, match=hint) as err:
        client.get("/api/v1/analytics/summary")
    assert err.value.status == status


def test_wrong_key(fake):
    with pytest.raises(ApiError, match="401"):
        OpenWebUIClient(fake.url, "wrong").get("/api/v1/analytics/summary")


def test_unreachable():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with pytest.raises(ApiError, match="cannot reach"):
        OpenWebUIClient(f"http://127.0.0.1:{port}", "k", timeout=2).get("/api/version")


def test_not_json(fake, client):
    fake.overrides["/api/v1/analytics/summary"] = b"<html>login</html>"
    with pytest.raises(ApiError, match="not JSON"):
        client.get("/api/v1/analytics/summary")


def test_trailing_slash_in_url(seeded):
    assert OpenWebUIClient(seeded.url + "/", "sk-test-0123456789").get("/api/version")["version"] == "0.14.3"


def test_tls_options():
    verify = OpenWebUIClient("https://openwebui.example", "k")
    assert verify._ssl is not None and verify._ssl.check_hostname
    insecure = OpenWebUIClient("https://openwebui.example", "k", verify_tls=False)
    assert insecure._ssl is not None and not insecure._ssl.check_hostname
    assert OpenWebUIClient("http://openwebui.example", "k")._ssl is None
    with pytest.raises(OSError):
        OpenWebUIClient("https://openwebui.example", "k", ca_file="/nonexistent/ca.pem")
