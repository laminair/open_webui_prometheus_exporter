"""Container healthcheck: healthy when the exporter answers and its last poll is fresh.

    python3 -m open_webui_prometheus_exporter.healthcheck

Port and address are read from the exporter's own command line (PID 1 in a container).
"""

from __future__ import annotations

import sys
import urllib.request

from .__main__ import parse_args

NAMES = ("open-webui-prometheus-exporter", "open_webui_prometheus_exporter")


def target(argv: list[str]) -> str:
    """URL of /metrics for an exporter started with `argv` (arguments only)."""
    args = parse_args(argv)
    host = args.listen_address
    if host in ("0.0.0.0", "", "::"):
        host = "127.0.0.1"
    elif ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{args.port}/metrics"


def exporter_argv(cmdline: bytes) -> list[str]:
    """Arguments of the exporter from a /proc/<pid>/cmdline (program name dropped)."""
    parts = [p.decode() for p in cmdline.split(b"\0") if p]
    for i, part in enumerate(parts):
        if part.endswith(NAMES[0]) or part == NAMES[1]:
            return parts[i + 1 :]
    return []


def main(pid: int = 1) -> int:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            url = target(exporter_argv(f.read()))
        with urllib.request.urlopen(url, timeout=4) as r:
            healthy = any(line == b"openwebui_up 1.0" for line in r.read().splitlines())
    except (OSError, SystemExit) as exc:
        print(f"unhealthy: {exc}", file=sys.stderr)
        return 1
    if not healthy:
        print("unhealthy: no fresh reading from Open WebUI (openwebui_up 0)", file=sys.stderr)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
