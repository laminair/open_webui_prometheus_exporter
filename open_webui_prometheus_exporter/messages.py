"""Per-reply statistics from Open WebUI's message API (opt-in: ``--message-stats``).

Open WebUI stores each reply's usage as the provider reported it: besides input and output
tokens, cached and reasoning tokens (OpenAI-style ``*_tokens_details``, Anthropic-style
``cache_*_input_tokens``, llama.cpp ``cache_n``) and, for Ollama and llama.cpp, durations.
The analytics aggregates do not carry these, only ``/api/v1/analytics/messages`` does, and
that endpoint returns whole messages, text included. This module reads the numeric usage
fields and the message timestamps of each reply and nothing else: text fields are never
read, stored, logged or exported.

Each poll asks, per model, for the replies started within ``lookback`` seconds. A reply is
counted once, when it is first seen with usage (Open WebUI fills usage in when the reply
finishes). Replies already finished when the exporter starts are the baseline and are not
counted, like the other counters.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any

from .client import OpenWebUIClient

PAGE = 100  # the endpoint's maximum
DURATION_BUCKETS = (0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 60.0, 120.0, 300.0, 600.0)
FIRST_TOKEN_BUCKETS = (0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 60.0)
RATE_BUCKETS = (1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 50.0, 75.0, 100.0, 150.0, 250.0, 500.0)


@dataclass
class Histogram:
    buckets: tuple[float, ...]
    counts: list[int] = field(default_factory=list)  # per bucket, not cumulative; last: +Inf
    total: float = 0.0
    count: int = 0

    def __post_init__(self) -> None:
        self.counts = self.counts or [0] * (len(self.buckets) + 1)

    def observe(self, value: float) -> None:
        index = next((i for i, bound in enumerate(self.buckets) if value <= bound), len(self.buckets))
        self.counts[index] += 1
        self.total += value
        self.count += 1

    def cumulative(self) -> list[tuple[str, float]]:
        out, running = [], 0
        for bound, n in zip([*map(str, self.buckets), "+Inf"], self.counts, strict=True):
            running += n
            out.append((bound, float(running)))
        return out


@dataclass
class ModelMessageStats:
    responses: int = 0  # replies measured by this module
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    duration: Histogram = field(default_factory=lambda: Histogram(DURATION_BUCKETS))
    first_token: Histogram = field(default_factory=lambda: Histogram(FIRST_TOKEN_BUCKETS))
    output_rate: Histogram = field(default_factory=lambda: Histogram(RATE_BUCKETS))


@dataclass
class ReplyStats:
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    duration: float | None = None  # seconds from the start of the reply to its end
    first_token: float | None = None  # seconds until the first output token (measured by the provider)
    output_rate: float | None = None  # output tokens per second while generating (measured by the provider)


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def _seconds(value: Any, scale: float) -> float | None:
    """A positive duration in seconds (value * scale), or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value) * scale


def _detail(usage: dict, section: str, key: str) -> int:
    details = usage.get(section)
    return _count(details.get(key)) if isinstance(details, dict) else 0


def _epoch(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return value / 1000 if value > 10_000_000_000 else float(value)  # legacy rows in milliseconds


def reply_stats(message: dict) -> ReplyStats | None:
    """The numbers of one finished assistant reply; None if it is none (yet)."""
    usage = message.get("usage")
    if message.get("role") != "assistant" or not isinstance(usage, dict) or not usage:
        return None
    stats = ReplyStats(
        cached_tokens=_count(usage.get("cache_read_input_tokens"))
        or _detail(usage, "prompt_tokens_details", "cached_tokens")
        or _detail(usage, "input_tokens_details", "cached_tokens")
        or _count(usage.get("cache_n")),  # llama.cpp
        cache_write_tokens=_count(usage.get("cache_creation_input_tokens")),
        reasoning_tokens=_detail(usage, "completion_tokens_details", "reasoning_tokens")
        or _detail(usage, "output_tokens_details", "reasoning_tokens"),
    )
    output = _count(usage.get("output_tokens") or usage.get("completion_tokens") or usage.get("eval_count"))

    # Ollama: nanoseconds, measured on the server
    total = _seconds(usage.get("total_duration"), 1e-9)
    generating = _seconds(usage.get("eval_duration"), 1e-9)
    if total is not None:
        stats.duration = total
        load = _seconds(usage.get("load_duration"), 1e-9) or 0.0
        prompt = _seconds(usage.get("prompt_eval_duration"), 1e-9)
        if prompt is not None:
            stats.first_token = load + prompt
        if generating and _count(usage.get("eval_count")):
            stats.output_rate = _count(usage.get("eval_count")) / generating
        return stats

    # llama.cpp timings: milliseconds
    prompt_ms = _seconds(usage.get("prompt_ms"), 1e-3)
    predicted_ms = _seconds(usage.get("predicted_ms"), 1e-3)
    if prompt_ms is not None or predicted_ms is not None:
        stats.duration = (prompt_ms or 0.0) + (predicted_ms or 0.0)
        stats.first_token = prompt_ms
        if predicted_ms and output:
            stats.output_rate = output / predicted_ms
        return stats

    # Other providers report no timings: the time between the reply's start and its last
    # save in Open WebUI (whole seconds, includes the network)
    created, updated = _epoch(message.get("created_at")), _epoch(message.get("updated_at"))
    if created is not None and updated is not None and updated > created:
        stats.duration = updated - created
    return stats


class MessageStats:
    """Accumulates per-model reply statistics over polls."""

    def __init__(self, client: OpenWebUIClient, lookback: float = 3600.0) -> None:
        self.client = client
        self.lookback = lookback
        self.models: dict[str, ModelMessageStats] = {}
        self._seen: dict[str, float] = {}  # message id -> start time (for pruning)
        self._baseline = True

    def poll(self, model_ids: list[str], now: float | None = None) -> None:
        """Reads the recent replies of each model (raises ApiError)."""
        now = time.time() if now is None else now
        since = int(now - self.lookback)
        for model_id in model_ids:
            skip = 0
            while True:
                page = self.client.get(
                    "/api/v1/analytics/messages",
                    {"model_id": model_id, "start_date": since, "skip": skip, "limit": PAGE},
                )
                messages = [m for m in page if isinstance(m, dict)] if isinstance(page, list) else []
                for message in messages:
                    self._add(model_id, message, now)
                if len(messages) < PAGE:
                    break
                skip += PAGE
        self._seen = {mid: started for mid, started in self._seen.items() if started >= since - 60}
        self._baseline = False

    def _add(self, model_id: str, message: dict, now: float) -> None:
        message_id = message.get("id")
        if not isinstance(message_id, str) or message_id in self._seen:
            return
        stats = reply_stats(message)
        if stats is None:  # not finished yet: counted once its usage arrives
            return
        self._seen[message_id] = _epoch(message.get("created_at")) or now
        if self._baseline:
            return
        m = self.models.setdefault(model_id, ModelMessageStats())
        m.responses += 1
        m.cached_tokens += stats.cached_tokens
        m.cache_write_tokens += stats.cache_write_tokens
        m.reasoning_tokens += stats.reasoning_tokens
        if stats.duration is not None:
            m.duration.observe(stats.duration)
        if stats.first_token is not None:
            m.first_token.observe(stats.first_token)
        if stats.output_rate is not None:
            m.output_rate.observe(stats.output_rate)

    def snapshot(self) -> dict[str, ModelMessageStats]:
        return copy.deepcopy(self.models)
