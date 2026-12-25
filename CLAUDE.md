# Binjamin — context for Claude sessions

Binjamin (binjamin.uk, by Alfred) is a free WhatsApp assistant that messages UK residents the
evening before bin day with which bins to put out. Owner: Adnan (adnan@alfred.co.uk).
Note the spelling: binjamin.uk, not benjamin.uk (that's someone else's site).

## Stack and deploy
- FastAPI + SQLAlchemy + Postgres, Docker on AWS Lightsail (instance `binjamin`).
- Two processes: the API (`app/main.py`) and the worker (`app/workers/main.py`, APScheduler:
  dispatch every minute, `send_fallbacks` every 15s, nightly monitor/purge jobs).
- Deploy = Adnan merges a pull request into `main`. GitHub runs the tests, then moves `live`, and the
  server rebuilds itself within about 8 minutes (`deploy/autoupdate.sh`). Never push to `main`.
- Work goes on a branch from `origin/main`, one job a branch. Until 2 January 2027 the branch
  `everything` (a bigger rebuild) stays out of `main`.
- Server config: `deploy/.env.production` on the server (never commit it; example file in repo).
- Tests: `python -m pytest -q` (must stay green before every commit), and `ruff check` on what you changed.
- This repository is public. No resident's name, address or number, no server address and no key goes in a
  commit, a test, a document or a pull request.

## Looking after it
- `docs/running-it.md` — what runs by itself, what Claude may do alone and what waits for a person.
  Read it before working on a job from the board. The how-to for each kind of job is in
  `.claude/skills/`: `shift`, `council-page`, `mend-a-lookup`,
  `find-days`, `resident-reply`.
- `app/services/jobs.py` — the board in #binjamin-inbox. `python -m app.tools.ops` — look things up on
  the server without writing a script.

## Where things live
- `app/services/reminders.py` — all WhatsApp copy and inbound handling (`handle_inbound`),
  settings menus, share messages, not-understood fallbacks.
- `app/services/wa_signup.py` — sign-up inside WhatsApp. `app/services/inbox.py` — team Slack inbox.
- `app/services/normalize.py` + `app/data/council_colours.json` — bin colours per council
  (341 of 343 checked; Google Sheet "Binjamin – council bin colours" is the working copy).
- `web/designs/oat.html` — the main website (HOME_DESIGN=oat). `web/designs/og.html` is
  based on `silly.html` (the original page, at /d/og) and gets the same updates as oat.
  Don't edit silly.
- `app/services/analytics.py` + `docs/analytics.md` — PostHog product analytics (site and server,
  one person per user id). Off without `POSTHOG_KEY`.
- `app/data/christmas/` — what each council's own Christmas page says (its README has the format).
  `app/services/xmas_check.py` checks calendars against it, `xmas_lists.py` sends a street's list when
  they agree, `put_right.py` corrects our own dates.
- `app/services/basics.py` + `app/data/bin_basics.json` — for councils that block lookups: which bins and how
  often, in the council's words, so people joining only give their day and the next dates.
- `docs/` — running it, inbox playbook, WhatsApp templates, analytics events.

## Product rules (don't break these)
- Never bombard people (Adnan, 23 Dec 2026). They get the welcome, their reminders, and answers to what they
  write. Everything else counts towards one limit, three messages in seven days, held in the code for every
  way of sending (`app/services/unasked.py`). Once a street's list has gone, nothing updates or corrects it.
  A new kind of message counts as unasked until it's let through there on purpose.
- Never guess a date. Nothing goes to a resident unless the council's calendar and its own page agree, or
  a person has looked.
- Never guess a bin colour. Only use the council's own words; if unsure, leave it blank.
  Colours come from: the bin's label, then residents' picks, then council_colours.json.
  Where a council uses a few colours ("black or grey"), `options` limits the picker to those.
- Bot messages say "the evening before"; marketing copy may say "the night before".
- Not-understood messages: no instant reply. Wait for 60s of quiet, answer the burst once, at
  most once per 24h; everything still goes to the team inbox.
- Sign-up ends with the resident messaging Binjamin first ("Hi Binjamin, please start my bin
  reminders", pre-typed): it proves the number is theirs and opens WhatsApp's free 24h window,
  so no template is needed. The website's last step explains this in plain words on every
  device and only says "all set" once the message has arrived. No "I'm Bin" joke.
- After sign-up: the street's list five minutes later, then the family question. Never the other way round,
  never later than an hour after joining (nobody who missed them is chased), and nothing else unasked that week.
- British English. Brand name comes from settings (`brand_name`), never hard-coded in copy.
- Analytics stay cookieless (page memory only) with no autocapture or recording, and never
  carry a phone number, postcode, address or message text. Add new events to docs/analytics.md.

## Working conventions
- Commit messages end with the Co-Authored-By / Claude-Session trailers the session gives you.
- Don't sweep someone else's uncommitted changes into a commit; stage only your files.
- Never commit secrets or `.env` files; never print keys.
- Running several sessions at once: give each its own branch or git worktree
  (`git worktree add ../binbot-<task> -b <task>`), so they don't edit the same files.
- Show screenshots for UI changes (phone and desktop).
