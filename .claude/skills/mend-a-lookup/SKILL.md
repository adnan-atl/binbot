---
name: mend-a-lookup
description: Find out why a council's bin lookup is failing and mend it. Use for a lookup, quiet or typed job, or when people joining from a council are asked to type their bins in.
---

# Mending a council's lookup

## First, is it ours to mend?

Look at the error in the job (the board's thread, or `ops council <name>`) and at the page itself. `ops try
<name>` in the board's thread asks the council again now: it may have mended itself.

| What you see | What it is | What to do |
|---|---|---|
| several councils at once, all `achieveservice.com` or an SSL error | their supplier is down (22 Dec 2026: Granicus maintenance took out five from 6pm) | nothing. Say so once, look again next time |
| "Just a moment…", a CAPTCHA, a 403 with a challenge | the council doesn't want automated visits | never get round it. Add it to `BLOCKED` in `app/adapters/registry.py` with today's date and the link to its own checker, so people go straight to typing their bins in. Where its site says plainly which bins go out and how often, add them to `app/data/bin_basics.json` too, with its words: then they only give their day and the next dates |
| a browser timeout after 90s | the page changed, or the library waits for something that never comes | write our own, over plain HTTP |
| "no collections" for one address | a flat, a shop, or a new home | not a broken lookup. Leave it |
| a parse error | the page's wording changed | mend the parsing, with the new page as the test |
| "its dates have all passed" | the library works the dates out from a list that has run out, or reads a page the council has left | write our own from the page the council uses now |
| "no adapter for council" | nobody has built one, so people there can only type their bins in | write our own, starting with the council that has the most people waiting |
| "adapter needs uprn" | we had no exact address to ask with: the address search was down, or hadn't that street | not the council's lookup. `docs/running-it.md`, "Address search" |

## Mending it

1. **See what the form really does.** Most need two or three plain requests: get the page, send the
   postcode, send the address. ASP.NET pages want their hidden fields back each time. No browser unless
   there's no other way: it's 20 to 90 seconds against 1.
2. **Pick the home by its UPRN.** Failing that, by the number at the start of the address. Never the first
   address that contains it: "1" is in most of the street.
3. **Write it** as its own file in `app/adapters/`, like `dacorum.py`, and add it in `ukbcd.py`. Use the
   council's own words for each bin. Raise `NoCollectionsForAddress` when it answers with nothing,
   `AdapterError` for the rest.
4. **Test it** against a made-up page with made-up addresses (the repository is public), including the
   wrong-house trap.
5. **Try it for real** from the server before opening the pull request: two or three homes in different
   parts of the council, and a flat. Say in the pull request what came back and how long it took. Can't get
   to the server? Open it as a draft and say this check is missing.
6. Check what it gives against the council's Christmas page.

## Days somebody typed in

A `typed` job. `ops typed` lists everybody, `ops resident 1234` shows one person's days.

- **They aren't the council's.** `ops try <council>` first: is the lookup sound? The resident may be right, so
  look for what else says so (a neighbour's calendar, the council's own page, whether they answered "done" on
  those days). Tell Adnan who, which day and when their next reminder goes. Changing their days, or
  asking them, takes his yes.
- **Nothing to check against.** Use the council's own checker or printed calendar: the day, and which week each
  bin goes. A lookup we could build settles it for everybody there.
- **They're right after all, or it's confirmed:** `ops checked 1234` in the board's thread. Only on the council's
  word or theirs, never because it looks likely.

Nothing to mend, because the council or its supplier is down? Whoever has just joined there still needs their days:
skill `find-days`.

Never put a resident's address in a test, a commit or a pull request. Go easy on the council: a handful of
requests, not hundreds.
