"""Our own testers' invites, kept while they reset.

Testing the sign-up means texting DELETE and joining again, and deleting an account rightly wipes who it
invited. For the numbers in KEEP_INVITES_PHONES (ours, never a resident's) the invite link and the people
who joined with it are put by at DELETE and handed back when that number's reminders go on again. Everybody
else's go for good, as the message they get says.

Handed back as they were: the original dates, so the reports don't count them as new, and what the tester
has been told already, so it isn't news twice.
"""
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import ChangeLog, Referral, User

KIND = "kept_invites"


def is_kept(phone: str | None) -> bool:
    return bool(phone) and phone in {p.strip() for p in get_settings().keep_invites_phones.split(",")}


def _put_by(db: Session, phone: str | None) -> ChangeLog | None:
    if not is_kept(phone):
        return None
    return db.scalar(select(ChangeLog).where(ChangeLog.kind == KIND, ChangeLog.scope_id == phone))


def put_by(db: Session, user: User) -> bool:
    """Take the invites off this account, which is about to go. False if it isn't one of ours.
    Doesn't commit."""
    from app.services.signup import new_referral_code

    if not is_kept(user.phone_e164):
        return False
    give_back(db, user)  # anything still put by joins the rest
    credits = db.scalars(select(Referral).where(Referral.referrer_id == user.id)).all()
    friends = db.scalars(select(User.id).where(User.referred_by_id == user.id)).all()
    db.add(ChangeLog(scope="invites", scope_id=user.phone_e164, kind=KIND, diff={
        "code": user.referral_code,
        "friends": list(friends),
        "credits": [{"who": r.referred_id, "at": r.created_at.isoformat(),
                     "told": r.announced_at.isoformat() if r.announced_at else None} for r in credits]}))
    db.execute(delete(Referral).where(Referral.referrer_id == user.id))
    db.execute(update(User).where(User.referred_by_id == user.id).values(referred_by_id=None))
    user.referral_code = new_referral_code()  # frees the old one for the next account
    db.flush()
    return True


def give_back(db: Session, user: User) -> None:
    """Hand what was put by to the account now on this number. Doesn't commit."""
    row = _put_by(db, user.phone_e164)
    if row is None:
        return
    kept = row.diff
    db.delete(row)
    if not db.scalar(select(User.id).where(User.referral_code == kept["code"], User.id != user.id)):
        user.referral_code = kept["code"]
    above = _invited_by(db, user)
    for friend in db.scalars(select(User).where(User.id.in_(kept["friends"]))):
        # Not if somebody else has brought them since, or they brought this account: two people can't
        # each have invited the other.
        if friend.referred_by_id is None and friend.id not in above:
            friend.referred_by_id = user.id
    whos = [c["who"] for c in kept["credits"] if c["who"]]
    still_here = set(db.scalars(select(User.id).where(User.id.in_(whos))))
    already = set(db.scalars(select(Referral.referred_id).where(Referral.referrer_id == user.id)))
    for c in kept["credits"]:
        if c["who"] and c["who"] in already:
            continue
        db.add(Referral(referrer_id=user.id, referred_id=c["who"] if c["who"] in still_here else None,
                        created_at=datetime.fromisoformat(c["at"]),
                        announced_at=datetime.fromisoformat(c["told"]) if c["told"] else None))
    db.flush()


def _invited_by(db: Session, user: User) -> set[str]:
    """This account, whoever invited it, whoever invited them, and so on up."""
    above, at = {user.id}, user.referred_by_id
    while at and at not in above:
        above.add(at)
        at = db.scalar(select(User.referred_by_id).where(User.id == at))
    return above


def code_for(db: Session, user: User) -> str:
    """The invite code this account has, or is about to get back. The website shows the link on its last
    step but asks for it just before the resident's message turns their reminders on."""
    row = _put_by(db, user.phone_e164)
    return row.diff["code"] if row else user.referral_code
