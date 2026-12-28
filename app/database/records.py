"""Messages for staff, call statistics and privacy clean-up.

Privacy choice: what people say is never stored here. A call record keeps only
numbers, what happened, and the last four digits of the caller's phone.
"""
from datetime import datetime, timedelta

from app.database import booking

KEEP_DAYS = 90

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id {ID},
    created TEXT NOT NULL,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    message TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS calls (
    id {ID},
    started TEXT NOT NULL,
    caller TEXT NOT NULL,        -- last four digits only
    seconds INTEGER NOT NULL,
    turns INTEGER NOT NULL,
    avg_reply REAL,              -- seconds from customer stopping to bot speaking
    slowest_reply REAL,
    errors INTEGER NOT NULL,
    outcomes TEXT NOT NULL       -- e.g. "book" or "message", empty if nothing was done
);
"""


def connect(target=None):
    conn = booking.connect(target)
    conn.create_tables(SCHEMA)
    return conn


def save_message(conn, name, phone, message):
    with conn.transaction():
        conn.execute(
            "INSERT INTO messages(created, name, phone, message) VALUES (?, ?, ?, ?)",
            (datetime.now().isoformat(timespec="minutes"), name, phone, message),
        )


class CallRecord:
    """Counts what happens in one call, then saves one row."""

    def __init__(self, caller_phone=None):
        self.started = datetime.now()
        self.caller = caller_phone[-4:] if caller_phone else "hidden"
        self.turns = 0
        self.errors = 0
        self.replies = []
        self.last_voice = None  # when the customer was last heard
        self.last_reply = 0.0

    def bot_started_speaking(self, at):
        """Add one reply time, but only if the customer spoke since the last reply."""
        if self.last_voice and self.last_reply < self.last_voice < at:
            self.replies.append(at - self.last_voice)
            self.last_reply = at

    def save(self, conn, outcomes):
        seconds = round((datetime.now() - self.started).total_seconds())
        average = round(sum(self.replies) / len(self.replies), 2) if self.replies else None
        slowest = round(max(self.replies), 2) if self.replies else None
        with conn.transaction():
            conn.execute(
                """INSERT INTO calls(started, caller, seconds, turns, avg_reply, slowest_reply, errors, outcomes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (self.started.isoformat(timespec="seconds"), self.caller, seconds, self.turns,
                 average, slowest, self.errors, ", ".join(outcomes)),
            )


def delete_old(conn, days=KEEP_DAYS):
    """Delete personal data we no longer need."""
    limit = (datetime.now() - timedelta(days=days)).isoformat(timespec="minutes")
    with conn.transaction():
        conn.execute(
            "DELETE FROM appointments WHERE slot_id IN (SELECT id FROM slots WHERE start < ?)", (limit,)
        )
        conn.execute("DELETE FROM messages WHERE created < ?", (limit,))
        conn.execute("DELETE FROM calls WHERE started < ?", (limit,))


def delete_person(conn, phone) -> int:
    """Delete the appointments and messages of one phone number."""
    phone = booking.clean_phone(phone)
    with conn.transaction():
        count = conn.execute("DELETE FROM appointments WHERE phone = ?", (phone,)).rowcount
        count += conn.execute("DELETE FROM messages WHERE phone = ?", (phone,)).rowcount
    return count
