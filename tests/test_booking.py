"""Checks the booking rules in the database."""
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path

from app.database import booking as b

RAVI, SITA = "9845012345", "9876543210"


class BookingTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = str(Path(self.dir.name) / "test.db")
        self.conn = b.connect(self.path)
        today = date.today()
        self.monday = today + timedelta(days=7 - today.weekday())
        b.add_slots(self.conn, self.monday)
        self.slots = b.check_slots(self.conn, self.monday.isoformat())

    def tearDown(self):
        self.conn.close()
        self.dir.cleanup()

    def test_two_callers_same_slot_only_one_wins(self):
        slot, results = self.slots[0]["id"], []
        gate = threading.Barrier(2)

        def caller(name, phone):
            conn = b.connect(self.path)
            gate.wait()  # both callers go at the same moment
            results.append(b.book_appointment(conn, name, phone, slot, name))
            conn.close()

        calls = [threading.Thread(target=caller, args=a) for a in (("Ravi", RAVI), ("Sita", SITA))]
        for t in calls: t.start()
        for t in calls: t.join()
        self.assertEqual(sorted(r["ok"] for r in results), [False, True])

    def test_retry_does_not_book_twice(self):
        slot = self.slots[0]["id"]
        first = b.book_appointment(self.conn, "Ravi", RAVI, slot, "req-1")
        again = b.book_appointment(self.conn, "Ravi", RAVI, slot, "req-1")
        self.assertTrue(first["ok"])
        self.assertEqual(first, again)

    def test_failed_reschedule_keeps_old_booking(self):
        old, taken = self.slots[0]["id"], self.slots[1]["id"]
        ravi = b.book_appointment(self.conn, "Ravi", RAVI, old, "r1")["appointment_id"]
        b.book_appointment(self.conn, "Sita", SITA, taken, "r2")
        self.assertEqual(b.reschedule(self.conn, ravi, RAVI, taken)["error"], "slot_taken")
        row = self.conn.execute("SELECT slot_id, status FROM appointments WHERE id=?", (ravi,)).fetchone()
        self.assertEqual(tuple(row), (old, "booked"))

    def test_reschedule_frees_old_slot(self):
        old, new = self.slots[0]["id"], self.slots[1]["id"]
        ravi = b.book_appointment(self.conn, "Ravi", RAVI, old, "r1")["appointment_id"]
        self.assertTrue(b.reschedule(self.conn, ravi, RAVI, new)["ok"])
        free = [s["id"] for s in b.check_slots(self.conn, self.monday.isoformat())]
        self.assertIn(old, free)
        self.assertNotIn(new, free)

    def test_wrong_phone_cannot_cancel(self):
        ravi = b.book_appointment(self.conn, "Ravi", RAVI, self.slots[0]["id"], "r1")["appointment_id"]
        self.assertFalse(b.cancel(self.conn, ravi, SITA)["ok"])
        self.assertTrue(b.cancel(self.conn, ravi, RAVI)["ok"])

    def test_closed_on_sunday(self):
        sunday = self.monday + timedelta(days=6)
        self.assertEqual(b.check_slots(self.conn, sunday.isoformat()), [])

    def test_phone_check(self):
        self.assertEqual(b.clean_phone("+91 98450 12345"), RAVI)
        self.assertIsNone(b.clean_phone("98450"))


if __name__ == "__main__":
    unittest.main()
