"""Provider-neutral read/route boundary for an explicitly eligible model gateway.

This module does not grant AGF task authority, approve providers or authorize
billing. A caller must supply its own allowed models and verified free/paid
policy before dispatch. Unknown or substituted effective models fail closed.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import time
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener
from urllib.request import urlopen as _stdlib_urlopen

urlopen = _stdlib_urlopen

_DEFAULT_SECRETS_PATH = Path.home() / ".config/antigravity/secrets.env"
VERIFIED_OMNIROUTE_PREFIXES = ("ollama/", "ollama-local/")


class ModelGatewayError(RuntimeError):
    """Gateway routing or provenance is unverified."""


@dataclass(frozen=True)
class GatewayResult:
    model: str
    provider: str
    content: str
    prompt_tokens: int
    completion_tokens: int
    gateway: str = "omniroute"
    latency_ms: float = 0.0
    effective_model: str = ""


def _read_omniroute_pass_from_secrets() -> str | None:
    if os.environ.get("OMNIROUTE_PASS"):
        return os.environ["OMNIROUTE_PASS"]
    if not _DEFAULT_SECRETS_PATH.is_file():
        return None
    try:
        for line in _DEFAULT_SECRETS_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "OMNIROUTE_PASS":
                return v.strip().strip('"').strip("'")
    except OSError:
        return None
    return None


class ModelGatewayProvider:
    """Read-only provider catalog and allowlisted chat completions interface."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:20128",
        *,
        token: str | None = None,
        auto_login: bool = True,
    ):
        parsed = urlparse(base_url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ModelGatewayError("pilot gateway must use local loopback HTTP")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.auto_login = auto_login
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = build_opener(HTTPCookieProcessor(self._cookie_jar))
        self._logged_in = False

    def _ensure_login(self) -> None:
        if self.token or self._logged_in or not self.auto_login:
            return
        password = _read_omniroute_pass_from_secrets()
        if not password:
            return
        req = Request(
            self.base_url + "/api/auth/login",
            data=json.dumps({"password": password}).encode("utf-8"),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
        try:
            with self._opener.open(req, timeout=10) as resp:
                if resp.status == 200:
                    self._logged_in = True
        except OSError:
            pass

    def _read(self, path: str, payload: dict | None = None, *, timeout: float = 90.0) -> dict:
        if path != "/api/health":
            self._ensure_login()
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = Request(
            self.base_url + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers=headers,
        )
        try:
            open_fn = urlopen if urlopen is not _stdlib_urlopen else self._opener.open
            with open_fn(request, timeout=timeout) as response:
                value = json.load(response)
        except urllib.error.HTTPError as exc:
            ra = exc.headers.get("Retry-After") if exc.headers else None
            ra_suffix = f" (retry_after={ra}s)" if ra else ""
            body = ""
            try:
                raw_body = exc.read(400).decode("utf-8", "replace").strip()
                if raw_body:
                    body = f" — {raw_body}"
            except OSError:
                pass
            raise ModelGatewayError(
                f"model gateway HTTP {exc.code}: {exc.reason}{ra_suffix}{body}"
            ) from exc
        except TimeoutError as exc:
            raise ModelGatewayError(
                f"model gateway request timed out after {timeout:.0f}s"
            ) from exc
        except (ValueError, OSError) as exc:
            detail = str(exc).strip()
            if "timed out" in detail.lower():
                raise ModelGatewayError(
                    f"model gateway request timed out after {timeout:.0f}s"
                ) from exc
            raise ModelGatewayError(
                f"model gateway request failed ({type(exc).__name__}: {detail[:180]})"
            ) from exc
        if not isinstance(value, dict):
            raise ModelGatewayError("gateway returned non-object payload")
        return value

    def health(self) -> bool:
        return self._read("/api/health", timeout=5.0).get("status") == "ok"

    def catalog(self) -> list[str]:
        response = self._read("/v1/models", timeout=15.0)
        items = response.get("data")
        if not isinstance(items, list):
            raise ModelGatewayError("model catalog invalid")
        return [m["id"] for m in items if isinstance(m, dict) and isinstance(m.get("id"), str)]

    def list_zero_cost_models(self) -> list[str]:
        """Return only explicitly verified local Ollama models from OmniRoute catalog."""
        return [mid for mid in self.catalog() if mid.startswith(VERIFIED_OMNIROUTE_PREFIXES)]

    def provider_health_summary(self) -> dict[str, Any]:
        healthy = False
        model_count = 0
        sample_free: list[str] = []
        error: str | None = None
        try:
            healthy = self.health()
            if healthy:
                models = self.catalog()
                model_count = len(models)
                sample_free = [m for m in models if m.startswith("ollama/") or "free" in m][:10]
        except ModelGatewayError as exc:
            error = str(exc)
        return {
            "healthy": healthy,
            "model_count": model_count,
            "sample_free_models": sample_free,
            "error": error,
        }

    def complete(
        self,
        *,
        model: str,
        messages: list[dict],
        eligible_models: frozenset[str],
        verified_zero_cost: bool = False,
        max_output_tokens: int = 2400,
        timeout: float = 90.0,
    ) -> GatewayResult:
        if not model or model == "auto" or model not in eligible_models:
            raise ModelGatewayError("requested model is not AGF-approved")
        if not model.startswith(VERIFIED_OMNIROUTE_PREFIXES):
            raise ModelGatewayError(
                "indirect omniroute provider is not verified zero-cost and authorized"
            )
        if not verified_zero_cost:
            raise ModelGatewayError("zero-cost model eligibility evidence missing")
        if not messages:
            raise ModelGatewayError("empty messages")
        if type(max_output_tokens) is not int or not 64 <= max_output_tokens <= 2400:
            raise ModelGatewayError("model response token budget is invalid")
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_output_tokens,
            "think": False,
            "response_format": {"type": "json_object"},
            "stream": False,
        }
        if model.startswith("ollama/"):
            # OmniRoute uses OpenAI's canonical no-thinking field when
            # translating to Ollama. Merely passing `think: false` is not
            # sufficient: Qwen spends the entire output limit on reasoning.
            payload["reasoning_effort"] = "none"
        t0 = time.monotonic()
        response = self._read("/v1/chat/completions", payload, timeout=timeout)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        effective = response.get("model")
        # Upstream provider passthrough (e.g. ollama/, ddgw/) reports the bare upstream model name.
        allowed_effective = {model}
        if "/" in model and not model.startswith("auto/"):
            allowed_effective.add(model.split("/", 1)[1])
        if effective not in allowed_effective:
            raise ModelGatewayError("gateway selected a different effective model")
        try:
            content = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelGatewayError("gateway response lacks content") from exc
        if not isinstance(content, str):
            raise ModelGatewayError("gateway response text invalid")
        usage = response.get("usage") or {}
        return GatewayResult(
            model=model,
            provider=model.split("/", 1)[0] if "/" in model else "unknown",
            content=content,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            latency_ms=latency_ms,
            effective_model=str(effective or model),
        )
