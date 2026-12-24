---
name: find-days
description: Find bin days another way for people who've just joined and whose council gave us none. Use for a days job, or when started with "No bin days".
---

# Days for somebody who's just joined

They joined minutes ago, and their council's lookup gave us nothing. Somebody left without days at the door is
somebody lost, so go straight to it. Started for this? Do these councils and stop: no board, no other jobs.

1. **Who.** The thread you were given in #binjamin-inbox says which council, and who: the last four digits, the street and
   what's missing. `ops resident 1234` in the board's thread shows what they have now. All have their days
   already? Say so in one line in the thread and stop.
2. **Is it really the council?** `ops try <council>`. If the fault is ours, that's the fix: skill `mend-a-lookup`.
3. **Look for another way**, the council's own word only, in this order:
   - its own map or "my property" page, which often runs on something other than the bin form
   - printed calendars, by street or by round, and a list saying which street is on which
   - whoever collects for it: some councils share one contractor with its own page
   - its news page, for days that have changed
4. **Mind the door.** Before a page is read by machine, look at the site's robots.txt and its terms. If it asks AI or
   automated visitors to keep out, or puts up a check that a person is there, don't open it, in anybody's browser. Give Adnan the
   link to look himself. Elmbridge's map (`BY_HAND` in `app/services/no_days.py`) is one of those.
5. **Never guess.** A day needs the council's word for that street, and which week each bin goes. A neighbour's
   day, or "most of the town is Tuesdays", isn't that.

Then write it in the same Slack thread, once. **Start with "For Adnan"** if there's anything for them to do: that's what tags
them. If there's nothing for them, start with "Nothing found".

- For each person, by their last four digits: which bin, which day, which week, the next date with Christmas in it, and
  the page it's from. For days they typed in, whether they're right.
- What Adnan has to do: say yes to those days, or open the link and say what it shows.
- Nothing found: where you looked, in a line, so nobody looks there again.

**A way that works for every home there**, and lets us read it? Open a pull request that adds it to
`app/services/council_maps.py`, so the next person gets their days as they join. Found a page only a person may
open? Add it to `BY_HAND`.

Changing somebody's days or writing to them takes Adnan's yes. Once their typed days are confirmed,
`ops checked 1234` takes them off the job. No house numbers, names or full numbers, in Slack or on GitHub.

Close your own thread (mark it resolved) when it's written: what Adnan does next, they do in Slack. Leave it open
if there's a pull request to merge.
