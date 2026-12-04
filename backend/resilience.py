"""Retry, timeout and fallback helpers shared by the STT/LLM/TTS wrappers in
resilient_services.py.

Every external model/API call in the voice pipeline goes through
``call_with_retry``: bounded exponential backoff with jitter, a per-attempt
timeout, and span/metric recording so a flaky provider shows up on dashboards
instead of only in logs.
"""

import asyncio
import os
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeVar

from loguru import logger

from observability import (
    STAGE_ERRORS_TOTAL,
    STAGE_RETRIES_TOTAL,
    record_stage_latency,
    trace_stage,
)

T = TypeVar("T")


class Stage(StrEnum):
    STT = "stt"
    LLM = "llm"
    TTS = "tts"


@dataclass(frozen=True)
class RetryConfig:
    """Bounded exponential backoff parameters for one stage.

    ``timeout_seconds`` bounds a single attempt, not the whole call: a stage
    that times out on attempt 1 still gets up to ``max_attempts`` tries, each
    with its own fresh timeout budget.
    """

    max_attempts: int = 3
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 8.0
    timeout_seconds: float = 10.0


class StageExhaustedError(Exception):
    """All retries for a stage were used up without a successful attempt."""

    def __init__(self, stage: Stage, attempts: int, last_exception: BaseException):
        super().__init__(f"{stage.value} failed after {attempts} attempt(s): {last_exception}")
        self.stage = stage
        self.attempts = attempts
        self.last_exception = last_exception


def backoff_delay(attempt: int, config: RetryConfig) -> float:
    """Exponential delay for the attempt that just failed (0-indexed), with full jitter.

    Full jitter (random in [0, cap]) rather than a fixed exponential curve avoids
    every concurrent call on a down provider retrying in lockstep and re-hammering
    it the moment it comes back.
    """
    cap = min(config.max_delay_seconds, config.base_delay_seconds * (2**attempt))
    return random.uniform(0, cap)


async def call_with_retry(
    fn: Callable[[], Awaitable[T]],
    *,
    stage: Stage,
    config: RetryConfig,
    span_attributes: dict | None = None,
) -> T:
    """Run ``fn()`` with bounded exponential-backoff retry and a per-attempt timeout.

    Each attempt is its own OpenTelemetry span (child of the current one); the
    stage's latency histogram only records the attempt that actually succeeded,
    so dashboards reflect user-facing latency rather than retry noise. Raises
    ``StageExhaustedError`` if every attempt fails.
    """
    last_exception: BaseException | None = None
    for attempt in range(config.max_attempts):
        start = time.monotonic()
        try:
            async with trace_stage(
                f"{stage.value}.attempt",
                attempt=attempt + 1,
                **(span_attributes or {}),
            ):
                result = await asyncio.wait_for(fn(), timeout=config.timeout_seconds)
            record_stage_latency(stage.value, time.monotonic() - start)
            return result
        except Exception as exc:  # noqa: BLE001 - any provider failure is retryable here
            last_exception = exc
            is_last_attempt = attempt == config.max_attempts - 1
            logger.warning(
                f"{stage.value} attempt {attempt + 1}/{config.max_attempts} failed: {exc!r}"
                + (" (giving up)" if is_last_attempt else " (retrying)")
            )
            if is_last_attempt:
                break
            STAGE_RETRIES_TOTAL.labels(stage=stage.value).inc()
            await asyncio.sleep(backoff_delay(attempt, config))

    STAGE_ERRORS_TOTAL.labels(stage=stage.value).inc()
    assert last_exception is not None
    raise StageExhaustedError(stage, config.max_attempts, last_exception)


def config_from_env(stage: Stage) -> RetryConfig:
    """Build a RetryConfig from env vars, falling back to sane per-stage defaults.

    Env vars: ``{STAGE}_MAX_ATTEMPTS``, ``{STAGE}_TIMEOUT_SECONDS``,
    ``{STAGE}_RETRY_BASE_DELAY_SECONDS``, ``{STAGE}_RETRY_MAX_DELAY_SECONDS``.
    """
    prefix = stage.value.upper()
    defaults = RetryConfig()
    return RetryConfig(
        max_attempts=int(os.environ.get(f"{prefix}_MAX_ATTEMPTS", defaults.max_attempts)),
        base_delay_seconds=float(
            os.environ.get(f"{prefix}_RETRY_BASE_DELAY_SECONDS", defaults.base_delay_seconds)
        ),
        max_delay_seconds=float(
            os.environ.get(f"{prefix}_RETRY_MAX_DELAY_SECONDS", defaults.max_delay_seconds)
        ),
        timeout_seconds=float(
            os.environ.get(f"{prefix}_TIMEOUT_SECONDS", defaults.timeout_seconds)
        ),
    )
