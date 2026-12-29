"""Configuration, binary discovery, security tokens, and isolated directory paths."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DUAL_ROOM_DATA_DIR", str(PROJECT_ROOT / "data"))).resolve()
MEETINGS_DIR = DATA_DIR / "meetings"
ATTACHMENTS_STORE_DIR = DATA_DIR / "attachments_store"
CACHE_DIR = DATA_DIR / "cache"
LOGS_DIR = DATA_DIR / "logs"
ISOLATED_TURNS_DIR = DATA_DIR / "isolated_turns"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("DUAL_ROOM_PORT", "8843"))


def ensure_data_dirs() -> None:
    for d in (DATA_DIR, MEETINGS_DIR, ATTACHMENTS_STORE_DIR, CACHE_DIR, LOGS_DIR, ISOLATED_TURNS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _find_binary(candidates: list[str], env_var: Optional[str] = None) -> Optional[str]:
    if env_var and os.environ.get(env_var):
        p = Path(os.environ[env_var]).expanduser()
        if p.exists() and os.access(p, os.X_OK):
            return str(p.resolve())
    for c in candidates:
        if "/" in c or c.startswith("~"):
            p = Path(c).expanduser()
            if p.exists() and os.access(p, os.X_OK):
                return str(p.resolve())
        else:
            found = shutil.which(c)
            if found:
                return str(Path(found).resolve())
    return None


def probe_binary_version(binary: Optional[str]) -> str:
    if not binary:
        return "MISSING"
    try:
        p = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10)
        out = (p.stdout or p.stderr or "").strip().splitlines()
        return out[0].strip() if out else f"rc={p.returncode}"
    except Exception as exc:
        return f"ERROR:{type(exc).__name__}"


@dataclass(frozen=True)
class DetectedBinaries:
    codex: Optional[str]
    agy: Optional[str]
    pdftotext: Optional[str]
    pdftoppm: Optional[str]

    def to_dict(self) -> Dict[str, Optional[str]]:
        return asdict(self)


def detect_binaries() -> DetectedBinaries:
    # Gemini CLI: prioritize ~/.gemini/bin/agy, then PATH, then configurable paths
    agy = _find_binary(
        [
            "~/.gemini/bin/agy",
            "agy",
            "~/.gemini/antigravity/bin/agy",
        ],
        env_var="DUAL_ROOM_AGY_BIN",
    )
    # Codex CLI: prioritize configurable path, PATH, then official ChatGPT.app bundle
    codex = _find_binary(
        [
            "codex",
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            "~/.local/bin/codex",
        ],
        env_var="DUAL_ROOM_CODEX_BIN",
    )
    pdftotext = _find_binary(
        ["pdftotext", "/opt/homebrew/bin/pdftotext"],
        env_var="DUAL_ROOM_PDFTOTEXT_BIN",
    )
    pdftoppm = _find_binary(
        ["pdftoppm", "/opt/homebrew/bin/pdftoppm"],
        env_var="DUAL_ROOM_PDFTOPPM_BIN",
    )
    return DetectedBinaries(codex=codex, agy=agy, pdftotext=pdftotext, pdftoppm=pdftoppm)


def compute_env_fingerprint(provider: str, binary: Optional[str], version: str) -> str:
    """Compute a privacy-safe account/environment fingerprint for cache isolation."""
    parts = [provider, binary or "none", version]
    if provider == "gpt":
        codex_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()
        parts.append(str(codex_home))
        for fname in ("auth.json", "config.toml"):
            fp = codex_home / fname
            if fp.exists():
                try:
                    st = fp.stat()
                    parts.append(f"{fname}:{st.st_size}:{int(st.st_mtime)}")
                except OSError:
                    pass
    elif provider == "gemini":
        gemini_home = Path(os.environ.get("GEMINI_HOME", str(Path.home() / ".gemini"))).expanduser()
        parts.append(str(gemini_home))
        for fname in ("oauth_creds.json", "settings.json", "google_accounts.json"):
            fp = gemini_home / fname
            if fp.exists():
                try:
                    st = fp.stat()
                    parts.append(f"{fname}:{st.st_size}:{int(st.st_mtime)}")
                except OSError:
                    pass
    raw = "|".join(parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def load_or_create_session_token(data_dir: Optional[Path] = None) -> str:
    """Create a per-process or persisted loopback CSRF/session token."""
    base = data_dir or DATA_DIR
    base.mkdir(parents=True, exist_ok=True)
    token_file = base / ".session_token"
    if token_file.exists():
        try:
            tok = token_file.read_text(encoding="utf-8").strip()
            if len(tok) >= 32:
                return tok
        except OSError:
            pass
    tok = secrets.token_urlsafe(32)
    fd = os.open(str(token_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(tok + "\n")
    return tok


def write_server_info(host: str, port: int, pid: int, data_dir: Optional[Path] = None) -> Path:
    base = data_dir or DATA_DIR
    base.mkdir(parents=True, exist_ok=True)
    info_path = base / ".server_info.json"
    payload = {"host": host, "port": port, "pid": pid, "url": f"http://{host}:{port}/"}
    info_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return info_path
