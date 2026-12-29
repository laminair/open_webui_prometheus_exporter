"""The Docker image, built and run for real.

    docker build --load -t owpe:test .
    OWPE_IMAGE=owpe:test uv run pytest -m docker

With Podman: podman build --format docker ..., then OWPE_DOCKER=podman (its Docker API
drops healthchecks).

The exporter container talks to a fake Open WebUI (tests/fakeowui.py, run with the same
image's Python) on a private Docker network.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.request
import uuid

import pytest
from fakeowui import API_KEY
from helpers import ROOT, TESTS, value

IMAGE = os.environ.get("OWPE_IMAGE", "")
DOCKER = os.environ.get("OWPE_DOCKER", "docker")
MODULE = "open_webui_prometheus_exporter"

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(not IMAGE, reason="set OWPE_IMAGE to the image to test"),
    pytest.mark.skipif(shutil.which(DOCKER) is None, reason=f"{DOCKER} not installed"),
]


def docker(*args, check=True, timeout=120) -> subprocess.CompletedProcess:
    r = subprocess.run([DOCKER, *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise AssertionError(f"{DOCKER} {' '.join(args)} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r


def python(script: str) -> str:
    return docker("run", "--rm", "--entrypoint", "python3", IMAGE, "-c", script).stdout.strip()


class Container:
    def __init__(self, name: str) -> None:
        self.name = name

    def inspect(self) -> dict:
        return json.loads(docker("inspect", self.name).stdout)[0]

    def metrics(self) -> str:
        ports = self.inspect()["NetworkSettings"]["Ports"]
        (binding,) = next(v for v in ports.values() if v)
        with urllib.request.urlopen(f"http://127.0.0.1:{binding['HostPort']}/metrics", timeout=3) as r:
            return r.read().decode()

    def wait_for(self, predicate, timeout=30.0) -> str:
        deadline, last = time.time() + timeout, ""
        while time.time() < deadline:
            if not self.inspect()["State"]["Running"]:
                raise AssertionError(f"container stopped:\n{self.logs()}")
            try:
                last = self.metrics()
                if predicate(last):
                    return last
            except (OSError, StopIteration, ValueError):
                pass
            time.sleep(0.25)
        raise AssertionError(f"condition not met in {timeout}s. Last scrape:\n{last[:1500]}\nLogs:\n{self.logs()}")

    def health(self) -> str:
        return self.inspect()["State"].get("Health", {}).get("Status", "none")

    def wait_health(self, status: str, timeout=60.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.health() == status:
                return
            time.sleep(0.5)
        health = self.inspect()["State"].get("Health", {})
        raise AssertionError(f"health is {self.health()!r}, wanted {status!r}: {health.get('Log', [])[-3:]}")

    def wait_probe_fails(self, timeout=30.0) -> str:
        """The health probe fails (Docker then reports unhealthy; Podman stays "starting"
        while the container has never been healthy)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            log = self.inspect()["State"].get("Health", {}).get("Log") or []
            if len(log) >= 2 and all(e["ExitCode"] != 0 for e in log[-2:]) and self.health() != "healthy":
                return log[-1]["Output"]
            time.sleep(0.5)
        raise AssertionError(f"health probe does not fail: {self.inspect()['State'].get('Health')}")

    def logs(self) -> str:
        r = docker("logs", self.name, check=False)
        return r.stdout + r.stderr


@pytest.fixture
def net():
    """A private network with the fake Open WebUI reachable as http://fake:8080."""
    tag = uuid.uuid4().hex[:8]
    network, fake = f"owpe-test-{tag}", f"owpe-fake-{tag}"
    docker("network", "create", network)
    docker(
        "run",
        "-d",
        "--name",
        fake,
        "--network",
        network,
        "--network-alias",
        "fake",
        "-v",
        f"{TESTS}:/tests:ro",
        "--entrypoint",
        "python3",
        IMAGE,
        "/tests/fakeowui.py",
        "8080",
    )
    names = [fake]

    class Net:
        name = network
        fake_container = Container(fake)

        def run(self, *args, docker_args=(), env=None, key=API_KEY):
            name = f"owpe-test-{uuid.uuid4().hex[:8]}"
            env = {"OPENWEBUI_URL": "http://fake:8080", **({"OPENWEBUI_API_KEY": key} if key else {}), **(env or {})}
            cmd = [
                "run",
                "-d",
                "--name",
                name,
                "--network",
                network,
                "-p",
                "127.0.0.1::10069",
                "-p",
                "127.0.0.1::9300",
                "--health-interval",
                "1s",
                "--health-start-period",
                "0s",
                "--health-retries",
                "2",
            ]
            for k, v in env.items():
                cmd += ["-e", f"{k}={v}"]
            docker(*cmd, *docker_args, IMAGE, "--interval", "5", *args)
            names.append(name)
            return Container(name)

    deadline = time.time() + 30
    while "fake Open WebUI on port" not in Container(fake).logs():
        assert time.time() < deadline, Container(fake).logs()
        time.sleep(0.2)
    yield Net()
    for name in names:
        docker("rm", "-f", name, check=False)
    docker("network", "rm", network, check=False)


def up(text):
    return "openwebui_up 1.0" in text


# --- image contents -------------------------------------------------------------------


def test_metadata():
    info = json.loads(docker("image", "inspect", IMAGE).stdout)[0]
    cfg = info["Config"]
    assert cfg["Entrypoint"] == ["python3", "-m", MODULE]
    assert cfg["User"] not in ("", "0", "root", "0:0"), "image must not run as root by default"
    assert "10069/tcp" in cfg["ExposedPorts"]
    healthcheck = cfg.get("Healthcheck") or info.get("Healthcheck")  # Podman: top level
    assert healthcheck["Test"] == ["CMD", "python3", "-m", f"{MODULE}.healthcheck"]
    assert cfg["Labels"]["org.opencontainers.image.licenses"] == "AGPL-3.0-only"
    assert info["Architecture"] in ("arm64", "amd64")


def test_version_matches_package():
    import tomllib  # Python 3.11+ (the docker CI job)

    expected = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert docker("run", "--rm", IMAGE, "--version").stdout.strip() == f"open-webui-prometheus-exporter {expected}"


def test_help():
    assert "--user-label" in docker("run", "--rm", IMAGE, "--help").stdout


def test_no_build_leftovers():
    assert python("import os, shutil; print(os.path.exists('/src'), shutil.which('gcc'), os.getcwd())").split() == [
        "False",
        "None",
        "/",
    ]


def test_no_shell_or_package_manager():
    """Distroless: Python only, nothing to run commands with."""
    tools = ("sh", "bash", "busybox", "apt", "apt-get", "pip", "pip3")
    assert python(f"import shutil; print([t for t in {tools!r} if shutil.which(t)])") == "[]"
    assert docker("run", "--rm", "--entrypoint", "sh", IMAGE, "-c", "true", check=False).returncode != 0


def test_runs_as_non_root_by_default():
    assert python("import os; print(os.getuid())") != "0"


def test_image_size():
    size = json.loads(docker("image", "inspect", IMAGE).stdout)[0]["Size"]
    assert size < 120 * 1024 * 1024, f"{size / 1e6:.0f} MB"


def test_no_api_key_exits():
    r = docker("run", "--rm", IMAGE, check=False)
    assert r.returncode == 1
    assert "no API key" in r.stderr


# --- running --------------------------------------------------------------------------


def test_serves_metrics(net):
    c = net.run()
    text = c.wait_for(up)
    assert value(text, "openwebui_model_stored_tokens", model="llama3.2:3b", type="output") > 0
    assert value(text, "openwebui_user_stored_responses", user="Alice") > 0
    assert "listening on 0.0.0.0:10069" in c.logs()
    assert API_KEY not in c.logs()
    c.wait_health("healthy")


@pytest.mark.parametrize("mode", ["id", "none"])
def test_user_label_from_environment(net, mode):
    text = net.run(env={"OPENWEBUI_USER_LABEL": mode}).wait_for(up)
    assert 'user="Alice"' not in text
    assert ('user="u-alice"' in text) is (mode == "id")


def test_api_key_file_as_secret(net, tmp_path):
    key = tmp_path / "key"
    key.write_text(API_KEY + "\n")
    key.chmod(0o644)
    c = net.run("--api-key-file", "/run/secrets/key", key=None, docker_args=["-v", f"{key}:/run/secrets/key:ro"])
    c.wait_for(up)


def test_wrong_api_key(net):
    c = net.run(key="sk-wrong")
    text = c.wait_for(lambda t: "openwebui_up 0.0" in t and "openwebui_poll_errors_total 1.0" in t)
    assert "openwebui_up 0.0" in text
    assert "missing, wrong or expired" in c.logs()
    assert "sk-wrong" not in c.logs()
    assert "openwebui_up 0" in c.wait_probe_fails()


def test_healthcheck_follows_open_webui(net):
    c = net.run("--max-age", "6")
    c.wait_health("healthy")
    docker("stop", "-t", "1", net.fake_container.name)  # Open WebUI goes away
    c.wait_for(lambda t: "openwebui_up 0.0" in t)
    c.wait_health("unhealthy")
    assert c.inspect()["State"]["Running"]  # stays up and recovers by itself
    docker("start", net.fake_container.name)
    c.wait_for(up)
    c.wait_health("healthy")
    assert "works again" in c.logs()


def test_healthcheck_with_other_port(net):
    net.run("--port", "9300").wait_health("healthy")


def test_hardened_runtime(net):
    """Read-only root filesystem, no capabilities, no new privileges, nobody user."""
    c = net.run(
        docker_args=["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "65534:65534"]
    )
    c.wait_for(up)
    c.wait_health("healthy")


def test_graceful_stop(net):
    c = net.run()
    c.wait_for(up)
    started = time.time()
    docker("stop", "-t", "10", c.name)
    assert time.time() - started < 5, "SIGTERM not handled (docker had to kill)"
    assert c.inspect()["State"]["ExitCode"] == 0
