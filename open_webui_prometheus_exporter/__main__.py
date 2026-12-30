"""open-webui-prometheus-exporter: Open WebUI usage (tokens, replies, users per model) for Prometheus.

The API key is read from OPENWEBUI_API_KEY or from --api-key-file (never pass it on the
command line, where other users can see it). It must belong to an admin.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import signal
import sys
import threading

from prometheus_client import REGISTRY, start_http_server

from . import __version__
from .client import OpenWebUIClient
from .collector import USER_LABELS, OpenWebUICollector
from .messages import MessageStats
from .source import OpenWebUISource

log = logging.getLogger("open_webui_prometheus_exporter")
DEFAULT_PORT = 10069


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    # no abbreviations: "--api-key sk-..." must fail instead of being read as --api-key-file
    parser = argparse.ArgumentParser(prog="open-webui-prometheus-exporter", description=__doc__, allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--url",
        default=os.environ.get("OPENWEBUI_URL", "http://localhost:8080"),
        help="address of Open WebUI (default: $OPENWEBUI_URL or http://localhost:8080)",
    )
    parser.add_argument(
        "--api-key-file", help="file that contains the API key of an admin (default: $OPENWEBUI_API_KEY)"
    )
    parser.add_argument("--listen-address", default="0.0.0.0", help="address to listen on (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port for /metrics (default: {DEFAULT_PORT})")
    parser.add_argument(
        "--interval", type=float, default=60.0, help="seconds between polls of Open WebUI, at least 5 (default: 60)"
    )
    parser.add_argument(
        "--max-age",
        type=float,
        default=None,
        help="readings older than this many seconds are not exported; openwebui_up becomes 0 (default: 3 x --interval)",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds (default: 30)")
    parser.add_argument(
        "--user-label",
        choices=USER_LABELS,
        default=os.environ.get("OPENWEBUI_USER_LABEL", "name"),
        help="per-user metrics labelled by display name, by user id, or none at all "
        "(default: $OPENWEBUI_USER_LABEL or name). Email addresses are never exported.",
    )
    parser.add_argument(
        "--message-stats",
        action="store_true",
        default=os.environ.get("OPENWEBUI_MESSAGE_STATS", "").strip().lower() in ("1", "true", "yes", "on"),
        help="also read recent replies through Open WebUI's message API for cached/reasoning tokens, latency and "
        "generation speed. That API returns the reply text too: the exporter reads only the numbers and never "
        "stores, logs or exports text (default: $OPENWEBUI_MESSAGE_STATS or off)",
    )
    parser.add_argument(
        "--message-lookback",
        type=float,
        default=3600.0,
        help="--message-stats: replies started this many seconds ago are still checked for usage, i.e. the longest "
        "reply that is still counted (default: 3600)",
    )
    parser.add_argument("--ca-file", help="CA certificate(s) to verify an https:// Open WebUI with")
    parser.add_argument(
        "--insecure-skip-tls-verify", action="store_true", help="do not verify the TLS certificate (not recommended)"
    )
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"], type=str.upper)
    args = parser.parse_args(argv)
    # NaN passes every comparison below (nan < 5 is False) and inf slips past the
    # positivity checks; either would break the poller (a NaN interval makes
    # Event.wait return at once, so it would poll in a busy loop).
    for name in ("interval", "max_age", "timeout", "message_lookback"):
        value = getattr(args, name)
        if value is not None and not math.isfinite(value):
            parser.error(f"--{name.replace('_', '-')} must be a finite number")
    if args.interval < 5:
        parser.error("--interval must be at least 5 seconds")
    if args.max_age is None:
        args.max_age = 3 * args.interval
    if args.max_age <= 0 or args.timeout <= 0:
        parser.error("--max-age and --timeout must be positive")
    if args.message_lookback < 2 * args.interval:
        parser.error("--message-lookback must be at least twice --interval")
    if not 0 < args.port < 65536:
        parser.error("--port must be between 1 and 65535")
    if not args.url.startswith(("http://", "https://")):
        parser.error("--url must start with http:// or https://")
    return args


def read_api_key(args: argparse.Namespace) -> str:
    if args.api_key_file:
        try:
            with open(args.api_key_file, encoding="utf-8") as f:
                key = f.read().strip()
        except OSError as exc:
            sys.exit(f"cannot read --api-key-file: {exc}")
    else:
        key = os.environ.get("OPENWEBUI_API_KEY", "").strip()
    if not key:
        sys.exit("no API key: set OPENWEBUI_API_KEY or use --api-key-file (key of an Open WebUI admin)")
    return key


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    client = OpenWebUIClient(
        args.url,
        read_api_key(args),
        timeout=args.timeout,
        verify_tls=not args.insecure_skip_tls_verify,
        ca_file=args.ca_file,
    )
    messages = MessageStats(client, lookback=args.message_lookback) if args.message_stats else None
    source = OpenWebUISource(client, interval=args.interval, per_user=args.user_label != "none", messages=messages)
    REGISTRY.register(OpenWebUICollector(source, max_age=args.max_age, user_label=args.user_label))
    try:
        start_http_server(args.port, addr=args.listen_address)
    except OSError as exc:
        log.error("cannot listen on %s:%d: %s", args.listen_address, args.port, exc)
        sys.exit(1)
    log.info(
        "open-webui-prometheus-exporter %s listening on %s:%d, polling %s every %.0fs (user labels: %s, "
        "message stats: %s)",
        __version__,
        args.listen_address,
        args.port,
        args.url,
        args.interval,
        args.user_label,
        "on" if args.message_stats else "off",
    )
    source.start()

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    source.stop()
    log.info("stopped")


if __name__ == "__main__":
    main()
