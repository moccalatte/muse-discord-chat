# UPDATING.md — update muse-discord-chat

This guide is written for a Muse agent to execute with its user. The goal:
the new release running, with nothing of the user's lost. An update never
repeats SETUP.md — `.env`, hooks, cron, and runtime state stay as they are,
and the user does nothing in Discord.

## What belongs to the user (never overwrite)

- `.env` (token and config)
- `data/` — queues, sessions, ledgers, log, attachments
- `venv/` and `wheelhouse/` (rebuilt by the installer when needed)
- Registered hooks and the cron job (only their scripts may be refreshed)
- Any local edits to tracked files (see step 2)

## Steps

1. **Look before touching.** In the gateway directory:
   `cat VERSION`, `git status --porcelain`, `git fetch --tags`, then read
   the target release's `CHANGELOG.md` entry. Tell the user what changes.
2. **Local modifications?** If `git status` shows edits to tracked files,
   show the user what they changed and what the update touches. Back up
   first: `tar czf ../gateway-pre-update-$(date +%Y%m%d).tar.gz --exclude=venv --exclude=data .`
3. **Apply.** `git checkout <tag>` (e.g. `v0.2.0`). On conflict, stop and
   go through it file by file with the user — never force.
4. **Refresh the plumbing.** Re-copy `hooks/*.sh` to `~/hooks/scripts/`
   if they changed (keep the `$HOME`-based paths). If `worker-prompt.md`
   changed, update the cron job body to match, preserving the user's
   language and mirror-chat rules.
5. **Restart and verify.** `./install-service.sh` (it rebuilds the venv
   if needed and verifies a fresh `online as` log line), then
   `venv/bin/python doctor.py`. All checks should pass.
6. **Report.** Tell the user the version now running (`cat VERSION`) and
   anything that needs their attention. If the update came from the
   bot's update DM, that notice will not repeat for this version.

## Rollback

`git checkout <previous-tag>` then `./install-service.sh`. Config and
state are untouched by updates, so rollback is the same two commands.
