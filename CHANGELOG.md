# Changelog

## v0.3.1 (2026-12-29): stale hook script lesson + anti-race defense

- **Hook script edits may not take effect until the hook is
  re-registered.** Observed live 2026-12-29: the inbox hook kept
  executing its pre-standby script (no coverage check, no `uncovered`
  log line) after the script file on disk was updated, so cold
  workers raced standbys for covered jobs. Updating the hook
  definition file did not reload the script either. After editing a
  hook script, verify from the hook log that the new code runs
  (e.g. the `uncovered` observation), and re-register the hook if it
  does not. Defense in depth: a cold worker that claims a fresh job
  (<5 minutes) for a thread with a live standby heartbeat returns it
  to the inbox for the standby instead of answering in parallel.

## v0.3.0 (2026-12-29): standby fast path — replies in seconds, cron no longer burns tokens

- **Standby agents per active thread.** Cold-starting a worker for
  every job cost ~60 seconds before the answer started, and the
  1-minute cron cold-started an agent 1,440 times a day mostly to find
  an empty inbox. Now a standby agent in each active thread's mirror
  side chat blocks in `standby_wait.py` — a plain script poll, zero
  model tokens while idle — and claims its thread's jobs within
  seconds. Standbys idle out after 45 minutes (only active threads
  keep one), recycle after ~25 jobs so context cannot bloat forever,
  and a single-instance lock per thread prevents two standbys racing.
- **The hook no longer wakes cold workers for covered jobs.**
  `standby_wait.py check` counts inbox jobs without a fresh standby
  heartbeat; the inbox hook wakes a worker only for those, and fails
  open (wakes as before) if the check itself fails. Heartbeat
  freshness windows: waiting 30s, job_found 60s, processing 300s —
  after that a queued job may go to a cold worker in parallel, with
  the atomic claim and sent ledger keeping it safe.
- **Silent death is bounded, never fatal.** If a standby dies
  (deployment, compaction, closed chat), its heartbeat goes stale
  within 30 seconds and the hook/cron cold path takes over. No job is
  held only in an agent's memory; queue files remain the truth.
- **Cron backstop relaxed from 1 minute to 5 minutes** in SETUP and
  the worker prompt: standby + hook are the fast paths, the cron
  guarantees nothing waits forever and still checks approval cards
  (also checked on every standby/hook wake).
- `doctor.py` reports standby heartbeats (alive/stale/corrupt) as
  OK/NOTE, never PROBLEM — standby is an optimization, not a
  requirement. New `test_standby.py` covers wait/check/touch, DM
  session keys, malformed jobs, single-instance locking, and every
  heartbeat freshness window.

## v0.2.5 (2026-12-20): titles set once + audit bug fixes

- **Titles are set exactly once.** The worker used to rename the
  thread/forum-post title on every judged topic change (observed: one
  thread renamed 11 times), disturbing users who organize their forums
  by title. Now the bot enforces rename-once deterministically
  (`data/renamed_threads.json` ledger, seeded from rename history +
  mirror map on first run): the first rename applies, later rename
  files for the same thread are skipped and logged. Worker prompt
  updated to match; mirror side chats may still be renamed.
- Bug fixes from a full audit: `split_message` no longer drops
  characters to fit the `(i/n)` marker; `fit_embeds` enforces the
  6000-char cap across all embeds in a message, not per embed;
  catchup/gap-repair now scans active threads, so a forum post tagging
  the bot while it was offline is no longer missed (and private
  channels it cannot read no longer spam the log every 10 minutes);
  update checks persist their last-check time so restarts cannot burn
  the GitHub rate limit; malformed outbox files fail once instead of
  being retried every 5 seconds forever; the secret scan now covers
  small attached files' contents, not just filenames; a 50035 retry
  sends the whole reply instead of only the first 1500 chars;
  attachment downloads are capped at 100 MiB; a corrupt state file is
  preserved as `.corrupt-*` instead of silently overwritten;
  `send_channel.py` now exits non-zero when the send fails; `doctor.py`
  also checks the new state files and stuck control files.

## v0.2.4 (2026-12-16): short English thread titles + "still working" notice

- Thread and forum-post titles are no longer the raw prompt truncated at
  100 chars (which mangled long prompts into unreadable titles). The bot
  has no brain, so it no longer guesses: threads it creates start as
  "New chat with Muse", adopted forum posts keep their starter title,
  and the worker renames both to a short, concise English title (3–8
  words, max 60 chars) on the first job and whenever the topic changes.
- `worker-prompt.md`: titling is now a mandatory worker step with the
  rules and an example; side chats are never named after the raw trigger
  message either.
- "Still working" notice: the bot shows typing while Muse works, and
  if no reply has arrived after 3 minutes it posts one short, casual
  note in the thread ("🛠️ Still on it — Muse is chewing through this
  one, hang tight…", picked from a small rotating set) so people know
  Muse is still on it instead of staring at a silent thread. Skipped
  when the reply is already ready to send. Tune or disable with
  `STILL_WORKING_SECONDS` in `.env` (0 = off). Typing now continues
  past the notice, capped at 30 minutes.

## v0.2.3 (2026-12-16): status points to /help

- The bot's custom status now reads
  "👀 @mention me — for complete guidance type /help", so the
  status itself tells people how to start and where the full
  guidance lives. `/help` is answered directly by the bot.
- Still overridable with `BOT_STATUS` in `.env`; empty means
  no status.

## v0.2.2 (2026-12-16): a status with some nerve

- The bot's Discord status is now a custom status —
  "👀 @mention me — I dare you" — instead of the flat
  "Listening to mentions in channel". It says the same thing
  (mention me to start) with a bit more personality.
- Override it with `BOT_STATUS` in `.env` (see `.env.example`);
  set it empty for no status at all. The applied status is
  logged on startup (`presence set: ...`).

## v0.2.1 (2026-12-16): forum post titles follow the prompt

- Mentioning the bot inside an existing thread or forum post now renames
  it after your prompt — for a forum post that edits the post title —
  matching threads the bot creates from a channel mention, which were
  already named after the prompt. The rename is best-effort (a missing
  Manage Threads permission logs a warning, never blocks the reply), and
  the worker still renames later when the topic becomes clear or changes.
- `worker-prompt.md`: on the first job in a forum post, issue the control
  rename with the real topic even if `last_topic` equals the trigger
  text, since the title may still be the starter title.

## v0.2.0 (2026-12-14): approval-card notices

- The worker checks for pending Muse approval cards every run and
  pings your Discord notify channel once per card (what is waiting,
  where it came from, when it expires), so work never dies silently
  on a card you did not see. Cards still resolve in the Muse app —
  Discord is the doorbell, not the key. Dedup state lives in
  `data/approval_notice.json`; cards younger than 45 seconds are left
  alone in case you are already approving them in the app.
- Worker guidance: prefer routes already covered by standing grants
  so fewer cards appear; if a job does fail on a timed-out or denied
  card, the Discord reply says exactly that and asks for a "retry"
  after approving, never a generic failure.
- `doctor.py` also validates `data/approval_notice.json`.
- `worker-prompt.md` gains a `{{NOTIFY_CHANNEL_ID}}` placeholder.

## v0.1.0 (2026-12-13): first public release

- Discord bot as ears/mouth only (no AI in the bot); Muse is the brain,
  connected through JSON file queues (inbox → processing → outbox).
- Mention → thread session; DMs; `/help`, `/new`, `/done`.
- Burst coalescing (8s quiet, 30s max), last-8-message history context.
- Attachment enrichment: PDF/DOCX/text extraction, video/GIF frames,
  audio forwarded for transcription.
- One job = one reply: sent ledger + deterministic `enforce_nonce`.
- Secret scan on every outgoing message; matches are held, never sent.
- Self-healing: startup catchup, 10-minute REST gap repair, fail-fast
  reconnect, watchdog, installer that verifies real online state,
  token-rejection stop instead of a crash loop.
- `doctor.py` self-check (OK/NOTE/PROBLEM with fixes, `--wait-mention`).
- Update notices: GitHub release check, owner DM once per new version.
- Agent-executable `SETUP.md` and `UPDATING.md`; one-message install.
