"""Booking rules for the voice bot. The LLM calls these; the database decides the facts."""
import re
from datetime import date, datetime, time, timedelta

from app.database import db

CLOSED_WEEKDAY = 6  # Sunday (Monday is 0)
OPEN_HOURS = ((10, 13), (17, 19))  # 10 AM to 1 PM, 5 PM to 7 PM


def is_open(now: datetime) -> bool:
    """True if clinic staff are there to answer a call."""
    return now.weekday() != CLOSED_WEEKDAY and any(a <= now.hour < b for a, b in OPEN_HOURS)


SCHEMA = """
CREATE TABLE IF NOT EXISTS slots (
    id {ID},
    start TEXT NOT NULL UNIQUE              -- e.g. 2026-12-19T17:00
);
CREATE TABLE IF NOT EXISTS appointments (
    id {ID},
    slot_id INTEGER NOT NULL REFERENCES slots(id),
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'booked',  -- booked or cancelled
    request_id TEXT NOT NULL UNIQUE         -- same request twice = one booking
);
-- Only one ACTIVE booking per slot. This line prevents double booking.
CREATE UNIQUE INDEX IF NOT EXISTS one_booking_per_slot
    ON appointments(slot_id) WHERE status = 'booked';
"""


def connect(target=None):
    """Open the database: a SQLite file path or a PostgreSQL URL."""
    conn = db.Database(target or db.default_target())
    conn.create_tables(SCHEMA)
    return conn


def add_slots(conn, first_day: date, days=7, hours=(10, 11, 12, 17, 18)):
    """Create the clinic's slots. Closed on Sunday."""
    with conn.transaction():
        for n in range(days):
            day = first_day + timedelta(days=n)
            if day.weekday() == CLOSED_WEEKDAY:
                continue
            for hour in hours:
                start = datetime.combine(day, time(hour)).isoformat(timespec="minutes")
                conn.execute("INSERT INTO slots(start) VALUES (?) ON CONFLICT (start) DO NOTHING", (start,))


def only_digits(text: str) -> str:
    """Keep the digits and turn Kannada or Hindi digits (೯, ९) into 0-9."""
    return "".join(str(int(c)) for c in text if c.isdecimal())


def clean_phone(phone: str) -> str | None:
    """Return a 10-digit Indian mobile number, or None if it is not valid."""
    digits = only_digits(phone)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    return digits if re.fullmatch(r"[6-9]\d{9}", digits) else None


def _now():
    return datetime.now().isoformat(timespec="minutes")


def _slot_is_open(conn, slot_id):
    """True if the slot exists and is in the future."""
    return conn.execute(
        "SELECT 1 FROM slots WHERE id = ? AND start > ?", (slot_id, _now())
    ).fetchone() is not None


def check_slots(conn, day: str) -> list[dict]:
    """Free future slots on a day, given as YYYY-MM-DD."""
    rows = conn.execute(
        """SELECT id, start FROM slots
           WHERE start LIKE ? AND start > ?
             AND id NOT IN (SELECT slot_id FROM appointments WHERE status = 'booked')
           ORDER BY start""",
        (day + "T%", _now()),
    )
    return rows.fetchall()


def free_slot_start(conn, slot_id) -> str | None:
    """The start time of a slot if it is free and in the future, otherwise None."""
    row = conn.execute(
        """SELECT start FROM slots WHERE id = ? AND start > ?
             AND id NOT IN (SELECT slot_id FROM appointments WHERE status = 'booked')""",
        (slot_id, _now()),
    ).fetchone()
    return row["start"] if row else None


def book_appointment(conn, name, phone, slot_id, request_id) -> dict:
    """Book a slot. Safe to retry with the same request_id."""
    phone = clean_phone(phone)
    if not phone:
        return {"ok": False, "error": "invalid_phone"}

    def already_saved():
        return conn.execute(
            "SELECT id FROM appointments WHERE request_id = ?", (request_id,)
        ).fetchone()

    if saved := already_saved():
        return {"ok": True, "appointment_id": saved["id"]}
    if not _slot_is_open(conn, slot_id):
        return {"ok": False, "error": "slot_not_available"}
    try:
        with conn.transaction():  # saves fully, or not at all
            new = conn.execute(
                """INSERT INTO appointments(slot_id, name, phone, request_id)
                   VALUES (?, ?, ?, ?) RETURNING id""",
                (slot_id, name, phone, request_id),
            ).fetchone()
        return {"ok": True, "appointment_id": new["id"]}
    except db.IntegrityError:
        if saved := already_saved():  # the same request arrived twice together
            return {"ok": True, "appointment_id": saved["id"]}
        return {"ok": False, "error": "slot_taken"}


def reschedule(conn, appointment_id, phone, new_slot_id) -> dict:
    """Move a booking. If the new slot is taken, the old booking stays."""
    if not _slot_is_open(conn, new_slot_id):
        return {"ok": False, "error": "slot_not_available"}
    try:
        with conn.transaction():
            cur = conn.execute(
                """UPDATE appointments SET slot_id = ?
                   WHERE id = ? AND phone = ? AND status = 'booked'""",
                (new_slot_id, appointment_id, clean_phone(phone)),
            )
    except db.IntegrityError:
        return {"ok": False, "error": "slot_taken"}
    return {"ok": True} if cur.rowcount else {"ok": False, "error": "booking_not_found"}


def cancel(conn, appointment_id, phone) -> dict:
    with conn.transaction():
        cur = conn.execute(
            """UPDATE appointments SET status = 'cancelled'
               WHERE id = ? AND phone = ? AND status = 'booked'""",
            (appointment_id, clean_phone(phone)),
        )
    return {"ok": True} if cur.rowcount else {"ok": False, "error": "booking_not_found"}


def find_bookings(conn, phone) -> list[dict]:
    """Upcoming active bookings for one phone number."""
    rows = conn.execute(
        """SELECT a.id AS appointment_id, a.name, s.start
           FROM appointments a JOIN slots s ON s.id = a.slot_id
           WHERE a.phone = ? AND a.status = 'booked' AND s.start > ?
           ORDER BY s.start""",
        (clean_phone(phone), _now()),
    )
    return rows.fetchall()
