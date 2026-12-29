from __future__ import annotations

import pytest
from fakeowui import API_KEY, FakeOpenWebUI, seed

from open_webui_prometheus_exporter.client import OpenWebUIClient
from open_webui_prometheus_exporter.source import OpenWebUISource


@pytest.fixture
def fake():
    server = FakeOpenWebUI().start()
    yield server
    server.stop()


@pytest.fixture
def seeded(fake):
    return seed(fake)


@pytest.fixture
def client(fake):
    return OpenWebUIClient(fake.url, API_KEY, timeout=5)


@pytest.fixture
def source(client):
    return OpenWebUISource(client, interval=60)
