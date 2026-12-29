# Clinic Voice Agent

An AI phone receptionist for a demo clinic. It talks with callers in **Kannada, Hindi and English**, books, reschedules and cancels appointments, and answers questions about the clinic.

Built with LiveKit Agents, Gemini Live, LangGraph, and SQLite or PostgreSQL. You can call it from a web page or a laptop microphone; a real phone line is not connected yet.

## What it does

- Understands speech and replies by voice in the caller's language
- Checks free slots, and books, reschedules and cancels appointments
- Offers to use the caller's own number instead of asking for 10 digits
- Sends a one-time code (OTP) before it shows, moves or cancels a booking
- Answers questions only from [clinic_info.md](app/agent/clinic_info.md), and says so when it doesn't know
- Connects the caller to a person with a short summary, or takes a message if nobody answers
- Records call statistics for monitoring, without storing what was said
- Also runs as a text chat, with the same prompt, tools and rules

## How it works

![Architecture: the caller's voice goes through LiveKit Cloud to Gemini Live. Python booking rules prepare, ask and confirm before saving to SQLite or PostgreSQL. Clinic staff get messages and call reports, and a text chat uses the same rules.](docs/architecture.png)

The LLM handles the conversation. Code decides the facts and controls what gets saved.

## Design decisions

| Problem | Solution |
|---|---|
| Two callers want the same slot | A partial unique index allows one active booking per slot |
| A retry could book twice | Each booking has a unique request ID, created by code |
| A caller changes their mind after booking, and the LLM books again instead of moving it | Code refuses a second booking in the same call until the bot has asked "move it or book another?" and the caller has answered |
| A failed reschedule could lose the old slot | The booking moves in a single update |
| The LLM could save without permission | `prepare` and `confirm` are separate. `confirm` is refused unless the details were read out and the caller replied |
| Callers pause between phone digits | Code counts the digits and the agent asks only for the missing ones |
| The LLM could read out the caller's full number | It only receives the last four digits |
| The LLM sometimes passes on only some of the digits | Code compares them with what the caller was heard saying |
| Caller ID can be faked, and web calls have none | Before showing, moving or cancelling a booking, the caller reads back a 6-digit code sent by SMS. New bookings need no code |
| The LLM could leak or guess the code | Code creates and checks it. The LLM never sees it. Each code lasts 5 minutes and allows 3 tries, and a call can ask for 3 codes |
| A caller could ask about someone else's booking | Callers can only see and change bookings of the number they proved with the code |
| Staff may not answer a transfer | The agent returns to the caller and takes a message |
| A public number could run up costs | Each call ends after 10 minutes |
| The laptop and a server need different databases | The same booking code runs on SQLite or PostgreSQL. One setting, `DATABASE_URL`, picks it |
| The LLM could invent clinic details | It answers only from the clinic file. The file is short, so it is in the prompt instead of using RAG |

**Latency:** in test calls with recorded speech, the agent usually began replying 1 to 2 seconds after the caller stopped. In a full test call through LiveKit Cloud, the average was 2.5 seconds. A longer silence wait was tested for phone numbers, but it slowed every reply, so the digit check above was used instead.

## Run it

You need Python 3.11 or newer and a [Gemini API key](https://aistudio.google.com/api-keys).

**Windows (PowerShell)**

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env
```

**macOS or Linux**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
```

Add your key to `.env`. Then run one of these (on macOS or Linux, use `.venv/bin/python`):

```powershell
.venv\Scripts\python -m app.channels.voice console   # talk, using headphones
.venv\Scripts\python -m app.channels.chat            # type
.venv\Scripts\python -m pytest                       # tests, no API key needed
.venv\Scripts\python -m app.admin report             # call statistics
.venv\Scripts\python -m app.admin messages           # messages for staff
```

**Call from a web page:** create a free [LiveKit Cloud](https://cloud.livekit.io) project, add its three `LIVEKIT_` values to `.env`, and run these in two terminals. Then open http://localhost:8000.

```powershell
.venv\Scripts\python -m app.channels.voice start
.venv\Scripts\python -m app.web.server
```

The server keeps the LiveKit secret and gives each caller a pass for one private room, valid for 5 minutes to join and limited to the microphone.

**One-time codes:** no SMS service is connected, because it costs money. The code is printed only in the terminal that runs the bot, so read it from there when you test. The call page just says "Code sent to number ending 1111", because a caller who could see the code would pass the check. To send real SMS, replace `send_sms` in [receptionist.py](app/agent/receptionist.py) with an SMS provider.

**PostgreSQL:** SQLite is used by default. To use PostgreSQL instead, start it with Docker and set `DATABASE_URL` in `.env`:

```powershell
docker compose up -d
# in .env: DATABASE_URL=postgresql://clinic:clinic@127.0.0.1:5432/clinic
```

To run the tests on both databases:

```powershell
$env:TEST_DATABASE_URL="postgresql://clinic:clinic@127.0.0.1:5432/clinic_test"
.venv\Scripts\python -m pytest
```

Try: *"Somavara sanje aidu gantege appointment beku"* (I want an appointment on Monday at 5 PM).

## Monitoring and privacy

- Each call record keeps the time, length, number of turns, approximate reply time, errors, result and the caller's last four digits. It never keeps what was said.
- LiveKit recording is turned off, and the caller is told the call is not recorded.
- Appointments, messages and call records are deleted after 90 days.
- `python -m app.admin delete-data PHONE` removes one person's appointments and messages.
- Speech is processed by Google's Gemini API. Check its data terms, and use a paid plan, before handling real customers.

## Project structure

```text
app/
  agent/                 the brain
    receptionist.py      tools and confirmation rule
    otp.py               one-time codes
    prompt.py            instructions for the LLM
    clinic_info.md       clinic details used for answers
  channels/              ways to talk to the agent
    voice.py             voice agent, caller ID and human handoff
    chat.py              text version for testing
  database/
    db.py                same code for SQLite and PostgreSQL
    booking.py           slots and booking rules
    records.py           messages, call statistics and data deletion
  web/
    server.py            gives each caller a pass
    call.html            the call page
  admin.py               commands for clinic staff
tests/                   automated tests, on SQLite and PostgreSQL
docker-compose.yml       local PostgreSQL
```

## Limits

This is a learning project and is not ready for real customers. It would still need:

- A phone line. Caller ID and human transfer have only been tested with simulated calls
- An SMS provider. The demo shows the code on screen, so it proves nothing about the phone yet
- Limits on codes across calls, not only within one call
- Encryption and a legal privacy review
- Alerts and load tests

The confirmation rule checks that the caller replied, but the LLM still judges whether the reply meant yes.

The clinic details and phone numbers are made up.
