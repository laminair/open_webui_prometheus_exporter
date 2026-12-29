# Changelog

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
