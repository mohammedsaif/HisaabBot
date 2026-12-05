"""Meta WhatsApp Cloud API webhook.  Run:  uv run uvicorn hisaab.whatsapp:app --port 8000

Customer screenshot / voice note / text -> Inbox (read with SIE, ledger decision, reply in the
customer's language).  Text from an owner -> agent.  Every reply passes the SIE guard first.
Always answers 200 quickly (Meta retries otherwise); the work runs in the background.
"""

from __future__ import annotations

import logging
import os
from collections import deque
from typing import Any

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import PlainTextResponse

from hisaab.config import ROOT, load_rules
from hisaab.inbox import Inbox
from hisaab.ledger import Ledger
from hisaab.pipeline import OfflineReader

log = logging.getLogger("hisaab.whatsapp")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

GRAPH = "https://graph.facebook.com/v21.0"
SEND_SCREENSHOT = "🙏 Hi! Please send your UPI payment screenshot here and we'll record it."

app = FastAPI(title="HisaabBot")

_state: dict[str, Any] = {}
_seen: deque[str] = deque(maxlen=500)  # message ids already handled (Meta re-delivers)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def owner_phones() -> set[str]:
    return {p.strip().lstrip("+") for p in env("OWNER_PHONES").split(",") if p.strip()}


def rules() -> dict:
    if "rules" not in _state:
        _state["rules"] = load_rules()
    return _state["rules"]


def ledger() -> Ledger:
    if "ledger" not in _state:
        _state["ledger"] = Ledger.from_rules(env("HISAAB_DB") or ROOT / "hisaab.db", rules())
    return _state["ledger"]


def reader():
    if "reader" not in _state:
        from hisaab.sie import SIEReader, sie_configured

        if sie_configured():
            _state["reader"] = SIEReader(rules())
        else:
            log.warning("SIE_API_KEY / SIE_BASE_URL not set: using the OFFLINE reader "
                        "(it can only read the synthetic samples).")
            _state["reader"] = OfflineReader(rules())
    return _state["reader"]


def inbox() -> Inbox:
    if "inbox" not in _state:
        # send is looked up on each call so tests (and a token set later) take effect.
        _state["inbox"] = Inbox(ledger(), reader(), rules(), owners=owner_phones(),
                                send=lambda to, text: send(to, text))
        if getattr(_state["inbox"].agent, "uses_model", True) is False:
            log.warning("ANTHROPIC_API_KEY not set: owner questions use the free keyword helper.")
    return _state["inbox"]


# ── Graph API ────────────────────────────────────────────────────────────────
def send(to: str, text: str) -> None:
    token, phone_id = env("WHATSAPP_TOKEN"), env("WHATSAPP_PHONE_NUMBER_ID")
    if not token or not phone_id:
        log.info("would send to %s: %s", to, text)
        return
    resp = httpx.post(
        f"{GRAPH}/{phone_id}/messages",
        headers={"Authorization": f"Bearer {token}"},
        json={"messaging_product": "whatsapp", "to": to, "type": "text",
              "text": {"preview_url": False, "body": text[:4000]}},
        timeout=30,
    )
    if resp.status_code >= 400:
        log.error("send to %s failed: %s %s", to, resp.status_code, resp.text[:300])


def download_media(media_id: str) -> bytes:
    headers = {"Authorization": f"Bearer {env('WHATSAPP_TOKEN')}"}
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        meta = client.get(f"{GRAPH}/{media_id}", headers=headers)
        meta.raise_for_status()
        media = client.get(meta.json()["url"], headers=headers)
        media.raise_for_status()
        return media.content


def _audio_format(mime: str) -> str:
    """WhatsApp voice notes are 'audio/ogg; codecs=opus'."""
    sub = (mime or "audio/ogg").split(";")[0].split("/")[-1].lower()
    return {"mpeg": "mp3", "x-wav": "wav", "wave": "wav", "mp4": "m4a", "aac": "aac"}.get(sub, sub or "ogg")


# ── handlers ─────────────────────────────────────────────────────────────────
def handle_message(msg: dict[str, Any]) -> None:
    sender = str(msg.get("from", "")).lstrip("+")
    kind = msg.get("type")
    item = f"wa-{msg.get('id', '')}"
    box = inbox()
    try:
        if kind == "image":
            box.screenshot(sender, download_media(msg["image"]["id"]), item)
        elif kind == "document" and str(msg["document"].get("mime_type", "")).startswith("image/"):
            box.screenshot(sender, download_media(msg["document"]["id"]), item)
        elif kind == "audio":
            audio = msg["audio"]
            box.voice(sender, download_media(audio["id"]), _audio_format(audio.get("mime_type", "")), item)
        elif kind == "text":
            body = msg.get("text", {}).get("body", "").strip()
            if sender in box.owners:
                box.owner(sender, body)
            else:
                box.text(sender, body, item)
        elif sender not in box.owners:
            box.deliver(sender, SEND_SCREENSHOT)
    except Exception:  # noqa: BLE001 - one bad message must never take the bot down
        log.exception("failed to handle message %s from %s", msg.get("id"), sender)
        try:
            send(sender, "😕 Sorry, something went wrong. Please try again in a minute.")
        except Exception:  # noqa: BLE001
            log.exception("could not send the error reply")


# ── routes ───────────────────────────────────────────────────────────────────
@app.get("/webhook")
def verify(request: Request) -> PlainTextResponse:
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == env("WHATSAPP_VERIFY_TOKEN", "hisaabbot"):
        return PlainTextResponse(q.get("hub.challenge", ""))
    return PlainTextResponse("forbidden", status_code=403)


@app.post("/webhook")
async def receive(request: Request, background: BackgroundTasks) -> dict[str, str]:
    try:
        payload = await request.json()
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                for msg in change.get("value", {}).get("messages", []) or []:
                    mid = msg.get("id")
                    if mid and mid in _seen:
                        continue
                    if mid:
                        _seen.append(mid)
                    background.add_task(handle_message, msg)
    except Exception:  # noqa: BLE001
        log.exception("bad webhook payload")
    return {"status": "ok"}


@app.get("/")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "HisaabBot"}
