"""Call the bot from a web page, with no phone number needed.

Terminal 1: .venv\\Scripts\\python -m app.channels.voice start
Terminal 2: .venv\\Scripts\\python -m app.web.server      then open http://localhost:8000
"""
import os
import uuid
from datetime import timedelta
from pathlib import Path

from aiohttp import web
from dotenv import load_dotenv
from livekit import api

PAGE = Path(__file__).with_name("call.html")


def new_call() -> dict:
    """A pass for one private call. The API secret stays here and never reaches the browser."""
    room = f"web-{uuid.uuid4().hex}"  # every caller gets a separate room
    token = (
        api.AccessToken(os.environ["LIVEKIT_API_KEY"], os.environ["LIVEKIT_API_SECRET"])
        .with_identity("caller")
        .with_ttl(timedelta(minutes=5))  # time allowed to join
        .with_grants(
            api.VideoGrants(room_join=True, room=room, can_publish_sources=["microphone"])
        )
    )
    return {"url": os.environ["LIVEKIT_URL"], "token": token.to_jwt()}


async def show_page(request):
    return web.FileResponse(PAGE)


async def start_call(request):
    return web.json_response(new_call(), headers={"Cache-Control": "no-store"})


def build_app():
    app = web.Application()
    app.router.add_get("/", show_page)
    app.router.add_post("/call", start_call)
    return app


if __name__ == "__main__":
    load_dotenv()
    web.run_app(build_app(), host="127.0.0.1", port=8000)  # this laptop only
