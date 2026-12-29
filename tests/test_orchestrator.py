"""Tests for orchestrator: parallel首答, peer review, live interjection, interrupt, retry, budget, and Codex -i/-- fix."""
from __future__ import annotations

import threading
import time
from pathlib import Path

from app.adapters.base import AdapterTurnResult, CancellationHandle, ERR_QUOTA_LIMIT, ModelOption, StreamEvent
from app.adapters.gpt_adapter import build_codex_exec_command
from app.attachments import AttachmentManager
from app.context_budget import build_budgeted_history
from app.events import EventBus
from app.models_catalog import ModelCatalogManager
from app.orchestrator import MeetingOrchestrator
from app.storage import MeetingStore, now_iso


def test_codex_exec_command_image_double_dash_and_explicit_model(tmp_path: Path):
    """Regression test: `-i <img_path>` MUST precede `--` before prompt, and `-m` MUST be passed explicitly."""
    img = tmp_path / "fig.png"
    img.write_bytes(b"png")
    last_msg = tmp_path / "last.txt"

    cmd = build_codex_exec_command(
        binary="/usr/local/bin/codex",
        model_id="gpt-6.3-astra",
        last_msg_path=last_msg,
        images=[img],
        reasoning_effort="high",
        prompt_arg="-",
    )
    assert "-m" in cmd and cmd[cmd.index("-m") + 1] == "gpt-6.3-astra"
    assert "-i" in cmd and cmd[cmd.index("-i") + 1] == str(img.resolve())
    assert "--" in cmd
    assert cmd.index("-i") < cmd.index("--") < len(cmd) - 1
    assert cmd[-1] == "-"

    # Resume branch also passes explicit -m and `--`
    cmd_resume = build_codex_exec_command(
        binary="/usr/local/bin/codex",
        model_id="gpt-6.2-sol",
        last_msg_path=last_msg,
        images=[img],
        thread_id="tid_123",
        prompt_arg="-",
    )
    assert "resume" in cmd_resume
    assert "-m" in cmd_resume and cmd_resume[cmd_resume.index("-m") + 1] == "gpt-6.2-sol"
    assert cmd_resume.index("-i") < cmd_resume.index("--")


def _make_orchestrator(tmp_path: Path, gpt_fn, gem_fn):
    bus = EventBus()
    store = MeetingStore(tmp_path)
    cat = ModelCatalogManager(
        cache_dir=tmp_path / "cache",
        event_bus=bus,
        gpt_binary="/bin/echo",
        gemini_binary="/bin/echo",
        gpt_discover_fn=lambda: ([ModelOption("gpt", "gpt-test", "GPT Test", ["text", "image"], ["low"], "low", True)], {}),
        gemini_discover_fn=lambda: ([ModelOption("gemini", "gemini-test", "Gemini Test", ["text", "image"], [], None, True)], {}),
    )
    cat.refresh_provider("gpt")
    cat.refresh_provider("gemini")
    atts = AttachmentManager(tmp_path / "store", bus)
    orch = MeetingOrchestrator(
        store=store,
        event_bus=bus,
        catalog=cat,
        attachments=atts,
        isolated_turns_dir=tmp_path / "iso",
        gpt_runner=gpt_fn,
        gemini_runner=gem_fn,
    )
    mtg = store.create_meeting(
        selected_models={
            "gpt": cat.default_selection("gpt"),
            "gemini": cat.default_selection("gemini"),
        },
        mode="discuss",
    )
    return store, orch, mtg["id"]


def _wait_idle(orch: MeetingOrchestrator, mid: str, timeout: float = 10.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if not orch.get_active_status(mid)["busy"]:
            return
        time.sleep(0.03)
    raise AssertionError("Orchestrator did not become idle in time")


def test_parallel_discuss_peer_review_and_verbatim_exchange(tmp_path: Path):
    calls = []
    lock = threading.Lock()

    def make_runner(provider):
        def _run(prompt, model_id, isolated_dir, system_instructions, images, cancel_handle, on_event, **kw):
            t_start = time.monotonic()
            with lock:
                calls.append({"provider": provider, "t": t_start, "prompt": prompt})
            is_review = "互评要求" in prompt
            body = f"{provider.upper()}_{'REVIEW' if is_review else 'INDEP'}_观点_{len(calls)}"
            if on_event:
                on_event(StreamEvent(kind="text_delta", text=body))
            return AdapterTurnResult(
                provider=provider,
                channel=f"{provider}_sim",
                degraded_from=None,
                requested_model_id=model_id,
                returned_model_id=model_id,
                reasoning_effort=kw.get("reasoning_effort"),
                session_id=f"sess_{provider}",
                request_id=f"req_{len(calls)}",
                status="completed",
                text=body,
                error_code=None,
                error_message="",
                started_at=now_iso(),
                ended_at=now_iso(),
                first_chunk_ms=5,
                elapsed_ms=10,
            )
        return _run

    store, orch, mid = _make_orchestrator(tmp_path, make_runner("gpt"), make_runner("gemini"))
    orch.submit_user_message(mid, "请比较方案 A 和方案 B")
    _wait_idle(orch, mid)

    mtg = store.get_meeting(mid)
    msgs = mtg["messages"]
    # 1 user + 2 independent + 2 peer_review = 5 (stops cleanly, no loop!)
    assert len(msgs) == 5
    indep = [m for m in msgs if m["role_tag"] == "independent"]
    reviews = [m for m in msgs if m["role_tag"] == "peer_review"]
    assert len(indep) == 2 and len(reviews) == 2

    # Check parallel submission skew <= 300 ms
    first_two = sorted(calls[:2], key=lambda c: c["t"])
    assert (first_two[1]["t"] - first_two[0]["t"]) * 1000 < 300

    # Verify peer-review prompts actually contain the OTHER side's verbatim independent reply!
    gpt_indep_text = next(m["content"] for m in indep if m["sender"] == "gpt")
    gem_indep_text = next(m["content"] for m in indep if m["sender"] == "gemini")
    gpt_rev_call = next(c for c in calls[2:] if c["provider"] == "gpt")
    gem_rev_call = next(c for c in calls[2:] if c["provider"] == "gemini")
    assert gem_indep_text in gpt_rev_call["prompt"]
    assert gpt_indep_text in gem_rev_call["prompt"]


def test_soft_interjection_pauses_old_peer_review_and_interrupt_preserves_partial(tmp_path: Path):
    gate = threading.Event()
    started_both = threading.Barrier(2, timeout=5)

    def slow_runner(provider):
        def _run(prompt, model_id, isolated_dir, system_instructions, images, cancel_handle: CancellationHandle, on_event, **kw):
            if "第一轮问题" in prompt and "新条件" not in prompt:
                if on_event:
                    on_event(StreamEvent(kind="text_delta", text=f"{provider}_旧半句"))
                try:
                    started_both.wait()
                except Exception:
                    pass
                # Wait for gate or cancel
                for _ in range(40):
                    if cancel_handle.cancelled:
                        return AdapterTurnResult(
                            provider=provider, channel="sim", degraded_from=None,
                            requested_model_id=model_id, returned_model_id=model_id, reasoning_effort=None,
                            session_id="s", request_id="r", status="stopped", text=f"{provider}_旧半句",
                            error_code="CANCELLED", error_message="已停止", started_at=now_iso(), ended_at=now_iso(),
                            first_chunk_ms=5, elapsed_ms=30,
                        )
                    if gate.is_set():
                        break
                    time.sleep(0.02)
            body = f"{provider}_收到_{'新条件' if '新条件' in prompt else '旧条件'}"
            if on_event:
                on_event(StreamEvent(kind="text_delta", text=body))
            return AdapterTurnResult(
                provider=provider, channel="sim", degraded_from=None,
                requested_model_id=model_id, returned_model_id=model_id, reasoning_effort=None,
                session_id="s", request_id="r", status="completed", text=body,
                error_code=None, error_message="", started_at=now_iso(), ended_at=now_iso(),
                first_chunk_ms=5, elapsed_ms=20,
            )
        return _run

    store, orch, mid = _make_orchestrator(tmp_path, slow_runner("gpt"), slow_runner("gemini"))
    r1 = orch.submit_user_message(mid, "第一轮问题：预算 100")
    time.sleep(0.15)  # Both are now mid-flight in round 1

    # Soft interjection while round 1 is still running!
    r2 = orch.submit_user_message(mid, "插话：把条件改为新条件 200", interjection_strategy="soft_interject")
    assert r2["interjection"] is True
    gate.set()
    _wait_idle(orch, mid)

    mtg = store.get_meeting(mid)
    r1_msgs = [m for m in mtg["messages"] if m["round_id"] == r1["round_id"]]
    # Round 1 MUST NOT have auto-triggered peer_review because interjection paused it!
    assert not any(m["role_tag"] == "peer_review" for m in r1_msgs)
    # In-flight round 1 answers tagged as unseen_interjection_ids!
    assert all(r2["user_message"]["id"] in m.get("unseen_interjection_ids", []) for m in r1_msgs if m["sender"] in ("gpt", "gemini"))
    # Round 2 received the new condition and completed cleanly!
    r2_msgs = [m for m in mtg["messages"] if m["round_id"] == r2["round_id"] and m["sender"] in ("gpt", "gemini")]
    assert any("新条件" in m["content"] for m in r2_msgs)


def test_single_side_quota_failure_and_retry_reuses_other_side(tmp_path: Path):
    gpt_should_fail = {"flag": True}
    gem_calls = {"count": 0}

    def gpt_run(prompt, model_id, **kw):
        if gpt_should_fail["flag"]:
            return AdapterTurnResult(
                provider="gpt", channel="codex_app_server", degraded_from=None,
                requested_model_id=model_id, returned_model_id=None, reasoning_effort=None,
                session_id=None, request_id=None, status="failed", text="",
                error_code=ERR_QUOTA_LIMIT, error_message="Simulated quota limit",
                started_at=now_iso(), ended_at=now_iso(), first_chunk_ms=None, elapsed_ms=10,
            )
        return AdapterTurnResult(
            provider="gpt", channel="codex_app_server", degraded_from=None,
            requested_model_id=model_id, returned_model_id=model_id, reasoning_effort=None,
            session_id="s_gpt", request_id="r_gpt", status="completed", text="GPT重试成功",
            error_code=None, error_message="", started_at=now_iso(), ended_at=now_iso(),
            first_chunk_ms=5, elapsed_ms=10,
        )

    def gem_run(prompt, model_id, **kw):
        gem_calls["count"] += 1
        return AdapterTurnResult(
            provider="gemini", channel="agy_stream_json", degraded_from=None,
            requested_model_id=model_id, returned_model_id=model_id, reasoning_effort=None,
            session_id="s_gem", request_id="r_gem", status="completed", text="Gemini首答成功",
            error_code=None, error_message="", started_at=now_iso(), ended_at=now_iso(),
            first_chunk_ms=5, elapsed_ms=10,
        )

    store, orch, mid = _make_orchestrator(tmp_path, gpt_run, gem_run)
    orch.submit_user_message(mid, "测试单方限额")
    _wait_idle(orch, mid)

    mtg = store.get_meeting(mid)
    # Gemini succeeded, GPT failed -> NO automatic peer review!
    assert gem_calls["count"] == 1
    assert not any(m["role_tag"] == "peer_review" for m in mtg["messages"])
    failed_gpt = next(m for m in mtg["messages"] if m["sender"] == "gpt" and m["status"] == "failed")
    assert failed_gpt["call_details"]["error_code"] == ERR_QUOTA_LIMIT

    # Retry ONLY GPT -> Gemini's independent answer is reused, then peer review runs once
    gpt_should_fail["flag"] = False
    orch.retry_message(mid, failed_gpt["id"])
    _wait_idle(orch, mid)

    mtg2 = store.get_meeting(mid)
    assert any(m["sender"] == "gpt" and m["content"] == "GPT重试成功" for m in mtg2["messages"])
    assert any(m["role_tag"] == "peer_review" for m in mtg2["messages"])


def test_context_budget_keeps_recent_interjection_and_quoted_original():
    msgs = []
    for i in range(1, 12):
        msgs.append({
            "id": f"m_{i}",
            "round_index": i,
            "sender": "user" if i % 3 == 1 else ("gpt" if i % 3 == 2 else "gemini"),
            "role_tag": "interjection" if i == 10 else "user",
            "content": (f"关键被引用原话_QUOTED_999" if i == 1 else f"第{i}轮较长历史内容_" + ("长文" * 120)),
            "status": "completed",
            "quoted_message_ids": [],
        })
    msgs.append({
        "id": "m_cur",
        "round_index": 12,
        "sender": "user",
        "role_tag": "user",
        "content": "请问 m_1 和最近插话的关系",
        "status": "completed",
        "quoted_message_ids": ["m_1"],
    })
    hist, meta = build_budgeted_history(msgs, current_trigger_id="m_cur", must_keep_ids={"m_1"}, budget_chars=1200)
    assert meta["truncated"] is True
    assert "关键被引用原话_QUOTED_999" in hist  # Quoted original NEVER dropped!
    assert "m_10" in hist  # Recent interjection NEVER dropped!
    assert meta["omitted_ranges"]


def test_pause_lets_inflight_finish_holds_next_round_and_resume_continues(tmp_path: Path):
    """Pause MUST let in-flight replies finish, hold next auto-review, and Resume MUST one-click continue."""
    release_indep = threading.Event()
    entered_both = threading.Barrier(2, timeout=5)
    call_log = []

    def make_runner(provider):
        def _run(prompt, model_id, isolated_dir, system_instructions, images, cancel_handle, on_event, **kw):
            is_review = "互评要求" in prompt
            call_log.append((provider, "review" if is_review else "indep"))
            if not is_review:
                try:
                    entered_both.wait()
                except Exception:
                    pass
                release_indep.wait(timeout=5)
            assert not cancel_handle.cancelled, "Soft pause must NOT cancel in-flight generation!"
            body = f"{provider.upper()}_{'互评接续' if is_review else '首答完整写完'}"
            if on_event:
                on_event(StreamEvent(kind="text_delta", text=body))
            return AdapterTurnResult(
                provider=provider, channel="sim", degraded_from=None,
                requested_model_id=model_id, returned_model_id=model_id, reasoning_effort=None,
                session_id=f"s_{provider}", request_id=f"r_{len(call_log)}", status="completed", text=body,
                error_code=None, error_message="", started_at=now_iso(), ended_at=now_iso(),
                first_chunk_ms=5, elapsed_ms=15,
            )
        return _run

    store, orch, mid = _make_orchestrator(tmp_path, make_runner("gpt"), make_runner("gemini"))
    orch.submit_user_message(mid, "请讨论这个方案，我想慢慢看")
    time.sleep(0.12)

    # Press Pause while both independent answers are in-flight
    p_res = orch.pause_discussion(mid)
    assert p_res["discussion_paused"] is True

    # Allow both in-flight answers to complete naturally
    release_indep.set()
    _wait_idle(orch, mid)

    mtg = store.get_meeting(mid)
    indep = [m for m in mtg["messages"] if m["role_tag"] == "independent"]
    reviews = [m for m in mtg["messages"] if m["role_tag"] == "peer_review"]
    # Both in-flight independent answers MUST complete fully!
    assert len(indep) == 2 and all(m["status"] == "completed" for m in indep)
    # Next round (peer review) MUST NOT have started yet!
    assert len(reviews) == 0
    assert mtg["discussion_paused"] is True
    assert mtg["paused_continuation"]["kind"] == "peer_review"

    # Now user finishes reading and clicks "恢复讨论" -> one-click resumes held peer review!
    r_res = orch.resume_discussion(mid)
    assert r_res["discussion_paused"] is False
    assert r_res["resumed_action"] == "resumed_held_peer_review"
    _wait_idle(orch, mid)

    mtg2 = store.get_meeting(mid)
    reviews2 = [m for m in mtg2["messages"] if m["role_tag"] == "peer_review" and m["status"] == "completed"]
    assert len(reviews2) == 2
    assert mtg2["discussion_paused"] is False
    assert mtg2["paused_continuation"] is None

    # Pressing Pause when idle after completed round, then clicking Resume -> one-click continues another round!
    orch.pause_discussion(mid)
    r_res2 = orch.resume_discussion(mid)
    assert r_res2["resumed_action"] == "continued_next_round"
    _wait_idle(orch, mid)
    mtg3 = store.get_meeting(mid)
    reviews3 = [m for m in mtg3["messages"] if m["role_tag"] == "peer_review" and m["status"] == "completed"]
    assert len(reviews3) == 4
