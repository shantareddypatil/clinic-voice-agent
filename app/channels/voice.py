"""Talk to the bot using your laptop mic. Run with: .venv\\Scripts\\python -m app.channels.voice console

This is the speech-to-speech version: one Gemini Live model hears, thinks and speaks.
It uses the same prompt, tools and database as the text bot.
"""
import asyncio
import functools
import os
import time
from datetime import datetime

import numpy as np
from dotenv import load_dotenv
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    RunContext,
    ToolError,
    cli,
    function_tool,
)
from livekit import rtc
from livekit.agents.beta.workflows import WarmTransferTask
from livekit.agents.voice import io
from livekit.plugins import google

from app.agent import receptionist
from app.agent.prompt import greeting
from app.database import booking, records

load_dotenv()
VOICE_MODEL = os.getenv("VOICE_MODEL", "gemini-3.8-live")
# The number people dial, if it is a mobile that forwards its calls to the bot
PUBLIC_NUMBER = booking.clean_phone(os.getenv("PUBLIC_NUMBER", ""))
STAFF_PHONE = os.getenv("STAFF_PHONE")  # who to ring when a customer wants a person
STAFF_TRUNK = os.getenv("LIVEKIT_SIP_OUTBOUND_TRUNK")
MAX_CALL_SECONDS = 10 * 60
VOICE_LOUDNESS = 500  # quieter sound than this is treated as silence


def voice_tool(func):
    """Give LiveKit the same function the text bot uses."""

    @functools.wraps(func)
    async def run(*args, **kwargs):
        # A separate thread, so the database never freezes the audio.
        return await asyncio.to_thread(func, *args, **kwargs)

    return function_tool(run)


async def get_caller_id(ctx: JobContext) -> str | None:
    """The number the customer is calling from, or None if it is hidden."""
    if ctx.is_fake_job():  # laptop test: no phone line, so use a pretend number
        return os.getenv("TEST_CALLER_ID")
    await ctx.connect()
    caller = await ctx.wait_for_participant()
    number = booking.clean_phone(caller.attributes.get("sip.phoneNumber", ""))
    # Some networks show the forwarding mobile as the caller. Every customer would then look
    # like the same person and could see each other's bookings, so treat it as hidden.
    return None if number == PUBLIC_NUMBER else number


def on_web_page(ctx: JobContext) -> bool:
    """True if the customer called from the web page, not from a phone."""
    if ctx.is_fake_job():
        return False
    return any(p.kind != rtc.ParticipantKind.PARTICIPANT_KIND_SIP for p in ctx.room.remote_participants.values())


def web_sms(ctx: JobContext, loop):
    """Print the code in the terminal, and tell the call page only that it was sent.
    The page must never get the code: whoever is calling could read it and pass the check."""

    def send(phone, text):
        receptionist.demo_sms(phone, text)
        message = ctx.room.local_participant.send_text(
            f"Code sent to number ending {phone[-4:]}", topic="code-sent", compress=False
        )
        # Tools run in another thread; the room lives in the main event loop.
        asyncio.run_coroutine_threadsafe(message, loop).result(timeout=5)

    return send


def phone_transfer(call):
    """Human handoff on a real phone line: ring the staff, tell them what the call is about,
    and join them to the customer if they accept."""

    @function_tool
    async def transfer_to_human(ctx: RunContext, reason: str) -> dict:
        """Connect the customer to the clinic staff. reason is a few words."""
        if not (STAFF_PHONE and STAFF_TRUNK and booking.is_open(datetime.now())):
            return receptionist.NOBODY
        if booking.clean_phone(STAFF_PHONE) == PUBLIC_NUMBER:  # would forward back to the bot
            return receptionist.NOBODY
        await ctx.wait_for_playout()  # finish saying "I am connecting you"
        try:
            await WarmTransferTask(
                sip_call_to=STAFF_PHONE,
                sip_trunk_id=STAFF_TRUNK,
                ringing_timeout=25,
                chat_ctx=ctx.session.history,
                extra_instructions=f"Reason for the transfer: {reason}. Keep your summary to two sentences.",
            )
        except ToolError:  # no answer, busy or declined: back to the customer
            return receptionist.NOBODY
        call.outcomes.append("transferred")
        ctx.session.shutdown()  # the bot leaves, the customer and staff stay connected
        return {"ok": True}

    return transfer_to_human


class VoiceTimer(io.AudioInput):
    """Passes the customer's audio through and notes when their voice was last heard.

    Gemini decides when the customer has finished, so LiveKit cannot report reply time itself.
    The result is approximate, because loud background noise also counts as voice.
    """

    def __init__(self, source, record):
        super().__init__(label="VoiceTimer", source=source)
        self._record = record

    async def __anext__(self):
        frame = await self.source.__anext__()
        samples = np.frombuffer(frame.data, dtype=np.int16).astype(np.float32)
        if np.sqrt(np.mean(samples**2)) > VOICE_LOUDNESS:
            self._record.last_voice = time.time()
        return frame


def build_session(call, record):
    session = AgentSession(llm=google.realtime.RealtimeModel(model=VOICE_MODEL, voice="Aoede"))

    # Tell the call who spoke. The confirmation rule in receptionist.py depends on this.
    @session.on("conversation_item_added")
    def on_item(event):
        if getattr(event.item, "role", None) == "assistant":
            call.bot_spoke()

    @session.on("user_input_transcribed")
    def on_heard(event):
        if event.transcript.strip():
            call.customer_spoke(event.transcript)
            record.turns += event.is_final

    @session.on("agent_state_changed")
    def on_state(event):
        if event.new_state == "speaking":
            record.bot_started_speaking(event.created_at)

    @session.on("error")
    def on_error(event):
        record.errors += 1

    @session.on("close")
    def on_close(event):
        with receptionist.open_db() as conn:
            record.save(conn, call.outcomes)

    return session


def clinic_agent(call, on_phone=False):
    tools = [voice_tool(t) for t in call.tools() if not (on_phone and t.__name__ == "transfer_to_human")]
    if on_phone:
        tools.append(phone_transfer(call))
    return Agent(instructions=call.prompt(), tools=tools)


server = AgentServer()


@server.rtc_session()
async def answer_call(ctx: JobContext):
    await asyncio.to_thread(receptionist.prepare_db)
    call = receptionist.Call(await get_caller_id(ctx))
    if on_web_page(ctx):
        call.send_sms = web_sms(ctx, asyncio.get_running_loop())
    record = records.CallRecord(call.caller_phone)
    session = build_session(call, record)
    await session.start(
        clinic_agent(call, on_phone=not ctx.is_fake_job()),
        room=ctx.room,
        record=False,  # privacy: no audio or transcripts are uploaded to LiveKit
    )
    if session.input.audio:  # there is none when testing with text
        session.input.audio = VoiceTimer(session.input.audio, record)
    session.generate_reply(
        instructions=f'Say exactly this in English: "{greeting(datetime.now())} I am Sunrise Clinic\'s '
        "AI assistant. This call is not recorded. You can speak in Kannada, Hindi or English. "
        'How can I help you?"'
    )

    async def end_long_call():
        # Anyone can call a public number, so one call must not run up the bill forever.
        await asyncio.sleep(MAX_CALL_SECONDS)
        if "transferred" not in call.outcomes:
            session.shutdown()
            await ctx.delete_room()

    timer = asyncio.create_task(end_long_call())

    async def stop_timer():
        timer.cancel()

    ctx.add_shutdown_callback(stop_timer)


if __name__ == "__main__":
    cli.run_app(server)
