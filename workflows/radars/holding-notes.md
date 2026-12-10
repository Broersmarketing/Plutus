---
name: Holding notes due
description: A holding note's revisit date came, a price passed a level, a weight passed a limit or a holding is gone
enabled: true
schedule: weekly:mon
check: holding_note.py
args: [check]
silence_days: 30
find:
  - type: each
    path: triggers
    key: [key]
    message: "{text}"
---
# Holding notes due Radar

## What it watches
`holding_note.py check`: the latest note of each holding against the facts of the day: a date or a level the owner
set, or a holding they owned when they wrote the note and no longer own. Without notes it is silent.

## After a trigger
Show the owner their own note with its date (`tools/holding_note.py list --holding <SYMBOL>`) next to what changed.
A trigger is a reason to reread it. It never means buy or sell. If their view changed, propose a new note: the old one
stays as it was.

## Changing it
A new note with other levels replaces the levels: only the latest note of a holding counts.
