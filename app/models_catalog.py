"""Per-provider model discovery, environment-isolated cache, and upgrade/deprecation resilience."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.adapters.base import (
    ERR_BINARY_NOT_FOUND,
    ERROR_LABELS_ZH,
    ModelOption,
    classify_error,
)
from app.config import compute_env_fingerprint, probe_binary_version
from app.events import EventBus
from app.storage import atomic_write_json, now_iso


class ModelCatalogManager:
    """Manages independent GPT and Gemini model catalogs with version+account isolated caching.

    Rules:
    - Startup reads cache immediately (zero blocking) and refreshes in background.
    - Discovery failure preserves previous cached models and marks `unverified` (待验证).
    - Removed/deprecated models never silently switch; callers see `deprecated=True` and prompt user.
    - New compatible models appear automatically on refresh without frontend edits.
    """

    def __init__(
        self,
        cache_dir: Path,
        event_bus: EventBus,
        gpt_binary: Optional[str],
        gemini_binary: Optional[str],
        gpt_discover_fn: Callable[[], Tuple[List[ModelOption], Dict[str, Any]]],
        gemini_discover_fn: Callable[[], Tuple[List[ModelOption], Dict[str, Any]]],
    ):
        self.cache_dir = cache_dir.resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.event_bus = event_bus
        self._lock = threading.RLock()
        self._binaries = {"gpt": gpt_binary, "gemini": gemini_binary}
        self._discover_fns = {"gpt": gpt_discover_fn, "gemini": gemini_discover_fn}
        self._versions = {
            "gpt": probe_binary_version(gpt_binary),
            "gemini": probe_binary_version(gemini_binary),
        }
        self._fingerprints = {
            p: compute_env_fingerprint(p, self._binaries[p], self._versions[p])
            for p in ("gpt", "gemini")
        }
        self._state: Dict[str, Dict[str, Any]] = {}
        self._refreshing: Dict[str, bool] = {"gpt": False, "gemini": False}

        for p in ("gpt", "gemini"):
            self._state[p] = self._load_cached_provider(p)

    def _cache_file(self, provider: str) -> Path:
        fp = self._fingerprints[provider]
        return self.cache_dir / f"catalog_{provider}_{fp}.json"

    def _load_cached_provider(self, provider: str) -> Dict[str, Any]:
        binary = self._binaries[provider]
        version = self._versions[provider]
        fp = self._fingerprints[provider]
        cfile = self._cache_file(provider)
        base: Dict[str, Any] = {
            "provider": provider,
            "binary": binary,
            "binary_version": version,
            "env_fingerprint": fp,
            "status": "missing_binary" if not binary else "unverified",
            "status_label": "未找到客户端" if not binary else "待验证",
            "error_code": ERR_BINARY_NOT_FOUND if not binary else None,
            "error_message": f"未找到 {provider.upper()} 官方 CLI" if not binary else "",
            "models": [],
            "last_refreshed_at": None,
            "last_verified_at": None,
            "meta": {},
            "refreshing": False,
        }
        if cfile.exists():
            try:
                saved = json.loads(cfile.read_text(encoding="utf-8"))
                if saved.get("env_fingerprint") == fp and isinstance(saved.get("models"), list):
                    base["models"] = saved["models"]
                    base["last_verified_at"] = saved.get("last_verified_at")
                    base["last_refreshed_at"] = saved.get("last_refreshed_at")
                    base["meta"] = saved.get("meta") or {}
                    if binary and base["models"]:
                        base["status"] = "cached"
                        base["status_label"] = "已加载缓存"
            except Exception:
                pass
        return base

    def get_catalog(self) -> Dict[str, Any]:
        with self._lock:
            return {
                p: {**self._state[p], "refreshing": self._refreshing[p]}
                for p in ("gpt", "gemini")
            }

    def get_provider_state(self, provider: str) -> Dict[str, Any]:
        with self._lock:
            return {**self._state[provider], "refreshing": self._refreshing[provider]}

    def default_selection(self, provider: str) -> Dict[str, Optional[str]]:
        with self._lock:
            models = self._state[provider].get("models") or []
            if not models:
                return {"model_id": None, "display_name": None, "reasoning_effort": None}
            chosen = next((m for m in models if m.get("is_default")), models[0])
            return {
                "model_id": chosen.get("model_id"),
                "display_name": chosen.get("display_name"),
                "reasoning_effort": chosen.get("default_reasoning_effort"),
            }

    def check_selection_status(self, provider: str, model_id: Optional[str]) -> Dict[str, Any]:
        """Verify whether a meeting's selected model is still in the active catalog."""
        with self._lock:
            st = self._state[provider]
            models = st.get("models") or []
            if not model_id:
                return {"exists": False, "deprecated": False, "provider_status": st["status"], "model": None}
            found = next((m for m in models if m.get("model_id") == model_id), None)
            if found:
                return {"exists": True, "deprecated": False, "provider_status": st["status"], "model": found}
            # Only mark deprecated if catalog was actually verified with a non-empty list
            is_deprecated = bool(st.get("last_verified_at") and models)
            return {
                "exists": False,
                "deprecated": is_deprecated,
                "provider_status": st["status"],
                "model": None,
            }

    def refresh_async(self, providers: Optional[List[str]] = None) -> None:
        targets = providers or ["gpt", "gemini"]
        for p in targets:
            if p not in ("gpt", "gemini"):
                continue
            threading.Thread(
                target=self.refresh_provider,
                args=(p,),
                daemon=True,
                name=f"catalog-refresh-{p}",
            ).start()

    def refresh_provider(self, provider: str) -> Dict[str, Any]:
        with self._lock:
            if self._refreshing[provider]:
                return self.get_provider_state(provider)
            self._refreshing[provider] = True

        self.event_bus.publish("global", "catalog_updated", {"catalog": self.get_catalog()})
        try:
            if not self._binaries[provider]:
                with self._lock:
                    self._state[provider].update({
                        "status": "missing_binary",
                        "status_label": "未找到客户端",
                        "error_code": ERR_BINARY_NOT_FOUND,
                        "error_message": f"未找到 {provider.upper()} 官方 CLI 程序",
                        "last_refreshed_at": now_iso(),
                    })
                return self.get_provider_state(provider)

            models, meta = self._discover_fns[provider]()
            model_dicts = [m.to_dict() if isinstance(m, ModelOption) else dict(m) for m in models]
            ts = now_iso()

            with self._lock:
                if model_dicts:
                    self._state[provider].update({
                        "status": "ready",
                        "status_label": "可用",
                        "error_code": None,
                        "error_message": "",
                        "models": model_dicts,
                        "last_refreshed_at": ts,
                        "last_verified_at": ts,
                        "meta": meta or {},
                    })
                    atomic_write_json(self._cache_file(provider), {
                        "provider": provider,
                        "binary": self._binaries[provider],
                        "binary_version": self._versions[provider],
                        "env_fingerprint": self._fingerprints[provider],
                        "models": model_dicts,
                        "last_refreshed_at": ts,
                        "last_verified_at": ts,
                        "meta": meta or {},
                    })
                else:
                    # NEVER overwrite non-empty cache with empty discovery!
                    prev_models = self._state[provider].get("models") or []
                    self._state[provider].update({
                        "status": "unverified",
                        "status_label": "待验证（未发现可用型号）",
                        "error_code": "EMPTY_CATALOG",
                        "error_message": "模型发现返回为空，已保留上次缓存列表。",
                        "models": prev_models,
                        "last_refreshed_at": ts,
                    })
        except Exception as exc:
            err_code, err_msg = classify_error(1, str(exc))
            with self._lock:
                # CRITICAL: preserve previous cached models on failure and mark "待验证"
                prev_models = self._state[provider].get("models") or []
                label_prefix = ERROR_LABELS_ZH.get(err_code, "发现失败")
                self._state[provider].update({
                    "status": "unverified",
                    "status_label": f"待验证 · {label_prefix}" if prev_models else label_prefix,
                    "error_code": err_code,
                    "error_message": err_msg,
                    "models": prev_models,
                    "last_refreshed_at": now_iso(),
                })
        finally:
            with self._lock:
                self._refreshing[provider] = False
            self.event_bus.publish("global", "catalog_updated", {"catalog": self.get_catalog()})

        return self.get_provider_state(provider)
