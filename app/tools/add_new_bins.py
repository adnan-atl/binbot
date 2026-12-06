"""Give residents the bins their council started listing after they joined (signup.add_new_bins),
across every round. The monitor does this on each refresh from now on; this catches up.

    docker exec binny-api-1 python -m app.tools.add_new_bins          # list what would change
    docker exec binny-api-1 python -m app.tools.add_new_bins --apply  # add the bins, rebook reminders
"""
import sys

from sqlalchemy import select

from app.core.db import session_factory
from app.models import Property, User
from app.services import signup


def main(apply: bool) -> None:
    db = session_factory()()
    keys = sorted(set(db.scalars(select(Property.round_key)
                                 .join(User, User.property_id == Property.id)).all()))
    total = 0
    for key in keys:
        added = signup.add_new_bins(db, key, dry_run=not apply)
        if added:
            total += len(added)
            print(key, added)
    if apply:
        db.commit()
    print(("added" if apply else "would add"), total, "bin(s)")


if __name__ == "__main__":
    main("--apply" in sys.argv)
