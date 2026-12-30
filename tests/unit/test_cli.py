import pytest

from open_webui_prometheus_exporter.__main__ import DEFAULT_PORT, parse_args, read_api_key


def test_defaults(monkeypatch):
    monkeypatch.delenv("OPENWEBUI_URL", raising=False)
    monkeypatch.delenv("OPENWEBUI_USER_LABEL", raising=False)
    a = parse_args([])
    assert (a.url, a.port, a.interval, a.max_age, a.user_label) == (
        "http://localhost:8080",
        DEFAULT_PORT,
        60,
        180,
        "name",
    )


def test_environment(monkeypatch):
    monkeypatch.setenv("OPENWEBUI_URL", "https://chat.example")
    monkeypatch.setenv("OPENWEBUI_USER_LABEL", "none")
    a = parse_args([])
    assert (a.url, a.user_label) == ("https://chat.example", "none")


@pytest.mark.parametrize(
    "argv",
    [
        ["--interval", "1"],
        ["--port", "0"],
        ["--port", "70000"],
        ["--max-age", "0"],
        ["--timeout", "-1"],
        ["--interval", "nan"],  # NaN passes the >= 5 comparison; the poller would busy-loop
        ["--interval", "inf", "--message-lookback", "inf"],
        ["--max-age", "nan"],
        ["--timeout", "nan"],
        ["--timeout", "inf"],
        ["--message-lookback", "nan"],
        ["--message-lookback", "inf"],
        ["--url", "chat.example"],
        ["--user-label", "email"],
        ["--api-key", "sk-x"],  # keys never on the command line
    ],
)
def test_invalid(argv):
    with pytest.raises(SystemExit):
        parse_args(argv)


def test_api_key_from_env(monkeypatch):
    monkeypatch.setenv("OPENWEBUI_API_KEY", " sk-env \n")
    assert read_api_key(parse_args([])) == "sk-env"


def test_api_key_file_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENWEBUI_API_KEY", "sk-env")
    f = tmp_path / "key"
    f.write_text("sk-file\n")
    assert read_api_key(parse_args(["--api-key-file", str(f)])) == "sk-file"


def test_missing_api_key(monkeypatch):
    monkeypatch.delenv("OPENWEBUI_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="no API key"):
        read_api_key(parse_args([]))


def test_unreadable_api_key_file(tmp_path):
    with pytest.raises(SystemExit, match="cannot read"):
        read_api_key(parse_args(["--api-key-file", str(tmp_path / "missing")]))
