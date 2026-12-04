"""Autonomous error classification, circuit breakers, jittered backoff, and recovery."""

from __future__ import annotations

import random
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from typing import Callable


class ErrorCategory(StrEnum):
    HTTP_429 = "http_429"
    HTTP_503 = "http_503"
    QUOTA_EXHAUSTED = "quota_exhausted"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    PROCESS_CRASH = "process_crash"
    AUTH_ERROR = "auth_error"
    CONTEXT_OVERFLOW = "context_overflow"
    INVALID_REQUEST = "invalid_request"
    MODEL_UNAVAILABLE = "model_unavailable"
    INVALID_RESPONSE = "invalid_response"
    TOOL_FAILURE = "tool_failure"
    NO_PROGRESS = "no_progress"
    NETWORK_ERROR = "network_error"
    SERVICE_RESTART = "service_restart"


class RecoveryAction(StrEnum):
    RETRY_WITH_BACKOFF = "retry_with_backoff"
    FALLBACK_PROVIDER = "fallback_provider"
    COMPACT_AND_RETRY = "compact_and_retry"
    HUMAN_REQUIRED = "human_required"
    PERMANENT_FAIL = "permanent_fail"


@dataclass(frozen=True)
class ClassifiedError:
    category: ErrorCategory
    recoverable: bool
    action: RecoveryAction
    message: str


def classify_error(
    message: str, *, exit_code: int | None = None, http_status: int | None = None
) -> ClassifiedError:
    """Classify runtime/provider errors into structured recovery actions."""
    low = (message or "").lower()
    if http_status == 429 or "429" in low or "too many requests" in low:
        return ClassifiedError(
            ErrorCategory.HTTP_429, True, RecoveryAction.FALLBACK_PROVIDER, message
        )
    if http_status == 503 or "503" in low or "service unavailable" in low:
        return ClassifiedError(
            ErrorCategory.HTTP_503, True, RecoveryAction.RETRY_WITH_BACKOFF, message
        )
    if any(k in low for k in ("quota", "insufficient_quota", "billing", "credit", "usage limit")):
        return ClassifiedError(
            ErrorCategory.QUOTA_EXHAUSTED, True, RecoveryAction.FALLBACK_PROVIDER, message
        )
    if "rate limit" in low or "rate_limit" in low:
        return ClassifiedError(
            ErrorCategory.RATE_LIMIT, True, RecoveryAction.FALLBACK_PROVIDER, message
        )
    if any(
        k in low for k in ("auth", "unauthorized", "invalid_api_key", "401", "403", "forbidden")
    ):
        return ClassifiedError(
            ErrorCategory.AUTH_ERROR, False, RecoveryAction.HUMAN_REQUIRED, message
        )
    if any(
        k in low
        for k in (
            "context length",
            "context_length_exceeded",
            "max_tokens",
            "token limit",
            "exceeds the available context size",
            "context size",
            "prompt is too long",
            "too many tokens",
        )
    ):
        return ClassifiedError(
            ErrorCategory.CONTEXT_OVERFLOW, True, RecoveryAction.COMPACT_AND_RETRY, message
        )
    if http_status == 400 or any(k in low for k in ("http error 400", "http 400", "bad request")):
        return ClassifiedError(
            ErrorCategory.INVALID_REQUEST, True, RecoveryAction.FALLBACK_PROVIDER, message
        )
    if any(k in low for k in ("model not found", "model_not_found", "model unavailable", "404")):
        return ClassifiedError(
            ErrorCategory.MODEL_UNAVAILABLE, True, RecoveryAction.FALLBACK_PROVIDER, message
        )
    if any(k in low for k in ("timed out", "timeout", "deadline exceeded")):
        return ClassifiedError(
            ErrorCategory.TIMEOUT, True, RecoveryAction.RETRY_WITH_BACKOFF, message
        )
    if any(
        k in low
        for k in ("connection refused", "connection reset", "dns", "network", "unreachable")
    ):
        return ClassifiedError(
            ErrorCategory.NETWORK_ERROR, True, RecoveryAction.RETRY_WITH_BACKOFF, message
        )
    if any(k in low for k in ("restarted", "sigterm", "sigkill", "daemon restart")):
        return ClassifiedError(
            ErrorCategory.SERVICE_RESTART, True, RecoveryAction.RETRY_WITH_BACKOFF, message
        )
    if any(k in low for k in ("no progress", "stalemate", "unchanged")):
        return ClassifiedError(
            ErrorCategory.NO_PROGRESS, True, RecoveryAction.FALLBACK_PROVIDER, message
        )
    if any(k in low for k in ("invalid json", "malformed", "schema", "lacks content")):
        return ClassifiedError(
            ErrorCategory.INVALID_RESPONSE, True, RecoveryAction.RETRY_WITH_BACKOFF, message
        )
    if exit_code is not None and exit_code < 0:
        return ClassifiedError(
            ErrorCategory.PROCESS_CRASH, True, RecoveryAction.RETRY_WITH_BACKOFF, message
        )
    if any(k in low for k in ("tool", "command failed", "exit code")):
        return ClassifiedError(
            ErrorCategory.TOOL_FAILURE, True, RecoveryAction.RETRY_WITH_BACKOFF, message
        )
    return ClassifiedError(
        ErrorCategory.PROCESS_CRASH, True, RecoveryAction.RETRY_WITH_BACKOFF, message
    )


class CircuitState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreaker:
    """Per-provider circuit breaker with cooldown and half-open probe."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = monotonic,
    ):
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown_seconds = max(1.0, cooldown_seconds)
        self._clock = clock
        self._state = CircuitState.CLOSED
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> CircuitState:
        if self._state == CircuitState.OPEN and self._opened_at is not None:
            if (self._clock() - self._opened_at) >= self.cooldown_seconds:
                self._state = CircuitState.HALF_OPEN
        return self._state

    def allow_request(self) -> bool:
        return self.state in {CircuitState.CLOSED, CircuitState.HALF_OPEN}

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._state = CircuitState.CLOSED

    def record_failure(self) -> None:
        self._failures += 1
        if self._state == CircuitState.HALF_OPEN or self._failures >= self.failure_threshold:
            self._state = CircuitState.OPEN
            self._opened_at = self._clock()


def compute_backoff_seconds(
    attempt: int,
    *,
    base_seconds: float = 1.0,
    cap_seconds: float = 60.0,
    jitter_ratio: float = 0.25,
    rng: random.Random | None = None,
) -> float:
    """Exponential backoff with bounded jitter."""
    exp = min(cap_seconds, base_seconds * (2 ** max(0, attempt)))
    if jitter_ratio <= 0:
        return exp
    generator = rng or random
    delta = exp * jitter_ratio
    return max(0.0, exp + generator.uniform(-delta, delta))
