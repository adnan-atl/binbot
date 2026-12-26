---
name: growth-read
description: Read how Binjamin is growing and suggest what to change in sign-up or sharing. Use for the growth part of the morning brief and the weekly review, or when asked how growth is going.
---

# Reading how we're growing

The server does the counting (`app/services/growth.py`). `docker exec binny-api-1 python -m app.tools.ops growth`
on the server, or `ops growth` in the board's thread, gives a page of text. Don't count it all again yourself.

## In the morning brief: one line

What changed since yesterday that Adnan could act on: a place taking off, a source that dried up, a council
losing people. Nothing changed: leave the line out. Name no change that's only a handful of people.

## In the weekly review: one change

1. Take the list under "Worth improving". It's in order of joiners gained, by fixed rules, and only counts a
   gap that's bigger than chance.
2. Look at the thing itself before suggesting anything: the page or message as it is now, on a phone, and what
   has been tried already (closed pull requests, project memory). Never suggest the same change twice.
3. Suggest **one** change: what it is, the numbers behind it, what it should bring, and which number will show
   within a week whether it worked. If it's code, open the pull request.
4. Say how last week's change did, by the number named then, even if it did nothing.

## Never

- A message to residents that they didn't ask for, or a chaser. Adnan has ruled them out, however good the numbers.
- A place with fewer than five joiners, or anything that points at a person.
- A cause as fact. These are counts, not a test: "Facebook visitors join more often" is what's seen, not why.
- Anything about a home page test, unless Adnan asks about it himself.
