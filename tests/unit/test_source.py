"""Polling and the counters that never decrease."""

import logging
import time

import pytest

from open_webui_prometheus_exporter import source as src
from open_webui_prometheus_exporter.source import GrowthCounters, OpenWebUISource, fetch


def counter(source, *key):
    return source.snapshot().counters[key]


def test_fetch_maps_the_analytics(seeded, client):
    snap = fetch(client, per_user=True)
    assert snap.version == "0.14.3"
    assert (snap.chats, snap.messages, snap.models_used, snap.users_with_replies) == (3, 5, 3, 3)
    llama = snap.models["llama3.2:3b"]
    assert (llama.name, llama.responses, llama.input_tokens, llama.output_tokens) == ("Llama 3.2 3B", 2, 320, 490)
    assert (llama.users, llama.chats) == (1, 1)
    claude = snap.models["claude-sonnet"]
    assert claude.responses == 2  # the reply without usage counts as a reply, adds no tokens
    assert (claude.input_tokens, claude.output_tokens) == (1000, 2000)
    assert snap.users is not None
    assert snap.users["u-carol"].name == "Carol"
    assert snap.users["u-carol"].responses == 2


def test_active_users_per_window(seeded, client):
    assert fetch(client, per_user=False).active_users == {"1h": 1, "24h": 1, "7d": 2, "30d": 3}


def test_emails_are_never_kept(seeded, client):
    snap = fetch(client, per_user=True)
    assert "@" not in repr(snap)


def test_per_user_off_requests_no_user_list(seeded, client):
    snap = fetch(client, per_user=False)
    assert snap.users is None
    user_lists = [q for p, q in seeded.requests if p == "/api/v1/analytics/users" and "start_date" not in q]
    assert user_lists == []  # only the anonymous active-user counts were requested


def test_users_are_paged(fake, client, monkeypatch):
    monkeypatch.setattr(src, "USER_PAGE", 2)
    for i in range(5):
        fake.add_reply(f"c{i}", f"u{i}", "m", 10 * (i + 1), 1)
    snap = fetch(client, per_user=True)
    assert snap.users is not None
    assert sorted(snap.users) == [f"u{i}" for i in range(5)]


def test_version_is_optional(seeded, client):
    seeded.overrides["/api/version"] = ["not", "a", "dict"]
    assert fetch(client, per_user=False).version is None


def test_growth_counters():
    c = GrowthCounters()
    c.update({"a": 10})
    assert c.values == {"a": 0.0}  # baseline
    c.update({"a": 15})
    c.update({"a": 12})  # deleted chats: no decrease
    c.update({"a": 20, "b": 5})  # b is new since the last poll: all of it is new usage
    assert c.values == {"a": 13.0, "b": 5.0}
    c.update({"b": 5})  # a disappears (all its chats deleted): counter stays
    c.update({"a": 3, "b": 5})  # a comes back
    assert c.values == {"a": 16.0, "b": 5.0}


def test_counters_follow_new_usage(seeded, source):
    source.poll_once()
    assert counter(source, "model", "llama3.2:3b", "input") == 0  # starts at 0
    seeded.add_reply("c9", "u-alice", "llama3.2:3b", 30, 40)
    source.poll_once()
    assert counter(source, "model", "llama3.2:3b", "input") == 30
    assert counter(source, "model", "llama3.2:3b", "output") == 40
    assert counter(source, "model", "llama3.2:3b", "responses") == 1
    assert counter(source, "user", "u-alice", "output") == 40


def test_deleting_chats_does_not_decrease(seeded, source):
    source.poll_once()
    seeded.add_reply("c9", "u-bob", "gpt-4o-mini", 5, 5)
    source.poll_once()
    seeded.delete_chat("c2")  # Bob's older chat
    source.poll_once()
    snap = source.snapshot()
    assert snap.counters[("model", "gpt-4o-mini", "output")] == 5
    assert snap.models["gpt-4o-mini"].output_tokens == 5  # stored total dropped from 405


def test_reply_finishing_later_is_counted(seeded, source):
    """Open WebUI stamps a reply with its start time and adds usage when it finishes."""
    reply = seeded.add_reply("c9", "u-alice", "llama3.2:3b", None, None, created_at=time.time() - 3600)
    source.poll_once()
    seeded.finish(reply, 100, 900)
    source.poll_once()
    assert counter(source, "model", "llama3.2:3b", "output") == 900


def test_renamed_user_keeps_counters(seeded, source):
    source.poll_once()
    seeded.add_user("u-bob", "Robert")
    seeded.add_reply("c9", "u-bob", "gpt-4o-mini", 1, 2)
    source.poll_once()
    assert counter(source, "user", "u-bob", "output") == 2


def test_failed_poll_keeps_last_reading(seeded, source, caplog):
    source.poll_once()
    first = source.snapshot()
    seeded.status = 500
    with caplog.at_level(logging.WARNING):
        source.poll_once()
        source.poll_once()
    assert source.snapshot() is first
    assert source.errors == 2
    assert caplog.text.count("poll failed") == 1  # logged once, not on every retry
    seeded.status = None
    with caplog.at_level(logging.INFO):
        source.poll_once()
    assert "works again" in caplog.text
    assert source.snapshot() is not first


@pytest.mark.parametrize(
    "path",
    ["/api/v1/analytics/summary", "/api/v1/analytics/models", "/api/v1/analytics/tokens", "/api/v1/analytics/users"],
)
@pytest.mark.parametrize("garbage", [None, [], {"models": "x", "users": 5}, {"models": [1, None], "total": "many"}])
def test_garbage_answers_do_not_crash(seeded, client, path, garbage):
    seeded.overrides[path] = garbage
    source = OpenWebUISource(client)
    source.poll_once()  # either a (partial) reading or a failed poll, never an exception
    assert source.snapshot() is not None or source.errors == 1


def test_thread_survives_unexpected_errors(seeded, client, monkeypatch, caplog):
    source = OpenWebUISource(client, interval=0.05)
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("bug")

    monkeypatch.setattr(source, "poll_once", boom)
    with caplog.at_level(logging.ERROR):
        source.start()
        deadline = time.time() + 3
        while len(calls) < 2 and time.time() < deadline:
            time.sleep(0.02)
        source.stop()
    assert len(calls) >= 2
    assert "unexpected error" in caplog.text


def test_thread_is_daemon(client):
    assert OpenWebUISource(client)._thread.daemon
