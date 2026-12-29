<p align="center">
  <img src="assets/banner.webp" alt="muse-discord-chat — Your Muse, in Discord" width="100%">
</p>

# muse-discord-chat

**Chat with your [Muse](https://muse.ai) personal agent from Discord.**

Mention the bot in a channel and it opens a thread for the conversation.
Reply in the thread, send files, or DM the bot — your Muse answers there,
with its full tools, memory, and files. Long answers arrive whole, reports
arrive as attachments, and a 👀 reaction tells you your message landed.

## Install in one message

Don't install this by hand. Send this to your Muse:

```text
Set up the Discord gateway from https://github.com/moccalatte/muse-discord-chat — read SETUP.md and follow it.
```

Your Muse does the rest: clone, configure, install the service, wire up
the wake-up hook and cron, and verify end to end. The only part it cannot
do for you is creating the Discord bot in the Developer Portal — the
exact clicks are below.

## Create your bot (the one part you do yourself)

1. Open the [Discord Developer Portal](https://discord.com/developers/applications)
   → **New Application** → name it (e.g. `Muse`) → **Create**.
2. Left sidebar → **Bot**:
   - **Reset Token** → copy the token. It goes into `.env` during setup —
     never paste it in chat, a repo, or a screenshot.
   - **Public Bot**: turn **off** (only you should be able to add it).
   - **Require OAuth2 Code Grant**: leave **off**.
   - **Privileged Gateway Intents**:
     - **MESSAGE CONTENT INTENT**: **ON** (required — without it the bot
       sees empty messages)
     - Presence Intent: off · Server Members Intent: off (not needed)
   - Optional: set the bot's avatar and description here.
3. Left sidebar → **OAuth2 → URL Generator**:
   - **Scopes**: tick **`bot`** only. (`applications.commands` is not
     needed — commands here are plain text like `/help`.)
   - **Bot Permissions**: tick exactly these nine:
     - View Channel
     - Send Messages
     - Embed Links
     - Attach Files
     - Read Message History
     - Add Reactions
     - Create Public Threads
     - Send Messages in Threads
     - Manage Threads
   - That selection is permissions integer `326417632320`. Copy the
     generated URL, open it, pick your server, authorize.
4. In Discord: **Settings → Advanced → Developer Mode ON**, then
   right-click your own name → **Copy User ID**, and right-click the
   server icon → **Copy Server ID**. Your Muse needs both during setup.

## How it works

Muse has no inbound webhook, so the gateway splits into two halves that
talk through JSON file queues:

```
You mention the bot in Discord
        │  (Discord websocket, realtime)
        ▼
   bot.py ── writes job ──► data/inbox/<job_id>.json
        │                        │  hook polls inbox every 5s
        │ 👀 + typing            ▼
        │                   Muse worker wakes, claims the job,
        │                   does the work (tools, browser, files)
        │                        │
        │                        ▼
        │                   data/outbox/<job_id>.json (status: ready)
        ▼                        │
   bot.py polls outbox, sends the reply to your thread, adds ✅
   (failure → ❌ + an error message in the thread, never silence)
```

The bot is **ears and mouth only** — it never calls an AI model. It holds
the Discord token, enforces the allowlist, and is the security boundary.
Your Muse is the brain. A standby agent in each active thread's mirror
side chat blocks in a plain script (`standby_wait.py`, zero tokens while
idle) and claims jobs within seconds; a hook (5s poll) wakes a cold
worker for threads without a standby, and a 5-minute cron is the
backstop. Cold-starting a worker for every job used to cost ~60 seconds
before the answer even started — the standby removes that wait.

## Features

- **Thread per conversation** — mention in a channel, get a thread; replies
  inside need no re-tagging. Mention inside an existing thread or forum
  post and the bot adopts it. Titles are written by your Muse, not the
  bot: on the first job it renames the thread (the forum post title) to a
  short, concise English title summarizing the topic — never your raw
  prompt truncated, and never again after that: titles are set exactly
  once, so a forum you have organized is never disturbed by later
  prompts (the bot skips any later rename). Each thread mirrors to a
  Muse side chat, so context survives. `/new` starts fresh, `/done`
  closes, `/help` explains.
- **Burst coalescing** — send several short messages in a row; the bot waits
  for you to finish (8s quiet, 30s max) and your Muse answers once.
- **Context included** — each job carries the last 8 channel messages, so
  "continue that" works.
- **Attachments both ways** — PDFs/DOCX/text are extracted for the worker,
  videos/GIFs are sampled into frames; your Muse can send back files,
  embeds, and long reports as attachments.
- **No duplicate replies** — a sent-ledger plus deterministic Discord
  `enforce_nonce` makes double-sending impossible even if two workers race.
- **Secret scan** — outgoing text is checked for token-shaped secrets
  (including encoded forms) and held if matched. Nothing leaks by accident.
- **Self-healing** — catchup for messages sent while offline, a REST
  gap-repair scan every 10 minutes, fail-fast reconnect, a watchdog that
  restarts a wedged gateway, and an installer that verifies the bot is
  actually online (not just "service active"). A rejected token stops
  the restart loop instead of crash-looping.
- **Update notices** — the bot checks GitHub releases and DMs you once
  when a new version is out, with the one sentence to send your Muse
  to update (see [UPDATING.md](UPDATING.md)). Opt out with
  `UPDATE_CHECK=0`.
- **Standby fast path** — active threads keep a standby agent waiting in
  a deterministic script (no model polling, no idle token burn), so
  replies start in seconds instead of after a ~60s worker cold start.
  Standbys idle out after 45 minutes, recycle after ~25 jobs, and if one
  dies silently its heartbeat goes stale and the hook/cron cold path
  takes over — no job is ever held only in an agent's memory.
- **Approval-card notices** — when Muse needs your approval for a
  sensitive action, the card itself only exists in the Muse app, but
  the worker notices it on its next wake (standby job, hook, or the
  5-minute cron) and pings your notify channel. Honest limit: with no
  Discord traffic, notice latency is the cron interval, and cards
  typically expire in ~10 minutes — a slower cron can notice a card
  too late to act on
  on Discord with what is waiting and when the card expires, so work
  never dies silently on an unseen card. The worker also prefers
  routes already covered by your standing grants, so fewer cards
  appear in the first place.
- **"Still working" notice** — the bot shows typing while Muse works;
  if no reply has landed after 3 minutes, it posts one short, casual
  note in the thread ("🛠️ Still on it…") so nobody wonders whether it
  died. Change the delay or turn it off with `STILL_WORKING_SECONDS`
  in `.env` (0 = off).
- **A status that points the way** — the bot shows
  "👀 @mention me — for complete guidance type /help" under its name in Discord.
  Change it with `BOT_STATUS` in `.env`, or empty it for none.
- **Self-check** — `doctor.py` prints OK/NOTE/PROBLEM lines with the fix
  for every problem, and `--wait-mention` proves the intake path live.
- **Private by design** — mandatory user allowlist; the bot ignores
  everyone else, including other bots. No telemetry, ever.

## Prefer to do it yourself?

You need: a Muse account, a Discord account, and 10 minutes. The full
guide is [SETUP.md](SETUP.md) — the same one your Muse would follow.
In short:

1. Create the Discord bot as described in
   [Create your bot](#create-your-bot-the-one-part-you-do-yourself)
   above and invite it to your server.
2. Clone this repo into your Muse workspace, copy `.env.example` to
   `.env`, fill in the token and your user ID, `chmod 600 .env`.
3. Run `./install-service.sh` — builds the venv, installs the systemd
   unit, starts the bot, verifies it is online.
4. Register the two hooks in `hooks/` and a 1-minute scheduled task using
   [worker-prompt.md](worker-prompt.md) as its body.
5. Mention your bot in Discord. 👀 means it heard you.

## Security model

- The token lives only in `.env` (chmod 600) — never in chat, logs, or git.
- `ALLOWED_USER_IDS` is mandatory; the bot refuses to start without it.
- Only allowlisted humans can wake your Muse. This gateway is built for
  talking to **your own** Muse, not for serving a public community.
- Outgoing replies pass a secret scan; `@everyone` and role mentions are
  disabled in everything the bot sends.
- All queue writes are atomic; one inbox job produces exactly one reply.

## File map

| File | Role |
|---|---|
| `bot.py` | The only process that talks to Discord: intake, threads, burst coalescing, history, attachment extraction, outbox sending with secret scan + dedup ledger, reactions, catchup, fail-fast reconnect. |
| `bridge.py` | Stdlib helpers: atomic JSON, file locks, `.env` parsing, Discord limits (2000-char splitting, embed fitting, upload tiers), nonce, secret scan, DOCX extraction. |
| `send_channel.py` | CLI for proactive messages to a channel/thread (scheduled reports). |
| `install-service.sh` | Idempotent installer + self-heal entry point; verifies real online state. |
| `doctor.py` | Self-check: OK/NOTE/PROBLEM with fixes; `--wait-mention` live intake test. |
| `UPDATING.md` | Agent-executable update guide (config and state are never touched). |
| `CHANGELOG.md` / `VERSION` | Release history and current version (update notices compare against it). |
| `discord-gateway.service` | systemd unit template. |
| `standby_wait.py` | Deterministic wait/check/touch for standby agents: blocks at zero token cost until a thread's job lands; heartbeat + coverage check for the hook. |
| `hooks/discord-inbox-watch.sh` | Muse hook (5s poll): wakes a cold worker only for jobs no standby covers. |
| `hooks/discord-gateway-watch.sh` | Muse hook (60s poll): watchdog for a dead/wedged gateway. |
| `worker-prompt.md` | Template prompt for the Muse worker that answers jobs. |
| `test_failfast.py`, `test_safety.py`, `test_standby.py` | Unit tests; no Discord connection needed. |

Runtime state (`data/`, `venv/`, `.env`) is intentionally not in git.

## License

[MIT](LICENSE)
