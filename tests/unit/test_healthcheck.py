import pytest

from open_webui_prometheus_exporter import healthcheck


@pytest.mark.parametrize(
    ("argv", "url"),
    [
        ([], "http://127.0.0.1:10069/metrics"),
        (["--port", "9200"], "http://127.0.0.1:9200/metrics"),
        (["--listen-address", "10.0.0.5"], "http://10.0.0.5:10069/metrics"),
        (["--listen-address", "::1"], "http://[::1]:10069/metrics"),
        (["--listen-address", "::"], "http://127.0.0.1:10069/metrics"),
    ],
)
def test_target(argv, url):
    assert healthcheck.target(argv) == url


@pytest.mark.parametrize(
    "cmdline",
    [
        b"/opt/venv/bin/open-webui-prometheus-exporter\0--port\x009200\0",
        b"python3\0-m\0open_webui_prometheus_exporter\0--port\x009200\0",
    ],
)
def test_exporter_argv(cmdline):
    assert healthcheck.exporter_argv(cmdline) == ["--port", "9200"]


def test_exporter_argv_other_process():
    assert healthcheck.exporter_argv(b"/bin/sh\0-c\0sleep\0") == []


def test_main_unhealthy_without_process(tmp_path):
    assert healthcheck.main(pid=999999999) == 1
