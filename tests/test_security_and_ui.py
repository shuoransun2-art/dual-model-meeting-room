"""Security checks (loopback, token, redaction, XSS) and strict zero-green UI color audit."""
from __future__ import annotations

import colorsys
import re
from pathlib import Path

from starlette.testclient import TestClient

from app.adapters.base import redact_obj, redact_text
from app.main import RoomContext, create_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _is_green_or_teal_rgb(r: int, g: int, b: int) -> bool:
    """Return True if an RGB color falls in the forbidden green/teal hue band with visible saturation."""
    h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    hue_deg = h * 360.0
    # Strictly forbid green/lime/emerald/teal/cyan-green hues (75 deg .. 192 deg) when saturated
    return s >= 0.14 and 75.0 <= hue_deg <= 192.0


def test_strict_zero_green_across_all_ui_and_icon_files():
    """Verify NO green, teal, green checkmarks, or green brand hues exist anywhere in static UI or icon generator."""
    targets = [
        PROJECT_ROOT / "app/static/styles.css",
        PROJECT_ROOT / "app/static/index.html",
        PROJECT_ROOT / "app/static/app.js",
        PROJECT_ROOT / "launcher/generate_icon.py",
    ]
    hex_re = re.compile(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
    rgb_re = re.compile(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)")
    forbidden_words = re.compile(r"\b(green|lime|emerald|teal|mint|seagreen|forestgreen|springgreen|aquamarine|chartreuse)\b", re.I)

    violations = []
    for fp in targets:
        text = fp.read_text(encoding="utf-8")
        # Strip CSS/JS/Python comments for word check (comments may mention "ZERO GREEN")
        no_comments = re.sub(r"/\*[\s\S]*?\*/|//.*|#\s.*", "", text)
        for m in hex_re.finditer(text):
            h = m.group(1)
            if len(h) == 3:
                h = "".join(c * 2 for c in h)
            r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
            if _is_green_or_teal_rgb(r, g, b):
                violations.append(f"{fp.name}: hex #{h} (rgb={r},{g},{b})")
        for m in rgb_re.finditer(text):
            r, g, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if _is_green_or_teal_rgb(r, g, b):
                violations.append(f"{fp.name}: rgb({r},{g},{b})")
        for m in forbidden_words.finditer(no_comments):
            violations.append(f"{fp.name}: color keyword '{m.group(0)}'")
        if "✅" in text or "🟢" in text or "🟩" in text:
            violations.append(f"{fp.name}: green emoji found")

    assert not violations, f"Forbidden green/teal colors detected: {violations}"


def test_secret_and_reasoning_redaction():
    raw = "Authorization: Bearer abcdefghijklmnop12345 sk-1234567890abcdefghij AIzaSyA1234567890123456789012345"
    red = redact_text(raw)
    assert "abcdefghijklmnop12345" not in red
    assert "sk-1234567890" not in red
    assert "AIzaSyA123456" not in red

    obj = redact_obj({
        "api_key": "secret-val-123456",
        "internal_reasoning": "hidden chain of thought",
        "input_tokens": 120,
    })
    assert obj["api_key"] == "[REDACTED]"
    assert obj["internal_reasoning"] == "[OMITTED_REASONING]"
    assert obj["input_tokens"] == 120


def test_loopback_origin_and_session_token_enforcement(tmp_path: Path):
    ctx = RoomContext(data_dir=tmp_path, auto_refresh_catalog=False, enable_prewarm=False)
    app = create_app(ctx)
    with TestClient(app) as client:
        # Health works locally
        assert client.get("/api/health").status_code == 200

        # Mutating without token rejected
        r_no_tok = client.post("/api/meetings", json={})
        assert r_no_tok.status_code == 403

        # Cross-origin rejected even with token
        r_bad_origin = client.post(
            "/api/meetings",
            json={},
            headers={"X-Room-Token": ctx.session_token, "Origin": "https://evil.example.com"},
        )
        assert r_bad_origin.status_code == 403

        # Valid local request succeeds
        r_ok = client.post(
            "/api/meetings",
            json={"title": "安全测试"},
            headers={"X-Room-Token": ctx.session_token, "Origin": "http://127.0.0.1:8842"},
        )
        assert r_ok.status_code == 201
        mid = r_ok.json()["meeting"]["id"]

        # Attachment path traversal rejected
        r_trav = client.get(
            f"/api/meetings/{mid}/attachments/..%2F..%2Fetc%2Fpasswd/raw",
            headers={"X-Room-Token": ctx.session_token},
        )
        assert r_trav.status_code in (400, 403, 404)
