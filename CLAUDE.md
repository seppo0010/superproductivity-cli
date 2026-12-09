# sp-cli-telegram

A Telegram bot/daemon backed by Vikunja (self-hosted task manager). No web UI, no separate CLI —
`telegram_daemon.py` is the only entrypoint, run as the systemd user service `sp-cli-telegram`
(unit at `systemd/sp-cli-telegram.service`, also installed to `~/.config/systemd/user/`). Restart
after any change: `systemctl --user restart sp-cli-telegram` (user-scoped, no sudo).

Config comes from env vars (`VIKUNJA_URL`, `VIKUNJA_TOKEN`, `VIKUNJA_WEBHOOK_SECRET`,
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, ...) loaded via `EnvironmentFile=~/.config/sp-cli/telegram.env`
in the unit — see `sp_telegram/config.py` for the full list and defaults. State is small JSON files
under `~/.config/sp-cli/` (or `$SP_CLI_STATE_DIR`), one file per concern (notify state, bot update
offset, pending flows, undo snapshots, availability config, calendar URLs).

## Package layout (`sp_telegram/`)

One module per concern; `telegram_daemon.py` just wires the threads together (webhook server,
Telegram poll loop, reconciliation loop) and validates required env vars.

- `config.py` — env-derived constants, state file paths, logging setup. Imported by everything else.
- `state.py` — `_load_json`/`_save_json` + the `_state_lock` shared across threads for read-modify-write safety.
- `vikunja.py` — Vikunja REST client (`_vk_get/put/post/delete`) plus the domain logic built on it:
  due-date parsing/formatting, task queries (today/tomorrow/overdue/by-date-range), projects, the
  `[15m]`/`[1h30m]` title-prefix estimate convention, priority levels, and the availability-window
  (occupancy schedule) config and free-time calculation.
- `ical.py` — fetches/parses configured iCal feeds (commonly a Google Calendar secret address, but
  any iCal feed works) and expands recurring events; caches parsed calendars in memory.
- `subte.py` — subte status check for trips: calendar events with a `subte: D` (or `subte: D, C`)
  line in their description get a line-status check SUBTE_PRE_MINUTES (30) before start (message only
  on problems) and again at start (always messages). Status comes from Emova's public SignalR feed
  (the one behind its status web page; no auth, no documented API). Direct request only — Emova drops
  Tor exits. Uses the regular 4h calendar cache, so a trip tagged the same day needs
  `/calendario actualizar` to be seen. `/subte [líneas]` shows the current status on demand
  (all lines, or e.g. `/subte D C`).
- `emoji_suggest.py` — `suggest_emojis(title)`: best-effort emoji suggestions for a new task title,
  used by `new_task_flow.py`. A small hand-written Spanish task-verb overlay, backed by a much larger
  automatic reverse index built at import time from the `emoji` package's Spanish CLDR names.
- `stats.py` — completion history + `/stats [días]` (matplotlib PNG via `sendPhoto`, summary caption).
  See "Completion history" below.
- `formatting.py` — renders tasks/events into Telegram message text (HTML parse mode) and inline keyboards.
- `telegram_api.py` — thin Telegram Bot API wrapper (`_telegram_call`) + due-notification message builder.
- `notify.py` — webhook receiver (push path for `task.overdue`/`tasks.overdue`), the reconciliation
  safety-net pass (main loop, catches missed webhooks), and the once-a-day digest.
- Bot flows (each a two-step callback: pick a task, then pick a value), one module per flow:
  `new_task_flow.py`, `punt_flow.py` (postpone due date), `estimate_priority_flow.py`, `avance_flow.py`
  (`/avance`, partial progress — see below), `time_entry_flow.py`
  (plain-text "HH:MM"/"D/M[/Y]" replies typed instead of pressing a button), `undo.py`.
- `reading.py` — daily reading reminders (`/leer`). See "Daily readings" below.
- `callback.py` — dispatches inline-keyboard presses to the flow modules; also handles the simple
  one-shot actions (done/delete/snooze/tarjeta) inline.
- `commands.py` — dispatches slash commands (`/hoy`, `/pending`, `/carga`, `/disponibilidad`, `/calendario`, ...).
- `poll.py` — the `getUpdates` long-poll loop that feeds `callback.py`/`commands.py`.

## Conventions worth knowing before editing

- **23:59 local time = "no specific time" sentinel.** A task due "sometime today" with no explicit
  time is stored as 23:59 local (converted to UTC) since Vikunja has no native date-only due field.
  `_task_due_dt` returns `None` for these (never "overdue" by time, never shown with a clock time);
  `_task_local_date` still returns the calendar day. See the docstrings on both in `vikunja.py`.
- **Undo pattern**: every mutating flow snapshots the pre-change task into `UNDO_STATE_FILE` keyed by
  task id (`{"action": ..., "task": <pre-change task dict>}`) before applying the change, and attaches
  a "↩️ Deshacer" button. `undo.py` reads the snapshot back and knows how to reverse each action kind.
- **`_state_lock`** must wrap any read-modify-write of a state JSON file that more than one thread
  can touch (webhook thread, poll thread, main reconciliation loop) — see existing call sites for the pattern.
- **Postponing never changes a recurring task's schedule** (that's only edited in Vikunja itself).
  Every postpone path (punt flow, typed date/time, snooze buttons) goes through `vk._postpone_task`:
  a recurring task is forked into a one-off copy with the new due date, and the original's due date
  is moved to its next occurrence (`vk._next_occurrence_dt`) — never marked done, so no completion
  is recorded. The undo snapshot then carries `fork_id`, and undo deletes the copy before restoring
  the original's `due_date`.
- Vikunja's task update PATCH resets any field omitted from the body, so `_vk_task_update` always
  does fetch-merge-write, never a naive partial update.
- **New-task emoji prefix**: `new_task_flow._start_new_task` inserts an emoji-pick step (skipped if
  `emoji_suggest.suggest_emojis` finds nothing) before the project/due-date prompts, prepending the
  chosen emoji to the title. It always goes *after* any `[15m]`-style estimate prefix — `_set_estimate`
  forces that bracket to the very front regardless of what's already there, so the stored order ends
  up `[15m] 📞 Title`. While that prompt is showing, a plain-text reply is also accepted instead of a
  button press: `commands._handle_message` detects the pending state (present in
  `PENDING_TASK_STATE_FILE` but missing `project_ids`) and routes it to
  `new_task_flow._handle_new_task_emoji_text`, which scans the message for emoji characters via
  `emoji_suggest.extract_emojis` and uses whichever it finds, letting the user type an emoji that
  wasn't among the suggested buttons.

- **Completion history** (`stats.py`, `STATS_STATE_FILE`): Vikunja keeps no history of recurring
  completions, but sets `done_at` on every completion (one-off or recurring). A completion is recorded
  when a task's `done_at` is newer than the last one seen for that id, fed by `task.updated` webhooks
  (requires that event on the Vikunja webhook), the reconciliation pass (active tasks → recurring), and an
  hourly re-read of tasks done in the last 2 days (one-offs). First run backfills from current `done_at`s,
  so past recurring completions only count once (the latest). Undo of a `done` drops the newest entry but
  keeps `last_done_at`, so the undo's own webhook doesn't re-record it. A daily pending/overdue snapshot
  is stored alongside for the chart's overdue line.
- **Partial progress** (`/avance`, `avance_flow.py`): logs N minutes as a separate one-off task
  `[Nm] Title (avance)` in the same project, created then marked done; its id goes into
  `progress_ids` in the stats state *before* the done update, so `stats.py` records it as `partial`
  (counted in minutes, not as a completed task or in the chart bars). The original's estimate drops to
  what's left; a recurring task is forked via `vk._postpone_task` instead (remainder = one-off copy at
  the same due date), so its schedule and estimate never change. Typed durations reuse
  `PENDING_ESTIMATE_STATE_FILE` with `"kind": "avance"`. Undo deletes the progress task (+ its stats
  entry) and the fork, or restores the original title.

- **Daily readings** (`/leer`, `reading.py`, `READING_STATE_FILE`): the queue is the "Textos" sheet
  of `Tareas.xlsx` on Drive, read-only via `rclone --drive-starred-only cat` + openpyxl (rows without
  Leído/Abandonado, by P; texts with a matching file in `~/Desktop/Textos` first — `match_file`), cached
  24h. A few texts are "en curso"; each morning (main loop, before the digest) `ensure_today_readings`
  creates `daily_count` (default 2) tasks `[30m] 📖 Autor - Título` for today in the `📚Lecturas` project
  (created if missing), each a different text, most-recently-assigned first (a text continues day after day until
  finished/abandoned/swapped; 🔄, "más" and abandon replacements take the least recent instead). The same
  morning run re-reads the sheet and closes texts in progress marked Leído/Abandonado there (`sync_with_sheet`,
  also on `/leer actualizar`). Undone readings are moved to
  today the next day and keep their slot; at `READING_NUDGE_HOUR` (20) the pending ones are listed once.
  Reading progress itself is not tracked (it lives in KOReader on the Kobo). Finishing/abandoning a text
  only records it in the state (the sheet is never written) and pulls the next one from the queue. Undo
  entries for these use `rd<ms>` keys and `reading_*` actions, reversed by `reading.undo`. All of
  `reading.json` is touched only under `reading._reading_lock`, held across the Vikunja calls of one
  operation so the main loop and poll thread can't both create the day's tasks.

## Tests

`tests/` uses stdlib `unittest` (no pytest dependency). Run with:

```
python3 -m unittest discover -s tests
```

Covers the pure-logic pieces (date/time parsing, estimate parsing, availability windows, webhook
signature verification, message formatting) with mocked I/O — no real Vikunja/Telegram calls.
