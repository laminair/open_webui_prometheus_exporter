"""Polls Open WebUI's analytics API in a background thread.

Open WebUI aggregates usage in its database: per model and per user, over the assistant
replies that are stored right now. Those stored totals go down when someone deletes a
chat, so they are exported as gauges (``*_stored_*``). The counters (``*_total``) are
built here: each poll adds how much a stored total grew since the previous poll, and a
decrease (deleted chats) adds nothing. Counters start at 0 when the exporter starts.
Only if a chat is deleted in the same poll interval as new usage arrives for the same
model/user, that new usage is partly missed.

Counting by message time instead would miss replies that finish after their window:
Open WebUI stamps a reply with the time it started and fills in its token usage when it
finishes.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .client import ApiError, OpenWebUIClient
from .messages import MessageStats, ModelMessageStats

log = logging.getLogger(__name__)

ACTIVE_WINDOWS = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
USER_PAGE = 500
# counter key: (scope "model"|"user", model or user id, kind "responses"|"input"|"output")
Key = tuple[str, str, str]


@dataclass
class ModelStats:
    name: str | None = None
    responses: int = 0  # stored assistant replies
    input_tokens: int = 0
    output_tokens: int = 0
    users: int = 0
    chats: int = 0


@dataclass
class UserStats:
    name: str | None = None
    responses: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class Snapshot:
    taken_at: float
    version: str | None
    chats: int
    messages: int
    models_used: int
    users_with_replies: int
    active_users: dict[str, int]
    models: dict[str, ModelStats]
    users: dict[str, UserStats] | None  # None: per-user metrics turned off
    counters: dict[Key, float] = field(default_factory=dict)
    # every user seen since the exporter started -> last known display name: counters of
    # users whose replies are all deleted keep being exported under the same label
    user_names: dict[str, str | None] = field(default_factory=dict)
    # --message-stats: per-model reply statistics (None: turned off), and whether the
    # last reading of the message API succeeded
    message_stats: dict[str, ModelMessageStats] | None = None
    message_stats_ok: bool = False


class GrowthCounters:
    """Counters that only grow: the sum of the increases of observed totals."""

    def __init__(self) -> None:
        self._previous: dict[Key, float] | None = None
        self.values: dict[Key, float] = {}

    def update(self, current: dict[Key, float]) -> None:
        for key in current:
            self.values.setdefault(key, 0.0)
        if self._previous is not None:  # the first observation is the baseline
            for key, value in current.items():
                growth = value - self._previous.get(key, 0.0)
                if growth > 0:
                    self.values[key] += growth
        self._previous = dict(current)


def _int(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def _items(data: Any, key: str) -> Iterable[dict]:
    items = data.get(key) if isinstance(data, dict) else None
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def fetch(client: OpenWebUIClient, per_user: bool, now: float | None = None) -> Snapshot:
    """One complete reading of Open WebUI's analytics (raises ApiError)."""
    now = time.time() if now is None else now
    try:
        version = client.get("/api/version").get("version")
    except (ApiError, AttributeError):
        version = None

    summary = client.get("/api/v1/analytics/summary")
    if not isinstance(summary, dict):
        raise ApiError("/api/v1/analytics/summary: unexpected answer")

    models: dict[str, ModelStats] = {}
    for entry in _items(client.get("/api/v1/analytics/models"), "models"):
        if entry.get("model_id"):
            models[str(entry["model_id"])] = ModelStats(
                name=entry.get("name") if isinstance(entry.get("name"), str) else None,
                responses=_int(entry.get("count")),
                users=_int(entry.get("unique_users")),
                chats=_int(entry.get("unique_chats")),
            )
    for entry in _items(client.get("/api/v1/analytics/tokens"), "models"):
        if entry.get("model_id"):
            stats = models.setdefault(str(entry["model_id"]), ModelStats())
            stats.input_tokens = _int(entry.get("input_tokens"))
            stats.output_tokens = _int(entry.get("output_tokens"))

    users: dict[str, UserStats] | None = None
    if per_user:
        users = {}
        skip = 0
        while True:
            page = client.get("/api/v1/analytics/users", {"metric": "tokens", "skip": skip, "limit": USER_PAGE})
            entries = list(_items(page, "users"))
            for entry in entries:
                # the entry also carries the user's email: deliberately not read
                user_id = str(entry.get("user_id") or "")
                users[user_id] = UserStats(
                    name=entry.get("name") if isinstance(entry.get("name"), str) else None,
                    responses=_int(entry.get("count")),
                    input_tokens=_int(entry.get("input_tokens")),
                    output_tokens=_int(entry.get("output_tokens")),
                )
            skip += len(entries)
            total = _int(page.get("total")) if isinstance(page, dict) else 0
            if len(entries) < USER_PAGE or skip >= total:
                break

    active = {}
    for window, seconds in ACTIVE_WINDOWS.items():
        page = client.get("/api/v1/analytics/users", {"start_date": int(now - seconds), "limit": 1})
        active[window] = _int(page.get("total")) if isinstance(page, dict) else 0

    return Snapshot(
        taken_at=now,
        version=version if isinstance(version, str) else None,
        chats=_int(summary.get("total_chats")),
        messages=_int(summary.get("total_messages")),
        models_used=_int(summary.get("total_models")),
        users_with_replies=_int(summary.get("total_users")),
        active_users=active,
        models=models,
        users=users,
    )


def stored_totals(snap: Snapshot) -> dict[Key, float]:
    """The stored totals the counters follow, keyed by (scope, id, kind)."""
    totals: dict[Key, float] = {}
    for model_id, m in snap.models.items():
        totals[("model", model_id, "responses")] = m.responses
        totals[("model", model_id, "input")] = m.input_tokens
        totals[("model", model_id, "output")] = m.output_tokens
    for user_id, u in (snap.users or {}).items():  # keyed by id: a renamed user keeps their counters
        totals[("user", user_id, "responses")] = u.responses
        totals[("user", user_id, "input")] = u.input_tokens
        totals[("user", user_id, "output")] = u.output_tokens
    return totals


class OpenWebUISource:
    """Background poller; ``snapshot()`` returns the latest reading or None."""

    def __init__(
        self,
        client: OpenWebUIClient,
        interval: float = 60.0,
        per_user: bool = True,
        messages: MessageStats | None = None,
    ) -> None:
        self.client = client
        self.interval = interval
        self.per_user = per_user
        self.messages = messages
        self._messages_failing = False
        self.counters = GrowthCounters()
        self.user_names: dict[str, str | None] = {}
        self.errors = 0
        self.last_duration = 0.0
        self._snapshot: Snapshot | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._failing = False
        self._thread = threading.Thread(target=self._run, name="open-webui-poller", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> Snapshot | None:
        with self._lock:
            return self._snapshot

    def poll_once(self) -> None:
        started = time.monotonic()
        try:
            snap = fetch(self.client, self.per_user)
        except ApiError as exc:
            self.errors += 1
            if not self._failing:
                log.warning("Open WebUI poll failed: %s (keeps retrying every %.0fs)", exc, self.interval)
            self._failing = True
            return
        finally:
            self.last_duration = time.monotonic() - started
        self.counters.update(stored_totals(snap))
        snap.counters = dict(self.counters.values)
        for user_id, user in (snap.users or {}).items():
            self.user_names[user_id] = user.name
        snap.user_names = dict(self.user_names)
        if self.messages is not None:
            snap.message_stats_ok = self._poll_messages(self.messages, snap)
            snap.message_stats = self.messages.snapshot()
            self.last_duration = time.monotonic() - started
        if self._failing:
            log.info("Open WebUI poll works again")
        self._failing = False
        with self._lock:
            self._snapshot = snap

    def _poll_messages(self, messages: MessageStats, snap: Snapshot) -> bool:
        try:
            messages.poll(sorted(snap.models), snap.taken_at)
        except ApiError as exc:
            if not self._messages_failing:
                log.warning("Open WebUI message stats failed: %s (keeps retrying)", exc)
            self._messages_failing = True
            return False
        if self._messages_failing:
            log.info("Open WebUI message stats work again")
        self._messages_failing = False
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:  # never let the poller thread die
                self.errors += 1
                log.exception("unexpected error while polling Open WebUI")
            self._stop.wait(self.interval)
