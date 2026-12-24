"""
Looking things up from Slack. Claude works through the board from sessions that can't always reach the
server: the AWS sign-in runs out after a few hours, and on the first night shift (23 Dec 2026) that left
every job open, because nobody's calendar could be read. Slack is always there, so the board's thread
takes questions:

    ops resident 1234

and the answer, the same as `python -m app.tools.ops resident 1234` gives, turns up in one message in that
thread within a minute. It's edited, not posted again, so nobody's phone buzzes. Only what reads can be
asked for, and "ops checked 1234", which keeps a note and changes nothing anybody is sent. Only the people
SLACK_ALERT_MENTION names can ask (Claude's Slack posts as Adnan).
"""
import logging
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import ChangeLog
from app.services import jobs

log = logging.getLogger(__name__)

ASKED = "ops_asked"  # ChangeLog kind, one row: which board, how far we've read, what's been answered
A_QUESTION = re.compile(r"^\W*ops\b\W*(.*?)\W*$", re.I)
SENT_USING = re.compile(r"\W*sent using\W*<@.*$", re.IGNORECASE)  # Claude's Slack signs what it posts
HELP = ("*Look something up*: write `ops resident 1234` in this thread and the answer turns up here within a "
        "minute. Also `ops health`, `ops check hounslow`, `ops council elmbridge`, `ops try elmbridge`, `ops lists`, "
        "`ops typed`, `ops checked 1234`, `ops board`, `ops board lookup`.")


def answer(db: Session) -> int:
    """The worker, every minute. Returns how many questions it answered."""
    from app.services import inbox

    if not inbox.enabled() or not get_settings().jobs_board:
        return 0
    board = db.scalar(select(ChangeLog).where(ChangeLog.kind == jobs.BOARD).order_by(ChangeLog.detected_at.desc()).limit(1))
    if board is None or not board.diff.get("ts"):
        return 0
    channel, thread = board.diff["channel"], board.diff["ts"]
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == ASKED))
    if row is None:
        row = ChangeLog(scope="job", scope_id="ask", kind=ASKED, diff={})
        db.add(row)
    if row.diff.get("board") != thread:  # a new day's board: its own message for the answers
        got = inbox._api("chat.postMessage", channel=channel, thread_ts=thread, text=HELP, unfurl_links=False)
        if not got.get("ok"):
            db.rollback()
            return 0
        row.diff = {"board": thread, "ts": got["ts"], "read": got["ts"], "said": []}
        db.commit()

    questions, read = [], row.diff["read"]
    for m in inbox._get("conversations.replies", channel=channel, ts=thread, oldest=read, limit=100).get("messages") or []:
        if float(m["ts"]) > float(row.diff["read"]):
            read = max(read, m["ts"], key=float)
            questions += _questions(m)
    if read == row.diff["read"]:
        return 0
    row.diff = {**row.diff, "read": read}
    db.commit()  # before looking anything up, so a question that breaks something isn't asked again
    for q in questions[:5]:
        row.diff = {**row.diff, "said": [[q, look_up(db, q)], *row.diff["said"]][:5]}
        db.commit()
        inbox._api("chat.update", channel=channel, ts=row.diff["ts"], text=_text(row.diff["said"]))
    return len(questions[:5])


def _questions(m: dict) -> list[str]:
    """The lines of a message that start with "ops". Claude's Slack signs a message underneath, or on the end
    of the line when that's all there is: "ops check" was looked up as a council called "sent using"."""
    from app.services import inbox

    if inbox.ours(m) or not m.get("user") or f"<@{m['user']}>" not in get_settings().slack_alert_mention:
        return []
    found = (A_QUESTION.match(SENT_USING.sub("", line)) for line in (m.get("text") or "").splitlines())
    return [" ".join(f.group(1).lower().split()) for f in found if f]


def look_up(db: Session, question: str) -> str:
    from app.tools import ops

    words, can = question.split(), {**ops.READS, **ops.NOTES}
    if not ops.knows(words) or words[0] not in can:
        return "I can't look that up."
    try:
        return "\n".join(can[words[0]](db, words[1:])).strip()[:6000] or "Nothing found."
    except Exception:
        log.exception("ops %s failed", words[0])
        db.rollback()
        return "That broke. The reason is in the worker's log."


def _text(said: list[list[str]]) -> str:
    """The newest answer first, as many as fit in a message Slack will edit."""
    out = HELP
    for q, a in said:
        a = a.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("```", "'''")
        room = jobs.SLACK_EDIT - len(out) - len(q) - 20
        if len(a) > room:
            if out != HELP:
                break  # the older ones make way
            a = a[:room - 60].rsplit("\n", 1)[0] + "\n…cut short. Ask about one council or one person."
        out += f"\n\n*ops {q}*\n```{a}```"
    return out
