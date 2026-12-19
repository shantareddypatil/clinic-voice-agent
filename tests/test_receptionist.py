"""Checks the tools and safety rules with a scripted model (no API key or cost)."""
import asyncio
from contextlib import closing
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from livekit.agents import ToolError

from app.agent import receptionist
from app.agent.prompt import greeting
from app.channels import voice
from app.database import booking, records

CALLER = "9845054321"
TODAY = date.today()
MONDAY = TODAY + timedelta(days=7 - TODAY.weekday())


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.setattr(receptionist, "DB_PATH", str(tmp_path / "t.db"))
    with closing(booking.connect(receptionist.DB_PATH)) as conn:
        booking.add_slots(conn, MONDAY, days=1)
    return receptionist.Call("+91" + CALLER)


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
    assert call.find_bookings()["bookings"] == []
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
    assert call.prepare_reschedule(booked, second)["ok"]
    assert customer_says_yes(call)["ok"]
    assert first in slots(call) and second not in slots(call)
    assert receptionist.Call("9876543210").prepare_cancel(booked)["error"] == "booking_not_found"
    assert call.prepare_cancel(booked)["ok"]
    assert customer_says_yes(call)["ok"]
    assert call.find_bookings()["bookings"] == []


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
    assert call.find_bookings()["bookings"] == []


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
    for other in (receptionist.Call("9876543210"), receptionist.Call(None)):
        assert not other.find_bookings().get("bookings")
        assert other.prepare_reschedule(booked, slots(call)[0])["error"] == "booking_not_found"
        assert other.prepare_cancel(booked)["error"] == "booking_not_found"


def test_call_record_has_no_full_number(call):
    record = records.CallRecord(CALLER)
    record.turns, record.replies = 3, [1.0, 2.0]
    with closing(records.connect(receptionist.DB_PATH)) as conn:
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
    with closing(records.connect(receptionist.DB_PATH)) as conn:
        assert records.delete_person(conn, CALLER) == 1
        assert [r["name"] for r in conn.execute("SELECT name FROM messages")] == ["Sita"]
        conn.execute("UPDATE messages SET created = '2020-01-01T10:00'")
        records.delete_old(conn)
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
