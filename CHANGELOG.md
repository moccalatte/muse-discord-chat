# Changelog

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
