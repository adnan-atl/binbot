# Product analytics (PostHog)

Binjamin sends product events to PostHog's EU cloud so we can see how people find it, where
sign-up loses them, and what they do with their reminders. It's off unless `POSTHOG_KEY` is set
in `deploy/.env.production`.

## How it's set up

- **Website** (`web/designs/oat.html` at binjamin.uk and `web/designs/og.html` at /d/og; silly is
  untouched): PostHog's script, loaded
  through our own `/ingest` path. Caddy passes `/ingest` on to `eu.i.posthog.com`
  (`deploy/Caddyfile`), so ad blockers don't drop the events.
- **Server** (`app/services/analytics.py`): the official Python SDK, batched in a background
  thread in both the api and the worker.
- **One person, end to end**: once sign-up starts, the website calls `identify(<user id>)`, and
  every server event uses the same user id. A visit, the sign-up and the WhatsApp activity that
  follows line up as one person in PostHog.

## Privacy rules (don't break these)

- **Cookieless.** The website keeps PostHog's state in page memory only: no cookies, no
  localStorage, no banner needed. The trade-off: each page load is a new visitor, so "unique
  visitors" means visits, and there's no session replay.
- **No autocapture, no session recording, no heatmaps.** Only the named events below. Nothing a
  resident types (postcode, address, phone number, message text) is ever sent.
- **The distinct id is our random user id.** Never a phone number, postcode or address. Server
  properties are plain values and are run through the same scrubber as Sentry (`app/core/errors.py`).
- **Deleting an account** removes the user id from our database, so their PostHog events can no
  longer be tied back to anyone.
- The privacy page (`/privacy`) lists PostHog and describes the above. Change it if this changes.

## Events

Every website event carries `design`: `oat` (binjamin.uk) or `og` (/d/og), so the two versions
can be shown together or split. When sign-up starts, the person also gets `signup_design` (set
once), so server events (switched on, reminders, shares) can be broken down by the version they
signed up on: in PostHog, break down by the person property `signup_design`. Empty means they
signed up entirely in WhatsApp. A/B test (Nov 2026): oat's WhatsApp buttons are pink or the original green, picked at random
per visit (`?cta=pink` / `?cta=green` forces one). Every oat event carries `cta_variant`, and the
person gets `cta_variant` set once at sign-up, so switch-ons can be split by it too. The nightly
report has a "Button test" line: visits → reached the postcode step → switched on, per colour.

`offers_variant` (on every oat event, and on the person from sign-up) says how the phone step asked
about other Alfred services: `out` is a box to tick to say no, `in` a box to tick to say yes. It was a
50/50 test from 24 Nov to 26 Dec 2026; since then everyone gets `out`. Keep sending it, and keep the old
values: they're the only record of which question somebody was asked. Someone who saw `in` and didn't
tick it hasn't agreed to hear about Alfred.

Every server event carries `source: server`, `council` and
`referred` (joined from someone's link).

A visitor in a home page test (`app/services/homepage_test.py`) also carries `home_test`: `og` or `oat`,
and `signup_home_test` on the person. Its numbers are on a private page and never in the nightly
report, which counts all of them as binjamin.uk. `app/tools/homepage_test.py` starts and stops one.

### Website: visit and sign-up funnel

| Event | When | Properties |
|---|---|---|
| `$pageview` | Page load, and moving to /about, /faqs, /privacy, /terms | URL incl. `?ref=` and UTMs |
| `screen_viewed` | Every screen: home, postcode, parsing, confirm, phone, reminders, hi, binfluencer, about, faqs… | `screen` |
| `postcode_invalid` | Postcode didn't look like one | |
| `postcode_looked_up` | Council found for the postcode | `council`, `addresses` (count) |
| `postcode_lookup_failed` | Lookup errored | |
| `address_confirmed` | Address picked or house typed | `from_list`, `invite`, `own_lookup` |
| `calendar_loaded` / `calendar_failed` | Bin days back from the council (or not) | `council`, `bins`, `shared` |
| `signup_failed` | Sign-up call errored | |
| `not_my_days_tapped` | "These aren't my days" | |
| `bins_edit_opened`, `bins_edited` | Editing bins on the confirm step | `bins` |
| `calendar_confirmed` | "Yes, these are right" | `bins` |
| `phone_invalid`, `phone_added`, `phone_failed` | Phone step | `offers_ok` (didn't tick "Don't tell me about other services") |
| `turn_on_tapped` | "Turn on reminders" (time step). Was `say_hello_tapped` until Nov 2026 | `mode`, `time`, `on_computer` |
| `last_step_shown` | The last step: "send a message to Binjamin" (QR code on a computer, steps and a button on a phone) | `on_computer` |
| `whatsapp_opened` | "Open WhatsApp" on the last step (phone) | `retry` (tapped again after coming back without sending) |
| `last_step_retry_shown` | Came back from WhatsApp without sending: "Haven't sent it yet?" (once per visit) | |
| `whatsapp_web_opened` | "Or open WhatsApp on this computer" (QR screen) | |
| `share_tapped` | Share step | `how`: whatsapp, copy_message, copy_link |

### Server: sign-up and WhatsApp

| Event | When | Properties |
|---|---|---|
| `signup_started` | Website address step, or first message from a new number | `via` (website / whatsapp), website: `calendar`, `shared`, `calendar_error`, `bins`; WhatsApp: `invite` |
| `reminders_switched_on` | The welcome goes out (sign-up finished) | `via`, `mode`, `time`, `bins`, `offers_ok` (can hear about Alfred) |
| `bin_given_in_chat` | They told us a bin's day in WhatsApp | `category`, `frequency`, `how`: told, nearby (said yes to the days of the streets around them), map (said yes to what the council's map gives their home) |
| `referral_credited` | A friend they invited switched on (on the referrer) | |
| `reminder_sent` | A reminder reached WhatsApp | `bins`, `mode`, `time`, `retried`, `with_news` |
| `reminder_failed` | Gave up on a reminder | |
| `reminder_replied` | DONE, SNOOZE or WRONG | `reply` |
| `menu_tapped` | A settings menu button | `item` |
| `reminder_time_changed` | New reminder time | `mode`, `time` |
| `bin_switched_on` / `bin_switched_off` | A bin turned on or off | `category` |
| `reminders_paused` / `reminders_resumed` | STOP / START | |
| `share_message_sent` | We sent the message to forward | `trigger` (asked, share, …) |
| `message_not_understood` | A message the bot couldn't handle (no text sent) | `pointed_elsewhere` |
| `asked_for_human` | "Talk to a human" | |
| `account_deleted` | DELETE YES | `via` |
| `hi_from_unexpected_number` | The website's "hi" arrived from a number nobody typed on the site | |
| `signup_nudge_sent` | The one "nearly ready" nudge to someone who never sent their hi | |

## Useful insights to build

- **Sign-up funnel**: `$pageview` → `screen_viewed (postcode)` → `calendar_loaded` →
  `calendar_confirmed` → `phone_added` → `turn_on_tapped` → `last_step_shown` →
  `whatsapp_opened` (phone) → `reminders_switched_on`. For dates before the rename, use
  `say_hello_tapped` in place of `turn_on_tapped`.
- **Activation by channel**: `reminders_switched_on` broken down by `via`.
- **Weekly active residents**: unique people with `reminder_replied` or `menu_tapped`.
- **Reminder engagement**: `reminder_replied` / `reminder_sent`, by `reply`.
- **Retention**: `reminders_switched_on` → `reminders_paused` / `account_deleted`.
- **Councils**: `calendar_failed` and `reminders_switched_on` by `council`.
- **Sharing**: `share_tapped` by `how`, and `referral_credited` over time.

## Testing locally

Set `POSTHOG_KEY` and `POSTHOG_WEB_HOST=https://eu.i.posthog.com` in `.env` (there's no Caddy
locally, so `/ingest` doesn't exist). PostHog drops events from headless browsers as bots.

## Nightly report (#binjamin-analytics)

At midnight (London) the worker posts the day just ended to `SLACK_ANALYTICS_CHANNEL`
(`app/services/daily_report.py`). Every headline number is compared with the same day last week.

- **Headline**: visits, sign-ups started, switched on (website / WhatsApp), visit → switched on,
  active residents, visits and switch-ons by site (binjamin.uk, /d/og, WhatsApp only), and
  people stuck at the last step. Who tapped "Turn on reminders" on a phone vs a
  computer (the QR code), and how many of each then switched on.
- **New design vs old**: visit → postcode step → switched on for binjamin.uk under the new flat
  Binjamin (every day since 22 Dec 2026) and the old 3D one (the four weeks to 20 Dec), with and
  without visits from invite links. 21 Dec, the changeover day, is left out: most of its visits
  were us checking the pages. It's before and after, not side by side, so Christmas and busy group
  chats play a part. It says which is ahead only once the new design has 200 visits and the gap is
  bigger than chance would explain.
- **Alfred offers** (database): of those who gave their number today, how many opted out of
  hearing about Alfred (website: "Don't tell me about other Alfred services"; WhatsApp: "No
  feature updates"), the same for today's switch-ons, and how many of all active residents
  Alfred can contact. Compared with last week.
- **Website funnel**: unique visits at each step and the biggest drop.
- **Where visits came from**: invite links, UTMs, referring sites, direct.
- **Sharing and K-factor**: invite link clicks (`/r/<code>`), invited sign-ups and switch-ons,
  share messages and share taps, referrals credited. K-factor = invited switch-ons ÷ all
  switch-ons over 28 days (the steady-state viral coefficient: total = organic + K × total).
  Shown once there are 10 switch-ons to go on.
- **Engagement**: reminders sent and failed, reply rate (Done / Snooze / Wrong), pauses,
  deletions, settings changes, not understood, asked for a human.
- **Problem councils**: failed and slow (over 20s) lookups, bin days not found on the site,
  wrong-day votes, failed reminders, and councils whose health check is failing.

Sign-ups, invites, reminders and councils come from the database. Visits, the funnel, sources,
share taps, pauses and deletions come from PostHog and need `POSTHOG_PERSONAL_API_KEY` (scope
Query: read) and `POSTHOG_PROJECT_ID`; without them the report says so and sends the rest.
Preview any day on the server: `docker compose -f deploy/docker-compose.prod.yml exec worker
python -m app.services.daily_report 2026-11-07`.
