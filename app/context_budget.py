"""Transparent context budget management: preserves recent interjections & quoted originals."""
from __future__ import annotations

from typing import Any, Dict, List, Set, Tuple

DEFAULT_HISTORY_BUDGET_CHARS = 18_000


def build_budgeted_history(
    messages: List[Dict[str, Any]],
    current_trigger_id: str,
    must_keep_ids: Optional[Set[str]] = None,
    budget_chars: int = DEFAULT_HISTORY_BUDGET_CHARS,
) -> Tuple[str, Dict[str, Any]]:
    """Format prior conversation history within character budget while keeping full originals on disk.

    Guarantees:
    - Never drops the current user trigger, the last 2 interjections/user turns, or explicitly quoted messages.
    - Clearly discloses any summarized or omitted earlier rounds in both prompt text and UI metadata.
    """
    keep_ids: Set[str] = set(must_keep_ids or set())
    keep_ids.add(current_trigger_id)

    # Filter prior messages (before current trigger, excluding system/empty/failed-without-text)
    prior: List[Dict[str, Any]] = []
    for msg in messages:
        if msg["id"] == current_trigger_id:
            break
        if msg.get("sender") == "system":
            continue
        content = (msg.get("content") or "").strip()
        if not content:
            continue
        # Do NOT pass stopped/partial incomplete fragments as authoritative conclusions
        if msg.get("status") == "stopped" and msg.get("partial_preserved"):
            prior.append({**msg, "_note": "（已停止的半句片段，非完整结论）"})
        elif msg.get("status") in ("completed", "user"):
            prior.append(msg)
        elif msg.get("sender") == "user":
            prior.append(msg)

    # Always preserve the latest 2 user messages / interjections and any messages they quote
    user_msgs = [m for m in prior if m.get("sender") == "user"]
    for um in user_msgs[-2:]:
        keep_ids.add(um["id"])
        for qid in um.get("quoted_message_ids") or []:
            keep_ids.add(qid)

    # Also keep any quoted message referenced by the current trigger
    cur_msg = next((m for m in messages if m["id"] == current_trigger_id), None)
    if cur_msg:
        for qid in cur_msg.get("quoted_message_ids") or []:
            keep_ids.add(qid)

    def _fmt(m: Dict[str, Any]) -> str:
        who_map = {"user": "用户", "gpt": "GPT", "gemini": "Gemini"}
        who = who_map.get(m.get("sender", ""), m.get("sender", ""))
        tag_map = {
            "user": "提问",
            "interjection": "中途插话",
            "independent": "独立回答",
            "peer_review": "互评",
            "direct_reply": "点名回应",
        }
        tag = tag_map.get(m.get("role_tag", ""), m.get("role_tag", ""))
        note = m.get("_note") or ""
        return f"[{m['id']} | 第{m.get('round_index', 0)}轮 | {who}·{tag}{note}]\n{(m.get('content') or '').strip()}"

    if not prior:
        return "", {
            "total_prior_messages": 0,
            "included_verbatim_count": 0,
            "summarized_count": 0,
            "omitted_ranges": [],
            "prompt_history_chars": 0,
            "budget_chars": budget_chars,
            "truncated": False,
        }

    # Walk newest-to-oldest, greedily including verbatim messages within budget; force-include keep_ids
    selected_indices: Set[int] = set()
    used_chars = 0

    # Pass 1: mandatory messages (keep_ids)
    for idx, m in enumerate(prior):
        if m["id"] in keep_ids:
            selected_indices.add(idx)
            used_chars += len(_fmt(m)) + 2

    # Pass 2: fill remaining budget from most recent backward
    for idx in range(len(prior) - 1, -1, -1):
        if idx in selected_indices:
            continue
        formatted = _fmt(prior[idx])
        if used_chars + len(formatted) + 2 <= budget_chars:
            selected_indices.add(idx)
            used_chars += len(formatted) + 2

    omitted_indices = [i for i in range(len(prior)) if i not in selected_indices]
    summary_lines: List[str] = []
    omitted_ranges: List[str] = []

    if omitted_indices:
        # Group omitted messages into compact round-level summaries
        rounds_omitted = sorted({prior[i].get("round_index", 0) for i in omitted_indices})
        if rounds_omitted:
            omitted_ranges.append(f"第 {rounds_omitted[0]}–{rounds_omitted[-1]} 轮共 {len(omitted_indices)} 条较早发言已压缩摘要")
        for i in omitted_indices[:12]:
            m = prior[i]
            snippet = (m.get("content") or "").strip().replace("\n", " ")[:90]
            summary_lines.append(f"- [{m['id']}|第{m.get('round_index', 0)}轮|{m.get('sender')}] {snippet}...")
        if len(omitted_indices) > 12:
            summary_lines.append(f"- ...（另有 {len(omitted_indices) - 12} 条更早发言已省略，原文完整保存在本机记录中）")

    blocks: List[str] = []
    if summary_lines:
        blocks.append("【较早历史摘要（因上下文预算压缩，最近插话与被引用原话均完整保留）】\n" + "\n".join(summary_lines))
    for idx in sorted(selected_indices):
        blocks.append(_fmt(prior[idx]))

    history_text = "\n\n".join(blocks)
    manifest = {
        "total_prior_messages": len(prior),
        "included_verbatim_count": len(selected_indices),
        "summarized_count": len(omitted_indices),
        "omitted_ranges": omitted_ranges,
        "prompt_history_chars": len(history_text),
        "budget_chars": budget_chars,
        "truncated": bool(omitted_indices),
    }
    return history_text, manifest


# Needed for type annotations
from typing import Optional
