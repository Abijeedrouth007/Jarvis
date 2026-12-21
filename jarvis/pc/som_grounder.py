"""Lightweight OmniParser-style Set-of-Mark (SoM) visual grounder (0 GB PyTorch).

Draws crisp numbered bounding boxes (`#1`, `#2`, ...) over interactive UIA controls
on a screenshot using Pillow (already installed), then asks Gemini Vision to return
ONLY the matching box ID instead of guessing raw (x, y) pixel coordinates.
"""

from __future__ import annotations

import io
import json
import os
import re
from typing import Any, Callable

from jarvis.core.redactor import redact_secrets
from jarvis.pc.desktop_state import NumberedControl, capture_desktop_state
from jarvis.pc.vision_tools import capture_screen_jpeg

VisionSelector = Callable[[bytes, str, str], dict[str, Any]]


def render_som_overlay(
    image_bytes: bytes,
    controls: list[NumberedControl],
) -> bytes:
    """Annotate a screenshot with numbered bounding boxes (#1..#N) using Pillow."""
    from PIL import Image, ImageDraw

    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    draw = ImageDraw.Draw(img)
    w, h = img.size

    for ctrl in controls:
        left = max(0, min(w - 1, int(ctrl.left)))
        top = max(0, min(h - 1, int(ctrl.top)))
        right = max(left + 1, min(w - 1, int(ctrl.right)))
        bottom = max(top + 1, min(h - 1, int(ctrl.bottom)))
        draw.rectangle([left, top, right, bottom], outline=(255, 64, 64), width=2)
        tag = f"#{ctrl.box_id}"
        tag_w = max(22, len(tag) * 7 + 6)
        tag_h = 14
        tag_top = max(0, top - tag_h)
        draw.rectangle([left, tag_top, min(w - 1, left + tag_w), tag_top + tag_h], fill=(255, 64, 64))
        draw.text((left + 3, tag_top + 2), tag, fill=(255, 255, 255))

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=80)
    return out.getvalue()


def _default_gemini_som_selector(
    annotated_jpeg: bytes,
    target: str,
    legend_text: str,
) -> dict[str, Any]:
    api_key = str(os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return {"found": False, "reason": "GEMINI_API_KEY not configured for Set-of-Mark selection."}

    import base64
    import requests

    model = str(os.getenv("GEMINI_VISION_MODEL") or "gemini-2.5-flash").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    prompt = (
        f"You are selecting a UI control on a Windows screenshot annotated with red numbered boxes (#1..#N).\n"
        f"Target to click: {redact_secrets(target)}\n"
        f"Control legend:\n{legend_text}\n"
        "Respond with STRICT JSON only: {\"found\": true, \"id\": <integer>, \"confidence\": 0.0-1.0, \"label\": \"...\"} "
        "or {\"found\": false, \"reason\": \"...\"}."
    )
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": base64.b64encode(annotated_jpeg).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 120},
    }
    try:
        resp = requests.post(url, headers={"x-goog-api-key": api_key}, json=payload, timeout=10.0)
        resp.raise_for_status()
        data = resp.json()
        raw_text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
    except Exception as exc:
        return {"found": False, "reason": f"SoM vision request failed: {exc}"}

    match = re.search(r"\{.*\}", raw_text, flags=re.DOTALL)
    if not match:
        return {"found": False, "reason": "SoM vision returned non-JSON output."}
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else {"found": False, "reason": "Invalid JSON."}
    except json.JSONDecodeError:
        return {"found": False, "reason": "Malformed JSON from SoM vision."}


def locate_via_som(
    target: str,
    *,
    controls: list[NumberedControl] | None = None,
    screenshot_bytes: bytes | None = None,
    vision_selector: VisionSelector | None = None,
    max_controls: int = 35,
) -> dict[str, Any]:
    """Locate a UI target via numbered Set-of-Mark bounding boxes -> exact (x, y) center."""
    cleaned_target = str(target or "").strip()
    if not cleaned_target:
        return {"found": False, "reason": "Target cannot be empty."}

    active_controls = controls
    if active_controls is None:
        state = capture_desktop_state(max_controls=max_controls)
        if state.sensitive_redacted:
            return {"found": False, "reason": "Sensitive window active; Set-of-Mark capture blocked."}
        active_controls = state.controls

    if not active_controls:
        return {"found": False, "reason": "No numbered UIA controls available for Set-of-Mark grounding."}

    raw_img = screenshot_bytes
    if raw_img is None:
        try:
            raw_img, _mime = capture_screen_jpeg(max_dim=1280, quality=80)
        except Exception as exc:
            return {"found": False, "reason": f"Screenshot capture failed: {exc}"}

    annotated = render_som_overlay(raw_img, active_controls)
    legend = "\n".join(
        f"#{c.box_id}: {c.control_type} '{c.name}'" for c in active_controls[:max_controls]
    )

    selector = vision_selector or _default_gemini_som_selector
    result = selector(annotated, cleaned_target, legend)
    if not result.get("found"):
        return {"found": False, "reason": str(result.get("reason") or "Target box not found.")}

    try:
        chosen_id = int(result.get("id"))
    except (TypeError, ValueError):
        return {"found": False, "reason": "SoM selector returned an invalid box ID."}

    by_id = {c.box_id: c for c in active_controls}
    chosen = by_id.get(chosen_id)
    if chosen is None:
        return {"found": False, "reason": f"SoM box #{chosen_id} does not exist."}

    cx, cy = chosen.center
    return {
        "found": True,
        "x": cx,
        "y": cy,
        "box_id": chosen.box_id,
        "label": str(result.get("label") or chosen.name),
        "confidence": float(result.get("confidence", 0.9)),
        "source": "som",
    }
