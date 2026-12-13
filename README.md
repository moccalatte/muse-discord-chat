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
do for you is creating the Discord bot in the Developer Portal — it will
walk you through that when it gets there.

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
Your Muse is the brain, woken on demand by a hook (5s poll) with a
1-minute cron as backstop.

## Features

- **Thread per conversation** — mention in a channel, get a thread; replies
  inside need no re-tagging. Each thread mirrors to a Muse side chat, so
  context survives. `/new` starts fresh, `/done` closes, `/help` explains.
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
- **Self-healing** — catchup for messages sent while offline, fail-fast
  reconnect, a watchdog that restarts a wedged gateway, and an installer
  that verifies the bot is actually online (not just "service active").
  A rejected token stops the restart loop instead of crash-looping.
- **Private by design** — mandatory user allowlist; the bot ignores
  everyone else, including other bots. No telemetry, ever.

## Prefer to do it yourself?

You need: a Muse account, a Discord account, and 10 minutes. The full
guide is [SETUP.md](SETUP.md) — the same one your Muse would follow.
In short:

1. Create a Discord application + bot in the
   [Developer Portal](https://discord.com/developers/applications),
   enable **MESSAGE CONTENT INTENT**, invite it to your server.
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
| `discord-gateway.service` | systemd unit template. |
| `hooks/discord-inbox-watch.sh` | Muse hook (5s poll): wakes a worker when jobs arrive. |
| `hooks/discord-gateway-watch.sh` | Muse hook (60s poll): watchdog for a dead/wedged gateway. |
| `worker-prompt.md` | Template prompt for the Muse worker that answers jobs. |
| `test_failfast.py`, `test_safety.py` | Unit tests; no Discord connection needed. |

Runtime state (`data/`, `venv/`, `.env`) is intentionally not in git.

## License

[MIT](LICENSE)
