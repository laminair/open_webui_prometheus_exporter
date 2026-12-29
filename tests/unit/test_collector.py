"""Exported metrics, per user-label mode, and Prometheus conventions."""

import os
import re
import shutil
import subprocess
import time

import pytest
from helpers import TESTS, names, render, samples, value

from open_webui_prometheus_exporter.collector import OpenWebUICollector, user_labels
from open_webui_prometheus_exporter.source import OpenWebUISource


@pytest.fixture
def polled(seeded, client):
    def make(user_label="name"):
        source = OpenWebUISource(client, per_user=user_label != "none")
        source.poll_once()
        return source, OpenWebUICollector(source, max_age=60, user_label=user_label)

    return make


def test_model_metrics(polled):
    _, collector = polled()
    text = render(collector)
    assert value(text, "openwebui_up") == 1
    assert value(text, "openwebui_info", version="0.14.3") == 1
    assert value(text, "openwebui_model_stored_tokens", model="claude-sonnet", type="output") == 2000
    assert value(text, "openwebui_model_stored_responses", model="claude-sonnet") == 2
    assert value(text, "openwebui_model_tokens_total", model="claude-sonnet", type="output") == 0
    assert value(text, "openwebui_model_responses_total", model="claude-sonnet") == 0
    assert value(text, "openwebui_model_users", model="llama3.2:3b") == 1
    assert value(text, "openwebui_model_chats", model="llama3.2:3b") == 1
    assert value(text, "openwebui_model_info", model="llama3.2:3b", name="Llama 3.2 3B") == 1
    assert value(text, "openwebui_users_active", window="30d") == 3
    assert value(text, "openwebui_chats") == 3
    assert value(text, "openwebui_stored_responses") == 5


def test_counters_after_new_usage(seeded, polled):
    source, collector = polled()
    seeded.add_reply("c9", "u-bob", "gpt-4o-mini", 7, 11)
    source.poll_once()
    text = render(collector)
    assert value(text, "openwebui_model_tokens_total", model="gpt-4o-mini", type="input") == 7
    assert value(text, "openwebui_user_tokens_total", user="Bob", type="output") == 11
    assert value(text, "openwebui_user_responses_total", user="Bob") == 1


def test_counters_stay_when_all_chats_are_deleted(seeded, polled):
    source, collector = polled()
    seeded.add_reply("c9", "u-bob", "gpt-4o-mini", 3, 4)
    source.poll_once()
    seeded.delete_chat("c9")
    seeded.delete_chat("c2")  # no replies of Bob or of gpt-4o-mini left
    source.poll_once()
    text = render(collector)
    assert value(text, "openwebui_model_tokens_total", model="gpt-4o-mini", type="output") == 4
    assert value(text, "openwebui_user_tokens_total", user="Bob", type="output") == 4
    assert value(text, "openwebui_model_stored_tokens", model="gpt-4o-mini", type="output") is None
    assert value(text, "openwebui_user_stored_tokens", user="Bob", type="output") is None


def test_user_label_name(polled):
    text = render(polled("name")[1])
    assert value(text, "openwebui_user_stored_tokens", user="Carol", type="input") == 1000


def test_user_label_id(polled):
    text = render(polled("id")[1])
    assert value(text, "openwebui_user_stored_tokens", user="u-carol", type="input") == 1000
    assert not any("Carol" in line for line in text.splitlines() if line.startswith("openwebui_user"))


def test_user_label_none(polled, seeded):
    _, collector = polled("none")
    text = render(collector)
    assert not any(n.startswith("openwebui_user_") for n in names(text))
    assert value(text, "openwebui_users_active", window="30d") == 3  # aggregates stay
    assert not [q for p, q in seeded.requests if p == "/api/v1/analytics/users" and "start_date" not in q]


def test_emails_never_exported(polled):
    for mode in ("name", "id", "none"):
        assert "@" not in render(polled(mode)[1])


def test_same_display_name_gets_id_suffix(fake, client):
    fake.add_user("aaaaaaaa-1111", "Sam")
    fake.add_user("bbbbbbbb-2222", "Sam")
    fake.add_reply("c1", "aaaaaaaa-1111", "m", 1, 1)
    fake.add_reply("c2", "bbbbbbbb-2222", "m", 2, 2)
    fake.add_reply("c3", None, "m", 0, 0)  # anonymous
    fake.add_user("u-noname", None)
    fake.add_reply("c4", "u-noname", "m", 3, 3)
    source = OpenWebUISource(client)
    source.poll_once()
    labels = user_labels(source.snapshot(), "name")
    assert sorted(labels.values()) == ["Sam (aaaaaaaa)", "Sam (bbbbbbbb)", "anonymous", "u-noname"]
    samples(render(OpenWebUICollector(source, 60)))  # no duplicate series


def test_invalid_user_label(source):
    with pytest.raises(ValueError):
        OpenWebUICollector(source, 60, user_label="email")


def test_before_first_poll(source):
    text = render(OpenWebUICollector(source, 60))
    assert value(text, "openwebui_up") == 0
    assert "openwebui_model" not in text


def test_stale_reading(polled):
    source, collector = polled()
    source.snapshot().taken_at = time.time() - 120
    text = render(collector)
    assert value(text, "openwebui_up") == 0
    assert value(text, "openwebui_last_poll_success_timestamp_seconds") is not None
    assert "openwebui_model_" not in text  # no stale values


def test_poll_errors_counted(seeded, polled):
    source, collector = polled()
    seeded.status = 503
    source.poll_once()
    assert value(render(collector), "openwebui_poll_errors_total") == 1


# --- conventions ------------------------------------------------------------------------


def test_naming_conventions(polled):
    text = render(polled()[1])
    kinds = dict(re.findall(r"^# TYPE (\S+) (\S+)$", text, re.M))
    for name, kind in kinds.items():
        assert re.fullmatch(r"openwebui_[a-z_]+", name), name
        if kind != "counter":
            assert not name.endswith("_total"), f"{kind} {name} must not end in _total"
    for sample in names(text):
        family = next(n for n in kinds if sample == n or sample.startswith(n.removesuffix("_total") + "_"))
        if kinds[family] == "counter":
            assert sample.endswith(("_total", "_created")), sample


def test_counters_never_negative(polled):
    for (name, _), v in samples(render(polled()[1])).items():
        assert v >= 0, name


@pytest.mark.skipif(shutil.which("promtool") is None, reason="promtool not installed")
def test_promtool(polled):
    text = render(polled()[1])
    r = subprocess.run(["promtool", "check", "metrics"], input=text, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_golden(polled):
    """Names, labels, help texts of a full output (values of time-dependent metrics masked)."""
    text = render(polled()[1])
    text = re.sub(
        r"^(openwebui_(last_poll_success_timestamp_seconds|poll_duration_seconds)) .*$", r"\1 X", text, flags=re.M
    )
    text = re.sub(r'(openwebui_exporter_info\{version=")[^"]*', r"\1X", text)
    path = TESTS / "golden" / "seeded.prom"
    if os.environ.get("UPDATE_GOLDEN"):
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    assert text == path.read_text(), "output changed: review, then UPDATE_GOLDEN=1"


def test_readme_lists_every_metric(polled):
    readme = (TESTS.parent / "README.md").read_text()
    exported = {re.sub(r"_(total|info)$", "", n) for n in names(render(polled()[1]))}
    exported = {n.removesuffix("_bucket") for n in exported}
    missing = sorted(n for n in exported if n not in readme)
    assert not missing, f"not documented in README: {missing}"
