"""Checks the web call pass."""
from livekit import api

from app.web import server


def test_each_call_gets_its_own_limited_pass(monkeypatch):
    monkeypatch.setenv("LIVEKIT_URL", "wss://example.livekit.cloud")
    monkeypatch.setenv("LIVEKIT_API_KEY", "key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "s" * 40)
    calls = [server.new_call(), server.new_call()]
    passes = [api.TokenVerifier("key", "s" * 40).verify(c["token"]).video for c in calls]
    assert passes[0].room != passes[1].room
    assert passes[0].can_publish_sources == ["microphone"]
    assert not passes[0].room_admin and not passes[0].room_list
    assert "s" * 40 not in str(calls)
