# Open WebUI Prometheus Exporter

Prometheus metrics for [Open WebUI](https://github.com/open-webui/open-webui) usage: tokens
and replies per model and per user, active users, chats. With a Grafana dashboard.

- **No chat content.** By default the exporter only calls Open WebUI's admin *analytics*
  endpoints, which return numbers aggregated in Open WebUI's database. It never reads a
  chat. The opt-in [message statistics](#message-statistics-opt-in) (cached and reasoning
  tokens, latency, generation speed) need an endpoint that also returns the reply text;
  the exporter reads only the numbers from it.
- **No email addresses.** Users are labelled by display name, by user id, or not at all
  (`--user-label name|id|none`). The analytics API returns emails too; the exporter drops
  them on arrival.
- **Counters that don't go down when people delete chats** (see [Counters](#counters)).
- One dependency (`prometheus-client`), small distroless container image, runs as non-root.

Not affiliated with the Open WebUI project.

## Requirements

- Open WebUI with the analytics API (`/api/v1/analytics/*`); tested with 0.14.3 and the
  latest release in CI.
- An **API key of an admin** (the analytics endpoints are admin-only):
  1. API keys must be enabled: `ENABLE_API_KEYS=true` (or Admin Settings → General →
     Enable API Keys). If you use `ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS`, add
     `/api/v1/analytics` to `API_KEYS_ALLOWED_ENDPOINTS`.
  2. As an admin: Settings → Account → API Keys → create. Open WebUI shows the key only
     once, and since 0.14 asks you to confirm your sign-in first.

  Consider a dedicated admin account for the exporter, so the key can be revoked on its own.

## Installation

### Docker

```bash
docker run -d --name open-webui-exporter --restart unless-stopped \
    -p 10069:10069 \
    -e OPENWEBUI_URL=http://open-webui:8080 \
    -e OPENWEBUI_API_KEY=sk-... \
    ghcr.io/laminair/open-webui-prometheus-exporter:latest
```

Images for amd64 and arm64. Tags: `0.1.0` (fixed), `0.1` (patch releases), `latest`.
Releases carry build provenance
(`gh attestation verify oci://ghcr.io/laminair/open-webui-prometheus-exporter:latest --owner laminair`)
and an SBOM on the GitHub release.

docker compose, next to Open WebUI, with the key in a file instead of the environment:

```yaml
services:
  open-webui-exporter:
    image: ghcr.io/laminair/open-webui-prometheus-exporter:latest
    restart: unless-stopped
    command: ["--url", "http://open-webui:8080", "--api-key-file", "/run/secrets/openwebui_api_key"]
    secrets: [openwebui_api_key]
    ports: ["10069:10069"]
secrets:
  openwebui_api_key:
    file: ./openwebui_api_key.txt
```

### pip / systemd

```bash
python3 -m venv /opt/open-webui-exporter
/opt/open-webui-exporter/bin/pip install open-webui-prometheus-exporter
```

```ini
# /etc/systemd/system/open-webui-exporter.service
[Unit]
Description=Open WebUI Prometheus exporter
After=network-online.target

[Service]
DynamicUser=yes
LoadCredential=api-key:/etc/open-webui-exporter/api-key
ExecStart=/opt/open-webui-exporter/bin/open-webui-prometheus-exporter \
    --url http://127.0.0.1:8080 --api-key-file ${CREDENTIALS_DIRECTORY}/api-key
Restart=on-failure
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true

[Install]
WantedBy=multi-user.target
```

### Options

```
open-webui-prometheus-exporter [--url URL] [--api-key-file FILE] [--listen-address 0.0.0.0]
                               [--port 10069] [--interval 60] [--max-age 3x interval]
                               [--timeout 30] [--user-label name|id|none]
                               [--message-stats] [--message-lookback 3600]
                               [--ca-file FILE] [--insecure-skip-tls-verify] [--log-level INFO]
```

| Option | Default | Meaning |
|---|---|---|
| `--url` | `$OPENWEBUI_URL` or `http://localhost:8080` | Address of Open WebUI (`https://` works; see `--ca-file`) |
| `--api-key-file` | `$OPENWEBUI_API_KEY` | File with the admin API key. There is deliberately no option for the key itself (command lines are visible to other users) |
| `--port` | `10069` | Port for `/metrics` |
| `--interval` | `60` | Seconds between polls (at least 5). Each poll runs a few aggregate queries in Open WebUI's database |
| `--max-age` | 3 × interval | Older readings are not exported and `openwebui_up` becomes 0 |
| `--user-label` | `$OPENWEBUI_USER_LABEL` or `name` | Per-user metrics labelled by display name, by user id, or `none` (no per-user metrics) |
| `--message-stats` | `$OPENWEBUI_MESSAGE_STATS` or off | Also read recent replies for [message statistics](#message-statistics-opt-in) |
| `--message-lookback` | `3600` | Message statistics: replies started this many seconds ago are still checked (the longest reply that is still counted) |
| `--ca-file` | system CAs | CA certificate(s) for an `https://` Open WebUI with a private CA |
| `--insecure-skip-tls-verify` | off | Do not verify the TLS certificate |

## Prometheus

```yaml
scrape_configs:
  - job_name: openwebui
    static_configs:
      - targets: ["exporter.example:10069"]
```

Useful queries:

```promql
sum by (model) (increase(openwebui_model_tokens_total[1d]))     # tokens per model per day
sum by (user) (increase(openwebui_user_tokens_total[7d]))       # tokens per user per week
sum by (model) (rate(openwebui_model_responses_total[1h])) * 3600   # replies per hour
openwebui_users_active{window="24h"}                            # daily active users
sum by (type) (rate(openwebui_model_tokens_total[5m]))          # tokens per second, input / output
```

With `--message-stats`:

```promql
sum(rate(openwebui_model_detail_tokens_total{type="cached"}[1h]))
  / sum(rate(openwebui_model_tokens_total{type="input"}[1h]))   # share of input tokens from the cache
histogram_quantile(0.9, sum by (le, model) (rate(openwebui_response_duration_seconds_bucket[1h])))  # p90 latency
histogram_quantile(0.5, sum by (le, model) (rate(openwebui_response_output_tokens_per_second_bucket[1h])))  # median generation speed
```

Alerts:

```yaml
- alert: OpenWebUIExporterNoData   # Open WebUI unreachable, key revoked, ...
  expr: openwebui_up == 0
  for: 10m
```

## Metrics

All metrics start with `openwebui_`. `model` is Open WebUI's model id, `type` is `input`
or `output`, `user` follows `--user-label`.

| Metric | Labels | Meaning |
|---|---|---|
| `openwebui_up` | | 1 if the last poll is recent and succeeded |
| `openwebui_info` | version | Open WebUI version |
| `openwebui_exporter_info` | version | Version of this exporter |
| `openwebui_poll_errors_total` | | Failed polls |
| `openwebui_poll_duration_seconds` | | Duration of the last poll |
| `openwebui_last_poll_success_timestamp_seconds` | | Time of the last successful poll |
| `openwebui_model_tokens_total` | model, type | Tokens since the exporter started; never decreases |
| `openwebui_model_responses_total` | model | Assistant replies since the exporter started; never decreases |
| `openwebui_model_stored_tokens` | model, type | Tokens of the replies stored now (drops when chats are deleted) |
| `openwebui_model_stored_responses` | model | Replies stored now |
| `openwebui_model_users` / `openwebui_model_chats` | model | Users / chats with stored replies of the model |
| `openwebui_model_info` | model, name | Display name of a model, where it differs from the id |
| `openwebui_user_tokens_total` | user, type | Tokens per user since the exporter started; never decreases |
| `openwebui_user_responses_total` | user | Replies per user since the exporter started; never decreases |
| `openwebui_user_stored_tokens` | user, type | Tokens of the user's replies stored now |
| `openwebui_user_stored_responses` | user | The user's replies stored now |
| `openwebui_users_active` | window | Users who got a reply within `1h`, `24h`, `7d`, `30d` |
| `openwebui_users_with_replies` | | Users with at least one stored reply |
| `openwebui_chats` | | Chats with at least one stored reply |
| `openwebui_stored_responses` | | Assistant replies stored now |
| `openwebui_models_used` | | Models with at least one stored reply |

With `--message-stats` (see below):

| Metric | Labels | Meaning |
|---|---|---|
| `openwebui_message_stats_up` | | 1 if the last reading of the message API succeeded |
| `openwebui_model_detail_tokens_total` | model, type | `cached` (input tokens read from the provider's prompt cache), `cache_write` (written to it), `reasoning` (part of the output) |
| `openwebui_model_measured_responses_total` | model | Replies read by the message statistics |
| `openwebui_response_duration_seconds` | model | Histogram: time from the start of a reply to its end |
| `openwebui_response_first_token_seconds` | model | Histogram: time until the first output token, including model load (Ollama, llama.cpp) |
| `openwebui_response_output_tokens_per_second` | model | Histogram: generation speed (Ollama, llama.cpp) |

Tokens are those Open WebUI recorded from the providers' answers (Admin Panel → Analytics
shows the same numbers); replies without usage information count as replies, not tokens.

### Counters

Open WebUI's analytics are totals over the replies stored *right now*: they go down when
someone deletes a chat. Those are the `*_stored_*` gauges. The `*_total` counters are built
by the exporter: every poll adds how much a stored total grew since the previous poll; a
decrease adds nothing. So `increase()` and `rate()` work as expected.

- The counters start at 0 when the exporter starts (Prometheus handles that as a counter
  reset). Lifetime totals: the `*_stored_*` gauges.
- New usage is counted when Open WebUI has stored its token usage, also for replies that
  take long (Open WebUI stamps a reply with its start time).
- If a chat is deleted in the same poll interval as new usage arrives for the same model or
  user, that new usage is partly missed. A shorter `--interval` makes this rarer.
- Per-user counters follow the user id, so renaming a user keeps the numbers.

### Message statistics (opt-in)

Open WebUI stores each reply's usage as the provider reported it: cached and reasoning
tokens (OpenAI, OpenRouter, Anthropic, llama.cpp formats) and, for Ollama and llama.cpp,
measured durations. The analytics aggregates don't include these. `--message-stats` reads
them from `/api/v1/analytics/messages`:

- **What it reads.** That endpoint returns whole messages, the reply text included. The
  exporter takes only the usage numbers and timestamps of each reply; text is never stored,
  logged or exported. Turn it on only if that is acceptable for your instance. It needs
  admin chat access (`ENABLE_ADMIN_CHAT_ACCESS`, on by default in Open WebUI).
- **How.** Each poll asks, per model, for the replies started within `--message-lookback`
  (up to 100 per request). A reply is counted once, when Open WebUI has stored its usage.
  Replies finished before the exporter started are not counted.
- **Latency.** Ollama and llama.cpp report measured durations (total, time to first token,
  generation speed). Other providers report none: there the duration is the time from the
  reply's start to its last save in Open WebUI (whole seconds, includes the network), and
  there is no time to first token or generation speed.
- If the endpoint fails (for example admin chat access is disabled), the other metrics keep
  working and `openwebui_message_stats_up` is 0.

## Grafana dashboard

[`dashboards/openwebui.json`](dashboards/openwebui.json): usage over time per model and per
user, active users, top models and users, input/output tokens, exporter health. Import it
in Grafana (Dashboards → New → Import) or provision it as a file; pick the Prometheus data
source, job and instance at the top, and filter by model and user.

It works with every `--user-label`: the user panels show display names (`name`) or user
ids (`id`); with `none` they show a note that per-user data is turned off. Choose the mode
when you install the exporter; the dashboard needs no change.

## Troubleshooting

- `HTTP 401`: the key is wrong or was revoked, or its account is not an admin (Open WebUI
  answers 401 for both).
- `HTTP 403`: API keys are disabled, or endpoint restrictions do not include
  `/api/v1/analytics`.
- `HTTP 404`: the URL points somewhere else, or Open WebUI is too old for the analytics API.
- `openwebui_up 0` while the log is quiet: no poll within `--max-age` (very slow
  database?): check `openwebui_poll_duration_seconds`.

## Development

```bash
uv sync
uv run pytest                                  # unit + process tests (a fake Open WebUI)
uv run ruff check . && uv run ruff format --check . && uv run mypy

docker build --load -t owpe:test .
OWPE_IMAGE=owpe:test uv run pytest -m docker  # the image
OWPE_OPENWEBUI_IMAGE=ghcr.io/open-webui/open-webui:v0.14.3 uv run pytest -m e2e   # a real Open WebUI
```

With Podman: `podman build --format docker ...` and `OWPE_DOCKER=podman` (Podman's Docker
API drops healthchecks).

| Directory | What it checks |
|---|---|
| `tests/unit` | client (auth, errors, TLS), polling, counters (deleted chats, late replies, renamed users), robustness against malformed answers, metrics per `--user-label`, no emails, naming conventions, `promtool check metrics` (if installed), golden output, README completeness, CLI, healthcheck |
| `tests/integration` | the exporter as a process against the fake Open WebUI: counters over time, outage and recovery, wrong key, signals, port conflicts |
| `tests/docker` | the image: metadata, non-root, no shell, healthcheck, hardened runtime, graceful stop |
| `tests/e2e` | against a real Open WebUI container (CI: the tested version and the latest release): admin and user set up through its API, API key, chats with usage, deleted chat, all `--user-label` modes, a non-admin is refused |
| `tests/unit/test_dashboard.py` | the Grafana dashboard only queries exported metrics, every query is scoped to the selected job, instance, models and users, no fixed data source |

`tests/fakeowui.py` computes the analytics like Open WebUI does
(`open_webui/models/chat_messages.py`). Golden output: `UPDATE_GOLDEN=1 uv run pytest tests/unit/test_collector.py`.

Releases: bump `version` in `pyproject.toml`, add a `## X.Y.Z` section to `CHANGELOG.md`,
merge, then push a signed tag `vX.Y.Z` on master. The release workflow tests, builds, scans
and, after approval, publishes to PyPI and ghcr.io.

## License

AGPL-3.0-only. See [LICENSE](LICENSE).
