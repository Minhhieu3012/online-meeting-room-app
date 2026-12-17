"""Lightweight Prometheus metrics registry and structured JSON log formatter."""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_EXTRA_LOG_FIELDS = ("request_id", "method", "path", "status", "duration_ms")


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class MetricsRegistry:
    """Thread-safe in-process HTTP metrics store rendered in Prometheus 0.0.4 text format."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[tuple[str, str, str], int] = {}
        self._duration_sum: float = 0.0
        self._duration_count: int = 0

    def record_request(
        self,
        method: str,
        path: str,
        status_code: int,
        duration_seconds: float,
    ) -> None:
        key = (method.upper(), path, str(status_code))
        with self._lock:
            self._requests[key] = self._requests.get(key, 0) + 1
            self._duration_sum += max(0.0, duration_seconds)
            self._duration_count += 1

    def render_prometheus(self, active_rooms: int = 0) -> str:
        with self._lock:
            requests_snapshot = sorted(self._requests.items())
            duration_sum = self._duration_sum
            duration_count = self._duration_count

        lines = [
            "# HELP hph_http_requests_total Total HTTP requests handled by the API.",
            "# TYPE hph_http_requests_total counter",
        ]
        for (method, path, status), count in requests_snapshot:
            labels = (
                f'method="{_escape_label(method)}",'
                f'path="{_escape_label(path)}",'
                f'status="{_escape_label(status)}"'
            )
            lines.append(f"hph_http_requests_total{{{labels}}} {count}")

        lines.extend(
            [
                "# HELP hph_http_request_duration_seconds HTTP request duration in seconds.",
                "# TYPE hph_http_request_duration_seconds summary",
                f"hph_http_request_duration_seconds_sum {duration_sum:.6f}",
                f"hph_http_request_duration_seconds_count {duration_count}",
                "# HELP hph_active_rooms Number of currently active meeting rooms.",
                "# TYPE hph_active_rooms gauge",
                f"hph_active_rooms {int(active_rooms)}",
            ]
        )
        return "\n".join(lines) + "\n"


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects with optional HTTP request metadata."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in _EXTRA_LOG_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, separators=(",", ":"))
