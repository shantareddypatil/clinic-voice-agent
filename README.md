# Clinic Voice Agent

An AI phone receptionist for a demo clinic. It talks with callers in **Kannada, Hindi and English**, books, reschedules and cancels appointments, and answers questions about the clinic.

Built with LiveKit Agents, Gemini Live, LangGraph and SQLite. You can call it from a web page or a laptop microphone; a real phone line is not connected yet.

## What it does

- Understands speech and replies by voice in the caller's language
- Checks free slots, and books, reschedules and cancels appointments
- Offers to use the caller's own number instead of asking for 10 digits
- Answers questions only from [clinic_info.md](app/agent/clinic_info.md), and says so when it doesn't know
- Connects the caller to a person with a short summary, or takes a message if nobody answers
- Records call statistics for monitoring, without storing what was said
- Also runs as a text chat, with the same prompt, tools and rules

## How it works

```mermaid
flowchart LR
    C[Caller] <-->|speech| V[voice.py<br/>LiveKit + Gemini Live]
    C -.->|asks for a call pass| W[web/<br/>call page and passes]
    T[Tester] <-->|typing| X[chat.py<br/>LangGraph + Gemini]
    V --> A[agent/<br/>prompt, tools, confirmation rule]
    X --> A
    V -.->|handoff| H[Clinic staff]
    A --> B[booking.py<br/>booking rules]
    A --> R[records.py<br/>messages, statistics, privacy]
    B --> D[(SQLite)]
    R --> D
    S[Staff] --> M[admin.py<br/>report, messages] --> R
```

The LLM handles the conversation. Code decides the facts and controls what gets saved.

## Design decisions

| Problem | Solution |
|---|---|
| Two callers want the same slot | A partial unique index allows one active booking per slot |
| A retry could book twice | Each booking has a unique request ID, created by code |
| A failed reschedule could lose the old slot | The booking moves in a single update |
| The LLM could save without permission | `prepare` and `confirm` are separate. `confirm` is refused unless the details were read out and the caller replied |
| Callers pause between phone digits | Code counts the digits and the agent asks only for the missing ones |
| The LLM could read out the caller's full number | It only receives the last four digits |
| The LLM sometimes passes on only some of the digits | Code compares them with what the caller was heard saying |
| A caller could ask about someone else's booking | Callers can only see and change bookings made under the number they call from |
| Staff may not answer a transfer | The agent returns to the caller and takes a message |
| A public number could run up costs | Each call ends after 10 minutes |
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
    prompt.py            instructions for the LLM
    clinic_info.md       clinic details used for answers
  channels/              ways to talk to the agent
    voice.py             voice agent, caller ID and human handoff
    chat.py              text version for testing
  database/
    booking.py           slots and booking rules
    records.py           messages, call statistics and data deletion
  web/
    server.py            gives each caller a pass
    call.html            the call page
  admin.py               commands for clinic staff
tests/                   automated tests
```

## Limits

This is a learning project and is not ready for real customers. It would still need:

- A phone line. Caller ID and human transfer have only been tested with simulated calls
- OTP checks before changing a booking, because caller ID can be faked
- Encryption and a legal privacy review
- Alerts, load tests and a server database such as PostgreSQL

The confirmation rule checks that the caller replied, but the LLM still judges whether the reply meant yes.

The clinic details and phone numbers are made up.
