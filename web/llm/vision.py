"""Picking a vision-capable model when the active one cannot receive tool images."""
from __future__ import annotations

import logging
import re
import secrets
import struct
import threading
import time
import zlib

logger = logging.getLogger(__name__)
# Cheapest first: a short screenshot description does not need a flagship model.
_COST_ORDER = ("haiku", "mini", "flash", "nano", "sonnet")


def is_vision_model(model_id: str) -> bool:
    from llm import registry

    return registry.model_supports_vision(model_id)


def active_receives_tool_images() -> bool:
    """False when the active model's provider drops tool-result images (e.g. OpenAI-compatible)."""
    from llm import registry

    model = registry.get_active_model()
    if not model or model not in registry.MODEL_REGISTRY:
        return True
    return bool(registry.get_provider(model).receives_tool_images)


def _rank(model_id: str) -> tuple[int, int]:
    lower = model_id.lower()
    tier = next((i for i, k in enumerate(_COST_ORDER) if k in lower), len(_COST_ORDER))
    return (tier, 1 if "opus" in lower else 0)


def pick_vision_model() -> str | None:
    """Cheapest vision-capable model in the active profile, or None.

    A model the profile says nothing about is tested with a tiny picture, but only when no known vision model exists.
    """
    from llm import registry

    candidates = [m for m in registry.available_models() if is_vision_model(m)]
    if candidates:
        return sorted(candidates, key=_rank)[0]
    return _probe_for_vision_model()


# Probe results: True (sees), False (definitely does not), None (could not tell, so try again next time).
_PROBE_COLOURS = {"red": (255, 0, 0), "green": (0, 160, 0), "blue": (0, 0, 255), "yellow": (255, 220, 0)}
_PROBE_PROMPT = "What colour is this image? Answer with one word."
_MAX_PROBES = 3
_PROBE_BUDGET_S = 30.0
# Statuses where the gateway itself refused the image; anything else (network, timeout, 401/403/404/408/429/5xx) is transient.
_DEFINITE_REJECT = {400, 413, 415, 422}
_probe_lock = threading.Lock()


def _solid_png(rgb: tuple[int, int, int], size: int = 64) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    row = b"\x00" + bytes(rgb) * size
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(row * size))
        + chunk(b"IEND", b"")
    )


def _probe_model(model_id: str) -> bool | None:
    from llm import registry

    colour = secrets.choice(sorted(_PROBE_COLOURS))
    try:
        answer = registry.get_provider(model_id).describe_image(_solid_png(_PROBE_COLOURS[colour]), _PROBE_PROMPT, model_id, 20)
    except Exception as e:
        status = getattr(e, "status_code", None)
        # Class and HTTP status only: the message can carry request details.
        logger.warning("vision: probe failed model=%s error=%s status=%s", model_id, type(e).__name__, status)
        return False if status in _DEFINITE_REJECT else None
    words = set(re.findall(r"[a-z]+", (answer or "").lower()))
    if not words:
        return None
    return colour in words and not (words & (set(_PROBE_COLOURS) - {colour}))


def _persist_probe(model_id: str, value: bool) -> None:
    from llm import registry

    registry.record_vision(model_id, value)
    profile_id = registry.get_active_profile().get("id", "")
    if not profile_id:
        return

    def mutate(cfg: dict) -> None:
        from config import llm_profiles_with_plans
        for profile in llm_profiles_with_plans(cfg):
            if profile.get("id") == profile_id:
                seen = profile.get("model_vision")
                seen = dict(seen) if isinstance(seen, dict) else {}
                seen.setdefault(model_id, value)
                profile["model_vision"] = seen

    try:
        from config import update_config

        update_config(mutate)
    except Exception as e:
        logger.warning("vision: could not save probe result model=%s error=%s", model_id, type(e).__name__)


def _probe_for_vision_model() -> str | None:
    """Test unknown models cheapest-first, stopping at the first that sees. Lazy: only called when a helper is needed."""
    from llm import registry

    with _probe_lock:
        deadline = time.monotonic() + _PROBE_BUDGET_S
        unknown = sorted((m for m in registry.available_models() if not registry.vision_known(m)), key=_rank)
        for probes, model_id in enumerate(unknown):
            if probes >= _MAX_PROBES or time.monotonic() > deadline:
                break
            verdict = _probe_model(model_id)
            if verdict is not None:
                _persist_probe(model_id, verdict)
            if verdict:
                return model_id
    return None


def describe_image(image: bytes, prompt: str) -> tuple[str, str] | None:
    """Describe a PNG with a vision-capable model. Returns (description, model_id) or None."""
    from llm import registry

    model = pick_vision_model()
    if not model:
        return None
    provider = registry.get_provider(model)
    try:
        text = provider.describe_image(image, prompt, model)
    except Exception as e:
        # Class and HTTP status only: the message can carry request details.
        logger.warning(
            "vision: describe_image failed model=%s error=%s status=%s",
            model, type(e).__name__, getattr(e, "status_code", None),
        )
        return None
    text = (text or "").strip()
    return (text, model) if text else None
