"""The brain, shared by the text bot and the voice bot: tools and safety rules."""
import os
import uuid
from contextlib import closing
from datetime import date, datetime

from langchain.agents import create_agent
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from app.agent.prompt import CLINIC_INFO, PROMPT
from app.database import booking, records

DB_PATH = os.getenv("DB_PATH", "clinic.db")


def _db():
    # A new connection per tool call, because tools may run in other threads.
    return closing(records.connect(DB_PATH))


def prepare_db():
    """Make sure the next two weeks have slots, and delete old personal data."""
    with _db() as conn:
        records.delete_old(conn)
        booking.add_slots(conn, date.today(), days=14)


def _when(start):
    """A readable time, so the LLM never works out the weekday itself."""
    return datetime.fromisoformat(start).strftime("%A %d %B %Y, %I:%M %p")


def _spaced(digits):
    return " ".join(digits)


NOBODY = {"ok": False, "error": "nobody_available", "next_step": "offer_to_take_a_message"}


class Call:
    """One phone call. Remembers the caller and any change waiting for a yes.

    A change is saved only if these happen in order:
    1. a prepare tool runs  2. the bot speaks  3. the customer speaks  4. confirm runs
    """

    def __init__(self, caller_id=None):
        self.caller_phone = booking.clean_phone(caller_id or "")
        self.pending = None  # the function that will save the change
        self.stage = None  # "prepared" -> "read_out" -> "answered"
        self.last_words = ""  # what the customer said last, used to check phone digits
        self.outcomes = []  # what was achieved, for the call report

    # The text and voice apps report who spoke. The LLM cannot call these.
    def bot_spoke(self):
        if self.stage == "prepared":
            self.stage = "read_out"

    def customer_spoke(self, words=""):
        self.last_words = words
        if self.stage == "read_out":
            self.stage = "answered"

    def _prepare(self, save, **details):
        self.pending, self.stage, self.action = save, "prepared", details["action"]
        return {"ok": True, "saved": False, "ask_customer_to_confirm": details}

    def _phone(self, phone):
        return self.caller_phone if phone == "caller_id" else booking.clean_phone(phone)

    def _phone_label(self, phone):
        if phone == self.caller_phone:
            return f"the number you are calling from, ending {_spaced(phone[-4:])}"
        return _spaced(phone)

    # ---- Tools the LLM can use ----

    def check_phone(self, digits: str) -> dict:
        """Check a spoken phone number. Pass all the digits heard so far, e.g. 98450."""
        phone = booking.clean_phone(digits)
        if phone:
            return {"ok": True, "phone": phone, "read_back": f"{_spaced(phone[:5])}, {_spaced(phone[5:])}"}
        heard = booking.only_digits(digits)
        if len(heard) < 10:
            # The LLM sometimes passes only some of the digits, so check what was really said.
            full = booking.clean_phone(self.last_words)
            if heard and full and full.startswith(heard):
                return self.check_phone(full)
            return {"ok": False, "error": "digits_missing", "heard": heard, "missing": 10 - len(heard)}
        return {"ok": False, "error": "invalid_number_ask_again"}

    def check_slots(self, day: str) -> dict:
        """Get the free slots on one day. day must be YYYY-MM-DD."""
        try:
            wanted = date.fromisoformat(day)
        except ValueError:
            return {"ok": False, "error": "invalid_date"}
        if wanted.weekday() == booking.CLOSED_WEEKDAY:
            return {"ok": True, "slots": [], "reason": "clinic_closed_on_sunday"}
        with _db() as conn:
            slots = booking.check_slots(conn, wanted.isoformat())
        return {"ok": True, "slots": [{"slot_id": s["id"], "when": _when(s["start"])} for s in slots]}

    def find_bookings(self) -> dict:
        """Find the upcoming bookings made with the number the customer is calling from."""
        if not self.caller_phone:
            return {"ok": False, "error": "caller_number_hidden_offer_to_connect_to_staff"}
        with _db() as conn:
            rows = booking.find_bookings(conn, self.caller_phone)
        return {
            "ok": True,
            "bookings": [
                {"appointment_id": r["appointment_id"], "name": r["name"], "when": _when(r["start"])}
                for r in rows
            ],
        }

    def prepare_booking(self, name: str, phone: str, slot_id: int) -> dict:
        """Get a new booking ready. Saves nothing. phone is 10 digits, or "caller_id"."""
        number = self._phone(phone)
        if not number:
            return {"ok": False, "error": "invalid_phone"}
        with _db() as conn:
            start = booking.free_slot_start(conn, slot_id)
        if not start:
            return {"ok": False, "error": "slot_not_available"}
        request_id = uuid.uuid4().hex  # made once here, so a retry cannot book twice

        def save(conn):
            return booking.book_appointment(conn, name, number, slot_id, request_id)

        return self._prepare(
            save, action="book", name=name, phone=self._phone_label(number), when=_when(start)
        )

    def prepare_reschedule(self, appointment_id: int, new_slot_id: int) -> dict:
        """Get a change of time ready. Saves nothing."""
        with _db() as conn:
            old = self._own_booking(conn, appointment_id)
            start = booking.free_slot_start(conn, new_slot_id)
        if not old:
            return {"ok": False, "error": "booking_not_found"}
        if not start:
            return {"ok": False, "error": "slot_not_available"}

        def save(conn):
            return booking.reschedule(conn, appointment_id, self.caller_phone, new_slot_id)

        return self._prepare(
            save, action="reschedule", name=old["name"], old_time=_when(old["start"]), new_time=_when(start)
        )

    def prepare_cancel(self, appointment_id: int) -> dict:
        """Get a cancellation ready. Saves nothing."""
        with _db() as conn:
            old = self._own_booking(conn, appointment_id)
        if not old:
            return {"ok": False, "error": "booking_not_found"}

        def save(conn):
            return booking.cancel(conn, appointment_id, self.caller_phone)

        return self._prepare(save, action="cancel", name=old["name"], when=_when(old["start"]))

    def confirm(self) -> dict:
        """Save the prepared change. Call only after the customer says yes to its details."""
        if not self.pending:
            return {"ok": False, "error": "nothing_prepared"}
        if self.stage != "answered":  # the rule the LLM cannot skip
            return {"ok": False, "error": "say_the_details_and_wait_for_the_customer_to_answer"}
        with _db() as conn:
            result = self.pending(conn)
        if result["ok"]:
            self.outcomes.append(self.action)
        self.pending = self.stage = None
        return result

    def transfer_to_human(self, reason: str) -> dict:
        """Connect the customer to the clinic staff. reason is a few words."""
        return NOBODY  # channels/voice.py replaces this on a real phone line

    def take_message(self, name: str, phone: str, message: str) -> dict:
        """Save a short message for the staff. phone is 10 digits, or "caller_id"."""
        number = self._phone(phone)
        if not number:
            return {"ok": False, "error": "invalid_phone"}
        with _db() as conn:
            records.save_message(conn, name, number, message)
        self.outcomes.append("message")
        return {"ok": True}

    def _own_booking(self, conn, appointment_id):
        """Privacy rule: a caller can only see and change bookings under their own number."""
        rows = booking.find_bookings(conn, self.caller_phone or "")
        return next((r for r in rows if r["appointment_id"] == appointment_id), None)

    def tools(self):
        return [
            self.check_phone,
            self.check_slots,
            self.find_bookings,
            self.prepare_booking,
            self.prepare_reschedule,
            self.prepare_cancel,
            self.confirm,
            self.transfer_to_human,
            self.take_message,
        ]

    def prompt(self):
        if self.caller_phone:
            # The LLM sees only the last four digits, so it can never read out the rest.
            phone_rule = (
                "- When you need a phone number, first ask if you should use the number they are\n"
                f"  calling from, ending {_spaced(self.caller_phone[-4:])}. If yes, pass \"caller_id\" as the phone.\n"
                "  If no, ask for the other number."
            )
        else:
            phone_rule = "- The caller's number is not known, so ask for it when you need it."
        return PROMPT.format(
            today=date.today().strftime("%A %Y-%m-%d"), phone_rule=phone_rule, clinic_info=CLINIC_INFO
        )


def build_agent(model, call):
    """The text version: a LangGraph agent."""
    return create_agent(
        model,
        tools=[tool(t) for t in call.tools()],
        system_prompt=call.prompt(),
        checkpointer=InMemorySaver(),  # remembers the conversation
    )
