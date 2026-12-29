# SETUP.md — install muse-discord-chat

This guide is written for a Muse agent to execute on behalf of its user.
Follow it top to bottom. Ask the user only where a step says **ask**;
everything else, just do it and verify.

Goal state: a Discord bot (ears/mouth) running as a systemd service in the
Muse workspace, a hook that wakes a Muse worker when messages arrive, a
5-minute cron backstop, and a verified end-to-end reply in Discord.

## Ground rules

- **Never ask the user to paste the bot token in chat.** The token goes
  into `.env` only (chmod 600), never into logs, commits, or messages.
  If the user uploads a file containing the token, validate it by script
  without printing it, move it into `.env`, then delete the upload.
- Do not create a second Discord application if the user already has a bot
  for this. Ask first if unsure.
- Verify each step with real output (command results, log lines) before
  moving on. "Service active" is not "bot online" — the installer checks
  for a fresh `online as` log line; trust that, not `systemctl` alone.

## 1. Create the Discord bot (user does this part)

**Ask** the user to do the portal steps; you cannot click through their
Discord account for them:

1. https://discord.com/developers/applications → **New Application**,
   name it (e.g. `Muse`).
2. **Bot** tab → **Reset Token** → copy the token (they will put it in
   `.env` in step 3, or upload it as a file for you to place).
3. Same tab: **Public Bot OFF**, **Require OAuth2 Code Grant OFF**, and
   under Privileged Gateway Intents enable **MESSAGE CONTENT INTENT**
   only (Presence and Server Members stay off). Without message content
   the bot connects but sees empty messages.
4. **OAuth2 → URL Generator**: tick scope **`bot`** only (not
   `applications.commands`), then tick exactly these nine permissions:
   View Channel, Send Messages, Embed Links, Attach Files,
   Read Message History, Add Reactions, Create Public Threads,
   Send Messages in Threads, Manage Threads — integer `326417632320`.
   Open the generated URL and invite the bot to their server.
5. In Discord, enable Developer Mode (Settings → Advanced) so they can
   right-click → **Copy ID** for: their own user ID, the server ID, and
   optionally a notifications channel ID.

Collect from the user: bot token (via file or `.env` they edit), their
user ID, server ID, optional notification channel ID. The application ID
equals the bot's user ID; you can confirm it later from the log line
`online as <name> (id=...)`.

## 2. Clone

```bash
cd ~/workspace
git clone https://github.com/moccalatte/muse-discord-chat.git discord/gateway
cd discord/gateway
```

(If `discord/gateway` already exists with a running setup, stop and ask —
do not overwrite a live gateway.)

## 3. Configure `.env`

```bash
cp .env.example .env
chmod 600 .env
```

Fill in:

```
DISCORD_BOT_TOKEN=<token from step 1>
ALLOWED_USER_IDS=<user's Discord ID, comma-separated if several>
GUILD_ID=<server ID>
NOTIFY_CHANNEL_ID=<optional channel for proactive reports>
BOT_NAME=<display name, e.g. Muse>
```

`ALLOWED_USER_IDS` is mandatory — the bot refuses to start without it.
Only these users can wake Muse; everyone else is ignored.

## 4. Install and start the bot

```bash
./install-service.sh
```

This builds `venv/` (offline from `wheelhouse/` if present, else PyPI),
installs the systemd unit from `discord-gateway.service` (edit the
`WorkingDirectory`/paths in the unit first if the clone is not at
`~/workspace/discord/gateway`), starts the service, and waits for a fresh
`online as` line in `data/gateway.log`.

Expected output ends with `OK: gateway ONLINE`. If it reports the service
active but not online, check `data/gateway.log` — usually a wrong token,
missing MESSAGE CONTENT INTENT, or network egress. A rejected token makes
the installer stop the service and exit 2 on purpose; fix `.env` and
re-run.

Optional but recommended: run the unit tests (no Discord needed):

```bash
venv/bin/python test_failfast.py
venv/bin/python test_safety.py
venv/bin/python test_standby.py
```

## 5. Wake-up plumbing (hooks + cron)

The bot only writes job files; Muse workers do the answering. Two hooks
and one scheduled task connect them:

1. **Inbox hook** — register `hooks/discord-inbox-watch.sh` as a Muse
   hook polling every **5 seconds**. It wakes a worker only when
   `data/inbox/` has jobs no live standby agent covers (see
   `standby_wait.py check`), returns stuck `processing/` jobs to the
   inbox after 30 minutes, and suppresses duplicate wakes for 120
   seconds. Edit the `GATEWAY=` path at the top if your gateway lives
   elsewhere.
2. **Watchdog hook** — register `hooks/discord-gateway-watch.sh` polling
   every **60 seconds**. It restarts a dead or wedged gateway via
   `install-service.sh`, stays silent while healthy, and stops restarting
   if the token was rejected until `.env` changes. Edit its path
   constants to match your install.
3. **Cron backstop** — create a Muse scheduled task running every
   **5 minutes** whose body is [worker-prompt.md](worker-prompt.md) with
   the `{{PLACEHOLDERS}}` filled in (gateway dir, bot ID, guild ID,
   notify channel ID). Standby agents (worker-prompt.md, "Standby
   loop") are the fast path and the hook wakes cold workers for
   uncovered threads; the cron guarantees nothing waits forever and
   checks for pending Muse approval cards each run, pinging the
   notify channel once per card — set `NOTIFY_CHANNEL_ID` in `.env`
   to a channel you actually watch. The card itself still resolves in
   the Muse app. (A 1-minute cron also works, but it cold-starts an
   agent 1,440 times a day mostly to find an empty inbox; that is the
   token burn the standby path exists to remove.)

The worker prompt is the contract: claim job → mirror thread to a side
chat → answer → write exactly one outbox file. Do not trim its
idempotency or mirror-session sections.

## 6. Verify end to end

First run the self-check; every PROBLEM line carries its fix:

```bash
venv/bin/python doctor.py
venv/bin/python doctor.py --wait-mention 600   # then mention the bot
```

1. In Discord, mention the bot in a channel. Expect 👀 within a second
   and a new thread ("New chat with Muse" until the worker titles it).
2. Wait for the reply in the thread (first job cold-starts a worker;
   tens of seconds is normal). Expect ✅ on your original message.
3. Reply inside the thread without mentioning — it should answer again,
   faster this time: the first run arms a standby agent for the thread.
4. Send three short messages in a row — expect one combined answer.
5. Send `/help` — the bot answers directly, without waking Muse.
6. Check the queues: `data/inbox/` empty, your job in `data/outbox_done/`.

If 👀 appears but no reply: check the cron/hook actually ran and read the
worker's result; the job file in `data/inbox/` or `data/processing/`
shows where it stopped. If no 👀: check `data/gateway.log` for the
`online as` line and that your user ID is in `ALLOWED_USER_IDS`.

## 7. Optional: proactive reports

```bash
venv/bin/python send_channel.py <channel_or_thread_id> 'Report text'
venv/bin/python send_channel.py <channel_or_thread_id> --file report.md
```

Useful from scheduled tasks. Outgoing text passes the same secret scan as
replies; a match is refused, never sent.

## Troubleshooting

- **Bot online, messages empty** → MESSAGE CONTENT INTENT is off (step 1.3).
- **Installer exits 2** → token or intent rejected; service stopped on
  purpose. Fix `.env`/portal, re-run installer.
- **Disconnects** → normal in moderation; discord.py reconnects, the bot
  fail-fast exits after 120s wedged so systemd restarts it, and the
  watchdog is the backstop. Check `data/gateway.log` before intervening.
- **Duplicate replies** → should be impossible (sent-ledger +
  `enforce_nonce`). If seen, preserve `data/gateway.log` and the job IDs
  and report it as a bug.
- **403 Missing Access in catchup log** → private channels the bot cannot
  see. Expected noise, not an incident.
- **Anything else** → run `venv/bin/python doctor.py` first; it checks
  config, queues, log state, and the service, with fixes.
