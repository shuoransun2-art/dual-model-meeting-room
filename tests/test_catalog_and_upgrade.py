"""Tests for model discovery, vendor filtering, cache isolation, and simulated upgrade/failure scenarios."""
from __future__ import annotations

from pathlib import Path

from app.adapters.base import ModelOption
from app.adapters.gemini_adapter import is_gemini_model_id, parse_agy_models_output
from app.adapters.gpt_adapter import is_gpt_model_id
from app.events import EventBus
from app.models_catalog import ModelCatalogManager


def test_vendor_filtering_strict():
    raw_agy = """
    ⠋ Fetching available models...
    gemini-4-neon-high\tGemini Neon (High)
    gemini-4-neon-low             Gemini Neon (Low)
    claude-opus-5-5-high\tClaude Opus 5.5 (High)
    claude-sonnet-5-5-medium      Claude Sonnet 5.5 (Medium)
    gpt-6.2-sol                   GPT-6.2-Sol
    """
    parsed = parse_agy_models_output(raw_agy)
    ids = [m.model_id for m in parsed]
    assert ids == ["gemini-4-neon-high", "gemini-4-neon-low"]
    assert not any("claude" in i or "gpt" in i for i in ids)

    assert is_gpt_model_id("gpt-6.2-sol", "GPT-6.2-Sol")
    assert is_gpt_model_id("gpt-6.3-astra", "GPT-6.3-Astra")
    assert not is_gpt_model_id("claude-opus-5-5-high", "Claude Opus")
    assert not is_gpt_model_id("gemini-4-neon-high", "Gemini Neon")
    assert is_gemini_model_id("gemini-pro-orchestrator-neon", "Orchestrator (Neon)")
    assert not is_gemini_model_id("claude-sonnet-5-5-low", "Claude Sonnet")


def test_simulated_new_model_deprecation_timeout_and_cache_preservation(tmp_path: Path):
    """Explicitly simulated fixture covering: new model, deprecated model, catalog timeout -> 待验证."""
    bus = EventBus()

    gpt_stage = {"mode": "v1"}
    gem_stage = {"mode": "ok"}

    def fake_gpt_discover():
        if gpt_stage["mode"] == "v1":
            return [
                ModelOption(
                    provider="gpt",
                    model_id="gpt-sim-1",
                    display_name="GPT Sim 1",
                    input_modalities=["text", "image"],
                    supported_reasoning_efforts=["low", "high"],
                    default_reasoning_effort="low",
                    is_default=True,
                ),
            ], {"sim": "v1"}
        if gpt_stage["mode"] == "v2_upgrade_and_deprecate":
            # gpt-sim-1 removed, gpt-sim-2 added
            return [
                ModelOption(
                    provider="gpt",
                    model_id="gpt-sim-2",
                    display_name="GPT Sim 2 (New)",
                    input_modalities=["text", "image"],
                    supported_reasoning_efforts=["low", "medium", "high"],
                    default_reasoning_effort="medium",
                    is_default=True,
                ),
            ], {"sim": "v2"}
        raise TimeoutError("Simulated catalog timeout")

    def fake_gem_discover():
        if gem_stage["mode"] == "ok":
            return [
                ModelOption(
                    provider="gemini",
                    model_id="gemini-sim-1",
                    display_name="Gemini Sim 1",
                    input_modalities=["text", "image"],
                    is_default=True,
                )
            ], {"sim": "ok"}
        raise RuntimeError("Simulated network failure")

    mgr = ModelCatalogManager(
        cache_dir=tmp_path / "cache",
        event_bus=bus,
        gpt_binary="/bin/echo",
        gemini_binary="/bin/echo",
        gpt_discover_fn=fake_gpt_discover,
        gemini_discover_fn=fake_gem_discover,
    )

    # 1. Initial discovery populates cache
    mgr.refresh_provider("gpt")
    mgr.refresh_provider("gemini")
    assert [m["model_id"] for m in mgr.get_provider_state("gpt")["models"]] == ["gpt-sim-1"]
    assert mgr.get_provider_state("gpt")["status"] == "ready"

    # 2. Simulate timeout on GPT -> MUST keep cached gpt-sim-1 and mark unverified ("待验证")
    gpt_stage["mode"] = "timeout"
    mgr.refresh_provider("gpt")
    st_timeout = mgr.get_provider_state("gpt")
    assert st_timeout["status"] == "unverified"
    assert "待验证" in st_timeout["status_label"]
    assert [m["model_id"] for m in st_timeout["models"]] == ["gpt-sim-1"]
    # Gemini remains unaffected!
    assert mgr.get_provider_state("gemini")["status"] == "ready"

    # 3. Simulate upgrade: new model gpt-sim-2 appears, old gpt-sim-1 removed -> deprecated=True (NO silent swap)
    gpt_stage["mode"] = "v2_upgrade_and_deprecate"
    mgr.refresh_provider("gpt")
    assert [m["model_id"] for m in mgr.get_provider_state("gpt")["models"]] == ["gpt-sim-2"]
    chk_old = mgr.check_selection_status("gpt", "gpt-sim-1")
    assert chk_old["exists"] is False
    assert chk_old["deprecated"] is True
    chk_new = mgr.check_selection_status("gpt", "gpt-sim-2")
    assert chk_new["exists"] is True
    assert chk_new["deprecated"] is False
