"""Mock clinic data: doctors, slots and appointments, backed by SQLite.

This is intentionally a thin, synchronous data layer. The whole app is a single
small process, so plain sqlite3 calls are simple and fast enough; callers from
async code (the voice pipeline's tool functions) wrap these in asyncio.to_thread
so a slow disk write never blocks the pipeline's event loop. FastAPI route
handlers below are declared as plain `def`, which FastAPI itself off-loads to a
worker thread.
"""

import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

DB_PATH = Path(__file__).parent / "clinic.db"

DOCTORS = [
    ("Dr. Anika Mehta", "Cardiologist"),
    ("Dr. Rohan Shah", "General Physician"),
    ("Dr. Priya Nair", "Dermatologist"),
    ("Dr. Karan Verma", "Pediatrician"),
    ("Dr. Leela Iyer", "Dentist"),
]

SLOT_TIMES = ["09:30", "10:00", "10:30", "11:00", "14:00", "14:30", "15:00", "16:00"]


@contextmanager
def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with _conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS doctors (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                specialty TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS slots (
                id INTEGER PRIMARY KEY,
                doctor_id INTEGER NOT NULL REFERENCES doctors(id),
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'available'
            );
            CREATE TABLE IF NOT EXISTS appointments (
                id INTEGER PRIMARY KEY,
                slot_id INTEGER NOT NULL REFERENCES slots(id),
                phone_number TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'booked',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tool_calls (
                id INTEGER PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                request_id TEXT,
                tool_name TEXT NOT NULL,
                arguments TEXT,
                success INTEGER NOT NULL,
                error_reason TEXT,
                duration_ms REAL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tool_calls_conversation ON tool_calls(conversation_id);
            CREATE TABLE IF NOT EXISTS usage_events (
                id INTEGER PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                characters INTEGER NOT NULL DEFAULT 0,
                audio_seconds REAL NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_usage_events_conversation ON usage_events(conversation_id);
            """
        )
        if conn.execute("SELECT COUNT(*) FROM doctors").fetchone()[0] == 0:
            _seed(conn)


def _seed(conn):
    doctor_ids = []
    for name, specialty in DOCTORS:
        cur = conn.execute(
            "INSERT INTO doctors (name, specialty) VALUES (?, ?)", (name, specialty)
        )
        doctor_ids.append(cur.lastrowid)

    today = datetime.now().date()
    for day_offset in range(4):
        date_str = (today + timedelta(days=day_offset)).isoformat()
        for doctor_id in doctor_ids:
            for time in SLOT_TIMES:
                conn.execute(
                    "INSERT INTO slots (doctor_id, date, time, status) VALUES (?, ?, ?, 'available')",
                    (doctor_id, date_str, time),
                )

    # Pre-book a few slots so availability looks realistic, not empty.
    demo_bookings = [
        (doctor_ids[0], today.isoformat(), "10:00", "9876543210"),
        (doctor_ids[1], today.isoformat(), "14:00", "9123456780"),
        (doctor_ids[3], (today + timedelta(days=1)).isoformat(), "09:30", "9988776655"),
    ]
    for doctor_id, date_str, time, phone in demo_bookings:
        row = conn.execute(
            "SELECT id FROM slots WHERE doctor_id = ? AND date = ? AND time = ?",
            (doctor_id, date_str, time),
        ).fetchone()
        if row:
            conn.execute("UPDATE slots SET status = 'booked' WHERE id = ?", (row["id"],))
            conn.execute(
                "INSERT INTO appointments (slot_id, phone_number, status, created_at) "
                "VALUES (?, ?, 'booked', ?)",
                (row["id"], phone, datetime.now().isoformat()),
            )


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) > 10:
        digits = digits[-10:]
    return digits


def normalize_date(raw: str) -> str:
    text = (raw or "").strip().lower()
    today = datetime.now().date()
    if text in ("", "any", "anytime", "any date"):
        return "any"
    if text == "today":
        return today.isoformat()
    if text == "tomorrow":
        return (today + timedelta(days=1)).isoformat()
    try:
        datetime.strptime(text, "%Y-%m-%d")
        return text
    except ValueError:
        return text  # let the query simply find nothing; caller surfaces that


def _doctor_matches(query: str, name: str, specialty: str) -> bool:
    q = query.strip().lower()
    if q in ("", "any", "anyone", "any doctor"):
        return True
    q = re.sub(r"^(dr\.?|doctor)\s*", "", q).strip()
    name_norm = re.sub(r"^(dr\.?|doctor)\s*", "", name.lower())
    return q in name_norm or q in specialty.lower()


def list_doctors():
    with _conn() as conn:
        rows = conn.execute("SELECT id, name, specialty FROM doctors ORDER BY name").fetchall()
        return [dict(r) for r in rows]


def find_matching_doctors(doctor_query: str):
    with _conn() as conn:
        rows = conn.execute("SELECT id, name, specialty FROM doctors").fetchall()
        return [dict(r) for r in rows if _doctor_matches(doctor_query, r["name"], r["specialty"])]


def list_available_slots(doctor_query: str, date_query: str):
    """Returns available slots across doctors that match doctor_query/date_query."""
    date_norm = normalize_date(date_query)
    today = datetime.now().date().isoformat()

    doctors = find_matching_doctors(doctor_query)
    if not doctors:
        return []

    with _conn() as conn:
        results = []
        for doc in doctors:
            query = (
                "SELECT date, time FROM slots "
                "WHERE doctor_id = ? AND status = 'available' AND date >= ? "
            )
            params = [doc["id"], today]
            if date_norm != "any":
                query += "AND date = ? "
                params.append(date_norm)
            query += "ORDER BY date, time"
            slots = conn.execute(query, params).fetchall()
            if slots:
                results.append(
                    {
                        "doctor_name": doc["name"],
                        "specialty": doc["specialty"],
                        "slots": [{"date": s["date"], "time": s["time"]} for s in slots],
                    }
                )
        return results


def book_slot(doctor_query: str, date_str: str, time_str: str, phone_number: str):
    phone = normalize_phone(phone_number)
    if len(phone) != 10:
        return {"ok": False, "error": "invalid_phone_number"}

    doctors = find_matching_doctors(doctor_query)
    if not doctors:
        return {"ok": False, "error": "doctor_not_found"}
    if len(doctors) > 1:
        return {
            "ok": False,
            "error": "ambiguous_doctor",
            "matches": [d["name"] for d in doctors],
        }
    doctor = doctors[0]

    with _conn() as conn:
        slot = conn.execute(
            "SELECT id FROM slots WHERE doctor_id = ? AND date = ? AND time = ? AND status = 'available'",
            (doctor["id"], date_str, time_str),
        ).fetchone()
        if not slot:
            return {"ok": False, "error": "slot_unavailable"}

        conn.execute("UPDATE slots SET status = 'booked' WHERE id = ?", (slot["id"],))
        conn.execute(
            "INSERT INTO appointments (slot_id, phone_number, status, created_at) "
            "VALUES (?, ?, 'booked', ?)",
            (slot["id"], phone, datetime.now().isoformat()),
        )
        return {
            "ok": True,
            "doctor_name": doctor["name"],
            "specialty": doctor["specialty"],
            "date": date_str,
            "time": time_str,
            "phone_number": phone,
        }


def cancel_by_phone(phone_number: str, date_query: str = "any"):
    phone = normalize_phone(phone_number)
    date_norm = normalize_date(date_query)

    with _conn() as conn:
        query = (
            "SELECT a.id as appointment_id, s.id as slot_id, s.date, s.time, "
            "d.name as doctor_name, d.specialty "
            "FROM appointments a "
            "JOIN slots s ON s.id = a.slot_id "
            "JOIN doctors d ON d.id = s.doctor_id "
            "WHERE a.phone_number = ? AND a.status = 'booked' "
        )
        params = [phone]
        if date_norm != "any":
            query += "AND s.date = ? "
            params.append(date_norm)
        query += "ORDER BY s.date, s.time"

        matches = conn.execute(query, params).fetchall()
        if not matches:
            return {"ok": False, "error": "not_found"}

        target = matches[0]
        conn.execute(
            "UPDATE appointments SET status = 'cancelled' WHERE id = ?",
            (target["appointment_id"],),
        )
        conn.execute(
            "UPDATE slots SET status = 'available' WHERE id = ?", (target["slot_id"],)
        )
        return {
            "ok": True,
            "doctor_name": target["doctor_name"],
            "specialty": target["specialty"],
            "date": target["date"],
            "time": target["time"],
            "phone_number": phone,
            "other_appointments_remaining": len(matches) - 1,
        }


def list_appointments():
    with _conn() as conn:
        rows = conn.execute(
            "SELECT a.id, a.phone_number, a.status, a.created_at, "
            "s.date, s.time, d.name as doctor_name, d.specialty "
            "FROM appointments a "
            "JOIN slots s ON s.id = a.slot_id "
            "JOIN doctors d ON d.id = s.doctor_id "
            "ORDER BY a.created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def record_tool_call(
    conversation_id: str,
    request_id: str | None,
    tool_name: str,
    arguments: dict,
    success: bool,
    error_reason: str | None,
    duration_ms: float,
):
    """Persist one tool invocation's outcome, for the /api/tool-calls audit endpoint."""
    with _conn() as conn:
        conn.execute(
            "INSERT INTO tool_calls (conversation_id, request_id, tool_name, arguments, "
            "success, error_reason, duration_ms, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                conversation_id,
                request_id,
                tool_name,
                json.dumps(arguments, default=str),
                1 if success else 0,
                error_reason,
                duration_ms,
                datetime.now().isoformat(),
            ),
        )


def list_tool_calls(
    limit: int = 100,
    tool_name: str | None = None,
    success: bool | None = None,
    conversation_id: str | None = None,
):
    query = "SELECT * FROM tool_calls WHERE 1 = 1 "
    params: list = []
    if tool_name:
        query += "AND tool_name = ? "
        params.append(tool_name)
    if success is not None:
        query += "AND success = ? "
        params.append(1 if success else 0)
    if conversation_id:
        query += "AND conversation_id = ? "
        params.append(conversation_id)
    query += "ORDER BY created_at DESC LIMIT ?"
    params.append(limit)

    with _conn() as conn:
        rows = conn.execute(query, params).fetchall()
        results = []
        for r in rows:
            row = dict(r)
            row["success"] = bool(row["success"])
            try:
                row["arguments"] = json.loads(row["arguments"]) if row["arguments"] else {}
            except json.JSONDecodeError:
                pass
            results.append(row)
        return results


def record_usage_event(
    conversation_id: str,
    stage: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    characters: int = 0,
    audio_seconds: float = 0.0,
    cost_usd: float = 0.0,
):
    """Persist one stage's resource usage, for per-conversation and aggregate cost reporting."""
    with _conn() as conn:
        conn.execute(
            "INSERT INTO usage_events (conversation_id, stage, prompt_tokens, completion_tokens, "
            "characters, audio_seconds, cost_usd, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                conversation_id,
                stage,
                prompt_tokens,
                completion_tokens,
                characters,
                audio_seconds,
                cost_usd,
                datetime.now().isoformat(),
            ),
        )


def get_conversation_usage(conversation_id: str):
    with _conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(prompt_tokens), 0) as prompt_tokens, "
            "COALESCE(SUM(completion_tokens), 0) as completion_tokens, "
            "COALESCE(SUM(characters), 0) as characters, "
            "COALESCE(SUM(audio_seconds), 0) as audio_seconds, "
            "COALESCE(SUM(cost_usd), 0) as cost_usd, "
            "COUNT(*) as event_count "
            "FROM usage_events WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
        return dict(row)


def get_usage_summary(limit_conversations: int = 20):
    """Aggregate totals across all calls, plus a per-conversation breakdown."""
    with _conn() as conn:
        totals = conn.execute(
            "SELECT COALESCE(SUM(prompt_tokens), 0) as prompt_tokens, "
            "COALESCE(SUM(completion_tokens), 0) as completion_tokens, "
            "COALESCE(SUM(characters), 0) as characters, "
            "COALESCE(SUM(audio_seconds), 0) as audio_seconds, "
            "COALESCE(SUM(cost_usd), 0) as cost_usd, "
            "COUNT(DISTINCT conversation_id) as conversation_count "
            "FROM usage_events"
        ).fetchone()
        per_conversation = conn.execute(
            "SELECT conversation_id, "
            "SUM(prompt_tokens) as prompt_tokens, SUM(completion_tokens) as completion_tokens, "
            "SUM(characters) as characters, SUM(audio_seconds) as audio_seconds, "
            "SUM(cost_usd) as cost_usd, MAX(created_at) as last_activity_at "
            "FROM usage_events GROUP BY conversation_id "
            "ORDER BY last_activity_at DESC LIMIT ?",
            (limit_conversations,),
        ).fetchall()
        return {
            "totals": dict(totals),
            "conversations": [dict(r) for r in per_conversation],
        }
