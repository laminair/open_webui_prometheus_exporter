"""Start the exporter as a process against the fake Open WebUI and scrape it."""

from __future__ import annotations

import os

import pytest
from exporterproc import Exporter, free_port
from fakeowui import API_KEY
from helpers import ROOT


@pytest.fixture
def exporter():
    """exporter(fake, *args, key=API_KEY, port=None) -> running Exporter (stopped after the test)."""
    started: list[Exporter] = []

    def start(fake, *args: str, key: str | None = API_KEY, port: int | None = None) -> Exporter:
        port = port or free_port()
        env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUNBUFFERED="1")
        env.pop("OPENWEBUI_API_KEY", None)
        if key is not None:
            env["OPENWEBUI_API_KEY"] = key
        argv = ["--url", fake.url, "--listen-address", "127.0.0.1", "--port", str(port), "--interval", "5", *args]
        exp = Exporter(argv, env, port)
        started.append(exp)
        return exp

    yield start
    for exp in started:
        exp.stop()
