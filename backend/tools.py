"""The three tools the voice agent can call: availability, booking, cancellation.

Pipecat builds each tool's JSON schema automatically from the function's type
hints and its Google-style docstring, so the functions below are plain async
functions — no separate schema object to keep in sync. Each one offloads its
SQLite work to a thread so the pipeline's event loop never blocks on disk I/O.

Every call is also recorded (outcome, reason, duration) via ``store.record_tool_call``
and counted in Prometheus, so failed bookings/cancellations are visible on a
dashboard and queryable through ``GET /api/tool-calls`` — not just in logs.
"""

import asyncio
import time

import store
from loguru import logger
from pipecat.services.llm_service import FunctionCallParams

from observability import (
    APPOINTMENT_BOOKINGS_FAILED_TOTAL,
    TOOL_CALLS_TOTAL,
    conversation_id_var,
    get_tracer,
    request_id_var,
)

tracer = get_tracer()


async def _run_tool(tool_name: str, arguments: dict, work):
    """Shared instrumentation wrapper: span, timing, outcome metric, and audit row.

    ``work`` is a zero-arg async callable returning the tool's result dict. A
    result dict is treated as a failure for metrics/audit purposes when it has
    an ``"ok": False`` or ``"found": False`` field; anything else (including a
    plain dict with neither field) counts as success — the lookup itself did
    not error, even if it found nothing.
    """
    conversation_id = conversation_id_var.get()
    request_id = request_id_var.get()
    start = time.monotonic()
    error_reason: str | None = None
    try:
        with tracer.start_as_current_span(
            f"tool_call.{tool_name}",
            attributes={"conversation_id": conversation_id, "request_id": request_id},
        ):
            result = await work()
        success = result.get("ok", result.get("found", True))
        if not success:
            error_reason = result.get("error", result.get("message", "unknown"))
    except Exception as exc:
        success = False
        error_reason = f"{type(exc).__name__}: {exc}"
        result = {"ok": False, "error": "internal_error"}
        logger.exception(f"{tool_name} raised an unexpected error")

    duration_ms = (time.monotonic() - start) * 1000
    TOOL_CALLS_TOTAL.labels(tool=tool_name, outcome="success" if success else "failure").inc()
    if tool_name == "book_appointment" and not success:
        APPOINTMENT_BOOKINGS_FAILED_TOTAL.labels(reason=error_reason or "unknown").inc()

    await asyncio.to_thread(
        store.record_tool_call,
        conversation_id,
        request_id,
        tool_name,
        arguments,
        success,
        error_reason,
        duration_ms,
    )
    logger.info(
        f"{tool_name} outcome={'success' if success else 'failure'} "
        f"duration_ms={duration_ms:.1f} reason={error_reason}"
    )
    return result


async def check_doctor_availability(params: FunctionCallParams, doctor_name: str, date: str):
    """Look up a doctor's open appointment slots.

    Args:
        doctor_name: The doctor's name (e.g. "Dr. Mehta") or a specialty (e.g.
            "cardiologist", "dentist"). Pass "any" if the caller has no preference.
        date: The date to check, formatted YYYY-MM-DD. Convert relative terms like
            "today" or "tomorrow" into an actual date yourself before calling this.
            Pass "any" to see all upcoming availability regardless of date.
    """
    logger.info(f"check_doctor_availability(doctor_name={doctor_name!r}, date={date!r})")

    async def work():
        results = await asyncio.to_thread(store.list_available_slots, doctor_name, date)
        if not results:
            return {"found": False, "message": "No matching doctor or no open slots for that date."}
        return {"found": True, "availability": results}

    result = await _run_tool(
        "check_doctor_availability", {"doctor_name": doctor_name, "date": date}, work
    )
    await params.result_callback(result)


async def book_appointment(
    params: FunctionCallParams, phone_number: str, doctor_name: str, date: str, time: str
):
    """Book an appointment slot for the caller.

    Only call this after you have read the phone number back to the caller
    (grouped digit by digit) and they have explicitly confirmed it is correct.

    Args:
        phone_number: The caller's phone number, exactly as they said it.
        doctor_name: The doctor's name or specialty, matching one from a prior
            availability check.
        date: The appointment date, formatted YYYY-MM-DD.
        time: The appointment time, formatted 24-hour HH:MM (e.g. "14:00").
    """
    logger.info(
        f"book_appointment(phone={phone_number!r}, doctor={doctor_name!r}, "
        f"date={date!r}, time={time!r})"
    )

    async def work():
        return await asyncio.to_thread(store.book_slot, doctor_name, date, time, phone_number)

    result = await _run_tool(
        "book_appointment",
        {"phone_number": phone_number, "doctor_name": doctor_name, "date": date, "time": time},
        work,
    )
    await params.result_callback(result)


async def cancel_appointment(params: FunctionCallParams, phone_number: str, date: str):
    """Cancel the caller's existing appointment, identified only by phone number.

    Only call this after you have read the phone number back to the caller
    (grouped digit by digit) and they have explicitly confirmed it is correct.

    Args:
        phone_number: The caller's phone number, exactly as they said it.
        date: The date of the appointment to cancel, formatted YYYY-MM-DD, if the
            caller mentioned one. Pass "any" to cancel their next upcoming
            appointment regardless of date.
    """
    logger.info(f"cancel_appointment(phone={phone_number!r}, date={date!r})")

    async def work():
        return await asyncio.to_thread(store.cancel_by_phone, phone_number, date)

    result = await _run_tool(
        "cancel_appointment", {"phone_number": phone_number, "date": date}, work
    )
    await params.result_callback(result)
