"""Against a real Open WebUI container: users, chats with token usage, a deleted chat.

    OWPE_OPENWEBUI_IMAGE=ghcr.io/open-webui/open-webui:v0.14.3 uv run pytest -m e2e

Everything is set up through Open WebUI's own API the way an admin would: sign up (the
first account is the admin), add a user, create an API key, then chats whose assistant
replies carry usage, as Open WebUI stores them after a model answered.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid

import pytest
from exporterproc import Exporter, free_port
from helpers import ROOT, value

IMAGE = os.environ.get("OWPE_OPENWEBUI_IMAGE", "")
DOCKER = os.environ.get("OWPE_DOCKER", "docker")
PASSWORD = "e2e-Passw0rd-not-secret!"

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not IMAGE, reason="set OWPE_OPENWEBUI_IMAGE to the Open WebUI image to test"),
    pytest.mark.skipif(shutil.which(DOCKER) is None, reason=f"{DOCKER} not installed"),
]


def docker(*args, check=True, timeout=600) -> subprocess.CompletedProcess:
    r = subprocess.run([DOCKER, *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise AssertionError(f"{DOCKER} {' '.join(args)} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r


class OpenWebUI:
    def __init__(self, url: str) -> None:
        self.url = url

    def call(self, method: str, path: str, token: str | None = None, body: dict | None = None):
        req = urllib.request.Request(self.url + path, method=method, data=json.dumps(body).encode() if body else None)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise AssertionError(f"{method} {path}: HTTP {e.code} {e.read()[:500]!r}") from None

    def chat(self, token: str, model: str, replies: list[tuple[int, int] | dict | None]) -> str:
        """A chat with one user message and assistant replies (input, output tokens; None: no usage)."""
        now, messages, parent = int(time.time()), {}, None
        for usage in replies:
            ask, answer = uuid.uuid4().hex, uuid.uuid4().hex
            messages[ask] = {
                "id": ask,
                "parentId": parent,
                "childrenIds": [answer],
                "role": "user",
                "content": "hello",
                "timestamp": now,
                "models": [model],
            }
            messages[answer] = {
                "id": answer,
                "parentId": ask,
                "childrenIds": [],
                "role": "assistant",
                "content": "e2e-secret-reply",
                "model": model,
                "timestamp": now,
                "done": True,
            }
            if isinstance(usage, dict):  # the provider's usage as Open WebUI stores it
                messages[answer]["usage"] = usage
            elif usage:
                messages[answer]["usage"] = {"input_tokens": usage[0], "output_tokens": usage[1]}
            parent = answer
        chat = {"title": "e2e", "models": [model], "history": {"messages": messages, "currentId": parent}}
        return self.call("POST", "/api/v1/chats/new", token, {"chat": chat})["id"]


@pytest.fixture(scope="module")
def owui():
    name = f"owpe-e2e-{uuid.uuid4().hex[:8]}"
    docker("run", "-d", "--name", name, "-p", "127.0.0.1::8080",
           "-e", "WEBUI_SECRET_KEY=e2e-not-secret", "-e", "ENABLE_API_KEYS=true",
           "-e", "ENABLE_OLLAMA_API=false", "-e", "ENABLE_OPENAI_API=false",
           # no embedding model download at startup
           "-e", "RAG_EMBEDDING_ENGINE=openai", "-e", "OFFLINE_MODE=true", "-e", "ENABLE_VERSION_UPDATE_CHECK=false",
           IMAGE)  # fmt: skip
    try:
        port = docker("port", name, "8080/tcp").stdout.split(":")[-1].strip()
        url = f"http://127.0.0.1:{port}"
        deadline = time.time() + 300
        while True:
            try:
                with urllib.request.urlopen(url + "/health", timeout=3) as r:
                    if r.status == 200:
                        break
            except OSError:
                pass
            if time.time() > deadline or not json.loads(docker("inspect", name).stdout)[0]["State"]["Running"]:
                raise AssertionError("Open WebUI did not start:\n" + docker("logs", name, check=False).stderr[-3000:])
            time.sleep(1)
        yield OpenWebUI(url)
    finally:
        docker("rm", "-f", name, check=False)


@pytest.fixture(scope="module")
def setup(owui):
    admin = owui.call(
        "POST", "/api/v1/auths/signup", body={"name": "Ada", "email": "ada@example.org", "password": PASSWORD}
    )
    assert admin["role"] == "admin"
    owui.call("POST", "/api/v1/auths/add", admin["token"],
              {"name": "Ben", "email": "ben@example.org", "password": PASSWORD, "role": "user"})  # fmt: skip
    ben = owui.call("POST", "/api/v1/auths/signin", body={"email": "ben@example.org", "password": PASSWORD})
    key = owui.call("POST", "/api/v1/auths/api_key", admin["token"])["api_key"]
    return {"admin": admin, "ben": ben, "key": key}


@pytest.fixture
def exporter(owui, setup):
    started: list[Exporter] = []

    def start(*args: str, key: str | None = None) -> Exporter:
        port = free_port()
        env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUNBUFFERED="1", OPENWEBUI_API_KEY=key or setup["key"])
        argv = ["--url", owui.url, "--listen-address", "127.0.0.1", "--port", str(port), "--interval", "5", *args]
        started.append(Exporter(argv, env, port))
        return started[-1]

    yield start
    for exp in started:
        exp.stop()


def up(text):
    return "openwebui_up 1.0" in text


def test_version(owui, setup, exporter):
    version = owui.call("GET", "/api/version")["version"]
    text = exporter().wait_for(up, timeout=30)
    assert value(text, "openwebui_info", version=version) == 1


def test_usage_counters_and_deletion(owui, setup, exporter):
    admin, ben = setup["admin"]["token"], setup["ben"]["token"]
    owui.chat(admin, "e2e-model-a", [(100, 20), (150, 30)])
    owui.chat(admin, "e2e-model-b", [None])  # a reply without usage: counted as response, no tokens
    doomed = owui.chat(ben, "e2e-model-a", [(10, 5)])

    exp = exporter("--user-label", "name")
    text = exp.wait_for(up, timeout=30)
    assert value(text, "openwebui_model_stored_tokens", model="e2e-model-a", type="input") == 260
    assert value(text, "openwebui_model_stored_tokens", model="e2e-model-a", type="output") == 55
    assert value(text, "openwebui_model_stored_responses", model="e2e-model-a") == 3
    assert value(text, "openwebui_model_stored_responses", model="e2e-model-b") == 1
    assert value(text, "openwebui_model_users", model="e2e-model-a") == 2
    assert value(text, "openwebui_user_stored_tokens", user="Ada", type="output") == 50
    assert value(text, "openwebui_user_stored_tokens", user="Ben", type="input") == 10
    assert value(text, "openwebui_users_active", window="24h") == 2
    assert value(text, "openwebui_model_tokens_total", model="e2e-model-a", type="input") == 0  # counters start at 0
    assert "ada@example.org" not in text and "ben@example.org" not in text  # email is never exported

    owui.chat(ben, "e2e-model-a", [(1000, 400)])
    text = exp.wait_for(lambda t: value(t, "openwebui_model_tokens_total", model="e2e-model-a", type="output") == 400)
    assert value(text, "openwebui_user_tokens_total", user="Ben", type="input") == 1000
    assert value(text, "openwebui_model_responses_total", model="e2e-model-a") == 1

    assert owui.call("DELETE", f"/api/v1/chats/{doomed}", ben) is True
    text = exp.wait_for(lambda t: value(t, "openwebui_model_stored_tokens", model="e2e-model-a", type="output") == 450)
    # the stored totals dropped, the counters did not
    assert value(text, "openwebui_model_tokens_total", model="e2e-model-a", type="output") == 400
    assert value(text, "openwebui_user_tokens_total", user="Ben", type="input") == 1000


def test_message_stats(owui, setup, exporter):
    admin = setup["admin"]["token"]
    exp = exporter("--message-stats")
    assert value(exp.wait_for(up, timeout=30), "openwebui_message_stats_up") == 1
    openrouter = {
        "prompt_tokens": 5000,
        "completion_tokens": 800,
        "prompt_tokens_details": {"cached_tokens": 4096},
        "completion_tokens_details": {"reasoning_tokens": 512},
    }
    ollama = {
        "prompt_eval_count": 1200,
        "eval_count": 300,
        "total_duration": 13_000_000_000,
        "load_duration": 1_000_000_000,
        "prompt_eval_duration": 2_000_000_000,
        "eval_duration": 10_000_000_000,
    }
    owui.chat(admin, "e2e-model-c", [openrouter])
    owui.chat(admin, "e2e-model-d", [ollama])

    def measured(t):
        return all(
            value(t, "openwebui_model_measured_responses_total", model=m) == 1 for m in ("e2e-model-c", "e2e-model-d")
        )

    text = exp.wait_for(measured, timeout=30)
    assert value(text, "openwebui_model_detail_tokens_total", model="e2e-model-c", type="cached") == 4096
    assert value(text, "openwebui_model_detail_tokens_total", model="e2e-model-c", type="reasoning") == 512
    assert value(text, "openwebui_model_tokens_total", model="e2e-model-c", type="input") == 5000
    assert value(text, "openwebui_response_output_tokens_per_second_sum", model="e2e-model-d") == 30
    assert value(text, "openwebui_response_first_token_seconds_sum", model="e2e-model-d") == 3
    assert value(text, "openwebui_response_duration_seconds_sum", model="e2e-model-d") == 13
    assert "e2e-secret-reply" not in exp.output() + text


def test_user_label_id(owui, setup, exporter):
    text = exporter("--user-label", "id").wait_for(up, timeout=30)
    assert f'user="{setup["admin"]["id"]}"' in text
    assert 'user="Ada"' not in text


def test_user_label_none(owui, setup, exporter):
    text = exporter("--user-label", "none").wait_for(up, timeout=30)
    assert "openwebui_user_" not in text
    assert value(text, "openwebui_users_active", window="24h") is not None


def test_non_admin_is_refused(owui, setup, exporter):
    # users may not create API keys by default (features.api_keys): a user's session token
    # authenticates the same way and gets the answer a user's key would get
    exp = exporter(key=setup["ben"]["token"])
    text = exp.wait_for(lambda t: "openwebui_poll_errors_total 1.0" in t, timeout=30)
    assert "openwebui_up 0.0" in text
    assert "HTTP 401" in exp.output() and "not an admin" in exp.output()
