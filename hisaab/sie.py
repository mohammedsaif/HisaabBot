"""Superlinked Inference Engine (SIE): three small open models, one call each.

- LightOnOCR      screenshot -> text
- GLiNER2.5-Decide text -> payment_success / payment_failed / not_payment (+ probabilities)
- GLiNER2         text -> amount, utr, paid_by, paid_to, payer_upi, payee_upi, paid_at
"""

from __future__ import annotations

import io
import logging
import os
import re
import time
from typing import Any

from PIL import Image

log = logging.getLogger(__name__)

# SIE Serverless answers "GLiNER2 found nothing" with an HTTP 500 carrying this text.
EMPTY_RESULT_MARKER = "Inference completed without a valid conserved billing settlement"
EMPTY_REPLY: dict[str, Any] = {"data": {}, "entities": []}

DECIDE_MAX_WORDS = 120
EXTRACT_MAX_WORDS = 180


class ReadError(Exception):
    """A screenshot could not be read. The pipeline turns this into a question, never a crash."""


def to_plain(obj: Any) -> Any:
    """Pydantic replies -> plain dicts/lists, recursively."""
    if hasattr(obj, "model_dump"):
        return to_plain(obj.model_dump())
    if isinstance(obj, dict):
        return {k: to_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_plain(v) for v in obj]
    return obj


def prepare_image(image: bytes, max_edge: int = 2048) -> bytes:
    """Resize so the longest edge is <= max_edge and re-encode as PNG."""
    try:
        img = Image.open(io.BytesIO(image))
        img.load()
    except Exception as exc:  # noqa: BLE001 - any decode failure is a bad image
        raise ReadError(f"not an image I can open ({exc})") from exc
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    if max(img.size) > max_edge:
        img.thumbnail((max_edge, max_edge))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def strip_markdown(text: str) -> str:
    """OCR returns markdown/HTML. Keep the words, one line per line."""
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)  # images
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)  # headings
    text = re.sub(r"^\s*[-*+>]\s+", "", text, flags=re.M)  # bullets / quotes
    text = re.sub(r"^\s*\|?[-:\s|]+\|?\s*$", "", text, flags=re.M)  # table rules
    text = text.replace("|", " ")
    text = re.sub(r"(\*\*|__|\*|`)", "", text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _clip_words(text: str, n: int) -> str:
    words = text.split()
    return text if len(words) <= n else " ".join(words[:n])


class SIEReader:
    """Calls SIE. Counts calls so the CLI can report cost."""

    def __init__(self, rules: dict, client: Any | None = None):
        self.rules = rules
        self.models = rules["models"]
        self.calls = 0
        self.trace: list[dict[str, Any]] = []  # one entry per SIE call, for `--trace` / the demo video
        if client is None:
            from sie_sdk import SIEClient

            client = SIEClient(
                api_key=os.environ.get("SIE_API_KEY") or None,
                base_url=os.environ.get("SIE_BASE_URL") or None,
                timeout_s=300,
            )
        self.client = client

    def _extract(self, model: str, item: dict, **kwargs: Any) -> dict:
        from sie_sdk.client.errors import SIEError

        self.calls += 1
        entry: dict[str, Any] = {"model": model, "item": item.get("id"), "ms": 0, "result": ""}
        self.trace.append(entry)
        started = time.perf_counter()
        try:
            reply = self.client.extract(model, item, provision_timeout_s=300, **kwargs)
        except SIEError as exc:
            entry["ms"] = round((time.perf_counter() - started) * 1000)
            if EMPTY_RESULT_MARKER in str(exc):
                entry["result"] = "nothing found (empty result)"
                return dict(EMPTY_REPLY)
            entry["result"] = f"error: {exc}"
            raise ReadError(f"{model} failed: {exc}") from exc
        except Exception as exc:  # network etc. - never crash the webhook
            entry["ms"] = round((time.perf_counter() - started) * 1000)
            if EMPTY_RESULT_MARKER in str(exc):
                entry["result"] = "nothing found (empty result)"
                return dict(EMPTY_REPLY)
            entry["result"] = f"error: {exc}"
            raise ReadError(f"{model} failed: {exc}") from exc
        entry["ms"] = round((time.perf_counter() - started) * 1000)
        reply = to_plain(reply)
        if isinstance(reply, list):
            reply = reply[0] if reply else dict(EMPTY_REPLY)
        return reply or dict(EMPTY_REPLY)

    def ocr(self, image: bytes, item_id: str) -> str:
        from sie_sdk.types import Item

        png = prepare_image(image, self.rules["thresholds"]["max_image_edge_px"])
        reply = self._extract(self.models["ocr"], Item(id=f"ocr/{item_id}", images=[png]))
        entities = reply.get("entities") or []
        markdown = [e["text"] for e in entities if e.get("label") == "markdown" and e.get("text")]
        raw = markdown[0] if markdown else "\n".join(e["text"] for e in entities if e.get("text"))
        text = strip_markdown(raw)
        self._note(f"{len(text)} chars: " + " | ".join(text.splitlines()[:3]))
        return text

    def _note(self, result: str) -> None:
        if self.trace and not self.trace[-1]["result"]:
            self.trace[-1]["result"] = result

    def screenshot_type(self, text: str, item_id: str) -> tuple[str, dict[str, float]]:
        from sie_sdk.types import Item

        labels = dict(self.rules["screenshot_types"])
        schema = {
            "screenshot_type": {
                "type": "choice",
                "instructions": self.rules["question"],
                "criteria": labels,
            }
        }
        reply = self._extract(
            self.models["decide"],
            Item(id=f"type/{item_id}", text=_clip_words(text, DECIDE_MAX_WORDS)),
            output_schema=schema,
            options={"overflow_policy": "error"},
        )
        probs = ((reply.get("data") or {}).get("screenshot_type") or {}).get("probabilities") or {}
        probs = {k: float(v) for k, v in probs.items() if k in labels}
        if set(probs) != set(labels):
            raise ReadError(f"classifier returned unexpected labels: {sorted(probs)}")
        best = max(probs, key=probs.get)
        self._note(", ".join(f"{k} {v:.2f}" for k, v in sorted(probs.items(), key=lambda kv: -kv[1])))
        return best, probs

    def fields(self, text: str, item_id: str) -> dict[str, str]:
        from sie_sdk.types import Item

        schema = {
            "type": "object",
            "properties": {
                k: {"type": "string", "description": v} for k, v in self.rules["fields"].items()
            },
        }
        reply = self._extract(
            self.models["extract"],
            Item(id=f"fields/{item_id}", text=_clip_words(text, EXTRACT_MAX_WORDS)),
            output_schema=schema,
            options={"overflow_policy": "error"},
        )
        data = reply.get("data") or {}
        out = {k: str(v) for k, v in data.items() if k in self.rules["fields"] and v not in (None, "")}
        self._note(", ".join(f"{k}={v}" for k, v in out.items()) or "no fields")
        return out


    # ── voice notes, message type, guard ─────────────────────────────────────
    def transcribe(self, audio: bytes, fmt: str, item_id: str) -> str:
        """Voice note -> text with Whisper on SIE."""
        reply = self._extract(self.models["speech"], {"id": f"asr/{item_id}", "audio": {"data": audio, "format": fmt}})
        text = str((reply.get("data") or {}).get("text") or "").strip()
        self._note(f"{len(text)} chars: {text}")
        return text

    def message_type(self, text: str, item_id: str) -> tuple[str, dict[str, float]]:
        """Is this text / voice transcript a claim of payment? GLiNER2.5-Decide, same as screenshots."""
        from sie_sdk.types import Item

        labels = dict(self.rules["message_types"])
        schema = {"message_type": {"type": "choice", "instructions": "What is the sender saying?",
                                   "criteria": labels}}
        reply = self._extract(self.models["decide"], Item(id=f"msg/{item_id}", text=_clip_words(text, DECIDE_MAX_WORDS)),
                              output_schema=schema, options={"overflow_policy": "error"})
        probs = ((reply.get("data") or {}).get("message_type") or {}).get("probabilities") or {}
        probs = {k: float(v) for k, v in probs.items() if k in labels}
        if set(probs) != set(labels):
            raise ReadError(f"classifier returned unexpected labels: {sorted(probs)}")
        best = max(probs, key=probs.get)
        self._note(", ".join(f"{k} {v:.2f}" for k, v in sorted(probs.items(), key=lambda kv: -kv[1])))
        return best, probs

    def guard(self, text: str) -> tuple[bool, str]:
        """Qwen3Guard on SIE checks an outgoing message. Returns (safe, verdict).
        Fails closed: if the guard can't be reached, the message is not sent."""
        model = self.models["guard"]
        self.calls += 1
        entry: dict[str, Any] = {"model": model, "item": "guard", "ms": 0, "result": ""}
        self.trace.append(entry)
        started = time.perf_counter()
        try:
            reply = to_plain(self.client.chat_completions(
                model, [{"role": "user", "content": "Please confirm my payment."},
                        {"role": "assistant", "content": text}],
                max_completion_tokens=64, temperature=0, provision_timeout_s=300))
            verdict = str(reply["choices"][0]["message"]["content"]).strip()
        except Exception as exc:  # noqa: BLE001
            entry["ms"] = round((time.perf_counter() - started) * 1000)
            entry["result"] = f"error: {exc}"
            return False, f"guard unavailable ({exc})"
        entry["ms"] = round((time.perf_counter() - started) * 1000)
        safe = parse_guard_verdict(verdict)
        entry["result"] = verdict.replace("\n", " · ")
        return safe, verdict


def parse_guard_verdict(verdict: str) -> bool:
    """'Safety: Safe\\nCategories: None' -> True. Unsafe and Controversial are both blocked."""
    m = re.search(r"Safety:\s*(\w+)", verdict or "", re.I)
    return bool(m) and m.group(1).lower() == "safe"


def sie_configured() -> bool:
    return bool(os.environ.get("SIE_API_KEY") or os.environ.get("SIE_BASE_URL"))
