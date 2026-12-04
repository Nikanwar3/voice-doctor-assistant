"""Cross-cutting observability: tracing, metrics, structured logging, and cost accounting.

Importing this module has side effects (configuring the global loguru sink and the
global OpenTelemetry tracer provider) so it is safe to import once per process, early,
from both ``server.py`` and ``bot.py``. Re-importing is a no-op thanks to the module
cache, and both entry points need the same setup regardless of which one starts first.
"""

import json
import os
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from loguru import logger
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExportResult,
)
from opentelemetry.trace import Span, Status, StatusCode
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

# --------------------------------------------------------------------------
# Correlation IDs: threaded through every log line and span for one call.
# --------------------------------------------------------------------------

conversation_id_var: ContextVar[str] = ContextVar("conversation_id", default="-")
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


def new_id(prefix: str = "") -> str:
    """A short, URL-safe unique id (not a full UUID) for logs and dashboards."""
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def set_conversation_id(conversation_id: str) -> None:
    conversation_id_var.set(conversation_id)


def set_request_id(request_id: str) -> None:
    request_id_var.set(request_id)


def _inject_correlation_ids(record: dict) -> None:
    record["extra"].setdefault("conversation_id", conversation_id_var.get())
    record["extra"].setdefault("request_id", request_id_var.get())


# --------------------------------------------------------------------------
# Structured (JSON) logging.
# --------------------------------------------------------------------------

def configure_logging(level: str | None = None, json_logs: bool | None = None) -> None:
    """Replace loguru's sinks with one JSON (or human-readable) line per record.

    Safe to call more than once (e.g. once at import time with defaults, then
    again from ``server.py``'s ``__main__`` with a ``-v``-derived level):
    each call removes any sinks it previously added before adding its own.
    """
    level = level or os.environ.get("LOG_LEVEL", "INFO")
    if json_logs is None:
        json_logs = os.environ.get("LOG_FORMAT", "json").lower() != "text"

    logger.remove()
    logger.configure(patcher=_inject_correlation_ids)

    if json_logs:

        def _sink(message):
            record = message.record
            payload = {
                "timestamp": record["time"].isoformat(),
                "level": record["level"].name,
                "message": record["message"],
                "module": record["name"],
                "function": record["function"],
                "line": record["line"],
                "conversation_id": record["extra"].get("conversation_id", "-"),
                "request_id": record["extra"].get("request_id", "-"),
            }
            extras = {
                k: v
                for k, v in record["extra"].items()
                if k not in ("conversation_id", "request_id")
            }
            if extras:
                payload["extra"] = extras
            if record["exception"]:
                payload["exception"] = str(record["exception"])
            sys.stderr.write(json.dumps(payload, default=str) + "\n")

        logger.add(_sink, level=level)
    else:
        logger.add(
            sys.stderr,
            level=level,
            format=(
                "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | <level>{level: <8}</level> | "
                "conv={extra[conversation_id]} req={extra[request_id]} | "
                "<cyan>{name}</cyan>:<cyan>{function}</cyan> - <level>{message}</level>"
            ),
        )


# --------------------------------------------------------------------------
# OpenTelemetry tracing. Defaults to a console exporter so the app traces
# end-to-end with zero external infrastructure; set OTEL_TRACES_EXPORTER=otlp
# (plus OTEL_EXPORTER_OTLP_ENDPOINT) to ship spans to a real collector.
# --------------------------------------------------------------------------

_tracer_provider: TracerProvider | None = None


def configure_tracing() -> TracerProvider:
    global _tracer_provider
    if _tracer_provider is not None:
        return _tracer_provider

    service_name = os.environ.get("OTEL_SERVICE_NAME", "voice-doctor-assistant")
    exporter_kind = os.environ.get("OTEL_TRACES_EXPORTER", "console").lower()

    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: service_name}))

    if exporter_kind == "otlp":
        endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318/v1/traces")
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        logger.info(f"OpenTelemetry tracing: exporting to OTLP endpoint {endpoint}")
    elif exporter_kind == "none":
        logger.info("OpenTelemetry tracing: spans created but not exported (exporter=none)")
    else:
        # Console exporter is noisy at INFO volume for a voice pipeline (one span per
        # STT/LLM/TTS call), so it's wrapped in a sink that only prints a one-line
        # summary via loguru instead of the SDK's default multi-line JSON dump.
        provider.add_span_processor(SimpleSpanProcessor(_SummarizingConsoleExporter()))
        logger.info("OpenTelemetry tracing: exporting a one-line summary per span to stdout")

    trace.set_tracer_provider(provider)
    _tracer_provider = provider
    return provider


class _SummarizingConsoleExporter(ConsoleSpanExporter):
    """Logs one short line per finished span instead of a full JSON dump.

    Keeps the default "it just runs, visibly, with no external infra" behavior
    useful during local development instead of drowning the terminal.
    """

    def export(self, spans):
        for span in spans:
            duration_ms = (span.end_time - span.start_time) / 1_000_000
            logger.bind(
                conversation_id=span.attributes.get("conversation_id", "-"),
                request_id=span.attributes.get("request_id", "-"),
            ).debug(f"span '{span.name}' finished in {duration_ms:.1f}ms status={span.status.status_code.name}")
        return SpanExportResult.SUCCESS


def get_tracer():
    configure_tracing()
    return trace.get_tracer("voice-doctor-assistant")


@asynccontextmanager
async def trace_stage(name: str, **attributes) -> AsyncIterator[Span]:
    """Start a span for one pipeline stage, tagged with the current correlation ids."""
    tracer = get_tracer()
    attributes.setdefault("conversation_id", conversation_id_var.get())
    attributes.setdefault("request_id", request_id_var.get())
    with tracer.start_as_current_span(name, attributes=attributes) as span:
        try:
            yield span
        except Exception as exc:
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            span.record_exception(exc)
            raise


# --------------------------------------------------------------------------
# Prometheus metrics. One registry, imported everywhere so /metrics and the
# instrumentation call sites share the same counters.
# --------------------------------------------------------------------------

REGISTRY = CollectorRegistry(auto_describe=True)

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "HTTP requests handled, by method/path/status",
    ["method", "path", "status"],
    registry=REGISTRY,
)
API_LATENCY_SECONDS = Histogram(
    "api_request_latency_seconds",
    "End-to-end HTTP request latency",
    ["method", "path"],
    registry=REGISTRY,
)

# Separate histograms per pipeline stage (not one aggregate) so each stage's
# contribution to end-to-end call latency is independently visible.
STT_LATENCY_SECONDS = Histogram(
    "stt_latency_seconds",
    "Speech-to-text latency per transcription call",
    registry=REGISTRY,
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)
LLM_LATENCY_SECONDS = Histogram(
    "llm_latency_seconds",
    "LLM time-to-first-byte / inference latency per turn",
    registry=REGISTRY,
    buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 20),
)
TTS_LATENCY_SECONDS = Histogram(
    "tts_latency_seconds",
    "Text-to-speech latency per synthesis call",
    registry=REGISTRY,
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)

STAGE_RETRIES_TOTAL = Counter(
    "pipeline_stage_retries_total",
    "Retry attempts issued for a pipeline stage call",
    ["stage"],
    registry=REGISTRY,
)
STAGE_ERRORS_TOTAL = Counter(
    "pipeline_stage_errors_total",
    "Pipeline stage calls that failed after exhausting retries",
    ["stage"],
    registry=REGISTRY,
)
STAGE_FALLBACKS_TOTAL = Counter(
    "pipeline_stage_fallbacks_total",
    "Times a stage fell back to a canned spoken response after exhausting retries",
    ["stage"],
    registry=REGISTRY,
)

ACTIVE_CALLS = Gauge(
    "active_calls",
    "Voice calls currently in progress",
    registry=REGISTRY,
)

TOOL_CALLS_TOTAL = Counter(
    "tool_calls_total",
    "LLM tool calls executed, by tool name and outcome",
    ["tool", "outcome"],
    registry=REGISTRY,
)
APPOINTMENT_BOOKINGS_FAILED_TOTAL = Counter(
    "appointment_bookings_failed_total",
    "Appointment bookings that did not succeed, by reason",
    ["reason"],
    registry=REGISTRY,
)

LLM_TOKENS_TOTAL = Counter(
    "llm_tokens_total",
    "LLM tokens consumed, by kind (prompt/completion)",
    ["kind"],
    registry=REGISTRY,
)
TTS_CHARACTERS_TOTAL = Counter(
    "tts_characters_total",
    "Characters sent to the TTS provider",
    registry=REGISTRY,
)
STT_AUDIO_SECONDS_TOTAL = Counter(
    "stt_audio_seconds_total",
    "Seconds of audio submitted to the STT provider",
    registry=REGISTRY,
)
INFERENCE_COST_USD_TOTAL = Counter(
    "inference_cost_usd_total",
    "Modeled dollar cost of model/API usage, by stage",
    ["stage"],
    registry=REGISTRY,
)


def record_stage_latency(stage: str, seconds: float) -> None:
    {
        "stt": STT_LATENCY_SECONDS,
        "llm": LLM_LATENCY_SECONDS,
        "tts": TTS_LATENCY_SECONDS,
    }[stage].observe(seconds)


# --------------------------------------------------------------------------
# Token / character cost accounting. Price table is a plain dict so it can be
# overridden wholesale via COST_TABLE_JSON, or tweaked field-by-field via env.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PriceTable:
    llm_prompt_per_1k_tokens_usd: float
    llm_completion_per_1k_tokens_usd: float
    tts_per_1k_chars_usd: float
    stt_per_minute_usd: float


def _load_price_table() -> PriceTable:
    defaults = {
        # Gemini 2.0/2.5 Flash list pricing, text in/out, as of this writing.
        "llm_prompt_per_1k_tokens_usd": 0.0001,
        "llm_completion_per_1k_tokens_usd": 0.0004,
        # ElevenLabs Flash v2.5 creator-tier blended rate.
        "tts_per_1k_chars_usd": 0.03,
        # ElevenLabs STT list pricing.
        "stt_per_minute_usd": 0.006,
    }
    raw = os.environ.get("COST_TABLE_JSON")
    if raw:
        try:
            defaults.update(json.loads(raw))
        except (json.JSONDecodeError, TypeError) as exc:
            logger.warning(f"Ignoring invalid COST_TABLE_JSON ({exc}); using defaults/env overrides")
    for field_name in defaults:
        env_key = field_name.upper()
        if env_key in os.environ:
            try:
                defaults[field_name] = float(os.environ[env_key])
            except ValueError:
                logger.warning(f"Ignoring non-numeric {env_key}={os.environ[env_key]!r}")
    return PriceTable(**defaults)


PRICE_TABLE = _load_price_table()


def llm_cost_usd(prompt_tokens: int, completion_tokens: int) -> float:
    return (
        prompt_tokens / 1000 * PRICE_TABLE.llm_prompt_per_1k_tokens_usd
        + completion_tokens / 1000 * PRICE_TABLE.llm_completion_per_1k_tokens_usd
    )


def tts_cost_usd(characters: int) -> float:
    return characters / 1000 * PRICE_TABLE.tts_per_1k_chars_usd


def stt_cost_usd(audio_seconds: float) -> float:
    return audio_seconds / 60 * PRICE_TABLE.stt_per_minute_usd


configure_logging()
configure_tracing()
