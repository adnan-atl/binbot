# Binjamin inbox playbook

For anyone (people or Claude) replying in **#binjamin-inbox**. Each thread is one resident who
messaged Binjamin on WhatsApp. The first post has what you need: their street, council,
whether reminders are on, their reminder time and their bins.

## How replying works

1. Write the reply in the thread, exactly as the resident should see it. No "Here's a draft:",
   no notes to the team in the same message. Put notes in a separate message.
2. Someone reacts ✅ to the message that should go. Binjamin sends it on WhatsApp, as Binjamin,
   and confirms in the thread. Only a ✅ sends anything; editing after sending doesn't change
   what they got.
3. WhatsApp only lets us reply within 24 hours of their last message. After that the thread says
   "Not sent". It'll go through if they message again.
4. If they write back within 24 hours of a team reply, their message comes here instead of
   getting Binjamin's usual menu.
5. React 👌 on anything in the thread when there's nothing to answer ("thanks!"). That takes it off the
   board.

Who's waiting, and which replies are ready to tick, is on the board: one post a day at the top of the
morning, kept up to date (`docs/running-it.md`).

## Claude: drafting a reply

Claude writes the answers and a person ticks them. One reply that covers everything they asked, using the
context in the first post of the thread (`.claude/skills/resident-reply`).

- Voice: friendly, short, plain British English. One or two sentences is usually right. At most
  one emoji, and only if it fits.
- Binjamin messages people **the evening before** collection. Never "the day before" or "the
  night before".
- Only state collection dates that are in the thread's context. Never guess a date or day.
- Bins collected daily don't get reminders (that's on purpose).
- If you don't know (council-specific rules, prices, bookings), look it up on their council's own site
  and give them that page. Never a bare "check your council's website", and never a link you haven't
  opened.
- Offer what Binjamin can do from WhatsApp: "settings" (time and bins), "pause"/STOP, START,
  DELETE (removes their account), and "Wrong collection day" in Settings.

## Things Binjamin doesn't do

- **No advice on bills, energy, broadband, insurance or money.** Alfred is FCA regulated. Say
  it's not something Binjamin can help with here, and leave it there. Don't recommend deals,
  suppliers or savings.
- No personal data in replies beyond what they already told us. Never repeat their full address
  or number.
- No promises about council services (missed collections, bulky waste, new bins): those are the
  council's. Point them to the council.

## Christmas bin lists (22 Dec to 3 Jan)

New sign-ups get their road's Christmas bins to pass on, then an offer to do a relative's too. A list goes
by itself when every date matches the council's own Christmas page; if not, it waits until it does. A
relative's road that's still waiting after two hours is posted here, because someone wants an answer:

- **Ready to send: bins for …** is a finished list. Read the notes on it, check the dates against
  the council's Christmas page, then ✅ that post and it goes exactly as shown. To change anything,
  write the whole reply in the thread and ✅ that instead.
- **Needs correcting: bins for …** has a collection on Christmas Day or New Year's Day, which is
  wrong. A tick won't send it: copy the list into a reply, put the dates right and ✅ that.
- **No list yet for …** means the council couldn't be read. Look the dates up, write the reply in
  the thread (the last line to use is in the post) and ✅ it.

Someone waiting on a relative's bins comes first. Never fill in a date the council doesn't publish.

## Common questions

| They ask | Reply along these lines |
|---|---|
| Missed collection | "Sorry about that. Missed collections are reported to {council}: search '{council} missed bin'. I'll keep reminding you as normal." |
| Bulky waste / old furniture | "{council} handles bulky waste collections, usually for a fee. Search '{council} bulky waste' to book." |
| Christmas / bank holidays | "When the council moves collections for a bank holiday, I'll message you the new day." |
| Wrong days | "Thanks for flagging. Tap Settings, then Wrong collection day, and we'll check with the council." |
| Change time or bins | "Message 'settings' and pick Reminder time or My bins." |
| Stop reminders | "Reply STOP to pause, START to turn them back on, or DELETE to remove your account." |
| Who are you? | "I'm Binjamin, by Alfred. I message you the evening before bin day with which bins to put out." |
