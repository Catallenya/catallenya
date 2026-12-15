# afterimage

afterimage is an event inference pipeline for generating calendar entries from images.

# Capabilities

afterimage reads a screenshot, proposes the calendar events it describes, and
writes the approved ones to a private calendar server.

- A screenshot uploaded from a laptop hotkey or a phone is triaged the moment it
  lands. Nothing is scheduled and nothing is polled. PNG, JPEG and HEIC (a phone
  camera's photo of a poster or a sign) are accepted; HEIC is converted to JPEG on
  arrival, because the model's API does not read it.
- A vision model extracts the event details: title, date, time, location, the link
  to join an online meeting, and any alternative occasions the image offers.
- One image can describe several events. Each becomes its own proposal with its
  own notification and its own decision, sharing the original screenshot.
- Proposals arrive as a notification with Add and Discard buttons. Nothing
  reaches the calendar without a tap.
- Each screenshot is read alongside short notes on the ones before it, with what
  was decided about each, so a screenshot that leaves something out can be
  recognised as part of something larger. A screenshot with nothing to do with
  plans leaves no note, and notes fade after a month.
- Events that have already passed are detected in code rather than by the model,
  and collapsed into a single note.
- Before anything is proposed, the calendar itself is checked, in code. An event
  already there (same start, a word in common, nothing contradicting it) is not
  proposed again; every such event from one screenshot goes under a single note
  whose Add all anyway button still adds them. Something different at the same
  time asks instead: Keep existing, Replace or Keep both. Replace adds the new
  event before deleting the old one, refuses if the old one was edited since, and is
  never offered for a repeating or feed event. It has no undo button: the tap
  withdraws the notification at once. A copy of the deleted event is kept in the
  record, so it can be put back by hand.
  If the calendar cannot be read, the event is proposed as before and the
  notification says so. The Skipped note names what each event matched, and a
  word like "birthday" or "dinner" never makes a match on its own. Tapping OK, or
  leaving the note for a week, makes the skip final.
- A message that cancels something takes events away. The model reads what was
  cancelled and for which dates; code finds the matching events in the calendar, by
  the person or the kind of appointment, and each gets its own Remove and Keep
  buttons. Nothing is removed without a tap, an event edited since is refused, and a
  copy is kept in the record. Repeating and feed events, and cancellations that match
  nothing, are reported instead. A move is a removal and an addition, asked apart.
- An event that is only an offer or a question is proposed marked Not confirmed.
- A proposal left untouched is re-notified the following day and archived after a
  week. Notifications are withdrawn once their decision is made, so an
  outstanding message always means an outstanding decision.
- A transient model failure parks the record and retries it on a daily sweep
  rather than discarding the capture.
- Screenshots are pruned after a week. Each archived record carries its own
  decision, so no ledger is needed.
- Both common screenshot formats are accepted, and a file's real type is
  determined by inspection rather than by its name.
