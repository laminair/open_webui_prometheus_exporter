"""A fake Open WebUI: the analytics endpoints the exporter uses, computed from a list of
stored replies the way Open WebUI computes them (role assistant only; tokens only over
replies with usage; users ranked by tokens; ``total`` = users in the window).

    fake = FakeOpenWebUI().start()
    fake.add_reply("chat1", "u1", "llama3", input_tokens=10, output_tokens=20)
    ... fake.url ...
    fake.stop()

Run standalone (for the container tests): python tests/fakeowui.py <port> <api key>
"""

from __future__ import annotations

import itertools
import json
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

API_KEY = "sk-test-0123456789"


@dataclass
class Reply:
    id: int
    chat_id: str
    user_id: str | None
    model_id: str | None
    input_tokens: int | None  # None: the reply has no usage (yet)
    output_tokens: int | None
    created_at: int
    updated_at: int = 0
    extra: dict = field(default_factory=dict)  # further usage fields as the provider reported them
    content: str = "secret reply text"


class FakeOpenWebUI:
    def __init__(self, api_key: str = API_KEY, version: str = "0.14.3") -> None:
        self.api_key = api_key
        self.version = version
        self.replies: list[Reply] = []
        self.users: dict[str, tuple[str | None, str]] = {}  # id -> (name, email)
        self.model_names: dict[str, str] = {}
        self.status: int | None = None  # answer every request with this HTTP status
        self.overrides: dict[str, Any] = {}  # path -> JSON to return instead
        self.requests: list[tuple[str, dict]] = []  # (path, query)
        self.lock = threading.Lock()
        self._ids = itertools.count(1)
        self._server: ThreadingHTTPServer | None = None

    # --- data --------------------------------------------------------------------------
    def add_user(self, user_id: str, name: str | None, email: str | None = None) -> None:
        self.users[user_id] = (name, email or f"{user_id}@example.org")

    def add_reply(
        self,
        chat_id: str,
        user_id: str | None,
        model_id: str | None,
        input_tokens: int | None = 0,
        output_tokens: int | None = 0,
        created_at: float | None = None,
        model_name: str | None = None,
        usage: dict | None = None,
        updated_at: float | None = None,
    ) -> Reply:
        if user_id and user_id not in self.users:
            self.add_user(user_id, user_id.capitalize())
        if model_id and model_name:
            self.model_names[model_id] = model_name
        reply = Reply(
            next(self._ids),
            chat_id,
            user_id,
            model_id,
            input_tokens,
            output_tokens,
            int(time.time() if created_at is None else created_at),
        )
        reply.updated_at = int(time.time() if updated_at is None else updated_at)  # saved now
        reply.extra = dict(usage or {})
        with self.lock:
            self.replies.append(reply)
        return reply

    def finish(self, reply: Reply, input_tokens: int, output_tokens: int, usage: dict | None = None) -> None:
        """Usage arrives when the reply finishes; created_at stays the start time."""
        with self.lock:
            reply.input_tokens, reply.output_tokens = input_tokens, output_tokens
            reply.extra = dict(usage or {})
            reply.updated_at = int(time.time())

    def delete_chat(self, chat_id: str) -> None:
        with self.lock:
            self.replies = [r for r in self.replies if r.chat_id != chat_id]

    # --- aggregates as in open_webui/models/chat_messages.py ---------------------------
    def _window(self, q: dict) -> list[Reply]:
        start, end = int(q.get("start_date", 0) or 0), int(q.get("end_date", 0) or 0)
        with self.lock:
            return [
                r for r in self.replies if (not start or r.created_at >= start) and (not end or r.created_at <= end)
            ]

    def summary(self, q: dict) -> dict:
        rs = self._window(q)
        users = {r.user_id for r in rs if r.user_id}
        return {
            "total_messages": sum(1 for r in rs if r.model_id),
            "total_chats": len({r.chat_id for r in rs}),
            "total_models": len({r.model_id for r in rs if r.model_id}),
            "total_users": len(users) + (1 if any(r.user_id is None for r in rs) else 0),
        }

    def models(self, q: dict) -> dict:
        out: dict[str, dict] = {}
        for r in self._window(q):
            if r.model_id:
                m = out.setdefault(r.model_id, {"count": 0, "users": set(), "chats": set()})
                m["count"] += 1
                m["users"].add(r.user_id)
                m["chats"].add(r.chat_id)
        return {
            "models": [
                {
                    "model_id": mid,
                    "name": self.model_names.get(mid),
                    "count": m["count"],
                    "unique_users": len(m["users"]),
                    "unique_chats": len(m["chats"]),
                }
                for mid, m in sorted(out.items(), key=lambda x: -x[1]["count"])
            ]
        }

    def tokens(self, q: dict) -> dict:
        out: dict[str, dict] = {}
        for r in self._window(q):
            if r.model_id and r.input_tokens is not None:
                m = out.setdefault(r.model_id, {"input_tokens": 0, "output_tokens": 0, "message_count": 0})
                m["input_tokens"] += r.input_tokens
                m["output_tokens"] += r.output_tokens or 0
                m["message_count"] += 1
        models = [
            {"model_id": mid, **m, "total_tokens": m["input_tokens"] + m["output_tokens"]} for mid, m in out.items()
        ]
        models.sort(key=lambda m: -m["total_tokens"])
        tin, tout = sum(m["input_tokens"] for m in models), sum(m["output_tokens"] for m in models)
        return {
            "models": models,
            "total_input_tokens": tin,
            "total_output_tokens": tout,
            "total_tokens": tin + tout,
        }

    def user_analytics(self, q: dict) -> dict:
        usage: dict[str | None, dict] = {}
        for r in self._window(q):
            u = usage.setdefault(r.user_id, {"input_tokens": 0, "output_tokens": 0, "message_count": 0})
            u["message_count"] += 1
            if r.user_id is not None and r.input_tokens is not None:
                u["input_tokens"] += r.input_tokens
                u["output_tokens"] += r.output_tokens or 0
        for u in usage.values():
            u["total_tokens"] = u["input_tokens"] + u["output_tokens"]
        metric = q.get("metric", "messages")
        ranked = sorted(
            usage,
            key=lambda uid: (
                -usage[uid]["total_tokens"] if metric == "tokens" else -usage[uid]["message_count"],
                -usage[uid]["message_count"],
                uid or "",
            ),
        )
        skip, limit = int(q.get("skip", 0)), int(q.get("limit", 50))
        users = []
        for uid in ranked[skip : skip + limit]:
            name, email = self.users.get(uid or "", (None, None))
            u = usage[uid]
            users.append(
                {
                    "user_id": uid,
                    "name": name,
                    "email": email,
                    "count": u["message_count"],
                    "input_tokens": u["input_tokens"],
                    "output_tokens": u["output_tokens"],
                    "total_tokens": u["total_tokens"],
                }
            )
        return {"users": users, "total": len(usage)}

    def messages(self, q: dict) -> list[dict]:
        """/api/v1/analytics/messages?model_id=...: whole messages, newest first, at most 100."""
        if "model_id" not in q:
            return []
        limit = int(q.get("limit", 50))
        if limit > 100:
            raise ValueError("limit > 100")
        rs = [r for r in self._window(q) if r.model_id == q["model_id"]]
        rs.sort(key=lambda r: (-r.created_at, r.id))
        skip = int(q.get("skip", 0))
        out = []
        for r in rs[skip : skip + limit]:
            usage = None
            if r.input_tokens is not None:
                usage = {"input_tokens": r.input_tokens, "output_tokens": r.output_tokens or 0, **r.extra}
            out.append(
                {
                    "id": f"m{r.id}",
                    "chat_id": r.chat_id,
                    "user_id": r.user_id,
                    "role": "assistant",
                    "parent_id": None,
                    "content": r.content,
                    "output": [{"type": "message", "content": r.content}],
                    "model_id": r.model_id,
                    "done": r.input_tokens is not None,
                    "usage": usage,
                    "created_at": r.created_at,
                    "updated_at": r.updated_at,
                }
            )
        return out

    # --- HTTP --------------------------------------------------------------------------
    def handle(self, path: str, query: dict, auth: str | None) -> tuple[int, Any]:
        self.requests.append((path, query))
        if self.status:
            return self.status, {"detail": "forced"}
        if path in self.overrides:
            return 200, self.overrides[path]
        if path == "/api/version":
            return 200, {"version": self.version, "deployment_id": ""}
        if auth != f"Bearer {self.api_key}":
            return 401, {"detail": "Not authenticated"}
        routes = {
            "/api/v1/analytics/summary": self.summary,
            "/api/v1/analytics/models": self.models,
            "/api/v1/analytics/tokens": self.tokens,
            "/api/v1/analytics/users": self.user_analytics,
            "/api/v1/analytics/messages": self.messages,
        }
        if path not in routes:
            return 404, {"detail": "Not Found"}
        try:
            return 200, routes[path](query)
        except ValueError as exc:  # Open WebUI answers invalid parameters with 422
            return 422, {"detail": str(exc)}

    def start(self, port: int = 0, host: str = "127.0.0.1") -> FakeOpenWebUI:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                url = urllib.parse.urlsplit(self.path)
                query = dict(urllib.parse.parse_qsl(url.query))
                status, body = fake.handle(url.path, query, self.headers.get("Authorization"))
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return self

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()


def seed(fake: FakeOpenWebUI) -> FakeOpenWebUI:
    """A small, neutral data set: three users, three models, one reply without usage."""
    now = time.time()
    fake.add_user("u-alice", "Alice")
    fake.add_user("u-bob", "Bob")
    fake.add_user("u-carol", "Carol")
    fake.add_reply("c1", "u-alice", "llama3.2:3b", 120, 340, now - 600, model_name="Llama 3.2 3B")
    fake.add_reply("c1", "u-alice", "llama3.2:3b", 200, 150, now - 500)
    fake.add_reply("c2", "u-bob", "gpt-4o-mini", 50, 400, now - 2 * 86400, model_name="GPT-4o mini")
    fake.add_reply("c3", "u-carol", "claude-sonnet", 1000, 2000, now - 10 * 86400)
    fake.add_reply("c3", "u-carol", "claude-sonnet", None, None, now - 10 * 86400)  # no usage
    return fake


if __name__ == "__main__":  # standalone for the container tests
    server = seed(FakeOpenWebUI(api_key=sys.argv[2] if len(sys.argv) > 2 else API_KEY))
    server.start(port=int(sys.argv[1]) if len(sys.argv) > 1 else 0, host="0.0.0.0")
    print(f"fake Open WebUI on port {server.port}", flush=True)
    threading.Event().wait()
