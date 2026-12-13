# Changelog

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
