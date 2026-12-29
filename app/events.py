"""Monotonic sequenced SSE EventBus with Last-Event-ID replay and deduplication."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, AsyncIterator, Deque, Dict, List, Optional, Tuple


@dataclass
class SequencedEvent:
    seq: int
    event: str
    data: Dict[str, Any]
    ts_ms: int


class EventBus:
    """In-process pub/sub bus with monotonic sequence IDs per scope for reliable SSE resume."""

    def __init__(self, max_history_per_scope: int = 1200):
        self._max_history = max_history_per_scope
        self._lock = threading.Lock()
        self._seq: int = 0
        self._history: Dict[str, Deque[SequencedEvent]] = {}
        self._subscribers: Dict[str, List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}

    def publish(self, scope: str, event: str, data: Dict[str, Any]) -> SequencedEvent:
        with self._lock:
            self._seq += 1
            ev = SequencedEvent(
                seq=self._seq,
                event=event,
                data={**data, "_seq": self._seq},
                ts_ms=int(time.time() * 1000),
            )
            hist = self._history.setdefault(scope, deque(maxlen=self._max_history))
            hist.append(ev)
            subs = list(self._subscribers.get(scope, []))

        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(self._safe_put, q, ev)
            except RuntimeError:
                pass
        return ev

    @staticmethod
    def _safe_put(q: asyncio.Queue, ev: SequencedEvent) -> None:
        try:
            q.put_nowait(ev)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(ev)
            except Exception:
                pass

    def get_since(self, scope: str, last_seq: int) -> List[SequencedEvent]:
        with self._lock:
            hist = self._history.get(scope)
            if not hist:
                return []
            return [ev for ev in hist if ev.seq > last_seq]

    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    async def subscribe(
        self,
        scope: str,
        last_event_id: Optional[int] = None,
        heartbeat_s: float = 15.0,
    ) -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue(maxsize=500)

        with self._lock:
            self._subscribers.setdefault(scope, []).append((loop, q))
            replay = []
            if last_event_id is not None:
                hist = self._history.get(scope)
                if hist:
                    replay = [ev for ev in hist if ev.seq > last_event_id]

        last_sent_seq = last_event_id or 0
        try:
            # Initial hello with current seq so clients track continuity immediately
            yield f": connected seq={self.current_seq()}\n\n"
            for ev in replay:
                if ev.seq > last_sent_seq:
                    last_sent_seq = ev.seq
                    yield self._format_sse(ev)

            while True:
                try:
                    ev: SequencedEvent = await asyncio.wait_for(q.get(), timeout=heartbeat_s)
                    if ev.seq <= last_sent_seq:
                        continue
                    last_sent_seq = ev.seq
                    yield self._format_sse(ev)
                except asyncio.TimeoutError:
                    yield f": heartbeat {int(time.time())}\n\n"
        finally:
            with self._lock:
                subs = self._subscribers.get(scope, [])
                self._subscribers[scope] = [(lp, qq) for lp, qq in subs if qq is not q]

    @staticmethod
    def _format_sse(ev: SequencedEvent) -> str:
        payload = json.dumps(ev.data, ensure_ascii=False)
        return f"id: {ev.seq}\nevent: {ev.event}\ndata: {payload}\n\n"
