# Changelog

## 0.2.0

- Opt-in message statistics (`--message-stats`, `OPENWEBUI_MESSAGE_STATS`): cached input,
  cache write and reasoning tokens per model, reply latency, time to first token and
  generation speed (histograms), read from Open WebUI's message API. That API also returns
  the reply text; the exporter reads only the numbers and never stores, logs or exports
  text. Off by default. `--message-lookback` sets how long a reply may take to still be
  counted.
- Dashboard: a "Throughput" row (tokens per second in total, input/output and per model,
  replies per minute, peak, tokens per reply) and a "Latency and cache" row for the message
  statistics.
- The hint for HTTP 401 also names the most common cause: the key's account is not an
  admin (Open WebUI answers 401 for both).

## 0.1.0

First release.

- Metrics from Open WebUI's admin analytics API: tokens (input/output) and replies per
  model and per user, users and chats per model, active users (1h/24h/7d/30d), totals,
  Open WebUI version, exporter health.
- No chat content is read; email addresses are dropped on arrival and never exported.
  Users are labelled by display name, by id, or not at all (`--user-label`).
- Counters (`*_total`) that never decrease when chats are deleted, next to the stored
  totals as gauges (`*_stored_*`).
- API key from `OPENWEBUI_API_KEY` or `--api-key-file` (never on the command line);
  `https://` with `--ca-file`.
- Grafana dashboard template; distroless multi-arch container image (non-root, healthcheck);
  tests against a fake and a real Open WebUI; signed releases with provenance and SBOM;
  daily CVE scans.
