"""GPT adapter: Codex App Server stdio JSON-RPC (primary) with codex exec --json fallback."""
from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.adapters.base import (
    AdapterTurnResult,
    CancellationHandle,
    ERR_BINARY_NOT_FOUND,
    ERR_CANCELLED,
    ERR_EMPTY_RESPONSE,
    ERR_PROTOCOL_ERROR,
    ERR_TIMEOUT,
    ModelOption,
    StreamEvent,
    classify_error,
    redact_obj,
    redact_text,
)
from app.storage import now_iso

_DISALLOWED_VENDORS = ("claude", "gemini", "anthropic", "deepseek", "qwen", "llama", "mistral")


def is_gpt_model_id(model_id: str, display_name: str = "") -> bool:
    low_id = (model_id or "").strip().lower()
    low_name = (display_name or "").strip().lower()
    if not low_id:
        return False
    if any(v in low_id or v in low_name for v in _DISALLOWED_VENDORS):
        return False
    return low_id.startswith(("gpt-", "o1", "o3", "o4", "codex")) or "gpt" in low_name


def build_codex_exec_command(
    binary: str,
    model_id: str,
    last_msg_path: Path,
    images: Optional[List[Path]] = None,
    reasoning_effort: Optional[str] = None,
    thread_id: Optional[str] = None,
    prompt_arg: str = "-",
    sandbox: str = "read-only",
) -> List[str]:
    """Build codex exec / resume command with explicit -m, -i images, and `--` separator."""
    if thread_id:
        cmd = [
            binary,
            "exec",
            "resume",
            "--skip-git-repo-check",
            "-c",
            'approval_policy="never"',
            "--json",
            "-o",
            str(last_msg_path),
        ]
    else:
        cmd = [
            binary,
            "exec",
            "--skip-git-repo-check",
            "-s",
            sandbox,
            "-c",
            'approval_policy="never"',
            "--json",
            "-o",
            str(last_msg_path),
        ]
    if model_id:
        cmd.extend(["-m", model_id])
    if reasoning_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
    for img in images or []:
        cmd.extend(["-i", str(Path(img).resolve())])
    if thread_id:
        cmd.extend(["--", thread_id, prompt_arg])
    else:
        cmd.extend(["--", prompt_arg])
    return cmd


class _WarmAppServerProcess:
    """Single-use pre-initialized codex app-server process with one dedicated stdout reader queue."""

    def __init__(self, proc: subprocess.Popen, init_result: Optional[Dict[str, Any]] = None):
        self.proc = proc
        self.init_result: Dict[str, Any] = init_result or {}
        self.created_at = time.monotonic()
        self.line_q: queue.Queue = queue.Queue()
        self._reader = threading.Thread(target=self._pump_stdout, daemon=True)
        self._reader.start()

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self.line_q.put(line)
        except Exception:
            pass
        finally:
            self.line_q.put(None)

    def read_until_id(self, target_id: int, timeout_s: float = 15.0) -> Optional[Dict[str, Any]]:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                line = self.line_q.get(timeout=min(0.4, remaining))
            except queue.Empty:
                if self.proc.poll() is not None and self.line_q.empty():
                    return None
                continue
            if line is None:
                return None
            s = line.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except Exception:
                continue
            if msg.get("id") == target_id:
                return msg
        return None

    def alive(self) -> bool:
        return self.proc.poll() is None

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        except Exception:
            pass


class GPTAdapter:
    """Independent GPT adapter powered by Codex App Server stdio with codex exec fallback."""

    def __init__(self, binary: Optional[str], enable_warm_standby: bool = True):
        self.binary = binary
        self.enable_warm_standby = enable_warm_standby
        self._warm_lock = threading.Lock()
        self._warm_proc: Optional[_WarmAppServerProcess] = None
        self._warming = False

    def _spawn_and_init(self, timeout_s: float = 15.0) -> _WarmAppServerProcess:
        if not self.binary:
            raise FileNotFoundError("未找到 Codex CLI 程序")
        proc = subprocess.Popen(
            [self.binary, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        warm = _WarmAppServerProcess(proc)
        try:
            assert proc.stdin is not None and proc.stdout is not None
            init_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "dual-model-meeting-room", "version": "1.0.0"},
                    "capabilities": {"experimentalApi": True},
                },
            }
            proc.stdin.write(json.dumps(init_req) + "\n")
            proc.stdin.flush()

            init_resp = warm.read_until_id(1, timeout_s=timeout_s)
            if not init_resp or "error" in init_resp:
                err = (init_resp or {}).get("error") or "initialize failed"
                raise RuntimeError(f"PROTOCOL_INIT_FAILED: {err}")

            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n")
            proc.stdin.flush()
            warm.init_result = init_resp.get("result") or {}
            return warm
        except Exception:
            warm.close()
            raise

    def prewarm_async(self) -> None:
        if not self.enable_warm_standby or not self.binary:
            return
        with self._warm_lock:
            if self._warming or (self._warm_proc and self._warm_proc.alive()):
                return
            self._warming = True

        def _worker() -> None:
            try:
                warm = self._spawn_and_init(timeout_s=15.0)
                with self._warm_lock:
                    if self._warm_proc and self._warm_proc.alive():
                        warm.close()
                    else:
                        self._warm_proc = warm
            except Exception:
                pass
            finally:
                with self._warm_lock:
                    self._warming = False

        threading.Thread(target=_worker, daemon=True, name="codex-prewarm").start()

    def _acquire_initialized_process(self) -> _WarmAppServerProcess:
        warm: Optional[_WarmAppServerProcess] = None
        with self._warm_lock:
            if self._warm_proc and self._warm_proc.alive() and (time.monotonic() - self._warm_proc.created_at < 300):
                warm = self._warm_proc
                self._warm_proc = None
            elif self._warm_proc:
                self._warm_proc.close()
                self._warm_proc = None
        if warm is not None:
            self.prewarm_async()
            return warm
        fresh = self._spawn_and_init(timeout_s=15.0)
        self.prewarm_async()
        return fresh

    def shutdown(self) -> None:
        with self._warm_lock:
            if self._warm_proc:
                self._warm_proc.close()
                self._warm_proc = None

    @staticmethod
    def _read_until_id(
        proc: subprocess.Popen,
        target_id: int,
        timeout_s: float = 15.0,
    ) -> Optional[Dict[str, Any]]:
        assert proc.stdout is not None
        out_q: queue.Queue = queue.Queue()

        def _reader() -> None:
            while True:
                line = proc.stdout.readline()
                if not line:
                    out_q.put(None)
                    return
                out_q.put(line)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                line = out_q.get(timeout=min(0.5, remaining))
            except queue.Empty:
                if proc.poll() is not None:
                    return None
                continue
            if line is None:
                return None
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("id") == target_id:
                return msg
        return None

    def discover_models(self, timeout_s: float = 20.0) -> Tuple[List[ModelOption], Dict[str, Any]]:
        """Discover GPT models via Codex App Server paginated `model/list`."""
        if not self.binary:
            raise FileNotFoundError("未找到 Codex CLI 程序")
        warm = self._spawn_and_init(timeout_s=min(15.0, timeout_s))
        proc = warm.proc
        models: List[ModelOption] = []
        raw_pages = 0
        try:
            assert proc.stdin is not None and proc.stdout is not None
            cursor: Optional[str] = None
            req_id = 10
            seen_ids = set()
            while raw_pages < 20:
                params: Dict[str, Any] = {"includeHidden": False}
                if cursor:
                    params["cursor"] = cursor
                proc.stdin.write(json.dumps({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "model/list",
                    "params": params,
                }) + "\n")
                proc.stdin.flush()
                resp = warm.read_until_id(req_id, timeout_s=timeout_s)
                req_id += 1
                raw_pages += 1
                if not resp:
                    raise TimeoutError("Codex model/list 响应超时")
                if "error" in resp:
                    raise RuntimeError(str(resp["error"]))
                result = resp.get("result") or {}
                for item in result.get("data") or []:
                    mid = str(item.get("model") or item.get("id") or "").strip()
                    dname = str(item.get("displayName") or mid).strip()
                    if not mid or mid in seen_ids or not is_gpt_model_id(mid, dname):
                        continue
                    seen_ids.add(mid)
                    raw_mods = item.get("inputModalities")
                    if isinstance(raw_mods, list) and raw_mods:
                        modalities = [str(m) for m in raw_mods]
                        cap_known = True
                    else:
                        modalities = ["unknown"]
                        cap_known = False
                    efforts = []
                    for e in item.get("supportedReasoningEfforts") or []:
                        if isinstance(e, dict) and e.get("reasoningEffort"):
                            efforts.append(str(e["reasoningEffort"]))
                        elif isinstance(e, str):
                            efforts.append(e)
                    models.append(ModelOption(
                        provider="gpt",
                        model_id=mid,
                        display_name=dname,
                        description=str(item.get("description") or ""),
                        input_modalities=modalities,
                        supported_reasoning_efforts=efforts,
                        default_reasoning_effort=item.get("defaultReasoningEffort"),
                        is_default=bool(item.get("isDefault")),
                        deprecated=False,
                        capabilities_known=cap_known,
                    ))
                next_cursor = result.get("nextCursor")
                if not next_cursor:
                    break
                cursor = str(next_cursor)
            return models, {
                "channel": "codex_app_server",
                "pages": raw_pages,
                "userAgent": warm.init_result.get("userAgent"),
            }
        finally:
            warm.close()

    def stream_turn(
        self,
        prompt: str,
        model_id: str,
        isolated_dir: Path,
        system_instructions: str,
        images: Optional[List[Path]] = None,
        reasoning_effort: Optional[str] = None,
        timeout_s: int = 180,
        cancel_handle: Optional[CancellationHandle] = None,
        on_event: Optional[Callable[[StreamEvent], None]] = None,
        force_fallback_exec: bool = False,
    ) -> AdapterTurnResult:
        """Run one isolated GPT turn via Codex App Server, falling back to codex exec on protocol error."""
        started_at = now_iso()
        t0 = time.monotonic()

        if not self.binary:
            return AdapterTurnResult(
                provider="gpt",
                channel="codex_app_server",
                degraded_from=None,
                requested_model_id=model_id,
                returned_model_id=None,
                reasoning_effort=reasoning_effort,
                session_id=None,
                request_id=None,
                status="failed",
                text="",
                error_code=ERR_BINARY_NOT_FOUND,
                error_message="未找到 Codex CLI 程序，请确认已安装官方 Codex 客户端。",
                started_at=started_at,
                ended_at=now_iso(),
                first_chunk_ms=None,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
            )

        isolated_dir.mkdir(parents=True, exist_ok=True)
        cancel = cancel_handle or CancellationHandle()

        if not force_fallback_exec:
            try:
                return self._run_app_server_turn(
                    prompt=prompt,
                    model_id=model_id,
                    isolated_dir=isolated_dir,
                    system_instructions=system_instructions,
                    images=images or [],
                    reasoning_effort=reasoning_effort,
                    timeout_s=timeout_s,
                    cancel=cancel,
                    on_event=on_event,
                    started_at=started_at,
                    t0=t0,
                )
            except _AppServerProtocolIncompatible as exc:
                if on_event:
                    on_event(StreamEvent(
                        kind="warning",
                        label=f"Codex App Server 协议不兼容（{exc}），已单侧降级到 codex exec --json",
                    ))
                return self._run_codex_exec_fallback(
                    prompt=prompt,
                    model_id=model_id,
                    isolated_dir=isolated_dir,
                    system_instructions=system_instructions,
                    images=images or [],
                    reasoning_effort=reasoning_effort,
                    timeout_s=timeout_s,
                    cancel=cancel,
                    on_event=on_event,
                    degraded_from="codex_app_server",
                    degrade_reason=str(exc),
                )
        return self._run_codex_exec_fallback(
            prompt=prompt,
            model_id=model_id,
            isolated_dir=isolated_dir,
            system_instructions=system_instructions,
            images=images or [],
            reasoning_effort=reasoning_effort,
            timeout_s=timeout_s,
            cancel=cancel,
            on_event=on_event,
            degraded_from="codex_app_server",
            degrade_reason="explicit_fallback",
        )

    def _run_app_server_turn(
        self,
        prompt: str,
        model_id: str,
        isolated_dir: Path,
        system_instructions: str,
        images: List[Path],
        reasoning_effort: Optional[str],
        timeout_s: int,
        cancel: CancellationHandle,
        on_event: Optional[Callable[[StreamEvent], None]],
        started_at: str,
        t0: float,
    ) -> AdapterTurnResult:
        try:
            warm = self._acquire_initialized_process()
        except Exception as exc:
            raise _AppServerProtocolIncompatible(str(exc)) from exc

        proc = warm.proc
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        thread_id: Optional[str] = None
        turn_id: Optional[str] = None
        returned_model_id: Optional[str] = None
        chunks: List[str] = []
        first_chunk_ms: Optional[int] = None
        error_messages: List[str] = []
        unknown_events: List[str] = []
        raw_event_count = 0
        usage: Dict[str, Any] = {}
        turn_status: Optional[str] = None
        stderr_lines: List[str] = []
        sample_receipt_events: List[Dict[str, Any]] = []

        def _drain_stderr() -> None:
            for line in proc.stderr:
                if len(stderr_lines) < 50:
                    stderr_lines.append(line.rstrip())

        threading.Thread(target=_drain_stderr, daemon=True).start()

        interrupt_sent = threading.Event()

        def _do_cancel() -> None:
            if interrupt_sent.is_set():
                return
            interrupt_sent.set()
            try:
                if thread_id and turn_id and proc.poll() is None:
                    proc.stdin.write(json.dumps({
                        "jsonrpc": "2.0",
                        "id": 999,
                        "method": "turn/interrupt",
                        "params": {"threadId": thread_id, "turnId": turn_id},
                    }) + "\n")
                    proc.stdin.flush()
            except Exception:
                pass
            # Ensure termination even if server ignores interrupt
            def _late_kill() -> None:
                time.sleep(1.2)
                if proc.poll() is None:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    except Exception:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
            threading.Thread(target=_late_kill, daemon=True).start()

        cancel.on_cancel(_do_cancel)

        line_q = warm.line_q

        def _send(obj: Dict[str, Any]) -> None:
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        try:
            if on_event:
                on_event(StreamEvent(kind="progress", label="正在初始化 Codex 隔离会话"))
            _send({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "thread/start",
                "params": {
                    "model": model_id,
                    "cwd": str(isolated_dir.resolve()),
                    "approvalPolicy": "never",
                    "sandbox": "read-only",
                    "ephemeral": True,
                    "developerInstructions": system_instructions,
                },
            })

            deadline = time.monotonic() + timeout_s
            timed_out = False
            turn_started_sent = False

            while True:
                if time.monotonic() >= deadline:
                    timed_out = True
                    _do_cancel()
                    break
                remaining = max(0.05, deadline - time.monotonic())
                try:
                    line = line_q.get(timeout=min(0.4, remaining))
                except queue.Empty:
                    if cancel.cancelled and proc.poll() is not None:
                        break
                    if proc.poll() is not None and line_q.empty():
                        break
                    continue

                if line is None:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                raw_event_count += 1

                # Handle responses to our requests
                req_id = msg.get("id")
                if req_id == 2:
                    if "error" in msg:
                        err_obj = msg["error"]
                        err_str = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj)
                        if "method not found" in err_str.lower() or "invalid params" in err_str.lower():
                            raise _AppServerProtocolIncompatible(err_str)
                        error_messages.append(err_str)
                        break
                    res = msg.get("result") or {}
                    th = res.get("thread") or {}
                    thread_id = th.get("id") or res.get("threadId")
                    if res.get("model"):
                        returned_model_id = str(res["model"])
                    elif th.get("model"):
                        returned_model_id = str(th["model"])
                    if not thread_id:
                        raise _AppServerProtocolIncompatible("thread/start did not return thread.id")
                    sample_receipt_events.append(redact_obj({"event": "thread/start", "threadId": thread_id, "model": returned_model_id}))
                    if cancel.cancelled:
                        break

                    # Build multimodal input payload
                    input_items: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
                    for img in images:
                        input_items.append({"type": "localImage", "path": str(Path(img).resolve())})

                    turn_params: Dict[str, Any] = {
                        "threadId": thread_id,
                        "model": model_id,
                        "cwd": str(isolated_dir.resolve()),
                        "approvalPolicy": "never",
                        "input": input_items,
                    }
                    if reasoning_effort:
                        turn_params["effort"] = reasoning_effort

                    if on_event:
                        on_event(StreamEvent(kind="progress", label="已提交至 GPT，等待首段正文"))
                    _send({
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "turn/start",
                        "params": turn_params,
                    })
                    turn_started_sent = True
                    continue

                if req_id == 3:
                    if "error" in msg:
                        err_obj = msg["error"]
                        err_str = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj)
                        if "method not found" in err_str.lower() or "invalid params" in err_str.lower():
                            raise _AppServerProtocolIncompatible(err_str)
                        error_messages.append(err_str)
                        break
                    res = msg.get("result") or {}
                    turn_obj = res.get("turn") or {}
                    turn_id = turn_obj.get("id") or res.get("turnId")
                    if res.get("model"):
                        returned_model_id = str(res["model"])
                    if cancel.cancelled:
                        _do_cancel()
                    continue

                if req_id == 999:
                    continue

                # Handle server notifications (strictly verify threadId isolation!)
                method = msg.get("method")
                if not method:
                    continue
                params = msg.get("params") or {}
                notif_tid = params.get("threadId")
                if thread_id and notif_tid and notif_tid != thread_id:
                    continue  # Strict meeting/thread isolation

                if method == "turn/started":
                    t_obj = params.get("turn") or {}
                    if t_obj.get("id"):
                        turn_id = str(t_obj["id"])
                    if t_obj.get("model"):
                        returned_model_id = str(t_obj["model"])
                    sample_receipt_events.append(redact_obj({"event": "turn/started", "turnId": turn_id}))
                    if on_event:
                        on_event(StreamEvent(kind="progress", label="GPT 开始处理"))

                elif method == "model/rerouted":
                    to_model = params.get("toModel") or params.get("model")
                    if to_model:
                        returned_model_id = str(to_model)
                    sample_receipt_events.append(redact_obj({"event": "model/rerouted", "params": params}))

                elif method == "item/agentMessage/delta":
                    delta = str(params.get("delta") or "")
                    if delta:
                        if first_chunk_ms is None:
                            first_chunk_ms = int((time.monotonic() - t0) * 1000)
                        chunks.append(delta)
                        if on_event:
                            on_event(StreamEvent(kind="text_delta", text=delta))

                elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta", "item/reasoning/summaryPartAdded"):
                    # Progress only — NEVER leak internal reasoning into正文!
                    if on_event and first_chunk_ms is None:
                        on_event(StreamEvent(kind="progress", label="GPT 正在组织观点"))

                elif method == "thread/tokenUsage/updated":
                    usage = redact_obj(params.get("tokenUsage") or params)

                elif method == "error":
                    em = params.get("message") or (params.get("error") or {}).get("message") or json.dumps(params, ensure_ascii=False)
                    error_messages.append(str(em))
                    sample_receipt_events.append(redact_obj({"event": "error", "message": em}))

                elif method == "turn/completed":
                    t_obj = params.get("turn") or {}
                    turn_status = str(t_obj.get("status") or "")
                    if t_obj.get("model"):
                        returned_model_id = str(t_obj["model"])
                    if t_obj.get("error"):
                        eobj = t_obj["error"]
                        error_messages.append(str(eobj.get("message") if isinstance(eobj, dict) else eobj))
                    # If no deltas arrived, check final agentMessage items
                    if not chunks:
                        for it in t_obj.get("items") or []:
                            if it.get("type") == "agentMessage" and it.get("text"):
                                txt = str(it["text"])
                                if first_chunk_ms is None:
                                    first_chunk_ms = int((time.monotonic() - t0) * 1000)
                                chunks.append(txt)
                                if on_event:
                                    on_event(StreamEvent(kind="text_delta", text=txt))
                    sample_receipt_events.append(redact_obj({
                        "event": "turn/completed",
                        "status": turn_status,
                        "turnId": turn_id,
                        "durationMs": t_obj.get("durationMs"),
                    }))
                    break

                elif method in (
                    "thread/started", "thread/status/changed", "item/started", "item/completed",
                    "remoteControl/status/changed", "account/rateLimits/updated", "thread/readState/changed",
                    "rawResponseItem/completed", "turn/moderationMetadata",
                ):
                    if method == "item/completed":
                        it = params.get("item") or {}
                        if it.get("model"):
                            returned_model_id = str(it["model"])
                else:
                    if len(unknown_events) < 20 and method not in unknown_events:
                        unknown_events.append(method)
                    if on_event:
                        on_event(StreamEvent(kind="unknown_event", label=f"已忽略未知事件: {method}"))

            text = "".join(chunks)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            stderr_joined = "\n".join(stderr_lines)
            err_joined = "; ".join(dict.fromkeys(m for m in error_messages if m))

            if cancel.cancelled or turn_status == "interrupted":
                status = "stopped"
                err_code = ERR_CANCELLED
                err_msg = "已停止生成"
            elif timed_out:
                status = "failed"
                err_code = ERR_TIMEOUT
                err_msg = f"等待 GPT 响应超时（>{timeout_s}s）"
            elif turn_status == "completed" and text.strip():
                # Transient reconnect notices during an otherwise completed turn must NOT fail the reply
                status = "completed"
                err_code = None
                err_msg = ""
            elif err_joined or turn_status == "failed":
                err_code, err_msg = classify_error(proc.returncode or 1, err_joined, stderr_joined)
                status = "failed"
            elif text.strip():
                status = "completed"
                err_code = None
                err_msg = ""
            else:
                if not turn_started_sent:
                    raise _AppServerProtocolIncompatible(stderr_joined or "Codex App Server exited before turn start")
                status = "failed"
                err_code = ERR_EMPTY_RESPONSE
                err_msg = "GPT 未返回有效正文"

            return AdapterTurnResult(
                provider="gpt",
                channel="codex_app_server",
                degraded_from=None,
                requested_model_id=model_id,
                returned_model_id=returned_model_id,
                reasoning_effort=reasoning_effort,
                session_id=thread_id,
                request_id=turn_id,
                status=status,
                text=text,
                error_code=err_code,
                error_message=err_msg,
                started_at=started_at,
                ended_at=now_iso(),
                first_chunk_ms=first_chunk_ms,
                elapsed_ms=elapsed_ms,
                usage=usage,
                command_summary=[self.binary or "codex", "app-server", "--stdio", f"model={model_id}"],
                raw_event_count=raw_event_count,
                unknown_events=unknown_events,
                redacted_receipt={
                    "channel": "codex_app_server",
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "requested_model_id": model_id,
                    "returned_model_id": returned_model_id,
                    "reasoning_effort": reasoning_effort,
                    "image_count": len(images),
                    "raw_event_count": raw_event_count,
                    "unknown_events": unknown_events,
                    "events_summary": sample_receipt_events,
                    "stderr_excerpt": redact_text(stderr_joined, 600),
                },
            )
        finally:
            warm.close()

    def _run_codex_exec_fallback(
        self,
        prompt: str,
        model_id: str,
        isolated_dir: Path,
        system_instructions: str,
        images: List[Path],
        reasoning_effort: Optional[str],
        timeout_s: int,
        cancel: CancellationHandle,
        on_event: Optional[Callable[[StreamEvent], None]],
        degraded_from: str,
        degrade_reason: str,
    ) -> AdapterTurnResult:
        started_at = now_iso()
        t0 = time.monotonic()
        last_msg_path = isolated_dir / ".codex_last_msg.txt"
        full_prompt = f"[系统约束]\n{system_instructions}\n\n[本次输入]\n{prompt}"

        cmd = build_codex_exec_command(
            binary=self.binary or "codex",
            model_id=model_id,
            last_msg_path=last_msg_path,
            images=images,
            reasoning_effort=reasoning_effort,
            prompt_arg="-",  # Read full prompt from stdin, NEVER pass huge prompt in argv!
        )

        proc = subprocess.Popen(
            cmd,
            cwd=str(isolated_dir.resolve()),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )

        def _kill() -> None:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass

        cancel.on_cancel(_kill)

        stderr_lines: List[str] = []

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            for ln in proc.stderr:
                if len(stderr_lines) < 50:
                    stderr_lines.append(ln.rstrip())

        threading.Thread(target=_drain_stderr, daemon=True).start()

        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(full_prompt)
            proc.stdin.close()
        except Exception:
            pass

        thread_id: Optional[str] = None
        returned_model_id: Optional[str] = None
        chunks: List[str] = []
        error_msgs: List[str] = []
        unknown_events: List[str] = []
        first_chunk_ms: Optional[int] = None
        raw_event_count = 0
        timed_out = False

        line_q: queue.Queue = queue.Queue()

        def _read_stdout() -> None:
            for ln in proc.stdout:
                line_q.put(ln)
            line_q.put(None)

        threading.Thread(target=_read_stdout, daemon=True).start()
        deadline = time.monotonic() + timeout_s

        while True:
            if time.monotonic() >= deadline:
                timed_out = True
                _kill()
                break
            try:
                line = line_q.get(timeout=0.35)
            except queue.Empty:
                if proc.poll() is not None and line_q.empty():
                    break
                continue
            if line is None:
                break
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            raw_event_count += 1
            etype = str(ev.get("type") or "")
            if etype == "thread.started":
                thread_id = ev.get("thread_id") or thread_id
                if ev.get("model"):
                    returned_model_id = str(ev["model"])
            elif etype == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "agent_message" and item.get("text"):
                    txt = str(item["text"])
                    if first_chunk_ms is None:
                        first_chunk_ms = int((time.monotonic() - t0) * 1000)
                    chunks.append(txt)
                    if on_event:
                        on_event(StreamEvent(kind="text_delta", text=txt))
            elif etype == "error":
                if ev.get("message"):
                    error_msgs.append(str(ev["message"]))
            elif etype == "turn.failed":
                em = (ev.get("error") or {}).get("message")
                if em:
                    error_msgs.append(str(em))
            elif etype in ("turn.started", "turn.completed", "item.started"):
                if ev.get("model"):
                    returned_model_id = str(ev["model"])
            else:
                if etype and etype not in unknown_events and len(unknown_events) < 20:
                    unknown_events.append(etype)

        try:
            rc = proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = 124

        text = "".join(chunks)
        if not text.strip() and last_msg_path.exists():
            try:
                text = last_msg_path.read_text(encoding="utf-8")
                if text.strip() and first_chunk_ms is None:
                    first_chunk_ms = int((time.monotonic() - t0) * 1000)
            except OSError:
                pass

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        stderr_joined = "\n".join(stderr_lines)
        err_joined = "; ".join(dict.fromkeys(error_msgs))

        if cancel.cancelled:
            status = "stopped"
            err_code = ERR_CANCELLED
            err_msg = "已停止生成"
        elif timed_out:
            status = "failed"
            err_code = ERR_TIMEOUT
            err_msg = f"等待 GPT 响应超时（>{timeout_s}s）"
        elif rc != 0 or err_joined:
            err_code, err_msg = classify_error(rc, err_joined, stderr_joined)
            status = "failed"
        elif text.strip():
            status = "completed"
            err_code = None
            err_msg = ""
        else:
            status = "failed"
            err_code = ERR_EMPTY_RESPONSE
            err_msg = "GPT 未返回有效正文"

        return AdapterTurnResult(
            provider="gpt",
            channel="codex_exec",
            degraded_from=degraded_from,
            requested_model_id=model_id,
            returned_model_id=returned_model_id,
            reasoning_effort=reasoning_effort,
            session_id=thread_id,
            request_id=None,
            status=status,
            text=text,
            error_code=err_code,
            error_message=err_msg,
            started_at=started_at,
            ended_at=now_iso(),
            first_chunk_ms=first_chunk_ms,
            elapsed_ms=elapsed_ms,
            command_summary=cmd[:-1] + ["<stdin_prompt>"],
            raw_event_count=raw_event_count,
            unknown_events=unknown_events,
            redacted_receipt={
                "channel": "codex_exec",
                "degraded_from": degraded_from,
                "degrade_reason": redact_text(degrade_reason, 300),
                "thread_id": thread_id,
                "requested_model_id": model_id,
                "returned_model_id": returned_model_id,
                "reasoning_effort": reasoning_effort,
                "rc": rc,
                "image_count": len(images),
                "raw_event_count": raw_event_count,
                "unknown_events": unknown_events,
                "stderr_excerpt": redact_text(stderr_joined, 600),
            },
        )


class _AppServerProtocolIncompatible(RuntimeError):
    """Raised when codex app-server cannot initialize or speaks an incompatible protocol."""
