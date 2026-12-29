import signal
import time

import pytest
from helpers import value

pytestmark = pytest.mark.integration


def up(text: str) -> bool:
    return "openwebui_up 1.0" in text


def test_serves_metrics(seeded, exporter):
    text = exporter(seeded).wait_for(up)
    assert value(text, "openwebui_model_stored_tokens", model="claude-sonnet", type="output") == 2000
    assert value(text, "openwebui_user_stored_responses", user="Carol") == 2
    assert "@" not in text


def test_counters_grow_and_survive_deletion(seeded, exporter):
    exp = exporter(seeded)
    exp.wait_for(up)
    seeded.add_reply("c9", "u-bob", "gpt-4o-mini", 10, 90)
    exp.wait_for(lambda t: value(t, "openwebui_model_tokens_total", model="gpt-4o-mini", type="output") == 90)
    seeded.delete_chat("c9")
    seeded.delete_chat("c2")
    text = exp.wait_for(lambda t: value(t, "openwebui_model_stored_tokens", model="gpt-4o-mini", type="output") is None)
    assert value(text, "openwebui_model_tokens_total", model="gpt-4o-mini", type="output") == 90


def test_message_stats(seeded, exporter, monkeypatch):
    monkeypatch.setenv("OPENWEBUI_MESSAGE_STATS", "true")
    exp = exporter(seeded)
    assert value(exp.wait_for(up), "openwebui_message_stats_up") == 1
    exp.wait_for_log("message stats: on")
    usage = {
        "prompt_tokens_details": {"cached_tokens": 64},
        "total_duration": 2_000_000_000,
        "eval_count": 90,
        "eval_duration": 1_500_000_000,
        "load_duration": 0,
        "prompt_eval_duration": 500_000_000,
    }
    seeded.add_reply("c9", "u-bob", "llama3.2:3b", 100, 90, usage=usage)
    text = exp.wait_for(lambda t: value(t, "openwebui_model_measured_responses_total", model="llama3.2:3b") == 1)
    assert value(text, "openwebui_model_detail_tokens_total", model="llama3.2:3b", type="cached") == 64
    assert value(text, "openwebui_response_output_tokens_per_second_sum", model="llama3.2:3b") == 60
    assert "secret reply text" not in text + exp.output()


def test_user_label_none(seeded, exporter):
    text = exporter(seeded, "--user-label", "none").wait_for(up)
    assert "openwebui_user_" not in text


def test_user_label_id_from_environment(seeded, exporter, monkeypatch):
    monkeypatch.setenv("OPENWEBUI_USER_LABEL", "id")
    text = exporter(seeded).wait_for(up)
    assert value(text, "openwebui_user_stored_responses", user="u-carol") == 2


def test_outage_and_recovery(seeded, exporter):
    exp = exporter(seeded, "--max-age", "6")
    exp.wait_for(up)
    seeded.status = 502
    exp.wait_for(lambda t: "openwebui_up 0.0" in t, timeout=20)
    exp.wait_for_log("poll failed")
    seeded.status = None
    exp.wait_for(up, timeout=20)
    exp.wait_for_log("works again")


def test_wrong_api_key(seeded, exporter):
    exp = exporter(seeded, key="sk-wrong")
    exp.wait_for_log("HTTP 401")
    assert "openwebui_up 0.0" in exp.metrics()
    assert "sk-wrong" not in exp.output()  # the key is never logged


def test_no_api_key_exits(seeded, exporter):
    exp = exporter(seeded, key=None)
    assert exp.proc.wait(10) != 0
    exp.stop()
    assert "no API key" in exp.output()


def test_api_key_file(seeded, exporter, tmp_path):
    keyfile = tmp_path / "key"
    keyfile.write_text("sk-test-0123456789\n")
    assert up(exporter(seeded, "--api-key-file", str(keyfile), key=None).wait_for(up))


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_clean_shutdown(seeded, exporter, sig):
    exp = exporter(seeded)
    exp.wait_for(up)
    started = time.time()
    assert exp.stop(sig) == 0
    assert time.time() - started < 5
    assert "stopped" in exp.output()


def test_port_in_use(seeded, exporter):
    first = exporter(seeded)
    first.wait_for(up)
    second = exporter(seeded, port=first.port)
    assert second.proc.wait(10) == 1
    second.stop()
    assert "cannot listen" in second.output()


def test_version(exporter, seeded):
    exp = exporter(seeded, "--version")
    assert exp.proc.wait(10) == 0
    exp.stop()
    assert exp.output().startswith("open-webui-prometheus-exporter ")
