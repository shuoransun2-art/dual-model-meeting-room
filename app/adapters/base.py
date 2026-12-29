"""Shared adapter data types, error classification, and receipt redaction."""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

# Error code constants
ERR_BINARY_NOT_FOUND = "BINARY_NOT_FOUND"
ERR_NOT_LOGGED_IN = "NOT_LOGGED_IN"
ERR_NO_PERMISSION = "NO_PERMISSION"
ERR_QUOTA_LIMIT = "QUOTA_LIMIT"
ERR_MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
ERR_TIMEOUT = "TIMEOUT"
ERR_CANCELLED = "CANCELLED"
ERR_PROTOCOL_ERROR = "PROTOCOL_ERROR"
ERR_EMPTY_RESPONSE = "EMPTY_RESPONSE"
ERR_UNKNOWN = "ERROR"

ERROR_LABELS_ZH: Dict[str, str] = {
    ERR_BINARY_NOT_FOUND: "未找到官方客户端程序",
    ERR_NOT_LOGGED_IN: "客户端尚未登录或登录态已过期",
    ERR_NO_PERMISSION: "当前账号无权访问该模型或目录",
    ERR_QUOTA_LIMIT: "额度或调用频率已用尽",
    ERR_MODEL_UNAVAILABLE: "所选型号不可用或已下架",
    ERR_TIMEOUT: "模型响应超时",
    ERR_CANCELLED: "已由用户停止",
    ERR_PROTOCOL_ERROR: "客户端协议不兼容",
    ERR_EMPTY_RESPONSE: "模型未返回有效正文",
    ERR_UNKNOWN: "调用失败",
}


@dataclass
class ModelOption:
    provider: str  # "gpt" | "gemini"
    model_id: str
    display_name: str
    description: str = ""
    input_modalities: List[str] = field(default_factory=lambda: ["unknown"])
    supported_reasoning_efforts: List[str] = field(default_factory=list)
    default_reasoning_effort: Optional[str] = None
    is_default: bool = False
    deprecated: bool = False
    capabilities_known: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class StreamEvent:
    """Real-time event emitted by an adapter during a turn."""
    kind: str  # "progress" | "text_delta" | "meta" | "warning" | "unknown_event"
    text: str = ""
    label: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AdapterTurnResult:
    provider: str
    channel: str  # "codex_app_server" | "codex_exec" | "agy_stream_json" | "agy_json"
    degraded_from: Optional[str]
    requested_model_id: str
    returned_model_id: Optional[str]  # NEVER fabricated from requested_model_id
    reasoning_effort: Optional[str]
    session_id: Optional[str]
    request_id: Optional[str]
    status: str  # "completed" | "stopped" | "failed"
    text: str
    error_code: Optional[str]
    error_message: str
    started_at: str
    ended_at: str
    first_chunk_ms: Optional[int]
    elapsed_ms: int
    usage: Dict[str, Any] = field(default_factory=dict)
    command_summary: List[str] = field(default_factory=list)
    raw_event_count: int = 0
    unknown_events: List[str] = field(default_factory=list)
    redacted_receipt: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class CancellationHandle:
    """Thread-safe cancellation handle passed into adapters for live interruption."""

    def __init__(self) -> None:
        self._cancelled = False
        self._callbacks: List[Callable[[], None]] = []

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def on_cancel(self, cb: Callable[[], None]) -> None:
        if self._cancelled:
            try:
                cb()
            except Exception:
                pass
            return
        self._callbacks.append(cb)

    def cancel(self) -> None:
        if self._cancelled:
            return
        self._cancelled = True
        for cb in list(self._callbacks):
            try:
                cb()
            except Exception:
                pass


_SECRET_PATTERNS = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]{12,}", re.I), r"\1[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bya29\.[0-9A-Za-z_\-]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r'("?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|cookie|authorization|secret)"?\s*[:=]\s*"?)[^"\s,;]{8,}', re.I), r"\1[REDACTED]"),
]


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def redact_text(text: str, max_len: int = 2400) -> str:
    if not text:
        return ""
    out = _ANSI_ESCAPE_RE.sub("", text)
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    if len(out) > max_len:
        out = out[:max_len] + f"\n... [truncated {len(out) - max_len} chars]"
    return out


def redact_obj(obj: Any, depth: int = 0) -> Any:
    if depth > 6:
        return "[nested]"
    if isinstance(obj, str):
        return redact_text(obj, max_len=1200)
    if isinstance(obj, list):
        return [redact_obj(x, depth + 1) for x in obj[:40]]
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(s in kl for s in ("secret", "token", "cookie", "password", "authorization", "api_key", "apikey", "credential")):
                if kl not in ("input_tokens", "output_tokens", "thinking_tokens", "total_tokens", "cache_read_tokens", "token_usage"):
                    cleaned[k] = "[REDACTED]"
                    continue
            if any(r in kl for r in ("reasoning_text", "thought", "internal_reasoning", "chain_of_thought")):
                cleaned[k] = "[OMITTED_REASONING]"
                continue
            cleaned[k] = redact_obj(v, depth + 1)
        return cleaned
    return obj


def classify_error(
    rc: int,
    error_text: str,
    stderr: str = "",
    cancelled: bool = False,
    timed_out: bool = False,
) -> tuple[str, str]:
    if cancelled:
        return ERR_CANCELLED, "已停止生成"
    if timed_out or rc == 124:
        return ERR_TIMEOUT, "请求超时，未在规定时间内返回完整回复"

    combined = f"{error_text}\n{stderr}".strip()
    low = combined.lower()

    if any(k in low for k in ("usage limit", "rate limit", "quota", "too many requests", "429", "credit", "try again at")):
        hint = _extract_first_matching_line(combined, ("usage limit", "quota", "rate limit", "try again", "429", "limit"))
        return ERR_QUOTA_LIMIT, redact_text(hint or combined, 320)

    if any(k in low for k in ("not logged in", "login required", "unauthenticated", "authentication", "sign in", "401", "credentials", "please run `agy login`", "codex login")):
        hint = _extract_first_matching_line(combined, ("login", "auth", "sign in", "401", "credential"))
        return ERR_NOT_LOGGED_IN, redact_text(hint or combined, 320)

    if any(k in low for k in ("permission denied", "forbidden", "403", "not authorized", "eligibility check failed", "no access")):
        hint = _extract_first_matching_line(combined, ("permission", "forbidden", "403", "eligibility", "access"))
        return ERR_NO_PERMISSION, redact_text(hint or combined, 320)

    if any(k in low for k in ("model not found", "unknown model", "unsupported model", "model is not available", "invalid model", "deprecated")):
        hint = _extract_first_matching_line(combined, ("model", "deprecated", "unsupported", "invalid"))
        return ERR_MODEL_UNAVAILABLE, redact_text(hint or combined, 320)

    if any(k in low for k in ("unknown flag", "unrecognized option", "invalid jsonrpc", "method not found", "protocol")):
        return ERR_PROTOCOL_ERROR, redact_text(combined, 320)

    if not combined:
        return ERR_UNKNOWN, f"进程退出码 {rc}"
    return ERR_UNKNOWN, redact_text(combined, 360)


def _extract_first_matching_line(text: str, keywords: tuple[str, ...]) -> str:
    for line in text.splitlines():
        s = line.strip()
        if s and any(k in s.lower() for k in keywords):
            return s
    return text.strip().splitlines()[0] if text.strip() else ""
