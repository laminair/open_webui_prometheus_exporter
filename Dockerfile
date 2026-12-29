# open-webui-prometheus-exporter (container variant)
#
# Ready-made images (amd64, arm64): ghcr.io/laminair/open-webui-prometheus-exporter
#
#   docker run -d --name open-webui-prometheus-exporter --restart unless-stopped \
#     -p 10069:10069 -e OPENWEBUI_URL=http://open-webui:8080 \
#     -v ./openwebui-api-key:/run/secrets/openwebui-api-key:ro \
#     ghcr.io/laminair/open-webui-prometheus-exporter --api-key-file /run/secrets/openwebui-api-key
#
# The runtime image is distroless (Python and its runtime libraries only; no shell, no
# package manager) and runs as a non-root user.

# Python minor version of the builder = the one of the distroless image (Debian 13: 3.13).
FROM python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS build

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY open_webui_prometheus_exporter ./open_webui_prometheus_exporter
RUN python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check . \
 && /opt/venv/bin/pip uninstall --yes --disable-pip-version-check pip setuptools wheel \
 && find /opt/venv -name __pycache__ -prune -exec rm -rf {} + \
 && mkdir /out \
 && cp -a /opt/venv/lib/python3.13/site-packages /out/dist-packages


FROM gcr.io/distroless/python3-debian13:nonroot@sha256:ea9e345788506e3b546f48ac256f461ab4c98bd08360878ae27fb1ec500304f0

# Debian's python3 reads /usr/lib/python3/dist-packages; PYTHONPATH stays free for users.
COPY --from=build /out/dist-packages /usr/lib/python3/dist-packages

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

LABEL org.opencontainers.image.title="open-webui-prometheus-exporter" \
      org.opencontainers.image.description="Prometheus exporter for Open WebUI usage: models, tokens, users" \
      org.opencontainers.image.source="https://github.com/laminair/open_webui_prometheus_exporter" \
      org.opencontainers.image.licenses="AGPL-3.0-only"

WORKDIR /
EXPOSE 10069
# Healthy = answers and its last poll of Open WebUI is fresh; follows --port/--listen-address of PID 1.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD ["python3", "-m", "open_webui_prometheus_exporter.healthcheck"]

ENTRYPOINT ["python3", "-m", "open_webui_prometheus_exporter"]
CMD []
