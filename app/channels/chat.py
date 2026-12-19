"""Type to the bot. Run with: .venv\\Scripts\\python -m app.channels.chat"""
import os
import sys
import time
import uuid
from datetime import datetime

from dotenv import load_dotenv
from langchain.chat_models import init_chat_model

from app.agent import receptionist
from app.agent.prompt import greeting


def show_reply(bot, call, config, text):
    """Send one message and print each tool call, result and reply."""
    call.customer_spoke(text)
    updates = bot.stream({"messages": [("user", text)]}, config, stream_mode="updates")
    for update in updates:
        for step in update.values():
            for msg in (step or {}).get("messages", []):
                if msg.type == "tool":
                    print(f"   [result] {msg.content}")
                    continue
                for tc in getattr(msg, "tool_calls", []):
                    print(f"   [tool] {tc['name']} {tc['args']}")
                if msg.text:
                    print(f"Bot: {msg.text}")
                    call.bot_spoke()


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv()
    if not os.getenv("GOOGLE_API_KEY"):
        sys.exit("Add your Gemini key to the .env file first.")

    receptionist.prepare_db()

    # A small, fast model: on a phone call, speed matters more than deep reasoning.
    model = init_chat_model(
        os.getenv("MODEL", "google_genai:gemini-3.5-flash-lite"), timeout=12, max_retries=2
    )
    call = receptionist.Call(os.getenv("TEST_CALLER_ID"))
    bot = receptionist.build_agent(model, call)
    config = {"configurable": {"thread_id": str(uuid.uuid4())}}  # one thread = one call

    print(f"Bot: {greeting(datetime.now())} I am Sunrise Clinic's AI assistant. How can I help you?")
    print("(type 'quit' to end)")
    while (text := input("You: ").strip()) != "quit":
        if not text:
            continue
        start = time.perf_counter()
        try:
            show_reply(bot, call, config, text)
        except Exception as err:  # the call must continue even if the LLM service fails
            print(f"   [error] {type(err).__name__}: {str(err)[:200]}")
            print("Bot: Sorry, I'm having a technical problem. Could you please say that again?")
        print(f"   [time] {time.perf_counter() - start:.1f}s")


if __name__ == "__main__":
    main()
