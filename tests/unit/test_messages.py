"""--message-stats: per-reply numbers from /api/v1/analytics/messages, never the text."""

import logging
import os
import re
import shutil
import subprocess
import time

import pytest
from helpers import TESTS, names, render, samples, value

from open_webui_prometheus_exporter.client import ApiError
from open_webui_prometheus_exporter.collector import OpenWebUICollector
from open_webui_prometheus_exporter.messages import PAGE, Histogram, MessageStats, reply_stats
from open_webui_prometheus_exporter.source import OpenWebUISource

NOW = 1_800_000_000

OLLAMA = {  # as Open WebUI stores an Ollama reply (convert_ollama_usage_to_chat_completions)
    "input_tokens": 1200,
    "output_tokens": 300,
    "total_tokens": 1500,
    "prompt_tokens": 1200,
    "completion_tokens": 300,
    "response_token/s": 30.0,
    "prompt_token/s": 600.0,
    "total_duration": 13_000_000_000,
    "load_duration": 1_000_000_000,
    "prompt_eval_count": 1200,
    "prompt_eval_duration": 2_000_000_000,
    "eval_count": 300,
    "eval_duration": 10_000_000_000,
    "approximate_total": "0h0m13s",
}
OPENAI = {  # OpenRouter / OpenAI chat completions
    "prompt_tokens": 5000,
    "completion_tokens": 800,
    "total_tokens": 5800,
    "input_tokens": 5000,
    "output_tokens": 800,
    "prompt_tokens_details": {"cached_tokens": 4096},
    "completion_tokens_details": {"reasoning_tokens": 512},
}
ANTHROPIC = {
    "input_tokens": 40,
    "output_tokens": 90,
    "cache_read_input_tokens": 3000,
    "cache_creation_input_tokens": 700,
}
LLAMACPP = {"prompt_n": 100, "cache_n": 900, "predicted_n": 50, "prompt_ms": 250.0, "predicted_ms": 1000.0}


def msg(usage, role="assistant", created=NOW - 20, updated=NOW - 5, **extra):
    return {"id": "m1", "role": role, "usage": usage, "created_at": created, "updated_at": updated, **extra}


# --- one reply --------------------------------------------------------------------------


def test_ollama_timings():
    s = reply_stats(msg(OLLAMA))
    assert s.duration == pytest.approx(13.0)
    assert s.first_token == pytest.approx(3.0)  # load + prompt evaluation
    assert s.output_rate == pytest.approx(30.0)
    assert (s.cached_tokens, s.reasoning_tokens) == (0, 0)


def test_openai_cached_and_reasoning_tokens():
    s = reply_stats(msg(OPENAI))
    assert (s.cached_tokens, s.reasoning_tokens, s.cache_write_tokens) == (4096, 512, 0)
    assert s.duration == 15  # no timings from the provider: start to last save
    assert s.first_token is None and s.output_rate is None


def test_responses_api_style_details():
    usage = {
        "input_tokens": 10,
        "input_tokens_details": {"cached_tokens": 8},
        "output_tokens_details": {"reasoning_tokens": 3},
    }
    s = reply_stats(msg(usage))
    assert (s.cached_tokens, s.reasoning_tokens) == (8, 3)


def test_anthropic_cache_tokens():
    s = reply_stats(msg(ANTHROPIC))
    assert (s.cached_tokens, s.cache_write_tokens) == (3000, 700)


def test_llamacpp_timings():
    s = reply_stats(msg({**LLAMACPP, "output_tokens": 50}))
    assert s.cached_tokens == 900
    assert s.duration == pytest.approx(1.25)
    assert s.first_token == pytest.approx(0.25)
    assert s.output_rate == pytest.approx(50.0)


@pytest.mark.parametrize(
    "message",
    [
        msg(OLLAMA, role="user"),
        msg(None),
        msg({}),
        msg("garbage"),
        {"id": "m1", "role": "assistant"},
    ],
)
def test_not_a_finished_reply(message):
    assert reply_stats(message) is None


def test_garbage_values_are_ignored():
    usage = {
        "input_tokens": 5,
        "total_duration": "13s",
        "eval_duration": -1,
        "prompt_tokens_details": {"cached_tokens": "many"},
        "completion_tokens_details": [1, 2],
        "cache_read_input_tokens": True,
        "prompt_ms": None,
    }
    s = reply_stats(msg(usage, created="yesterday", updated=None))
    assert (s.cached_tokens, s.reasoning_tokens, s.duration, s.first_token, s.output_rate) == (0, 0, None, None, None)


def test_legacy_millisecond_timestamps():
    assert reply_stats(msg(OPENAI, created=(NOW - 20) * 1000, updated=(NOW - 8) * 1000)).duration == 12


def test_no_duration_when_saved_in_the_same_second():
    assert reply_stats(msg(OPENAI, created=NOW, updated=NOW)).duration is None


def test_histogram():
    h = Histogram((1.0, 5.0))
    for v in (0.5, 1.0, 3, 7):
        h.observe(v)
    assert h.cumulative() == [("1.0", 2.0), ("5.0", 3.0), ("+Inf", 4.0)]
    assert (h.count, h.total) == (4, 11.5)


# --- polling ----------------------------------------------------------------------------


@pytest.fixture
def stats(client):
    return MessageStats(client, lookback=3600)


def test_baseline_is_not_counted(seeded, stats):
    seeded.add_reply("c9", "u-bob", "gpt-4o-mini", 10, 20, usage=OPENAI)
    stats.poll(["gpt-4o-mini", "llama3.2:3b"])
    assert stats.snapshot() == {}


def test_new_reply_counted_once(seeded, stats):
    stats.poll(["gpt-4o-mini"])
    seeded.add_reply("c9", "u-bob", "gpt-4o-mini", 5000, 800, usage=OPENAI, created_at=time.time() - 30)
    stats.poll(["gpt-4o-mini"])
    stats.poll(["gpt-4o-mini"])  # the same reply again: not counted twice
    m = stats.snapshot()["gpt-4o-mini"]
    assert (m.responses, m.cached_tokens, m.reasoning_tokens) == (1, 4096, 512)
    assert m.duration.count == 1 and 25 <= m.duration.total <= 35


def test_reply_counted_when_it_finishes(seeded, stats):
    stats.poll(["llama3.2:3b"])
    reply = seeded.add_reply("c9", "u-bob", "llama3.2:3b", None, None)  # still generating
    stats.poll(["llama3.2:3b"])
    assert stats.snapshot() == {}
    seeded.finish(reply, 1200, 300, usage=OLLAMA)
    stats.poll(["llama3.2:3b"])
    m = stats.snapshot()["llama3.2:3b"]
    assert m.responses == 1
    assert m.output_rate.count == 1 and m.output_rate.total == pytest.approx(30.0)
    assert m.first_token.total == pytest.approx(3.0)


def test_replies_older_than_lookback_are_not_read(seeded, client):
    stats = MessageStats(client, lookback=600)
    stats.poll(["claude-sonnet"])
    seeded.requests.clear()
    stats.poll(["claude-sonnet"])
    ((_path, query),) = [r for r in seeded.requests if r[0].endswith("/messages")]
    assert int(query["start_date"]) >= time.time() - 601
    assert query["model_id"] == "claude-sonnet" and query["limit"] == str(PAGE)


def test_pagination(fake, stats):
    stats.poll(["m"])
    now = time.time()
    for i in range(PAGE * 2 + 5):
        fake.add_reply(f"c{i}", "u1", "m", 1, 1, created_at=now - i, usage=ANTHROPIC)
    stats.poll(["m"])
    assert stats.snapshot()["m"].responses == PAGE * 2 + 5
    assert stats.snapshot()["m"].cached_tokens == 3000 * (PAGE * 2 + 5)


def test_seen_ids_are_pruned(fake, client):
    stats = MessageStats(client, lookback=600)
    stats.poll(["m"])
    fake.add_reply("c1", "u1", "m", 1, 1, created_at=time.time() - 30, usage=ANTHROPIC)
    stats.poll(["m"])
    assert len(stats._seen) == 1
    stats.poll(["m"], now=time.time() + 3600)  # an hour later the reply is out of the window
    assert stats._seen == {}


def test_reply_text_is_never_kept(seeded, stats):
    stats.poll(["gpt-4o-mini"])
    seeded.add_reply("c9", "u-bob", "gpt-4o-mini", 5, 8, usage=OPENAI)
    stats.poll(["gpt-4o-mini"])
    assert "secret reply text" not in repr(vars(stats))
    assert "secret reply text" not in repr(stats.snapshot())


def test_errors_propagate(fake, stats):
    fake.status = 403
    with pytest.raises(ApiError, match="403"):
        stats.poll(["m"])


def test_unexpected_answers_are_ignored(fake, stats):
    fake.overrides["/api/v1/analytics/messages"] = {"detail": "not a list"}
    stats.poll(["m"])
    fake.overrides["/api/v1/analytics/messages"] = [1, "x", None, {"id": 5, "role": "assistant", "usage": OPENAI}]
    stats.poll(["m"])
    assert stats.snapshot() == {}


# --- in the exporter --------------------------------------------------------------------


@pytest.fixture
def polled(seeded, client):
    def make(user_label="name"):
        source = OpenWebUISource(client, per_user=user_label != "none", messages=MessageStats(client))
        source.poll_once()
        seeded.add_reply("c7", "u-alice", "llama3.2:3b", 1200, 300, usage=OLLAMA, created_at=time.time() - 13)
        old = time.time() - 7200  # finished, but started before the lookback window
        seeded.add_reply("c8", "u-bob", "gpt-4o-mini", 5000, 800, usage=OPENAI, created_at=old, updated_at=old + 5)
        seeded.add_reply("c8", "u-bob", "gpt-4o-mini", 5000, 800, usage=OPENAI, created_at=time.time() - 30)
        source.poll_once()
        return source, OpenWebUICollector(source, max_age=60, user_label=user_label)

    return make


def test_metrics(polled):
    text = render(polled()[1])
    assert value(text, "openwebui_message_stats_up") == 1
    assert value(text, "openwebui_model_detail_tokens_total", model="gpt-4o-mini", type="cached") == 4096
    assert value(text, "openwebui_model_detail_tokens_total", model="gpt-4o-mini", type="reasoning") == 512
    assert value(text, "openwebui_model_measured_responses_total", model="gpt-4o-mini") == 1  # the old one: outside
    assert value(text, "openwebui_model_measured_responses_total", model="llama3.2:3b") == 1
    assert value(text, "openwebui_response_output_tokens_per_second_bucket", model="llama3.2:3b", le="30.0") == 1
    assert value(text, "openwebui_response_output_tokens_per_second_count", model="llama3.2:3b") == 1
    assert value(text, "openwebui_response_first_token_seconds_sum", model="llama3.2:3b") == pytest.approx(3.0)
    assert value(text, "openwebui_response_duration_seconds_bucket", model="llama3.2:3b", le="+Inf") == 1
    # no provider timings for gpt-4o-mini: duration only, no first token / generation speed
    assert value(text, "openwebui_response_duration_seconds_count", model="gpt-4o-mini") == 1
    assert value(text, "openwebui_response_first_token_seconds_count", model="gpt-4o-mini") is None
    assert "secret reply text" not in text


def test_turned_off_by_default(seeded, client):
    source = OpenWebUISource(client)
    source.poll_once()
    text = render(OpenWebUICollector(source, max_age=60))
    assert "openwebui_message_stats" not in text and "openwebui_response_" not in text
    assert not [p for p, _ in seeded.requests if p.endswith("/messages")]


def test_message_api_failure_keeps_the_rest(seeded, client, caplog):
    source = OpenWebUISource(client, messages=MessageStats(client))
    seeded.overrides["/api/v1/analytics/messages"] = b"not json"
    with caplog.at_level(logging.WARNING):
        source.poll_once()
        source.poll_once()
    text = render(OpenWebUICollector(source, max_age=60))
    assert value(text, "openwebui_up") == 1
    assert value(text, "openwebui_message_stats_up") == 0
    assert value(text, "openwebui_poll_errors_total") == 0
    assert caplog.text.count("message stats failed") == 1  # logged once, not every poll
    del seeded.overrides["/api/v1/analytics/messages"]
    with caplog.at_level(logging.INFO):
        source.poll_once()
    assert value(render(OpenWebUICollector(source, max_age=60)), "openwebui_message_stats_up") == 1
    assert "message stats work again" in caplog.text


def test_naming_and_promtool(polled):
    text = render(polled()[1])
    kinds = dict(re.findall(r"^# TYPE (\S+) (\S+)$", text, re.M))
    assert kinds["openwebui_response_duration_seconds"] == "histogram"
    assert kinds["openwebui_model_detail_tokens_total"] == "counter"
    for (name, _), v in samples(text).items():
        assert v >= 0, name
    if shutil.which("promtool"):
        r = subprocess.run(["promtool", "check", "metrics"], input=text, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr


def test_golden(polled):
    text = render(polled()[1])
    text = re.sub(
        r"^(openwebui_(last_poll_success_timestamp_seconds|poll_duration_seconds)) .*$", r"\1 X", text, flags=re.M
    )
    text = re.sub(r'(openwebui_exporter_info\{version=")[^"]*', r"\1X", text)
    # the gpt-4o-mini duration depends on the clock: mask its sum and bucket placement
    text = re.sub(
        r'^(openwebui_response_duration_seconds_(bucket|sum)\{.*model="gpt-4o-mini".*\}) .*$', r"\1 X", text, flags=re.M
    )
    path = TESTS / "golden" / "message_stats.prom"
    if os.environ.get("UPDATE_GOLDEN"):
        path.write_text(text)
    assert text == path.read_text(), "output changed: review, then UPDATE_GOLDEN=1"


def test_readme_documents_the_metrics(polled):
    readme = (TESTS.parent / "README.md").read_text()
    exported = {re.sub(r"_(total|bucket|sum|count)$", "", n) for n in names(render(polled()[1]))}
    missing = sorted(n for n in exported if n not in readme)
    assert not missing, f"not documented in README: {missing}"
