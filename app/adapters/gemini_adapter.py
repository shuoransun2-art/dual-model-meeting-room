"""Gemini adapter: official Antigravity CLI (`agy`) with stream-json streaming and json fallback."""
from __future__ import annotations

import json
import os
import queue
import re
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
    ERR_TIMEOUT,
    ModelOption,
    StreamEvent,
    classify_error,
    redact_obj,
    redact_text,
)
from app.storage import now_iso

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\r")
_DISALLOWED_VENDORS = ("claude", "gpt", "openai", "anthropic", "deepseek", "llama", "mistral")


def is_gemini_model_id(model_id: str, display_name: str = "") -> bool:
    low_id = (model_id or "").strip().lower()
    low_name = (display_name or "").strip().lower()
    if not low_id:
        return False
    if any(v in low_id or v in low_name for v in _DISALLOWED_VENDORS):
        return False
    return low_id.startswith("gemini") or "gemini" in low_name


def parse_agy_models_output(raw_output: str) -> List[ModelOption]:
    """Parse `agy models` stdout and filter strictly to Gemini models."""
    cleaned = _ANSI_RE.sub("\n", raw_output)
    options: List[ModelOption] = []
    seen = set()
    for line in cleaned.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(("Fetching", "Error:", "warning:", "Available", "⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")):
            continue
        parts = re.split(r"\t+|\s{2,}", s, maxsplit=1)
        if len(parts) < 2:
            continue
        mid, dname = parts[0].strip(), parts[1].strip()
        if not re.match(r"^[a-z0-9][a-z0-9._-]+$", mid, re.I):
            continue
        if mid in seen or not is_gemini_model_id(mid, dname):
            continue
        seen.add(mid)
        options.append(ModelOption(
            provider="gemini",
            model_id=mid,
            display_name=dname,
            description="官方 Antigravity CLI Gemini 模型",
            input_modalities=["text", "image"],
            supported_reasoning_efforts=[],
            default_reasoning_effort=None,
            is_default=(len(options) == 0),
            deprecated=False,
            capabilities_known=True,
        ))
    return options


class GeminiAdapter:
    """Independent Gemini adapter powered by official `agy` headless stream-json."""

    def __init__(self, binary: Optional[str]):
        self.binary = binary

    def discover_models(self, timeout_s: float = 28.0) -> Tuple[List[ModelOption], Dict[str, Any]]:
        """Run `agy models` with single retry on transient network EOF and filter strictly to Gemini."""
        if not self.binary:
            raise FileNotFoundError("未找到 Antigravity CLI (`agy`) 程序")

        last_err = ""
        for attempt in range(2):
            try:
                p = subprocess.run(
                    [self.binary, "models"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                )
            except subprocess.TimeoutExpired as exc:
                last_err = f"agy models 超时（>{timeout_s}s）"
                if attempt == 0:
                    continue
                raise TimeoutError(last_err) from exc

            combined = (p.stdout or "") + "\n" + (p.stderr or "")
            parsed = parse_agy_models_output(combined)
            if p.returncode == 0 and parsed:
                return parsed, {"channel": "agy_models", "attempt": attempt + 1}

            last_err = redact_text(combined.strip(), 320) or f"rc={p.returncode}"
            if attempt == 0 and ("eof" in last_err.lower() or "timeout" in last_err.lower()):
                time.sleep(0.8)
                continue
            break

        err_code, err_msg = classify_error(1, last_err)
        raise RuntimeError(f"{err_code}: {err_msg}")

    def stream_turn(
        self,
        prompt: str,
        model_id: str,
        isolated_dir: Path,
        system_instructions: str,
        images: Optional[List[Path]] = None,
        timeout_s: int = 200,
        cancel_handle: Optional[CancellationHandle] = None,
        on_event: Optional[Callable[[StreamEvent], None]] = None,
        force_fallback_json: bool = False,
    ) -> AdapterTurnResult:
        """Run one isolated Gemini turn via `agy --input-format stream-json --output-format stream-json`."""
        started_at = now_iso()
        t0 = time.monotonic()

        if not self.binary:
            return AdapterTurnResult(
                provider="gemini",
                channel="agy_stream_json",
                degraded_from=None,
                requested_model_id=model_id,
                returned_model_id=None,
                reasoning_effort=None,
                session_id=None,
                request_id=None,
                status="failed",
                text="",
                error_code=ERR_BINARY_NOT_FOUND,
                error_message="未找到 Antigravity CLI (`agy`) 程序，请确认 ~/.gemini/bin/agy 可用。",
                started_at=started_at,
                ended_at=now_iso(),
                first_chunk_ms=None,
                elapsed_ms=int((time.monotonic() - t0) * 1000),
            )

        isolated_dir.mkdir(parents=True, exist_ok=True)
        cancel = cancel_handle or CancellationHandle()

        # Combine strict system guardrails with user prompt; reference ONLY isolated images inside isolated_dir
        img_instructions = ""
        if images:
            names = [p.name for p in images]
            img_list = "\n".join(f"- ./{n}" for n in names)
            img_instructions = (
                "\n\n[视觉附件说明]\n"
                "以下图片已复制到当前隔离工作目录，请务必调用只读查看文件工具（view_file）直接观看图片像素后再作答，"
                "禁止猜测或忽略图像内容，也禁止访问当前目录之外的任何文件：\n"
                f"{img_list}\n"
            )
        full_prompt = f"[系统约束]\n{system_instructions}{img_instructions}\n[本次输入]\n{prompt}"

        if not force_fallback_json:
            try:
                return self._run_stream_json(
                    full_prompt=full_prompt,
                    model_id=model_id,
                    isolated_dir=isolated_dir,
                    images=images or [],
                    timeout_s=timeout_s,
                    cancel=cancel,
                    on_event=on_event,
                    started_at=started_at,
                    t0=t0,
                )
            except _AgyStreamIncompatible as exc:
                if on_event:
                    on_event(StreamEvent(
                        kind="warning",
                        label=f"agy stream-json 不可用（{exc}），已单侧降级到 --output-format json",
                    ))
                return self._run_json_fallback(
                    full_prompt=full_prompt,
                    model_id=model_id,
                    isolated_dir=isolated_dir,
                    images=images or [],
                    timeout_s=timeout_s,
                    cancel=cancel,
                    on_event=on_event,
                    degraded_from="agy_stream_json",
                    degrade_reason=str(exc),
                )

        return self._run_json_fallback(
            full_prompt=full_prompt,
            model_id=model_id,
            isolated_dir=isolated_dir,
            images=images or [],
            timeout_s=timeout_s,
            cancel=cancel,
            on_event=on_event,
            degraded_from="agy_stream_json",
            degrade_reason="explicit_fallback",
        )

    def _run_stream_json(
        self,
        full_prompt: str,
        model_id: str,
        isolated_dir: Path,
        images: List[Path],
        timeout_s: int,
        cancel: CancellationHandle,
        on_event: Optional[Callable[[StreamEvent], None]],
        started_at: str,
        t0: float,
    ) -> AdapterTurnResult:
        assert self.binary is not None
        cmd = [
            self.binary,
            "--model",
            model_id,
            "--mode",
            "plan",
            "--sandbox",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{timeout_s}s",
            "--add-dir",
            str(isolated_dir.resolve()),
        ]

        if on_event:
            on_event(StreamEvent(kind="progress", label="正在连接 Gemini CLI（流式）"))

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
                def _hard() -> None:
                    time.sleep(1.0)
                    if proc.poll() is None:
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                threading.Thread(target=_hard, daemon=True).start()

        cancel.on_cancel(_kill)

        stderr_lines: List[str] = []

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            for ln in proc.stderr:
                if len(stderr_lines) < 60:
                    stderr_lines.append(ln.rstrip())

        threading.Thread(target=_drain_stderr, daemon=True).start()

        # Feed prompt via NDJSON stdin — NEVER via CLI argv!
        assert proc.stdin is not None and proc.stdout is not None
        try:
            payload = {"event": "user", "message": {"content": full_prompt}}
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
        except Exception as exc:
            _kill()
            raise _AgyStreamIncompatible(f"stdin write failed: {exc}") from exc

        conversation_id: Optional[str] = None
        returned_model_id: Optional[str] = None
        chunks: List[str] = []
        first_chunk_ms: Optional[int] = None
        result_obj: Dict[str, Any] = {}
        unknown_events: List[str] = []
        raw_event_count = 0
        sample_events: List[Dict[str, Any]] = []
        timed_out = False
        non_json_lines: List[str] = []

        line_q: queue.Queue = queue.Queue()

        def _read_stdout() -> None:
            for ln in proc.stdout:
                line_q.put(ln)
            line_q.put(None)

        threading.Thread(target=_read_stdout, daemon=True).start()
        deadline = time.monotonic() + timeout_s + 20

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
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except Exception:
                if len(non_json_lines) < 20:
                    non_json_lines.append(s)
                continue

            raw_event_count += 1
            etype = str(ev.get("event") or "")

            if etype == "init":
                conversation_id = ev.get("conversation_id") or conversation_id
                init_obj = ev.get("init") or {}
                if init_obj.get("model"):
                    returned_model_id = str(init_obj["model"])
                sample_events.append(redact_obj({
                    "event": "init",
                    "conversation_id": conversation_id,
                    "model": returned_model_id,
                }))
                if on_event:
                    on_event(StreamEvent(kind="progress", label="已提交至 Gemini，等待首段正文"))

            elif etype == "step_update":
                su = ev.get("step_update") or {}
                conversation_id = su.get("conversation_id") or conversation_id
                step_type = str(su.get("step_type") or "")
                state = str(su.get("state") or "")
                # STRICT: only true agent_response text_delta is正文!
                if step_type == "agent_response":
                    delta = str(su.get("text_delta") or "")
                    if delta:
                        if first_chunk_ms is None:
                            first_chunk_ms = int((time.monotonic() - t0) * 1000)
                        chunks.append(delta)
                        if on_event:
                            on_event(StreamEvent(kind="text_delta", text=delta))
                else:
                    # Progress events shown separately, NEVER mixed into正文
                    if on_event:
                        label_map = {
                            "user_input": "Gemini 已收到输入",
                            "thinking": "Gemini 正在思考",
                            "tool_call": "Gemini 正在查看只读附件",
                            "view_file": "Gemini 正在读取图片附件",
                        }
                        lbl = label_map.get(step_type, f"Gemini 阶段: {step_type or state}")
                        on_event(StreamEvent(kind="progress", label=lbl))

            elif etype == "result":
                result_obj = ev.get("result") or {}
                conversation_id = result_obj.get("conversation_id") or conversation_id
                final_resp = str(result_obj.get("response") or "")
                if not chunks and final_resp.strip():
                    if first_chunk_ms is None:
                        first_chunk_ms = int((time.monotonic() - t0) * 1000)
                    chunks.append(final_resp)
                    if on_event:
                        on_event(StreamEvent(kind="text_delta", text=final_resp))
                sample_events.append(redact_obj({
                    "event": "result",
                    "status": result_obj.get("status"),
                    "duration_seconds": result_obj.get("duration_seconds"),
                    "num_turns": result_obj.get("num_turns"),
                    "usage": result_obj.get("usage"),
                    "error": result_obj.get("error"),
                }))
                break

            else:
                if etype and etype not in unknown_events and len(unknown_events) < 20:
                    unknown_events.append(etype)
                if on_event:
                    on_event(StreamEvent(kind="unknown_event", label=f"已忽略未知事件: {etype or 'unknown'}"))

        try:
            rc = proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = 124

        stderr_joined = "\n".join(stderr_lines + non_json_lines)
        res_err = str(result_obj.get("error") or "")
        low_diag = f"{res_err}\n{stderr_joined}".lower()

        # Check for flag/protocol incompatibility before any body text arrived
        if not chunks and any(k in low_diag for k in ("unknown flag", "flag provided but not defined", "missing the \"event\" field", "unsupported input format")):
            raise _AgyStreamIncompatible(redact_text(res_err or stderr_joined, 260))

        text = "".join(chunks)
        # Prefer exact result.response if it cleanly matches and avoids trailing duplicate artifacts, while never losing partial text
        if result_obj.get("status") == "SUCCESS" and result_obj.get("response") and not text.strip():
            text = str(result_obj["response"])

        elapsed_ms = int((time.monotonic() - t0) * 1000)

        if cancel.cancelled:
            status = "stopped"
            err_code = ERR_CANCELLED
            err_msg = "已停止生成"
        elif timed_out:
            status = "failed"
            err_code = ERR_TIMEOUT
            err_msg = f"等待 Gemini 响应超时（>{timeout_s}s）"
        elif result_obj.get("status") == "SUCCESS" and text.strip():
            status = "completed"
            err_code = None
            err_msg = ""
        elif res_err or rc != 0:
            err_code, err_msg = classify_error(rc, res_err, stderr_joined)
            status = "failed"
        elif text.strip():
            status = "completed"
            err_code = None
            err_msg = ""
        else:
            status = "failed"
            err_code = ERR_EMPTY_RESPONSE
            err_msg = "Gemini 未返回有效正文"

        return AdapterTurnResult(
            provider="gemini",
            channel="agy_stream_json",
            degraded_from=None,
            requested_model_id=model_id,
            returned_model_id=returned_model_id,
            reasoning_effort=None,
            session_id=conversation_id,
            request_id=None,
            status=status,
            text=text,
            error_code=err_code,
            error_message=err_msg,
            started_at=started_at,
            ended_at=now_iso(),
            first_chunk_ms=first_chunk_ms,
            elapsed_ms=elapsed_ms,
            usage=redact_obj(result_obj.get("usage") or {}),
            command_summary=[self.binary, "--model", model_id, "--input-format", "stream-json", "--output-format", "stream-json", "<stdin_ndjson>"],
            raw_event_count=raw_event_count,
            unknown_events=unknown_events,
            redacted_receipt={
                "channel": "agy_stream_json",
                "conversation_id": conversation_id,
                "requested_model_id": model_id,
                "returned_model_id": returned_model_id,
                "image_count": len(images),
                "rc": rc,
                "raw_event_count": raw_event_count,
                "unknown_events": unknown_events,
                "events_summary": sample_events,
                "stderr_excerpt": redact_text(stderr_joined, 600),
            },
        )

    def _run_json_fallback(
        self,
        full_prompt: str,
        model_id: str,
        isolated_dir: Path,
        images: List[Path],
        timeout_s: int,
        cancel: CancellationHandle,
        on_event: Optional[Callable[[StreamEvent], None]],
        degraded_from: str,
        degrade_reason: str,
    ) -> AdapterTurnResult:
        assert self.binary is not None
        started_at = now_iso()
        t0 = time.monotonic()

        # Write full prompt to isolated file so we NEVER stuff large prompts into CLI argv
        prompt_file = isolated_dir / ".turn_prompt.md"
        prompt_file.write_text(full_prompt, encoding="utf-8")

        short_ptr = "请使用只读查看工具阅读当前目录下的 .turn_prompt.md，并严格按其中内容直接给出中文回复。"
        cmd = [
            self.binary,
            "--model",
            model_id,
            "--mode",
            "plan",
            "--sandbox",
            "--print-timeout",
            f"{timeout_s}s",
            "--output-format",
            "json",
            "--add-dir",
            str(isolated_dir.resolve()),
            "-p",
            short_ptr,
        ]
        if on_event:
            on_event(StreamEvent(kind="progress", label="已降级为 JSON 模式，等待 Gemini 完整回复"))

        proc = subprocess.Popen(
            cmd,
            cwd=str(isolated_dir.resolve()),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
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
        timed_out = False
        try:
            raw_out, raw_err = proc.communicate(timeout=timeout_s + 20)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill()
            raw_out, raw_err = proc.communicate(timeout=5)
            rc = 124

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        parsed: Dict[str, Any] = {}
        try:
            if raw_out.strip():
                parsed = json.loads(raw_out)
        except Exception:
            parsed = {}

        text = str(parsed.get("response") or "")
        first_chunk_ms = elapsed_ms if text.strip() else None
        if text.strip() and on_event:
            on_event(StreamEvent(kind="text_delta", text=text))

        cid = parsed.get("conversation_id")
        returned_model_id = parsed.get("model")  # None if CLI JSON did not return it!
        err_raw = str(parsed.get("error") or "")

        if cancel.cancelled:
            status = "stopped"
            err_code = ERR_CANCELLED
            err_msg = "已停止生成"
        elif timed_out:
            status = "failed"
            err_code = ERR_TIMEOUT
            err_msg = f"等待 Gemini 响应超时（>{timeout_s}s）"
        elif rc == 0 and parsed.get("status") == "SUCCESS" and text.strip():
            status = "completed"
            err_code = None
            err_msg = ""
        else:
            err_code, err_msg = classify_error(rc, err_raw, raw_err)
            status = "failed"

        return AdapterTurnResult(
            provider="gemini",
            channel="agy_json",
            degraded_from=degraded_from,
            requested_model_id=model_id,
            returned_model_id=str(returned_model_id) if returned_model_id else None,
            reasoning_effort=None,
            session_id=str(cid) if cid else None,
            request_id=None,
            status=status,
            text=text,
            error_code=err_code,
            error_message=err_msg,
            started_at=started_at,
            ended_at=now_iso(),
            first_chunk_ms=first_chunk_ms,
            elapsed_ms=elapsed_ms,
            usage=redact_obj(parsed.get("usage") or {}),
            command_summary=cmd[:-1] + ["<.turn_prompt.md>"],
            raw_event_count=1 if parsed else 0,
            unknown_events=[],
            redacted_receipt={
                "channel": "agy_json",
                "degraded_from": degraded_from,
                "degrade_reason": redact_text(degrade_reason, 300),
                "conversation_id": cid,
                "requested_model_id": model_id,
                "returned_model_id": returned_model_id,
                "rc": rc,
                "stderr_excerpt": redact_text(raw_err, 600),
            },
        )


class _AgyStreamIncompatible(RuntimeError):
    """Raised when `agy` does not accept stream-json flags/protocol."""
