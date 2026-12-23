"""The WhatsApp Cloud API webhook, normalised into handle_inbound()."""
import hashlib
import hmac
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse

from app.core.config import get_settings
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.services import inbox, jobs
from app.services.reminders import handle_inbound

router = APIRouter(prefix="/webhooks")


@router.get("/meta")
def meta_verify(req: Request):
    """Meta calls this once when you save the webhook URL: echo hub.challenge back if the
    verify token matches META_VERIFY_TOKEN."""
    q = req.query_params
    token = get_settings().meta_verify_token
    if q.get("hub.mode") == "subscribe" and token and q.get("hub.verify_token") == token:
        return PlainTextResponse(q.get("hub.challenge", ""))
    raise HTTPException(403, "verify token mismatch")


def signature_ok(raw: bytes, header: str | None, secret: str) -> bool:
    """Meta signs each POST: X-Hub-Signature-256: sha256=<HMAC-SHA256 of the raw body, keyed
    with the app secret>."""
    expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return bool(header) and hmac.compare_digest(expected, header)


@router.post("/meta")
async def meta(req: Request, db: Session = Depends(get_db)):
    raw = await req.body()
    s = get_settings()
    # No secret set: fine for local testing, never in production (anyone could be any resident).
    if (s.meta_app_secret or s.is_production) and not (
            s.meta_app_secret
            and signature_ok(raw, req.headers.get("X-Hub-Signature-256"), s.meta_app_secret)):
        raise HTTPException(403, "bad signature")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "body is not JSON")
    for entry in payload.get("entry", []):
        for ch in entry.get("changes", []):
            for st in ch.get("value", {}).get("statuses", []):
                if st.get("status") == "failed" and st.get("id"):
                    jobs.note_undelivered(db, st["id"], (st.get("errors") or [{}])[0])
            for m in ch.get("value", {}).get("messages", []):
                text = message_text(m)
                if text:
                    handle_inbound(db, "+" + m["from"], text)
                    inbox.note_inbound(db, "+" + m["from"])
    return {"ok": True}


@router.post("/slack")
async def slack(req: Request):
    """Slack Events API (the team inbox, services/inbox.py): the URL check when the app is set
    up, then ✅ reactions. Answers at once; the work happens off the request."""
    raw = await req.body()
    if not inbox.signature_ok(raw, req.headers.get("X-Slack-Request-Timestamp"),
                              req.headers.get("X-Slack-Signature")):
        raise HTTPException(403, "bad signature")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "body is not JSON")
    if payload.get("type") == "url_verification":
        return PlainTextResponse(payload.get("challenge", ""))
    if req.headers.get("X-Slack-Retry-Num"):
        return {"ok": True}  # already handled the first time (sending is never repeated anyway)
    if payload.get("type") == "event_callback":
        inbox.handle_event(payload)
    return {"ok": True}


def message_text(m: dict) -> str | None:
    """What the resident said: typed text, a quick-reply tap on a reminder template (our DONE /
    SNOOZE / WRONG / menu:settings payload), or a tap on a menu button or list row (its id, like
    "menu:time" or "bin:<id>"; reminders.handle_inbound routes those), or an emoji reaction as
    "react:<emoji>" (the WhatsApp sign-up reads a 👍 as "Looks right")."""
    kind = m.get("type")
    if kind == "text":
        return m.get("text", {}).get("body")
    if kind == "button":
        b = m.get("button", {})
        return b.get("payload") or b.get("text")
    if kind == "reaction":  # an emoji on one of our messages; empty when they take it back
        emoji = m.get("reaction", {}).get("emoji")
        return f"react:{emoji}" if emoji else None
    if kind == "interactive":
        i = m.get("interactive", {})
        reply = i.get("button_reply") or i.get("list_reply") or {}
        return reply.get("id") or reply.get("title")
    return None
