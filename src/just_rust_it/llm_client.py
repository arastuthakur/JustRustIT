"""Optional local-loopback LLM client (e.g., Ollama) guarded by offline policy."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

from just_rust_it.offline_guard import assert_local_endpoint

logger = logging.getLogger("just_rust_it")


class LocalLLMClient:
    """Strictly local inference client supporting Ollama over loopback HTTP."""

    def __init__(self, provider: str, model: str, endpoint: str, *, offline: bool = True) -> None:
        self.provider = provider.lower().strip()
        self.model = model.strip()
        self.endpoint = endpoint.rstrip("/")
        self.offline = offline
        if self.provider != "none":
            assert_local_endpoint(self.endpoint, offline=self.offline)

    def is_enabled(self) -> bool:
        return self.provider == "ollama" and bool(self.model)

    def refine_rust_function(self, source_code: str, draft_rust: str, context_note: str) -> str | None:
        """Ask local Ollama instance to refine a Rust translation; returns None on error."""
        if not self.is_enabled():
            return None
        assert_local_endpoint(self.endpoint, offline=self.offline)
        prompt = (
            "You are translating a function to safe idiomatic Rust.\n"
            "Preserve exact function name, parameters, and behavior.\n"
            f"Context: {context_note}\n"
            f"Original source:\n```\n{source_code}\n```\n"
            f"Draft Rust:\n```rust\n{draft_rust}\n```\n"
            "Return ONLY valid Rust code without markdown fences."
        )
        payload = json.dumps({
            "model": self.model,
            "prompt": prompt,
            "stream": False,
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{self.endpoint}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                text = str(body.get("response", "")).strip()
                if text.startswith("```"):
                    lines = text.splitlines()
                    if len(lines) >= 2:
                        text = "\n".join(lines[1:-1] if lines[-1].startswith("```") else lines[1:])
                return text or None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            logger.warning("Local Ollama endpoint unreachable or failed (%s); falling back to deterministic AST synthesis.", exc)
            return None
