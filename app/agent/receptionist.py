"""The brain, shared by the text bot and the voice bot: tools and safety rules."""
import uuid
from contextlib import closing
from datetime import date, datetime

from langchain.agents import create_agent
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from app.agent import otp
from app.agent.prompt import CLINIC_INFO, PROMPT
from app.database import booking, db, records

DATABASE = None  # a SQLite path or PostgreSQL URL; None means DATABASE_URL or DB_PATH from .env


def open_db():
    # A new connection per tool call, because tools may run in other threads.
    return closing(records.connect(DATABASE or db.default_target()))



def prepare_db():
    """Make sure the next two weeks have slots, and delete old personal data."""
    with open_db() as conn:
        records.delete_old(conn)
        booking.add_slots(conn, date.today(), days=14)


def _when(start):
    """A readable time, so the LLM never works out the weekday itself."""
    return datetime.fromisoformat(start).strftime("%A %d %B %Y, %I:%M %p")


def _spaced(digits):
    return " ".join(digits)


NOBODY = {"ok": False, "error": "nobody_available", "next_step": "offer_to_take_a_message"}
NOT_VERIFIED = {"ok": False, "error": "phone_not_verified", "next_step": "send_code_to_their_number"}
GIVE_UP = "offer_to_connect_to_staff"


def demo_sms(phone, text):
    """No paid SMS service, so the 'SMS' is printed in the terminal. Only the tester sees it."""
    print(f"\n   [demo SMS to number ending {phone[-4:]}] {text}\n", flush=True)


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
        self.phone_check = otp.PhoneCheck()
        self.booked_here = {}  # appointment_id -> phone, for bookings made in this call
        self.second_booking = None  # "asked" -> "read_out" -> "answered", like a change
        self.send_sms = demo_sms  # channels/voice.py also tells the web call page

    # The text and voice apps report who spoke. The LLM cannot call these.
    def bot_spoke(self):
        if self.stage == "prepared":
            self.stage = "read_out"
        if self.second_booking == "asked":
            self.second_booking = "read_out"

    def customer_spoke(self, words=""):
        self.last_words = words
        if self.stage == "read_out":
            self.stage = "answered"
        if self.second_booking == "read_out":
            self.second_booking = "answered"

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
        with open_db() as conn:
            slots = booking.check_slots(conn, wanted.isoformat())
        return {"ok": True, "slots": [{"slot_id": s["id"], "when": _when(s["start"])} for s in slots]}

    def send_code(self, phone: str) -> dict:
        """Send a one-time code by SMS, to check the customer owns this phone. phone is 10 digits, or "caller_id"."""
        number = self._phone(phone)
        if not number:
            return {"ok": False, "error": "invalid_phone"}
        if self.phone_check.verified == number:
            return {"ok": True, "already_verified": True}
        code = self.phone_check.new_code(number)
        if not code:
            return {"ok": False, "error": "too_many_codes", "next_step": GIVE_UP}
        try:
            self.send_sms(number, f"Your Sunrise Clinic code is {code}. It works for 5 minutes.")
        except Exception:
            return {"ok": False, "error": "sms_not_sent", "next_step": GIVE_UP}
        # The code itself is never returned: the LLM must not know it.
        return {"ok": True, "sent_to": self._phone_label(number), "next_step": "ask_for_the_6_digit_code"}

    def check_code(self, code: str) -> dict:
        """Check the code the customer read out from the SMS."""
        digits = booking.only_digits(code)
        if len(digits) != otp.DIGITS:
            heard = booking.only_digits(self.last_words)  # the LLM may drop a digit
            if len(heard) != otp.DIGITS:
                return {"ok": False, "error": "ask_for_all_6_digits"}
            digits = heard
        error = self.phone_check.check(digits)
        if error == "wrong_code":
            return {"ok": False, "error": error, "next_step": "ask_them_to_read_it_again"}
        if error == "no_code_sent":
            return {"ok": False, "error": error}
        if error:
            return {"ok": False, "error": error, "next_step": "offer_a_new_code_or_staff"}
        return {"ok": True, "verified": self._phone_label(self.phone_check.verified)}

    def find_bookings(self) -> dict:
        """Find the upcoming bookings of the verified phone number."""
        if not self.phone_check.verified:
            return NOT_VERIFIED
        with open_db() as conn:
            rows = booking.find_bookings(conn, self.phone_check.verified)
        return {
            "ok": True,
            "bookings": [
                {"appointment_id": r["appointment_id"], "name": r["name"], "when": _when(r["start"])}
                for r in rows
            ],
        }

    def prepare_booking(self, name: str, phone: str, slot_id: int, another_booking: bool = False) -> dict:
        """Get a new booking ready. Saves nothing. phone is 10 digits, or "caller_id".
        another_booking: true only if the customer said they want a second booking, not a move."""
        number = self._phone(phone)
        if not number:
            return {"ok": False, "error": "invalid_phone"}
        if self.booked_here and not (another_booking and self.second_booking == "answered"):
            # A customer who changes their mind usually wants to move the booking, not add one.
            # The LLM must ask, and the customer must answer, before a second booking.
            self.second_booking = "asked"
            with open_db() as conn:
                rows = [self._own_booking(conn, i, p) for i, p in self.booked_here.items()]
            return {
                "ok": False,
                "error": "already_booked_in_this_call",
                "booked_in_this_call": [
                    {"appointment_id": r["appointment_id"], "name": r["name"], "when": _when(r["start"])}
                    for r in rows if r
                ],
                "next_step": "ask_if_they_want_to_move_that_booking_or_make_another_one",
            }
        with open_db() as conn:
            start = booking.free_slot_start(conn, slot_id)
        if not start:
            return {"ok": False, "error": "slot_not_available"}
        request_id = uuid.uuid4().hex  # made once here, so a retry cannot book twice

        def save(conn):
            result = booking.book_appointment(conn, name, number, slot_id, request_id)
            if result["ok"]:
                self.booked_here[result["appointment_id"]] = number
                self.second_booking = None  # a third booking needs a new question
            return result

        details = {"name": name, "phone": self._phone_label(number), "when": _when(start)}
        if self.booked_here:
            details["note"] = "this_is_an_extra_booking_the_earlier_one_stays"
        return self._prepare(save, action="book", **details)

    def prepare_reschedule(self, appointment_id: int, new_slot_id: int) -> dict:
        """Get a change of time ready. Saves nothing."""
        phone = self._phone_for(appointment_id)
        if not phone:
            return NOT_VERIFIED
        with open_db() as conn:
            old = self._own_booking(conn, appointment_id, phone)
            start = booking.free_slot_start(conn, new_slot_id)
        if not old:
            return {"ok": False, "error": "booking_not_found"}
        if not start:
            return {"ok": False, "error": "slot_not_available"}

        def save(conn):
            return booking.reschedule(conn, appointment_id, phone, new_slot_id)

        return self._prepare(
            save, action="reschedule", name=old["name"], old_time=_when(old["start"]), new_time=_when(start)
        )

    def prepare_cancel(self, appointment_id: int) -> dict:
        """Get a cancellation ready. Saves nothing."""
        phone = self._phone_for(appointment_id)
        if not phone:
            return NOT_VERIFIED
        with open_db() as conn:
            old = self._own_booking(conn, appointment_id, phone)
        if not old:
            return {"ok": False, "error": "booking_not_found"}

        def save(conn):
            result = booking.cancel(conn, appointment_id, phone)
            if result["ok"]:
                self.booked_here.pop(appointment_id, None)
            return result

        return self._prepare(save, action="cancel", name=old["name"], when=_when(old["start"]))

    def confirm(self) -> dict:
        """Save the prepared change. Call only after the customer says yes to its details."""
        if not self.pending:
            return {"ok": False, "error": "nothing_prepared"}
        if self.stage != "answered":  # the rule the LLM cannot skip
            return {"ok": False, "error": "say_the_details_and_wait_for_the_customer_to_answer"}
        with open_db() as conn:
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
        with open_db() as conn:
            records.save_message(conn, name, number, message)
        self.outcomes.append("message")
        return {"ok": True}

    def _phone_for(self, appointment_id):
        """Who may change this booking: one made in this call, or one of the number proved by code."""
        return self.booked_here.get(appointment_id) or self.phone_check.verified

    def _own_booking(self, conn, appointment_id, phone):
        """Privacy rule: a caller can only change bookings under the number they may use."""
        rows = booking.find_bookings(conn, phone)
        return next((r for r in rows if r["appointment_id"] == appointment_id), None)

    def tools(self):
        return [
            self.check_phone,
            self.check_slots,
            self.send_code,
            self.check_code,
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
