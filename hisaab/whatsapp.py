"""Meta WhatsApp Cloud API webhook.  Run:  uv run uvicorn hisaab.whatsapp:app --port 8000

Screenshots from anyone -> pipeline -> ledger.  Text from an owner -> agent.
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
from hisaab.ledger import Ledger
from hisaab.pipeline import OfflineReader, read_screenshot

log = logging.getLogger("hisaab.whatsapp")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

GRAPH = "https://graph.facebook.com/v21.0"

CUSTOMER_REPLIES = {
    "booked": "✅ Payment received, thank you!",
    "duplicate": "👍 We already have this payment.",
    "question": "🙏 Thanks! We'll confirm this payment shortly.",
    "rejected": "⚠️ This doesn't look like a successful payment. Please check and send the "
                "payment receipt once it shows Successful.",
}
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
        _state["ledger"] = Ledger(env("HISAAB_DB") or ROOT / "hisaab.db")
    return _state["ledger"]


def reader():
    if "reader" not in _state:
        from hisaab.sie import SIEReader, sie_configured

        if sie_configured():
            _state["reader"] = SIEReader(rules())
        else:
            log.warning("SIE_API_KEY / SIE_BASE_URL not set: using the OFFLINE reader "
                        "(it can only read the synthetic sample screenshots).")
            _state["reader"] = OfflineReader(rules())
    return _state["reader"]


def agent():
    if "agent" not in _state:
        from hisaab.simple import SimpleAgent, make_agent

        _state["agent"] = make_agent(ledger(), rules())
        if isinstance(_state["agent"], SimpleAgent):
            log.warning("ANTHROPIC_API_KEY not set: owner questions use the free keyword helper.")
    return _state["agent"]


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


# ── handlers ─────────────────────────────────────────────────────────────────
def handle_screenshot(sender: str, media_id: str, msg_id: str) -> None:
    image = download_media(media_id)
    receipt = read_screenshot(reader(), image, f"wa-{msg_id}", rules())
    outcome = ledger().record(receipt, source_phone=sender)
    owners = owner_phones()
    if sender in owners:
        send(sender, outcome.message)
        return
    send(sender, CUSTOMER_REPLIES.get(outcome.status, CUSTOMER_REPLIES["question"]))
    if outcome.status == "question":
        for owner in owners:
            send(owner, f"From +{sender}: {outcome.message}")


def handle_message(msg: dict[str, Any]) -> None:
    sender = str(msg.get("from", ""))
    kind = msg.get("type")
    try:
        if kind == "image":
            handle_screenshot(sender, msg["image"]["id"], msg.get("id", ""))
        elif kind == "document" and str(msg["document"].get("mime_type", "")).startswith("image/"):
            handle_screenshot(sender, msg["document"]["id"], msg.get("id", ""))
        elif kind == "text":
            body = msg.get("text", {}).get("body", "").strip()
            if sender in owner_phones():
                send(sender, agent().ask(body, user=sender))
            else:
                send(sender, SEND_SCREENSHOT)
        else:
            if sender not in owner_phones():
                send(sender, SEND_SCREENSHOT)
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
