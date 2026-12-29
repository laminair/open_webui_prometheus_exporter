"""Prometheus exporter for Open WebUI usage: tokens, replies and users per model."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("open-webui-prometheus-exporter")
except PackageNotFoundError:  # running from a source tree without installation
    __version__ = "0+unknown"

__author__ = "Herbert Woisetschläger"
