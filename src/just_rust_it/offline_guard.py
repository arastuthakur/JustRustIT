"""Offline enforcement guard ensuring zero external network calls."""

from __future__ import annotations

from urllib.parse import urlparse


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


class OfflinePolicyViolation(RuntimeError):
    """Raised when an operation attempts to contact a non-local endpoint in offline mode."""


def assert_local_endpoint(url: str, *, offline: bool = True) -> None:
    """Validate that an optional LLM endpoint points strictly to loopback."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        raise OfflinePolicyViolation(
            f"Unsupported endpoint scheme '{parsed.scheme}'. Only local HTTP/HTTPS loopback is permitted."
        )
    if offline and host not in LOOPBACK_HOSTS:
        raise OfflinePolicyViolation(
            f"Offline mode forbids non-loopback host '{host}'. Use localhost/127.0.0.1 (e.g. Ollama) or disable LLM."
        )
