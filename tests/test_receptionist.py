"""Checks the tools and safety rules with a scripted model (no API key or cost)."""
import asyncio
import re
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from livekit.agents import ToolError

from app.agent import otp, receptionist
from app.agent.prompt import greeting
from app.channels import voice
from app.database import booking, records

CALLER = "9845054321"
TODAY = date.today()
MONDAY = TODAY + timedelta(days=7 - TODAY.weekday())


@pytest.fixture
def call(database, monkeypatch):
    monkeypatch.setattr(receptionist, "DATABASE", database)
    with receptionist.open_db() as conn:
        booking.add_slots(conn, MONDAY, days=1)
    return receptionist.Call("+91" + CALLER)


def phone_inbox(call):
    """Catch the demo SMS messages of a call."""
    inbox = []
    call.send_sms = lambda phone, text: inbox.append((phone, text))
    return inbox


def code_in(inbox):
    return re.search(r"\d{6}", inbox[-1][1]).group()


def verify(call, phone="caller_id"):
    """The customer gets the code by SMS and reads it out."""
    inbox = phone_inbox(call)
    assert call.send_code(phone)["ok"]
    assert call.check_code(code_in(inbox))["ok"]


def saved_bookings(phone=CALLER):
    """What is really in the database, without going through the bot."""
    with receptionist.open_db() as conn:
        return booking.find_bookings(conn, phone)


def slots(call):
    return [s["slot_id"] for s in call.check_slots(MONDAY.isoformat())["slots"]]


def customer_says_yes(call):
    call.bot_spoke()
    call.customer_spoke()
    return call.confirm()


# ---- The confirmation rule ----

def test_cannot_save_before_customer_answers(call):
    assert call.confirm()["error"] == "nothing_prepared"
    call.prepare_booking("Ravi", "caller_id", slots(call)[0])
    assert call.confirm()["ok"] is False  # bot did not read the details out
    call.customer_spoke()
    assert call.confirm()["ok"] is False  # customer spoke before hearing the details
    call.bot_spoke()
    assert call.confirm()["ok"] is False  # customer has not answered yet
    assert saved_bookings() == []
    call.customer_spoke()
    assert call.confirm()["ok"] is True
    assert call.confirm()["error"] == "nothing_prepared"  # one yes saves only one change


def test_changed_details_need_a_new_yes(call):
    first, second = slots(call)[:2]
    call.prepare_booking("Ravi", "caller_id", first)
    call.bot_spoke()
    call.customer_spoke()
    call.prepare_booking("Ravi", "caller_id", second)
    assert call.confirm()["ok"] is False


def test_reschedule_and_cancel(call):
    first, second = slots(call)[:2]
    call.prepare_booking("Ravi", "caller_id", first)
    booked = customer_says_yes(call)["appointment_id"]
    verify(call)
    assert call.prepare_reschedule(booked, second)["ok"]
    assert customer_says_yes(call)["ok"]
    assert first in slots(call) and second not in slots(call)
    assert call.prepare_cancel(booked)["ok"]
    assert customer_says_yes(call)["ok"]
    assert call.find_bookings()["bookings"] == []


def test_changing_mind_after_booking_does_not_book_twice(call):
    first, second = slots(call)[:2]
    call.prepare_booking("Ravi", "caller_id", first)
    booked = customer_says_yes(call)["appointment_id"]
    # "Actually, make it 11" - the LLM tries to book again instead of moving the booking
    result = call.prepare_booking("Ravi", "caller_id", second)
    assert result["error"] == "already_booked_in_this_call"
    assert [(b["appointment_id"], b["name"]) for b in result["booked_in_this_call"]] == [(booked, "Ravi")]
    # Saying it is another booking does not help until the customer was asked and answered
    assert call.prepare_booking("Ravi", "caller_id", second, another_booking=True)["ok"] is False
    # The right way: move it. A booking made in this call needs no code.
    assert call.prepare_reschedule(booked, second)["ok"]
    assert customer_says_yes(call)["ok"]
    assert [b["start"] for b in saved_bookings()] == [slot_start(second)]


def test_second_booking_only_after_the_customer_answers(call):
    first, second, third = slots(call)[:3]
    call.prepare_booking("Ravi", "caller_id", first)
    customer_says_yes(call)
    call.prepare_booking("Sita", "caller_id", second)  # refused: the bot must ask first
    call.bot_spoke()  # "Move it, or book another one?"
    call.customer_spoke("another one, for my mother")
    result = call.prepare_booking("Sita", "caller_id", second, another_booking=True)
    assert result["ask_customer_to_confirm"]["note"] == "this_is_an_extra_booking_the_earlier_one_stays"
    assert customer_says_yes(call)["ok"]
    assert len(saved_bookings()) == 2
    # A third booking needs a new question
    assert call.prepare_booking("Raju", "caller_id", third, another_booking=True)["ok"] is False


def test_booking_from_this_call_can_be_cancelled_without_code(call):
    call.prepare_booking("Ravi", "caller_id", slots(call)[0])
    booked = customer_says_yes(call)["appointment_id"]
    assert call.prepare_cancel(booked)["ok"]
    assert customer_says_yes(call)["ok"]
    assert saved_bookings() == []
    # A new call from the same number still needs the code
    assert receptionist.Call("+91" + CALLER).prepare_cancel(booked)["error"] == "phone_not_verified"


def slot_start(slot_id):
    with receptionist.open_db() as conn:
        return conn.execute("SELECT start FROM slots WHERE id = ?", (slot_id,)).fetchone()["start"]


def test_slot_taken_while_customer_was_deciding(call):
    slot = slots(call)[0]
    call.prepare_booking("Ravi", "caller_id", slot)
    other = receptionist.Call("9876543210")
    other.prepare_booking("Sita", "caller_id", slot)
    assert customer_says_yes(other)["ok"]
    assert customer_says_yes(call)["error"] == "slot_taken"


class ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def test_llm_cannot_prepare_and_confirm_in_one_turn(call):
    def use(name, args, id):
        return AIMessage("", tool_calls=[{"name": name, "args": args, "id": id}])

    booking_args = {"name": "Ravi", "phone": "caller_id", "slot_id": slots(call)[0]}
    model = ScriptedModel(messages=iter([
        use("prepare_booking", booking_args, "1"), use("confirm", {}, "2"), AIMessage("Is that correct?"),
    ]))
    call.customer_spoke()
    receptionist.build_agent(model, call).invoke(
        {"messages": [("user", "just book it")]}, {"configurable": {"thread_id": "1"}}
    )
    assert saved_bookings() == []


# ---- Phone numbers, dates and clinic information ----

def test_caller_number_is_never_given_to_the_llm(call):
    assert "ending 4 3 2 1" in call.prompt()
    result = call.prepare_booking("Ravi", "caller_id", slots(call)[0])
    for text in (call.prompt(), str(result)):
        assert CALLER not in text.replace(" ", "")


def test_hidden_caller_number():
    for hidden in (None, "", "anonymous"):
        hidden_call = receptionist.Call(hidden)
        assert "number is not known" in hidden_call.prompt()
        assert hidden_call.prepare_booking("Ravi", "caller_id", 1)["error"] == "invalid_phone"


def test_check_phone_counts_digits(call):
    assert call.check_phone("98450")["missing"] == 5
    assert call.check_phone("98450 12345")["read_back"] == "9 8 4 5 0, 1 2 3 4 5"
    assert call.check_phone("98450 123456")["ok"] is False  # 11 digits


def test_check_phone_recovers_digits_the_llm_dropped(call):
    call.customer_spoke("दूसरा नंबर है 9845012345")
    assert call.check_phone("98450")["phone"] == "9845012345"
    assert call.check_phone("97777")["error"] == "digits_missing"  # not what was said


def test_kannada_and_hindi_digits():
    assert booking.clean_phone("೯೮೪೫೦ ೧೨೩೪೫") == "9845012345"
    assert booking.clean_phone("९८४५० १२३४५") == "9845012345"


def test_days(call):
    assert call.check_slots("kal")["error"] == "invalid_date"
    assert call.check_slots((MONDAY + timedelta(days=6)).isoformat())["reason"] == "clinic_closed_on_sunday"
    assert "Monday" in call.check_slots(MONDAY.isoformat())["slots"][0]["when"]


def test_clinic_info_is_in_the_prompt(call):
    assert "500 rupees" in call.prompt()


def test_caller_id_from_phone_line_and_laptop(monkeypatch):
    monkeypatch.setenv("TEST_CALLER_ID", "+919845054321")
    caller = SimpleNamespace(attributes={"sip.phoneNumber": "+919876543210"})
    ctx = SimpleNamespace(connect=AsyncMock(), wait_for_participant=AsyncMock(return_value=caller))
    ctx.is_fake_job = lambda: False
    assert asyncio.run(voice.get_caller_id(ctx)) == "9876543210"
    monkeypatch.setattr(voice, "PUBLIC_NUMBER", "9876543210")  # forwarded, real caller not shown
    assert asyncio.run(voice.get_caller_id(ctx)) is None
    caller.attributes.clear()
    assert asyncio.run(voice.get_caller_id(ctx)) is None
    ctx.is_fake_job = lambda: True
    assert asyncio.run(voice.get_caller_id(ctx)) == "+919845054321"


def test_web_page_never_gets_the_code(capsys):
    sent = []

    async def send_text(text, **options):
        sent.append((text, options))

    async def run():
        ctx = SimpleNamespace(room=SimpleNamespace(local_participant=SimpleNamespace(send_text=send_text)))
        send = voice.web_sms(ctx, asyncio.get_running_loop())
        await asyncio.to_thread(send, "9845011111", "Your Sunrise Clinic code is 482913.")

    asyncio.run(run())
    assert sent == [("Code sent to number ending 1111", {"topic": "code-sent", "compress": False})]
    assert "482913" in capsys.readouterr().out  # the tester reads it in the terminal


def test_only_web_calls_show_the_code_sent_note(monkeypatch):
    def room_with(kind):
        caller = SimpleNamespace(kind=kind)
        return SimpleNamespace(is_fake_job=lambda: False, room=SimpleNamespace(remote_participants={"c": caller}))

    assert voice.on_web_page(room_with(voice.rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD))
    assert not voice.on_web_page(room_with(voice.rtc.ParticipantKind.PARTICIPANT_KIND_SIP))
    assert not voice.on_web_page(SimpleNamespace(is_fake_job=lambda: True))


def test_voice_tools_match_text_tools(call):
    wanted = sorted(t.__name__ for t in call.tools())
    for on_phone in (False, True):
        tools = voice.clinic_agent(call, on_phone).tools
        assert sorted(t.info.name for t in tools) == wanted


# ---- Human handoff ----

def transfer(call, monkeypatch, staff_answers, is_open=True):
    """Run the phone transfer with a pretend staff phone."""
    class FakeTransfer:
        def __init__(self, **kwargs):
            assert kwargs["sip_call_to"] == "+919800000000"

        def __await__(self):
            if not staff_answers:
                raise ToolError("no answer")
            return iter(())

    monkeypatch.setattr(voice, "WarmTransferTask", FakeTransfer)
    monkeypatch.setattr(voice, "STAFF_PHONE", "+919800000000")
    monkeypatch.setattr(voice, "STAFF_TRUNK", "ST_test")
    monkeypatch.setattr(booking, "is_open", lambda now: is_open)
    ctx = SimpleNamespace(wait_for_playout=AsyncMock(), session=Mock())
    return asyncio.run(voice.phone_transfer(call)(ctx, "wants a person")), ctx.session


def test_transfer_when_staff_answer(call, monkeypatch):
    result, session = transfer(call, monkeypatch, staff_answers=True)
    assert result["ok"] and call.outcomes == ["transferred"]
    session.shutdown.assert_called_once()


def test_bot_stays_when_staff_cannot_answer(call, monkeypatch):
    for answers, is_open in ((False, True), (True, False)):
        result, session = transfer(call, monkeypatch, answers, is_open)
        assert result["error"] == "nobody_available"
        session.shutdown.assert_not_called()
    monkeypatch.setattr(voice, "PUBLIC_NUMBER", "9800000000")  # staff phone forwards to the bot
    assert transfer(call, monkeypatch, staff_answers=True)[0]["error"] == "nobody_available"
    assert call.outcomes == []


def test_greeting_matches_the_time():
    words = {h: greeting(datetime(2026, 12, 21, h)) for h in (5, 11, 12, 16, 17, 21, 22, 3)}
    assert words == {
        5: "Hi, good morning!", 11: "Hi, good morning!",
        12: "Hi, good afternoon!", 16: "Hi, good afternoon!",
        17: "Hi, good evening!", 21: "Hi, good evening!",
        22: "Hi, good day!", 3: "Hi, good day!",
    }


def test_open_hours():
    day = datetime(2026, 12, 21)  # Monday
    assert [booking.is_open(day.replace(hour=h)) for h in (9, 10, 13, 17, 19)] == [
        False, True, False, True, False]
    assert not booking.is_open(datetime(2026, 12, 20, 11))  # Sunday


# ---- Privacy and monitoring ----

def test_caller_cannot_see_or_change_other_peoples_bookings(call):
    call.prepare_booking("Ravi", "caller_id", slots(call)[0])
    booked = customer_says_yes(call)["appointment_id"]
    sita = receptionist.Call("9876543210")
    verify(sita)  # Sita proves her own number, not Ravi's
    assert sita.find_bookings()["bookings"] == []
    assert sita.prepare_reschedule(booked, slots(call)[0])["error"] == "booking_not_found"
    assert sita.prepare_cancel(booked)["error"] == "booking_not_found"


# ---- One-time codes (OTP) ----

def test_bookings_are_locked_until_the_code_is_checked(call):
    call.prepare_booking("Ravi", "caller_id", slots(call)[0])  # booking needs no code
    booked = customer_says_yes(call)["appointment_id"]
    later = receptionist.Call("+91" + CALLER)  # the same number calls again another day
    # Caller ID alone is not enough: it can be faked.
    for result in (later.find_bookings(), later.prepare_cancel(booked), later.prepare_reschedule(booked, 1)):
        assert result["error"] == "phone_not_verified"
    verify(later)
    assert [b["appointment_id"] for b in later.find_bookings()["bookings"]] == [booked]


def test_the_llm_never_sees_the_code(call):
    inbox = phone_inbox(call)
    result = call.send_code("caller_id")
    code = code_in(inbox)
    assert inbox[0][0] == CALLER  # the SMS goes to the full number
    assert code not in str(result) + call.prompt()
    assert call.check_code(code) == {"ok": True, "verified": "the number you are calling from, ending 4 3 2 1"}


def test_wrong_codes(call):
    inbox = phone_inbox(call)
    assert call.check_code("123456")["error"] == "no_code_sent"
    call.send_code("caller_id")
    code = code_in(inbox)
    wrong = f"{(int(code) + 1) % 10 ** 6:06d}"
    assert call.check_code(wrong)["error"] == "wrong_code"
    assert call.check_code(wrong)["error"] == "wrong_code"
    assert call.check_code(wrong)["error"] == "too_many_wrong_codes"
    assert call.check_code(code)["ok"] is False  # that code is dead now
    assert call.find_bookings()["error"] == "phone_not_verified"


def test_only_three_codes_per_call(call):
    phone_inbox(call)
    for _ in range(otp.MAX_CODES):
        assert call.send_code("caller_id")["ok"]
    assert call.send_code("caller_id")["error"] == "too_many_codes"


def test_code_expires_after_five_minutes(call):
    now = [1000.0]
    call.phone_check = otp.PhoneCheck(clock=lambda: now[0])
    inbox = phone_inbox(call)
    call.send_code("caller_id")
    now[0] += otp.VALID_SECONDS + 1
    assert call.check_code(code_in(inbox))["error"] == "code_expired"


def test_code_spoken_in_kannada_and_digit_dropped_by_llm(call):
    inbox = phone_inbox(call)
    call.send_code("caller_id")
    code = code_in(inbox)
    call.customer_spoke("ಕೋಡ್ " + "".join(chr(0x0CE6 + int(d)) for d in code))
    assert call.check_code(code[:5])["ok"]


def test_hidden_caller_can_prove_another_number(call):
    sita = receptionist.Call("9876543210")
    sita.prepare_booking("Sita", "caller_id", slots(call)[0])
    booked = customer_says_yes(sita)["appointment_id"]
    web_caller = receptionist.Call(None)  # web calls have no caller ID
    verify(web_caller, "98765 43210")
    assert [b["appointment_id"] for b in web_caller.find_bookings()["bookings"]] == [booked]


def test_sms_failure_is_reported(call):
    def broken(phone, text):
        raise ConnectionError("SMS service down")

    call.send_sms = broken
    assert call.send_code("caller_id")["error"] == "sms_not_sent"


def test_call_record_has_no_full_number(call):
    record = records.CallRecord(CALLER)
    record.turns, record.replies = 3, [1.0, 2.0]
    with receptionist.open_db() as conn:
        record.save(conn, ["book"])
        row = dict(conn.execute("SELECT * FROM calls").fetchone())
    assert (row["caller"], row["avg_reply"], row["slowest_reply"]) == ("4321", 1.5, 2.0)
    assert CALLER not in str(row)


def test_reply_time_counts_each_answer_once():
    record = records.CallRecord()
    record.bot_started_speaking(100.0)  # greeting: the customer has not spoken yet
    record.last_voice = 110.0
    record.bot_started_speaking(111.5)
    record.bot_started_speaking(114.0)  # the bot continues after a tool
    assert record.replies == [1.5]


def test_delete_data(call):
    call.take_message("Ravi", "caller_id", "Please call me")
    call.take_message("Sita", "9876543210", "Report ready?")
    with receptionist.open_db() as conn:
        assert records.delete_person(conn, CALLER) == 1
        assert [r["name"] for r in conn.execute("SELECT name FROM messages")] == ["Sita"]
        conn.execute("UPDATE messages SET created = '2020-01-01T10:00'")
        records.delete_old(conn)
        assert conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"] == 0
