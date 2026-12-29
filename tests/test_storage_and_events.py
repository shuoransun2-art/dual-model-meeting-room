"""Tests for atomic storage, restart recovery, and monotonic SSE event bus."""
from __future__ import annotations

import asyncio
from pathlib import Path

from app.events import EventBus
from app.storage import MeetingStore, now_iso


def test_meeting_persistence_and_restart_recovery(tmp_path: Path):
    store = MeetingStore(tmp_path)
    mtg = store.create_meeting(title="恢复测试", mode="discuss")
    mid = mtg["id"]

    # Simulate an active streaming message + an empty queued message before crash
    def _seed(m):
        m["rounds"].append({"round_id": "rnd_1", "round_index": 1, "status": "running"})
        m["messages"].append({
            "id": "msg_partial",
            "meeting_id": mid,
            "round_id": "rnd_1",
            "round_index": 1,
            "sender": "gpt",
            "role_tag": "independent",
            "content": "这是重启前已经流式显示的半句",
            "status": "streaming",
            "created_at": now_iso(),
            "call_details": {"status": "streaming"},
        })
        m["messages"].append({
            "id": "msg_queued",
            "meeting_id": mid,
            "round_id": "rnd_1",
            "round_index": 1,
            "sender": "gemini",
            "role_tag": "independent",
            "content": "",
            "status": "waiting_first_chunk",
            "created_at": now_iso(),
            "call_details": {"status": "waiting_first_chunk"},
        })

    store.mutate_meeting(mid, _seed)

    # Simulate fresh process restart
    store2 = MeetingStore(tmp_path)
    recovered = store2.recover_inflight_after_restart()
    assert mid in recovered

    loaded = store2.get_meeting(mid)
    assert loaded is not None
    assert loaded["rounds"][0]["status"] == "stopped"
    m_partial = next(x for x in loaded["messages"] if x["id"] == "msg_partial")
    m_queued = next(x for x in loaded["messages"] if x["id"] == "msg_queued")
    assert m_partial["status"] == "stopped"
    assert m_partial["partial_preserved"] is True
    assert "半句" in m_partial["content"]
    assert m_queued["status"] == "stopped"
    assert m_queued["partial_preserved"] is False


def test_event_bus_monotonic_resume_and_dedup():
    bus = EventBus()
    e1 = bus.publish("mtg_1", "message_delta", {"delta": "A"})
    e2 = bus.publish("mtg_1", "message_delta", {"delta": "B"})
    e3 = bus.publish("mtg_1", "message_delta", {"delta": "C"})
    assert e1.seq < e2.seq < e3.seq

    missed = bus.get_since("mtg_1", e1.seq)
    assert [ev.seq for ev in missed] == [e2.seq, e3.seq]

    async def _collect():
        gen = bus.subscribe("mtg_1", last_event_id=e1.seq, heartbeat_s=0.1)
        chunks = []
        # First chunk is `: connected`, next two are e2 and e3
        for _ in range(3):
            chunks.append(await anext(gen))
        await gen.aclose()
        return chunks

    frames = asyncio.run(_collect())
    assert f"id: {e2.seq}\n" in frames[1]
    assert f"id: {e3.seq}\n" in frames[2]
    assert f"id: {e1.seq}\n" not in "".join(frames)
