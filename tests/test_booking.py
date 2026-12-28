"""Checks the booking rules in the database (SQLite and PostgreSQL)."""
import threading
from datetime import date, timedelta

import pytest

from app.database import booking as b

RAVI, SITA = "9845012345", "9876543210"
MONDAY = date.today() + timedelta(days=7 - date.today().weekday())


@pytest.fixture
def conn(database):
    conn = b.connect(database)
    b.add_slots(conn, MONDAY)
    yield conn
    conn.close()


@pytest.fixture
def slots(conn):
    return [s["id"] for s in b.check_slots(conn, MONDAY.isoformat())]


def test_two_callers_same_slot_only_one_wins(database, slots):
    results, gate = [], threading.Barrier(2)

    def caller(name, phone):
        conn = b.connect(database)
        gate.wait()  # both callers go at the same moment
        results.append(b.book_appointment(conn, name, phone, slots[0], name))
        conn.close()

    calls = [threading.Thread(target=caller, args=a) for a in (("Ravi", RAVI), ("Sita", SITA))]
    for t in calls:
        t.start()
    for t in calls:
        t.join()
    assert sorted(r["ok"] for r in results) == [False, True]


def test_retry_does_not_book_twice(conn, slots):
    first = b.book_appointment(conn, "Ravi", RAVI, slots[0], "req-1")
    again = b.book_appointment(conn, "Ravi", RAVI, slots[0], "req-1")
    assert first["ok"]
    assert first == again


def test_failed_reschedule_keeps_old_booking(conn, slots):
    old, taken = slots[0], slots[1]
    ravi = b.book_appointment(conn, "Ravi", RAVI, old, "r1")["appointment_id"]
    b.book_appointment(conn, "Sita", SITA, taken, "r2")
    assert b.reschedule(conn, ravi, RAVI, taken)["error"] == "slot_taken"
    row = conn.execute("SELECT slot_id, status FROM appointments WHERE id = ?", (ravi,)).fetchone()
    assert (row["slot_id"], row["status"]) == (old, "booked")


def test_reschedule_frees_old_slot(conn, slots):
    old, new = slots[0], slots[1]
    ravi = b.book_appointment(conn, "Ravi", RAVI, old, "r1")["appointment_id"]
    assert b.reschedule(conn, ravi, RAVI, new)["ok"]
    free = [s["id"] for s in b.check_slots(conn, MONDAY.isoformat())]
    assert old in free
    assert new not in free


def test_wrong_phone_cannot_cancel(conn, slots):
    ravi = b.book_appointment(conn, "Ravi", RAVI, slots[0], "r1")["appointment_id"]
    assert not b.cancel(conn, ravi, SITA)["ok"]
    assert b.cancel(conn, ravi, RAVI)["ok"]


def test_adding_slots_twice_adds_nothing(conn, slots):
    b.add_slots(conn, MONDAY)
    assert len(b.check_slots(conn, MONDAY.isoformat())) == len(slots)


def test_closed_on_sunday(conn):
    sunday = MONDAY + timedelta(days=6)
    assert b.check_slots(conn, sunday.isoformat()) == []


def test_phone_check():
    assert b.clean_phone("+91 98450 12345") == RAVI
    assert b.clean_phone("98450") is None
