"""Prometheus metrics from the latest Open WebUI reading."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Iterator

from prometheus_client.core import (
    CounterMetricFamily,
    GaugeMetricFamily,
    HistogramMetricFamily,
    InfoMetricFamily,
    Metric,
)
from prometheus_client.registry import Collector

from . import __version__
from .source import OpenWebUISource, Snapshot

USER_LABELS = ("name", "id", "none")


def user_labels(snap: Snapshot, mode: str) -> dict[str, str]:
    """user id -> label value, for every user seen since the exporter started. "name": the
    display name (with a short id suffix where two users share a name), "id": the Open WebUI
    user id. Users without id: "anonymous"."""
    known = {**snap.user_names, **{uid: u.name for uid, u in (snap.users or {}).items()}}
    if mode == "id":
        return {uid: uid or "anonymous" for uid in known}
    names = {uid: (name or "").strip() or uid or "anonymous" for uid, name in known.items()}
    taken = Counter(names.values())
    return {uid: f"{name} ({uid[:8]})" if taken[name] > 1 and uid else name for uid, name in names.items()}


class OpenWebUICollector(Collector):
    def __init__(self, source: OpenWebUISource, max_age: float, user_label: str = "name") -> None:
        if user_label not in USER_LABELS:
            raise ValueError(f"user_label must be one of {USER_LABELS}")
        self.source = source
        self.max_age = max_age
        self.user_label = user_label

    def describe(self) -> list[Metric]:
        return []  # dynamic: model and user labels come from Open WebUI

    def collect(self) -> Iterator[Metric]:
        snap = self.source.snapshot()
        fresh = snap is not None and time.time() - snap.taken_at <= self.max_age

        yield _gauge("openwebui_up", "1 if the last Open WebUI poll is recent and succeeded", 1 if fresh else 0)
        exporter = InfoMetricFamily("openwebui_exporter", "Version of this exporter")
        exporter.add_metric([], {"version": __version__})
        yield exporter
        yield CounterMetricFamily(
            "openwebui_poll_errors", "Failed polls of the Open WebUI API", value=self.source.errors
        )
        yield _gauge("openwebui_poll_duration_seconds", "Duration of the last poll", self.source.last_duration)
        if snap is None:
            return
        yield _gauge(
            "openwebui_last_poll_success_timestamp_seconds", "Unix time of the last successful poll", snap.taken_at
        )
        if not fresh:
            return

        if snap.version:
            info = InfoMetricFamily("openwebui", "Open WebUI version")
            info.add_metric([], {"version": snap.version})
            yield info
        yield _gauge("openwebui_chats", "Chats with at least one stored reply", snap.chats)
        yield _gauge(
            "openwebui_stored_responses", "Assistant replies stored now (drops when chats are deleted)", snap.messages
        )
        yield _gauge("openwebui_models_used", "Models with at least one stored reply", snap.models_used)
        yield _gauge("openwebui_users_with_replies", "Users with at least one stored reply", snap.users_with_replies)
        active = GaugeMetricFamily(
            "openwebui_users_active", "Users who got a reply within the window", labels=["window"]
        )
        for window, count in snap.active_users.items():
            active.add_metric([window], count)
        yield active

        yield from self._models(snap)
        if snap.message_stats is not None:
            yield from self._message_stats(snap)
        if snap.users is not None and self.user_label != "none":
            yield from self._users(snap)

    def _models(self, snap: Snapshot) -> Iterator[Metric]:
        c = snap.counters
        info = GaugeMetricFamily("openwebui_model_info", "Display name of a model (value 1)", labels=["model", "name"])
        tokens = CounterMetricFamily(
            "openwebui_model_tokens",
            "Tokens used per model since the exporter started (never decreases)",
            labels=["model", "type"],
        )
        replies = CounterMetricFamily(
            "openwebui_model_responses",
            "Assistant replies per model since the exporter started (never decreases)",
            labels=["model"],
        )
        stored_tokens = GaugeMetricFamily(
            "openwebui_model_stored_tokens",
            "Tokens of the replies stored now (drops when chats are deleted)",
            labels=["model", "type"],
        )
        stored_replies = GaugeMetricFamily(
            "openwebui_model_stored_responses", "Assistant replies stored now", labels=["model"]
        )
        users = GaugeMetricFamily("openwebui_model_users", "Users with stored replies of the model", labels=["model"])
        chats = GaugeMetricFamily("openwebui_model_chats", "Chats with stored replies of the model", labels=["model"])
        # counters: every model seen since the exporter started (also once all its chats are deleted)
        for model_id in sorted({key[1] for key in c if key[0] == "model"} | set(snap.models)):
            for kind in ("input", "output"):
                tokens.add_metric([model_id, kind], c.get(("model", model_id, kind), 0.0))
            replies.add_metric([model_id], c.get(("model", model_id, "responses"), 0.0))
        for model_id, m in sorted(snap.models.items()):
            if m.name and m.name != model_id:
                info.add_metric([model_id, m.name], 1)
            for kind, value in (("input", m.input_tokens), ("output", m.output_tokens)):
                stored_tokens.add_metric([model_id, kind], value)
            stored_replies.add_metric([model_id], m.responses)
            users.add_metric([model_id], m.users)
            chats.add_metric([model_id], m.chats)
        yield from (info, tokens, replies, stored_tokens, stored_replies, users, chats)

    def _message_stats(self, snap: Snapshot) -> Iterator[Metric]:
        yield _gauge(
            "openwebui_message_stats_up", "1 if the last reading of the message API succeeded", snap.message_stats_ok
        )
        stats = snap.message_stats or {}
        tokens = CounterMetricFamily(
            "openwebui_model_detail_tokens",
            "Cached input, cache write and reasoning tokens per model, as reported by the provider",
            labels=["model", "type"],
        )
        measured = CounterMetricFamily(
            "openwebui_model_measured_responses",
            "Replies read by the message statistics (the denominator for the detail metrics)",
            labels=["model"],
        )
        duration = HistogramMetricFamily(
            "openwebui_response_duration_seconds",
            "Time from the start of a reply to its end (Ollama/llama.cpp: measured by the server; "
            "others: start to last save in Open WebUI, whole seconds)",
            labels=["model"],
        )
        first_token = HistogramMetricFamily(
            "openwebui_response_first_token_seconds",
            "Time until the first output token, incl. model load (Ollama/llama.cpp only)",
            labels=["model"],
        )
        rate = HistogramMetricFamily(
            "openwebui_response_output_tokens_per_second",
            "Output tokens per second while generating (Ollama/llama.cpp only)",
            labels=["model"],
        )
        for model_id, m in sorted(stats.items()):
            for kind, value in (
                ("cached", m.cached_tokens),
                ("cache_write", m.cache_write_tokens),
                ("reasoning", m.reasoning_tokens),
            ):
                tokens.add_metric([model_id, kind], value)
            measured.add_metric([model_id], m.responses)
            for family, hist in ((duration, m.duration), (first_token, m.first_token), (rate, m.output_rate)):
                if hist.count:
                    family.add_metric([model_id], hist.cumulative(), hist.total)
        yield from (tokens, measured, duration, first_token, rate)

    def _users(self, snap: Snapshot) -> Iterator[Metric]:
        c = snap.counters
        labels = user_labels(snap, self.user_label)
        tokens = CounterMetricFamily(
            "openwebui_user_tokens",
            "Tokens used per user since the exporter started (never decreases)",
            labels=["user", "type"],
        )
        replies = CounterMetricFamily(
            "openwebui_user_responses",
            "Assistant replies per user since the exporter started (never decreases)",
            labels=["user"],
        )
        stored_tokens = GaugeMetricFamily(
            "openwebui_user_stored_tokens",
            "Tokens of the user's replies stored now (drops when chats are deleted)",
            labels=["user", "type"],
        )
        stored_replies = GaugeMetricFamily(
            "openwebui_user_stored_responses", "Assistant replies of the user stored now", labels=["user"]
        )
        current = snap.users or {}
        for user_id in sorted(labels, key=labels.__getitem__):
            label = labels[user_id]
            for kind in ("input", "output"):
                tokens.add_metric([label, kind], c.get(("user", user_id, kind), 0.0))
            replies.add_metric([label], c.get(("user", user_id, "responses"), 0.0))
            if user_id in current:
                u = current[user_id]
                for kind, value in (("input", u.input_tokens), ("output", u.output_tokens)):
                    stored_tokens.add_metric([label, kind], value)
                stored_replies.add_metric([label], u.responses)
        yield from (tokens, replies, stored_tokens, stored_replies)


def _gauge(name: str, documentation: str, value: float) -> GaugeMetricFamily:
    return GaugeMetricFamily(name, documentation, value=value)
