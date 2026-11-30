"""Unit tests for error classification, circuit breaker, and jittered backoff."""

from __future__ import annotations

import random

from agf_orchestrator.recovery import (
    CircuitBreaker,
    CircuitState,
    ErrorCategory,
    RecoveryAction,
    classify_error,
    compute_backoff_seconds,
)


def test_classify_error_categories() -> None:
    c429 = classify_error("HTTP 429 Too Many Requests", http_status=429)
    assert c429.category == ErrorCategory.HTTP_429
    assert c429.recoverable is True
    assert c429.action == RecoveryAction.FALLBACK_PROVIDER

    c_auth = classify_error("401 invalid_api_key", http_status=401)
    assert c_auth.category == ErrorCategory.AUTH_ERROR
    assert c_auth.recoverable is False
    assert c_auth.action == RecoveryAction.HUMAN_REQUIRED

    c_ctx = classify_error("context_length_exceeded: max_tokens reached")
    assert c_ctx.category == ErrorCategory.CONTEXT_OVERFLOW
    assert c_ctx.action == RecoveryAction.COMPACT_AND_RETRY

    c_quota = classify_error("insufficient_quota on provider")
    assert c_quota.category == ErrorCategory.QUOTA_EXHAUSTED
    assert c_quota.action == RecoveryAction.FALLBACK_PROVIDER


def test_circuit_breaker_open_cooldown_half_open_close() -> None:
    now = [0.0]
    cb = CircuitBreaker(failure_threshold=2, cooldown_seconds=30.0, clock=lambda: now[0])
    assert cb.state == CircuitState.CLOSED
    assert cb.allow_request() is True

    cb.record_failure()
    assert cb.state == CircuitState.CLOSED
    cb.record_failure()
    assert cb.state == CircuitState.OPEN
    assert cb.allow_request() is False

    now[0] = 31.0
    assert cb.state == CircuitState.HALF_OPEN
    assert cb.allow_request() is True

    cb.record_success()
    assert cb.state == CircuitState.CLOSED


def test_compute_backoff_bounded_jitter() -> None:
    rng = random.Random(42)
    val = compute_backoff_seconds(2, base_seconds=1.0, cap_seconds=10.0, jitter_ratio=0.25, rng=rng)
    assert 3.0 <= val <= 5.0
