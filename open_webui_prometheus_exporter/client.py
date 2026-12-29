"""Minimal client for the Open WebUI REST API (admin analytics endpoints only).

Only aggregated numbers are requested; the exporter never reads chat content. The user
analytics endpoint also returns each user's email address: it is dropped right away and
never stored or exported.
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import __version__


class ApiError(Exception):
    """A request to Open WebUI failed; the message says why in plain words."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class OpenWebUIClient:
    def __init__(
        self,
        url: str,
        api_key: str,
        timeout: float = 10.0,
        verify_tls: bool = True,
        ca_file: str | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": f"open-webui-prometheus-exporter/{__version__}",
        }
        self.timeout = timeout
        self._ssl: ssl.SSLContext | None = None
        if self.url.startswith("https://"):
            self._ssl = ssl.create_default_context(cafile=ca_file)
            if not verify_tls:
                self._ssl.check_hostname = False
                self._ssl.verify_mode = ssl.CERT_NONE

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        request = urllib.request.Request(f"{self.url}{path}{query}", headers=self._headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout, context=self._ssl) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ApiError(_explain(exc.code, path), exc.code) from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise ApiError(f"cannot reach {self.url}: {reason}") from None
        try:
            return json.loads(body)
        except ValueError:
            raise ApiError(f"{path}: the answer is not JSON (is {self.url} the address of Open WebUI?)") from None


def _explain(status: int, path: str) -> str:
    if status == 401:
        return f"{path}: HTTP 401, the API key is missing, wrong or expired, or its account is not an admin"
    if status == 403:
        return (
            f"{path}: HTTP 403, the API key is not allowed here: it must belong to an admin, and API keys "
            "must be enabled (ENABLE_API_KEYS=true; with ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS, add "
            "/api/v1/analytics to API_KEYS_ALLOWED_ENDPOINTS)"
        )
    if status == 404:
        return f"{path}: HTTP 404, endpoint not found (Open WebUI too old, or wrong URL/path prefix?)"
    return f"{path}: HTTP {status}"
