"""FastAPI server: WebRTC signaling for the voice agent + REST API for the dashboard.

Both halves share the same SQLite file (store.py). The voice pipeline writes to
it via the tool functions in tools.py; the dashboard reads it through the REST
routes below. Polling the REST routes from the frontend is what makes booked/
cancelled appointments show up on the dashboard during a live call.

Also exposes operational endpoints: Prometheus metrics (/metrics), liveness
and readiness checks (/health/live, /health/ready), and read-only audit
endpoints over the tool-call and usage/cost data recorded during calls.
"""

import argparse
import os
import time
from contextlib import asynccontextmanager

import observability
import store
import uvicorn
from bot import run_bot
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from pipecat.transports.smallwebrtc.request_handler import (
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

load_dotenv(override=True)
store.init_db()

small_webrtc_handler = SmallWebRTCRequestHandler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await small_webrtc_handler.close()


app = FastAPI(title="Voice Doctor Appointment Assistant", lifespan=lifespan)
FastAPIInstrumentor.instrument_app(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def request_correlation_and_metrics(request: Request, call_next):
    """Assigns each HTTP request a request id and records its latency/outcome.

    This is independent of the per-turn request id set inside a voice call
    (bot.py/usage_sink.py) — this one covers the dashboard's own REST calls,
    so those show up correlated in logs and in the api_request_latency_seconds
    histogram too.
    """
    request_id = request.headers.get("x-request-id") or observability.new_id("http_")
    observability.set_request_id(request_id)
    path = request.url.path
    start = time.monotonic()
    try:
        response = await call_next(request)
    except Exception:
        observability.HTTP_REQUESTS_TOTAL.labels(
            method=request.method, path=path, status="500"
        ).inc()
        raise
    duration = time.monotonic() - start
    observability.API_LATENCY_SECONDS.labels(method=request.method, path=path).observe(duration)
    observability.HTTP_REQUESTS_TOTAL.labels(
        method=request.method, path=path, status=str(response.status_code)
    ).inc()
    response.headers["X-Request-ID"] = request_id
    return response


@app.post("/api/offer")
async def offer(request: SmallWebRTCRequest, background_tasks: BackgroundTasks):
    """WebRTC SDP offer/answer exchange. Launches one bot run per call."""

    async def webrtc_connection_callback(connection):
        background_tasks.add_task(run_bot, connection)

    return await small_webrtc_handler.handle_web_request(
        request=request,
        webrtc_connection_callback=webrtc_connection_callback,
    )


@app.patch("/api/offer")
async def ice_candidate(request: SmallWebRTCPatchRequest):
    await small_webrtc_handler.handle_patch_request(request)
    return {"status": "success"}


@app.get("/api/doctors")
def get_doctors():
    return store.list_doctors()


@app.get("/api/doctors/{doctor_id}/slots")
def get_doctor_slots(doctor_id: int):
    doctors = {d["id"]: d for d in store.list_doctors()}
    doctor = doctors.get(doctor_id)
    if not doctor:
        return {"doctor": None, "availability": []}
    availability = store.list_available_slots(doctor["name"], "any")
    return {"doctor": doctor, "availability": availability[0]["slots"] if availability else []}


@app.get("/api/appointments")
def get_appointments():
    return store.list_appointments()


@app.get("/api/tool-calls")
def get_tool_calls(
    limit: int = 100,
    tool_name: str | None = None,
    success: bool | None = None,
    conversation_id: str | None = None,
):
    """Audit log of every tool invocation the voice agent made (book/cancel/check)."""
    return store.list_tool_calls(
        limit=limit, tool_name=tool_name, success=success, conversation_id=conversation_id
    )


@app.get("/api/usage")
def get_usage(conversation_id: str | None = None):
    """Token/character/audio usage and modeled $ cost, aggregate or per-conversation."""
    if conversation_id:
        return store.get_conversation_usage(conversation_id)
    return store.get_usage_summary()


@app.get("/metrics")
def metrics():
    return Response(content=generate_latest(observability.REGISTRY), media_type=CONTENT_TYPE_LATEST)


@app.get("/health/live")
def health_live():
    """Liveness: the process is up and able to handle a request. No dependency checks."""
    return {"status": "ok"}


@app.get("/health/ready")
def health_ready(response: Response):
    """Readiness: required downstream dependencies are reachable/configured.

    Checks the SQLite store is reachable and that the two provider API keys
    the voice pipeline needs are configured. Does not make a live call to
    Google/ElevenLabs — that would cost money/quota on every poll — so a
    present-but-invalid key is not caught here, only a missing one.
    """
    checks = {}

    try:
        store.list_doctors()
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = f"error: {exc}"

    checks["google_api_key"] = "configured" if os.environ.get("GOOGLE_API_KEY") else "missing"
    checks["elevenlabs_api_key"] = (
        "configured" if os.environ.get("ELEVENLABS_API_KEY") else "missing"
    )

    ready = all(v in ("ok", "configured") for v in checks.values())
    response.status_code = 200 if ready else 503
    return {"status": "ok" if ready else "not_ready", "checks": checks}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Voice doctor appointment assistant server")
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=7860)
    parser.add_argument("--verbose", "-v", action="count")
    args = parser.parse_args()

    observability.configure_logging(level="TRACE" if args.verbose else "DEBUG")
    logger.info(f"Starting server on {args.host}:{args.port}")

    uvicorn.run(app, host=args.host, port=args.port)
