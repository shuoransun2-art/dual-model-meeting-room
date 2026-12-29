"""Atomic JSON storage, file locking, meeting persistence, and crash recovery."""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


@contextlib.contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = lock_path.open("a+")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()


class MeetingStore:
    """Thread-safe, atomic file-backed store for meetings, messages, rounds, and receipts."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir.resolve()
        self.meetings_dir = self.data_dir / "meetings"
        self.meetings_dir.mkdir(parents=True, exist_ok=True)
        self._locks_guard = threading.Lock()
        self._mem_locks: Dict[str, threading.RLock] = {}

    def _lock_for(self, meeting_id: str) -> threading.RLock:
        with self._locks_guard:
            lk = self._mem_locks.get(meeting_id)
            if lk is None:
                lk = threading.RLock()
                self._mem_locks[meeting_id] = lk
            return lk

    def _validate_id(self, identifier: str) -> str:
        if not identifier or "/" in identifier or "\\" in identifier or ".." in identifier:
            raise ValueError(f"Invalid identifier: {identifier!r}")
        return identifier

    def meeting_dir(self, meeting_id: str) -> Path:
        self._validate_id(meeting_id)
        return self.meetings_dir / meeting_id

    def meeting_file(self, meeting_id: str) -> Path:
        return self.meeting_dir(meeting_id) / "meeting.json"

    def receipts_dir(self, meeting_id: str) -> Path:
        return self.meeting_dir(meeting_id) / "receipts"

    def create_meeting(
        self,
        title: Optional[str] = None,
        selected_models: Optional[Dict[str, Any]] = None,
        mode: str = "discuss",
    ) -> Dict[str, Any]:
        mid = new_id("mtg")
        ts = now_iso()
        meeting: Dict[str, Any] = {
            "id": mid,
            "title": (title or "").strip() or "新会议",
            "title_auto": not bool((title or "").strip()),
            "created_at": ts,
            "updated_at": ts,
            "mode": mode,
            "material_version": 0,
            "selected_models": selected_models or {
                "gpt": {"model_id": None, "display_name": None, "reasoning_effort": None},
                "gemini": {"model_id": None, "display_name": None, "reasoning_effort": None},
            },
            "attachments": [],
            "rounds": [],
            "messages": [],
            "shared_history_notice": None,
            "discussion_paused": False,
            "paused_continuation": None,
        }
        mdir = self.meeting_dir(mid)
        mdir.mkdir(parents=True, exist_ok=True)
        self.receipts_dir(mid).mkdir(parents=True, exist_ok=True)
        with self._lock_for(mid), file_lock(mdir / ".meeting.lock"):
            atomic_write_json(self.meeting_file(mid), meeting)
        return meeting

    def get_meeting(self, meeting_id: str) -> Optional[Dict[str, Any]]:
        self._validate_id(meeting_id)
        fp = self.meeting_file(meeting_id)
        if not fp.exists():
            return None
        with self._lock_for(meeting_id):
            return json.loads(fp.read_text(encoding="utf-8"))

    def save_meeting(self, meeting: Dict[str, Any]) -> Dict[str, Any]:
        mid = self._validate_id(meeting["id"])
        meeting["updated_at"] = now_iso()
        mdir = self.meeting_dir(mid)
        mdir.mkdir(parents=True, exist_ok=True)
        with self._lock_for(mid), file_lock(mdir / ".meeting.lock"):
            atomic_write_json(self.meeting_file(mid), meeting)
        return meeting

    def mutate_meeting(self, meeting_id: str, fn) -> Dict[str, Any]:
        mid = self._validate_id(meeting_id)
        mdir = self.meeting_dir(mid)
        fp = self.meeting_file(mid)
        with self._lock_for(mid), file_lock(mdir / ".meeting.lock"):
            if not fp.exists():
                raise FileNotFoundError(f"Meeting not found: {mid}")
            meeting = json.loads(fp.read_text(encoding="utf-8"))
            fn(meeting)
            meeting["updated_at"] = now_iso()
            atomic_write_json(fp, meeting)
            return meeting

    def list_meetings(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        if not self.meetings_dir.exists():
            return items
        for d in self.meetings_dir.iterdir():
            if not d.is_dir():
                continue
            fp = d / "meeting.json"
            if not fp.exists():
                continue
            try:
                m = json.loads(fp.read_text(encoding="utf-8"))
                msgs = m.get("messages") or []
                last_preview = ""
                for msg in reversed(msgs):
                    if msg.get("content"):
                        last_preview = str(msg["content"]).strip().replace("\n", " ")[:64]
                        break
                items.append({
                    "id": m["id"],
                    "title": m.get("title") or "新会议",
                    "created_at": m.get("created_at"),
                    "updated_at": m.get("updated_at"),
                    "message_count": len(msgs),
                    "attachment_count": len(m.get("attachments") or []),
                    "selected_models": m.get("selected_models"),
                    "mode": m.get("mode", "discuss"),
                    "preview": last_preview,
                })
            except Exception:
                continue
        items.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
        return items

    def delete_meeting(self, meeting_id: str) -> bool:
        import shutil
        mid = self._validate_id(meeting_id)
        mdir = self.meeting_dir(mid)
        if not mdir.exists():
            return False
        with self._lock_for(mid):
            shutil.rmtree(mdir, ignore_errors=True)
        return True

    def save_receipt(self, meeting_id: str, receipt_id: str, payload: Dict[str, Any]) -> Path:
        self._validate_id(meeting_id)
        self._validate_id(receipt_id)
        rdir = self.receipts_dir(meeting_id)
        rdir.mkdir(parents=True, exist_ok=True)
        path = rdir / f"{receipt_id}.json"
        atomic_write_json(path, payload)
        return path

    def load_receipt(self, meeting_id: str, receipt_id: str) -> Optional[Dict[str, Any]]:
        self._validate_id(meeting_id)
        self._validate_id(receipt_id)
        path = self.receipts_dir(meeting_id) / f"{receipt_id}.json"
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def recover_inflight_after_restart(self) -> List[str]:
        """Reconcile any in-flight messages/rounds left active before a crash or restart.
        Never re-triggers any model calls automatically.
        """
        recovered_meetings: List[str] = []
        active_statuses = {"queued", "preparing", "waiting_first_chunk", "streaming"}
        for info in self.list_meetings():
            mid = info["id"]
            changed = False

            def _fix(m: Dict[str, Any]) -> None:
                nonlocal changed
                for msg in m.get("messages") or []:
                    if msg.get("status") in active_statuses:
                        has_partial = bool((msg.get("content") or "").strip())
                        msg["status"] = "stopped"
                        msg["partial_preserved"] = has_partial
                        msg["progress_note"] = "服务重启时中断（已保留已生成片段，未自动重发）" if has_partial else "服务重启时中断（未自动重发）"
                        cd = msg.get("call_details") or {}
                        cd["status"] = "stopped"
                        cd["error_code"] = "RESTART_INTERRUPTED"
                        cd["error_message"] = "应用重启导致在途生成停止，可手动重试。"
                        msg["call_details"] = cd
                        changed = True
                for rnd in m.get("rounds") or []:
                    if rnd.get("status") in ("running", "reviewing", "queued"):
                        rnd["status"] = "stopped"
                        changed = True

            try:
                self.mutate_meeting(mid, _fix)
                if changed:
                    recovered_meetings.append(mid)
            except Exception:
                continue
        return recovered_meetings
