"""
Outbound WhatsApp. One interface, two providers:
  stub   - writes to the outbox table and the log. Default; no credentials needed.
  meta   - WhatsApp Cloud API. Free text only reaches people inside the 24-hour window after
           their last message; reminders and date changes use approved templates
           (docs/whatsapp-templates.md).
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Protocol

import httpx
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Outbox
from app.services import unasked

log = logging.getLogger(__name__)


class SendResult:
    def __init__(self, ok: bool, message_id: str | None = None, error: str | None = None):
        self.ok, self.message_id, self.error = ok, message_id, error


class MessageProvider(Protocol):
    name: str

    def send(self, to_phone: str, body: str) -> SendResult: ...


class StubProvider:
    name = "stub"

    def send(self, to_phone: str, body: str, preview: bool = True) -> SendResult:
        log.info("[stub whatsapp] -> %s: %s", to_phone, body)
        return SendResult(ok=True, message_id="stub")

    def send_buttons(self, to_phone: str, body: str, buttons: list[tuple[str, str]]) -> SendResult:
        return self.send(to_phone, readable(body, buttons=buttons))

    def send_list(self, to_phone: str, body: str, button_label: str,
                  sections: list[tuple[str, list[tuple[str, str, str]]]]) -> SendResult:
        return self.send(to_phone, readable(body, sections=sections))

    def send_link_button(self, to_phone: str, body: str, label: str, url: str) -> SendResult:
        return self.send(to_phone, readable(body, link=(label, url)))

    def send_contact(self, to_phone: str, card: dict) -> SendResult:
        return self.send(to_phone, contact_readable(card))

    def send_image(self, to_phone: str, data: bytes, mime: str, caption: str = "") -> SendResult:
        return self.send(to_phone, image_readable(len(data), caption))


class MetaProvider:
    name = "meta"

    def _post(self, payload: dict) -> SendResult:
        s = get_settings()
        r = httpx.post(
            f"https://graph.facebook.com/v20.0/{s.meta_phone_number_id}/messages",
            headers={"Authorization": f"Bearer {s.meta_token}"},
            json={"messaging_product": "whatsapp", **payload},
            timeout=15,
        )
        if r.status_code >= 300:
            return SendResult(ok=False, error=r.text[:300])
        return SendResult(ok=True, message_id=(r.json().get("messages") or [{}])[0].get("id"))

    def send(self, to_phone: str, body: str, preview: bool = True) -> SendResult:
        """Free text: only delivered inside the 24-hour window after the user's last message."""
        # A link in the text gets WhatsApp's preview card (Binjamin's picture for binjamin.uk links)
        text = {"body": body, **({"preview_url": True} if preview and "https://" in body else {})}
        return self._post({"to": to_phone.lstrip("+"), "type": "text", "text": text})

    def send_template(self, to_phone: str, name: str, lang: str, body_params: list[str],
                      buttons=False) -> SendResult:
        """An approved template ({{1}}, {{2}}... filled from body_params), deliverable any time.
        With buttons=True, the template's quick replies carry the QUICK_REPLIES payloads, in order;
        a list of payloads instead fills that template's own quick replies."""
        components = [{"type": "body",
                       "parameters": [{"type": "text", "text": p} for p in body_params]}]
        if buttons:
            components += [{"type": "button", "sub_type": "quick_reply", "index": str(i),
                            "parameters": [{"type": "payload", "payload": payload}]}
                           for i, payload in enumerate(
                               QUICK_REPLIES_FOR.get(name, QUICK_REPLIES) if buttons is True else buttons)]
        return self._post({"to": to_phone.lstrip("+"), "type": "template",
                           "template": {"name": name, "language": {"code": lang},
                                        "components": components}})

    def send_buttons(self, to_phone: str, body: str, buttons: list[tuple[str, str]]) -> SendResult:
        """Up to 3 reply buttons (id, title <= 20 chars). Free-form: only inside the 24-hour
        window, which is open whenever the resident has just messaged or tapped."""
        return self._post({"to": to_phone.lstrip("+"), "type": "interactive", "interactive": {
            "type": "button", "body": {"text": body},
            "action": {"buttons": [{"type": "reply", "reply": {"id": i, "title": t[:20]}}
                                   for i, t in buttons[:3]]}}})

    def send_image(self, to_phone: str, data: bytes, mime: str, caption: str = "") -> SendResult:
        """A picture (JPEG or PNG, up to 5 MB), with an optional caption under it. Uploaded to
        WhatsApp first, then sent by its media id. Free-form: inside the 24-hour window only."""
        s = get_settings()
        r = httpx.post(
            f"https://graph.facebook.com/v20.0/{s.meta_phone_number_id}/media",
            headers={"Authorization": f"Bearer {s.meta_token}"},
            data={"messaging_product": "whatsapp", "type": mime},
            files={"file": ("image." + mime.rsplit("/", 1)[-1], data, mime)},
            timeout=30,
        )
        if r.status_code >= 300 or not r.json().get("id"):
            return SendResult(ok=False, error=f"upload: {r.text[:280]}")
        image = {"id": r.json()["id"], **({"caption": caption[:1024]} if caption else {})}
        return self._post({"to": to_phone.lstrip("+"), "type": "image", "image": image})

    def send_contact(self, to_phone: str, card: dict) -> SendResult:
        """A contact card (WhatsApp shows Binjamin's business card, with Message). People can
        forward it to anyone without leaving WhatsApp. Free-form: inside the 24-hour window."""
        return self._post({"to": to_phone.lstrip("+"), "type": "contacts", "contacts": [card]})

    def send_link_button(self, to_phone: str, body: str, label: str, url: str) -> SendResult:
        """One button that opens a web link (label <= 20 chars). Free-form: inside the 24-hour
        window only."""
        return self._post({"to": to_phone.lstrip("+"), "type": "interactive", "interactive": {
            "type": "cta_url", "body": {"text": body},
            "action": {"name": "cta_url",
                       "parameters": {"display_text": label[:20], "url": url}}}})

    def send_list(self, to_phone: str, body: str, button_label: str,
                  sections: list[tuple[str, list[tuple[str, str, str]]]]) -> SendResult:
        """A list menu: up to 10 rows in all (id, title <= 24, description <= 72)."""
        out, left = [], 10
        for title, rows in sections:
            rows = rows[:left]
            left -= len(rows)
            if rows:
                out.append({"title": title[:24], "rows": [
                    {"id": i, "title": t[:24], **({"description": d[:72]} if d else {})}
                    for i, t, d in rows]})
        return self._post({"to": to_phone.lstrip("+"), "type": "interactive", "interactive": {
            "type": "list", "body": {"text": body},
            "action": {"button": button_label[:20], "sections": out}}})


# Payloads on the reminder template's quick-reply buttons, in button order. Taps come back
# through the webhook as these words. "Wrong collection day" lives in the Settings menu, and
# SNOOZE still works typed. bin_reminder_v2 (Dec 2026): "Done", "Settings", "Share with my
# street" (a resident asked for a way to share with their village or street).
QUICK_REPLIES = ("DONE", "menu:settings", "menu:share")
# Templates approved with other buttons keep their own payloads until META_REMINDER_TEMPLATE
# points at the new one, so switching template and buttons is one change.
QUICK_REPLIES_FOR = {"bin_reminder": ("DONE", "SNOOZE", "menu:settings"),
                     "bin_reminder_news": ("DONE", "SNOOZE", "menu:settings")}


def image_readable(size: int, caption: str = "") -> str:
    return f"[Image, {max(1, size // 1024)} KB]" + (f" {caption}" if caption else "")


def contact_readable(card: dict) -> str:
    phone = (card.get("phones") or [{}])[0].get("phone", "")
    return f"[Contact card: {card.get('name', {}).get('formatted_name', '')} {phone}]"


def _refused(db: Session, to_phone: str, kind: str, asked: bool) -> Outbox | None:
    """Every send asks this first: is it one message too many (services/unasked.py)? If so, what comes
    back is a row with the reason as its error, and nothing is sent or kept."""
    why = None if asked else unasked.why_not(db, to_phone, kind)
    if why is None:
        return None
    log.info("not sent to …%s (%s): %s", to_phone[-4:], kind, why)
    return Outbox(to_phone=to_phone, body="", kind=kind, provider=get_provider().name, error=f"Not sent: {why}")


def send_contact(db: Session, to_phone: str, card: dict, kind: str, asked: bool = False) -> Outbox:
    """Send a contact card and record it."""
    refused = _refused(db, to_phone, kind, asked)
    if refused is not None:
        return refused
    p = get_provider()
    return _record(db, p, to_phone, contact_readable(card), kind, p.send_contact(to_phone, card), asked)


def readable(body: str, buttons=(), sections=(), link=None) -> str:
    """What a menu message looks like as plain text: for the outbox, logs and tests."""
    lines = [body]
    if link:
        lines.append(f"[{link[0]} -> {link[1]}]")
    if buttons:
        lines.append(" ".join(f"[{t}]" for _, t in buttons))
    for title, rows in sections:
        lines.append(f"{title}:")
        lines += [f"- {t}" + (f" ({d})" if d else "") for _, t, d in rows]
    return "\n".join(lines)


def get_provider() -> MessageProvider:
    name = get_settings().message_provider
    return {"meta": MetaProvider}.get(name, StubProvider)()


def send_message(db: Session, to_phone: str, body: str, kind: str, preview: bool = True,
                 asked: bool = False) -> Outbox:
    """Send and record. Every message lands in `outbox` regardless of provider. preview=False: no
    picture card under a link. asked: they've just asked for exactly this, so the weekly limit on
    what they didn't ask for (services/unasked.py) has nothing to say about it."""
    refused = _refused(db, to_phone, kind, asked)
    if refused is not None:
        return refused
    p = get_provider()
    res = p.send(to_phone, body) if preview else p.send(to_phone, body, preview=False)
    return _record(db, p, to_phone, body, kind, res, asked)


def send_image(db: Session, to_phone: str, data: bytes, mime: str, caption: str,
               kind: str) -> Outbox:
    """Send a picture and record it (the outbox keeps a line saying so, not the image)."""
    refused = _refused(db, to_phone, kind, False)
    if refused is not None:
        return refused
    p = get_provider()
    try:
        res = p.send_image(to_phone, data, mime, caption)
    except Exception as e:  # a timeout on the upload fails this picture, not the caller
        res = SendResult(ok=False, error=str(e)[:300])
    return _record(db, p, to_phone, image_readable(len(data), caption), kind, res)


def template_and_lang(template: str) -> tuple[str, str]:
    """A template setting is its name, or name:language when it was approved in a language other
    than META_TEMPLATE_LANG (bin_reminder_v2 went in as English "en", the rest as English UK
    "en_GB"; Meta finds a template only by name and language together)."""
    name, _, lang = template.partition(":")
    return name, (lang or get_settings().meta_template_lang)


def uses_template(template: str) -> bool:
    """True when a template is configured and the active provider can send templates."""
    return bool(template) and hasattr(get_provider(), "send_template")


def _deliver_template(p, to_phone: str, template: str, params: list[str], body: str,
                      buttons) -> SendResult:
    """The network part only (no database), so it can run on a worker thread."""
    try:
        if uses_template(template):
            name, lang = template_and_lang(template)
            return p.send_template(to_phone, name, lang, params, buttons)
        return p.send(to_phone, body)
    except Exception as e:  # a timeout or dropped connection fails this message, not the batch
        log.warning("send to %s failed: %s", to_phone[-4:], e)
        return SendResult(ok=False, error=str(e)[:300])


def _record(db: Session, p, to_phone: str, body: str, kind: str, res: SendResult,
            asked: bool = False) -> Outbox:
    row = Outbox(to_phone=to_phone, body=body, kind=kind, provider=p.name,
                 provider_message_id=res.message_id, error=res.error,
                 unasked=not asked and unasked.counts(db, to_phone, kind))
    db.add(row)
    db.flush()
    return row


def send_template_message(db: Session, to_phone: str, template: str, params: list[str],
                          body: str, kind: str, buttons=False) -> Outbox:
    """Send an approved template when one is configured and the provider supports templates;
    otherwise send `body` as free text. `body` is what's recorded in the outbox either way."""
    refused = _refused(db, to_phone, kind, False)
    if refused is not None:
        return refused
    p = get_provider()
    return _record(db, p, to_phone, body, kind, _deliver_template(p, to_phone, template, params,
                                                                   body, buttons))


# Messages sent at once by send_template_batch. Each send is a ~0.2s HTTP call, so 10 at once is
# about 50 a second (3,000 a minute), under Meta's default limit of 80 a second per number.
SEND_CONCURRENCY = 10


def send_template_batch(db: Session, template: str, jobs: list[tuple[str, list[str], str]],
                        kind: str, buttons=False) -> list[Outbox]:
    """send_template_message for many people at once: jobs are (phone, params, body). The HTTP
    calls run SEND_CONCURRENCY at a time; the outbox rows are written here, on the caller's
    thread, in the same order as jobs. Nobody is in a batch twice: the limit is asked once, before it."""
    p = get_provider()
    refused = [_refused(db, phone, kind, False) for phone, _, _ in jobs]
    with ThreadPoolExecutor(max_workers=SEND_CONCURRENCY) as pool:
        results = list(pool.map(
            lambda j: None if j[1] is not None else _deliver_template(p, j[0][0], template, j[0][1], j[0][2], buttons),
            zip(jobs, refused)))
    return [no if no is not None else _record(db, p, phone, body, kind, res)
            for (phone, _, body), no, res in zip(jobs, refused, results)]


def send_reply(db: Session, to_phone: str, text: str, kind: str, buttons=(), list_button: str = "",
               sections=(), link=None) -> Outbox:
    """Send a reply that may carry tap options: a list menu, reply buttons, or plain text.
    The outbox records the readable version (body plus options)."""
    refused = _refused(db, to_phone, kind, False)
    if refused is not None:
        return refused
    p = get_provider()
    if link:  # (label, url): one button that opens a web link
        res = p.send_link_button(to_phone, text, link[0], link[1])
    elif sections:
        res = p.send_list(to_phone, text, list_button, list(sections))
    elif buttons:
        res = p.send_buttons(to_phone, text, list(buttons))
    else:
        res = p.send(to_phone, text)
    return _record(db, p, to_phone, readable(text, buttons, sections, link), kind, res)
