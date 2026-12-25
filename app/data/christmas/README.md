# What each council's Christmas page says

One entry a council, in the file for its first letter, in alphabetical order. An entry says what the
council's **own** Christmas 2026 page says about its bins, and nothing else. How to read a page
without falling into its traps: `.claude/skills/council-page/SKILL.md`.

It decides three things, so a wrong entry misleads a whole street:

- whether a street's Christmas list can go out with nobody looking (`app/services/xmas_check.py`)
- the days filled in for people who type their bins in (`app/services/holidays.py`)
- where a council's lookup leaves its changes out, the dates themselves

```json
{
  "code": "E07000000",
  "council": "Example",
  "checked": "2026-12-22, example.gov.uk",
  "timetable": "a_day_later",
  "moves": {"2027-01-04": null},
  "categories": {
    "garden": {"paused": ["2026-12-28", "2027-01-10"]}
  }
}
```

| | |
|---|---|
| `checked` | the day it was read, and whose site it was on |
| `secondary` | `true`: it's somebody's copy of the page. Good for a hint, never enough for a list to go out by itself |
| `timetable` | one of the tables most councils use, from `_timetables.json` |
| `moves` | usual day → the day it's collected instead. On top of the timetable, if there is one. `null`: not collected, and not made up. `"unknown"`: it moves, but the page doesn't say to when |
| `calendar` | `true`: the page has no table and says the council's own calendar already has the changes |
| `as_usual` | bank holidays the page says are collected on as normal |
| `categories` | kinds of bin that differ: `general`, `recycling`, `paper`, `glass`, `food`, `garden`. `moves` replaces the main one, `skip` is days it isn't collected, `paused` is the first and last day of a stop, `often` is what's different for a home where it goes out more than once a week |
| `garden` | nearly always has its own rules, so it's only checked when it's here. `{}`: it moves with the rest |
| `areas` | a timetable for each area, when they differ |
| `bins` | what a colour means here, when it isn't obvious: `{"brown": "recycling"}` |
| `lookup` | the council's lookup still shows the usual days, so this page beats it: `true`, or the kinds of bin it's true for. Only after seeing it do that, or when our scraper works the dates out from the round. `"weekday"`: it only names the day ("Fridays"), so it can never know about Christmas. With `areas`, only a list works, and only for a `paused` that every area shares |

A home still down for Christmas Day, when the page moves that day, gets the page's dates whether or
not `lookup` is there: nobody has put the changes in for it.

Tests check every entry (`holidays.unsound`). To try one before it's in here:

    cat entry.json | docker exec -i binny-api-1 python -m app.tools.ops add-page

That only ever lets a list go out when the council's calendar agrees. It never changes a date; for
that the entry has to be in this folder, and deployed.
