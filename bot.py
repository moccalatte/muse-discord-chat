"""bot.py — Discord I/O only for the Muse gateway.

This bot calls no model or AI of any kind. The brain is Muse, running
through separate cron/hook workers and communicating via JSON file
queues in data/ (inbox -> processing -> outbox). The split is deliberate.

Flow:
  message in -> (burst: wait for 8s of quiet, max 30s, merge fragments)
  -> write data/inbox/<job_id>.json (atomic, + last 8 messages as history)
  Muse worker claims it -> data/processing/ -> does the work
  -> writes data/outbox/<job_id>.json with status "ready"
  -> bot polls every 5 seconds, secret-scans, sends to Discord
     (deterministic nonce + dedup ledger: one job = one reply)
  -> data/outbox_done/ (failure -> data/outbox_failed/ + reason)

Security: only users in ALLOWED_USER_IDS are processed. The token is
read from .env (chmod 600) and never written to the log. Replies
containing secret patterns (tokens etc.) are held by the secret scan
and never sent. Dedup, enforce_nonce, secret scan, and burst
coalescing are tuned for private allowlist use (no community-style
owner-power nonce binding).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord.ext import tasks

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge  # noqa: E402

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
INBOX = DATA / "inbox"
PROCESSING = DATA / "processing"
OUTBOX = DATA / "outbox"
OUTBOX_DONE = DATA / "outbox_done"
OUTBOX_FAILED = DATA / "outbox_failed"
ATTACHMENTS = DATA / "attachments"
CONTROL = DATA / "control"
CONTROL_DONE = DATA / "control_done"
SESSIONS_FILE = DATA / "sessions.json"
PROCESSED_FILE = DATA / "processed_ids.json"
SENT_LEDGER_FILE = DATA / "sent_ledger.json"
RENAMED_FILE = DATA / "renamed_threads.json"
SIDECHAT_MAP_FILE = DATA / "sidechat_map.json"
UPDATE_NOTICE_FILE = DATA / "update_notice.json"
VERSION_FILE = BASE / "VERSION"
LOG_FILE = DATA / "gateway.log"

for _d in (INBOX, PROCESSING, OUTBOX, OUTBOX_DONE, OUTBOX_FAILED,
           ATTACHMENTS, CONTROL, CONTROL_DONE):
    _d.mkdir(parents=True, exist_ok=True)

# --- logging ----------------------------------------------------------------

logger = logging.getLogger("muse-gateway")
logger.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
_fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
_fh.setFormatter(_fmt)
logger.addHandler(_fh)
_sh = logging.StreamHandler()
_sh.setFormatter(_fmt)
logger.addHandler(_sh)


# --- discord.py logging (log_handler=None used to be a blind spot) ----------
# discord.py internals (connect/resume/session invalidated/ratelimit) go
# to gateway.log at INFO. DEBUG is not used: every packet and heartbeat
# ack would be logged, far too noisy. Each reconnect attempt is logged
# explicitly in on_connect/on_disconnect/on_resumed below.
_discord_logger = logging.getLogger("discord")
_discord_logger.setLevel(logging.INFO)
if _fh not in _discord_logger.handlers:
    _discord_logger.addHandler(_fh)


def log(level: str, msg: str) -> None:
    getattr(logger, level)(msg)


# --- config -----------------------------------------------------------------

ENV = bridge.load_dotenv(BASE / ".env")
TOKEN = ENV.get("DISCORD_BOT_TOKEN", "")
ALLOWED_USER_IDS = {
    int(x) for x in ENV.get("ALLOWED_USER_IDS", "").split(",") if x.strip().isdigit()
}
GUILD_ID = int(ENV["GUILD_ID"]) if ENV.get("GUILD_ID", "").isdigit() else None
NOTIFY_CHANNEL_ID = (
    int(ENV["NOTIFY_CHANNEL_ID"]) if ENV.get("NOTIFY_CHANNEL_ID", "").isdigit() else None
)
# Update notice: check GitHub releases and DM the owner once per new
# version. Set UPDATE_CHECK=0 in .env to disable; UPDATE_REPO overrides
# the repository checked (owner/name).
UPDATE_CHECK = ENV.get("UPDATE_CHECK", "1") != "0"
# Presence/status shown under the bot's name in Discord. Override with
# BOT_STATUS in .env; set it empty for no status at all.
BOT_STATUS = ENV.get("BOT_STATUS", "👀 @mention me — for complete guidance type /help").strip()
UPDATE_REPO = ENV.get("UPDATE_REPO", "moccalatte/muse-discord-chat")

HELP_TEXT = (
    "**Muse — help**\n"
    "How to use:\n"
    "• Mention me in a channel → I create a thread; keep chatting there, no need to mention me again.\n"
    "• In a thread or DM, just write — I will reply.\n"
    "• Send several messages in a row — I wait until you are done, then reply once.\n"
    "• Send a file (PDF, etc.) — I read it.\n"
    "• Taking a while? After ~3 minutes I post a short \"still working\" note so you know Muse is on it.\n"
    "Reactions:\n"
    "• 👀 = your message was received and is being processed\n"
    "• ✅ = the reply has been sent\n"
    "• ❌ = failed; check the error message in the thread\n"
    "Commands:\n"
    "• /help — show this help\n"
    "• /new — archive this thread and start a new session\n"
    "• /done — close the session and archive the thread"
)

ERROR_TEXT = (
    "Sorry, your reply failed to send from the gateway ({reason}). "
    "Please try again, or mention me once more. If it keeps failing, check the gateway log."
)

# Fail-fast: normal reconnects recover within 58s (176 measured). If the
# bot has connected before and then stays disconnected >120s without
# READY/resume, the process exits so systemd Restart=always recovers it —
# faster than the watchdog (180s threshold + 60s poll). The watchdog
# remains the backstop if this loop itself wedges.
FAIL_FAST_AFTER_SECONDS = 120

# Burst coalescing: rapid-fire
# messages from the same person in the same channel merge into one job.
# Wait for 8 seconds of quiet, but no more than 30 seconds from the first
# fragment. Worker startup alone takes ~60 seconds, so the extra 8
# seconds are unnoticeable, and the reply is far more coherent than
# answering each fragment separately.
BURST_QUIET_SECONDS = 8
BURST_MAX_SECONDS = 30

# Context history: the last 8 messages before the trigger ride along in
# the job JSON (text truncated to 300 chars).
HISTORY_LIMIT = 8
HISTORY_TEXT_MAX = 300

# Typing indicator + "still working" notice: the bot shows typing while
# Muse works. If no reply has arrived after STILL_WORKING_AFTER_SECONDS
# (default 3 minutes), the bot posts one short, casual notice in the
# thread so people know Muse is still on it instead of staring at a
# silent thread wondering whether it died. Set STILL_WORKING_SECONDS=0
# in .env to disable the notice; any other value changes the delay.
# Typing itself stops after TYPING_MAX_SECONDS; 👀 remains the marker
# for very long tasks.
def _still_working_seconds() -> int:
    raw = ENV.get("STILL_WORKING_SECONDS", "180").strip()
    return int(raw) if raw.isdigit() else 180


STILL_WORKING_AFTER_SECONDS = _still_working_seconds()
TYPING_MAX_SECONDS = 1800  # 30-minute cap; the notice fires long before
STILL_WORKING_MESSAGES = (
    "🛠️ Still on it — Muse is chewing through this one, hang tight…",
    "🧠 Brain's cooking, not frozen. Give it a little longer…",
    "⏳ Still working on it — good answers take a sec, hang tight!",
    "🔍 Digging into it… Muse hasn't forgotten you, promise.",
    "☕ Taking a bit longer than usual — still on the case!",
    "🐢 Slow and steady… Muse is still working on your request.",
)

# Extracted attachment text is capped at this size in the job JSON (the
# full file remains at local_path / extracted_text_path).
EXTRACT_TEXT_MAX = 10000


def _to_discord_embeds(embeds_raw: list) -> list:
    """Convert API-format embed dicts (from the worker) to discord.Embed.
    discord.py does not accept raw dicts in send()/reply()."""
    out = []
    for raw in embeds_raw or []:
        if not isinstance(raw, dict):
            continue
        color = raw.get("color")
        try:
            color = discord.Color(int(color)) if color is not None else None
        except (TypeError, ValueError):
            color = None
        emb = discord.Embed(
            title=raw.get("title") or None,
            description=raw.get("description") or None,
            color=color,
        )
        footer = (raw.get("footer") or {}).get("text")
        if footer:
            emb.set_footer(text=footer)
        author = (raw.get("author") or {}).get("name")
        if author:
            emb.set_author(name=author)
        for field in raw.get("fields") or []:
            if not isinstance(field, dict):
                continue
            emb.add_field(
                name=str(field.get("name") or "")[:256] or "\u200b",
                value=str(field.get("value") or "")[:1024] or "\u200b",
                inline=bool(field.get("inline", False)),
            )
        out.append(emb)
    return out


class PermanentFail(Exception):
    """A send failure that must not be retried."""


# --- state (sessions.json, processed_ids.json) -------------------------------

def _read_state(path: Path, default):
    return bridge.read_json(path, default)


def _update_state(path: Path, default, mutate):
    return bridge.atomic_update_json(path, default, mutate)


def _is_processed(message_id: int) -> bool:
    return str(message_id) in _read_state(PROCESSED_FILE, [])


def _mark_processed(message_id: int) -> None:
    def mutate(ids):
        ids = [str(i) for i in (ids or [])]
        if str(message_id) not in ids:
            ids.append(str(message_id))
        return ids[-2000:]  # cap 2000 ID
    _update_state(PROCESSED_FILE, [], mutate)


# Dedup ledger. Two
# workers waking at once once replied to the same job twice because the
# worker-side outbox_done check raced. This bot-side ledger is
# deterministic: a job that has been sent is never sent again, no matter
# who writes the second outbox file.
def _already_sent(job_id: str) -> bool:
    return str(job_id) in _read_state(SENT_LEDGER_FILE, [])


def _mark_sent(job_id: str) -> None:
    def mutate(ids):
        ids = [str(i) for i in (ids or [])]
        if str(job_id) not in ids:
            ids.append(str(job_id))
        return ids[-2000:]  # cap 2000 ID
    _update_state(SENT_LEDGER_FILE, [], mutate)


def _get_session(thread_id: int):
    return _read_state(SESSIONS_FILE, {}).get(str(thread_id))


def _save_session(thread_id: int, info: dict) -> None:
    def mutate(sessions):
        sessions[str(thread_id)] = info
        return sessions
    _update_state(SESSIONS_FILE, {}, mutate)


def _delete_session(thread_id: int) -> None:
    def mutate(sessions):
        sessions.pop(str(thread_id), None)
        return sessions
    _update_state(SESSIONS_FILE, {}, mutate)


# Rename-once ledger. A thread/forum-post title is set exactly once, on
# the first job; after that the title belongs to the user organizing
# their forum, and later renames only disturb that organization.
# Workers used to rename on every judged topic change (observed: 31
# renames across 12 threads, one thread renamed 11 times), so the rule
# is enforced here deterministically, not left to worker judgment:
# the first rename control file for a thread applies, later ones are
# skipped and logged. /new creates a new thread_id, which naturally
# earns its own single rename.
def _seed_renamed_threads() -> list:
    """One-time migration, only when renamed_threads.json is absent:
    every thread already renamed (control_done history) or already
    mirrored with a topic (sidechat_map) counts as renamed, so the
    fix stops further renames immediately. Never re-seed afterwards:
    a new thread enters sidechat_map before its first rename, and
    re-seeding would wrongly mark it renamed before it is titled."""
    seeded: set[str] = set()
    for path in CONTROL_DONE.glob("rename-*.json"):
        data = bridge.read_json(path, None)
        if isinstance(data, dict) and data.get("thread_id"):
            seeded.add(str(data["thread_id"]))
    sidechat_map = bridge.read_json(SIDECHAT_MAP_FILE, {})
    if isinstance(sidechat_map, dict):
        seeded.update(str(tid) for tid in sidechat_map.keys())
    result = sorted(seeded)
    bridge.atomic_write_json(RENAMED_FILE, result)
    log("info", f"renamed_threads seeded with {len(result)} already-titled "
                "thread(s); titles are now set once per thread")
    return result


def _renamed_threads() -> list:
    if not RENAMED_FILE.exists():
        return _seed_renamed_threads()
    data = _read_state(RENAMED_FILE, [])
    return [str(i) for i in data] if isinstance(data, list) else []


def _already_renamed(thread_id) -> bool:
    return str(thread_id) in _renamed_threads()


def _mark_renamed(thread_id) -> None:
    _renamed_threads()  # ensure the one-time seed exists first
    def mutate(ids):
        ids = [str(i) for i in (ids or [])]
        if str(thread_id) not in ids:
            ids.append(str(thread_id))
        return ids
    _update_state(RENAMED_FILE, [], mutate)


# --- egress proxy ------------------------------------------------------------
# Some hosts can only reach the internet through an egress proxy (direct
# 443 blocked). The proxy needs no auth; if the env carries userinfo,
# strip it — never write proxy credentials to the log.

def _proxy_config() -> tuple[str | None, None]:
    raw = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
    if not raw:
        return None, None
    u = urllib.parse.urlparse(raw)
    if not u.hostname:
        return None, None
    clean = f"{u.scheme or 'http'}://{u.hostname}:{u.port or 3128}"
    return clean, None


PROXY_URL, _PROXY_AUTH = _proxy_config()


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = []
    for piece in version.strip().lstrip("v").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


# --- bot ---------------------------------------------------------------------

class GatewayBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # required; toggle in the portal (4014 if missing)
        super().__init__(intents=intents, proxy=PROXY_URL, proxy_auth=_PROXY_AUTH)
        self.typing_tasks: dict[str, asyncio.Task] = {}
        # Pending bursts per (target_channel_id, author_id).
        self.bursts: dict[tuple[int, int], dict] = {}
        self._catchup_running = False
        self._ever_connected = False
        self._disconnected_since: datetime | None = None

    # -- lifecycle ------------------------------------------------------------

    async def setup_hook(self) -> None:
        self.poll_queues.start()
        self.fail_fast_watch.start()
        self.gap_repair.start()
        if UPDATE_CHECK:
            self.update_check.start()

    async def on_ready(self):
        self._ever_connected = True
        self._disconnected_since = None
        log("info", f"online as {self.user} (id={self.user.id}), guilds={[g.name for g in self.guilds]}")
        if BOT_STATUS:
            await self.change_presence(
                activity=discord.CustomActivity(name=BOT_STATUS[:128])
            )
            log("info", f"presence set: {BOT_STATUS[:128]}")
        asyncio.create_task(self._catchup())

    async def on_connect(self):
        log("info", "gateway connect (websocket connected, waiting for READY/resume)")

    async def on_resumed(self):
        self._ever_connected = True
        self._disconnected_since = None
        log("info", "gateway session resumed")

    async def on_disconnect(self):
        if self._ever_connected and self._disconnected_since is None:
            self._disconnected_since = datetime.now(timezone.utc)
        log("warning", "gateway disconnect (will reconnect automatically)")

    # -- incoming messages -----------------------------------------------------

    async def on_message(self, message: discord.Message):
        try:
            await self.process_message(message)
        except Exception as exc:  # never let the handler die silently
            log("error", f"on_message failed msg={message.id}: {type(exc).__name__}: {exc}")

    async def process_message(self, message: discord.Message, burst: bool = True):
        if message.author.bot:
            return  # ignore ourselves and other bots
        if message.author.id not in ALLOWED_USER_IDS:
            return  # allowlist is mandatory: without it anyone could use the bot
        if _is_processed(message.id):
            return

        content = message.content or ""
        stripped = content.strip()
        channel = message.channel
        is_dm = isinstance(channel, discord.DMChannel)
        is_thread = isinstance(channel, discord.Thread)
        is_forum = bool(
            is_thread and channel.parent is not None
            and isinstance(channel.parent, discord.ForumChannel)
        )
        mentioned = self.user in message.mentions

        # /help is answered DIRECTLY by the bot, never via the inbox.
        if stripped == "/help" or stripped.startswith("/help "):
            _mark_processed(message.id)
            try:
                await self._reply_or_send(message, HELP_TEXT)
            except Exception as exc:
                log("error", f"/help failed msg={message.id}: {exc}")
            return

        command = None
        if stripped == "/new" or stripped.startswith("/new "):
            command = "new"
        elif stripped == "/done" or stripped.startswith("/done "):
            command = "done"

        # Determine target + kind.
        kind: str | None = None
        target = None
        thread_id: int | None = None
        if is_dm:
            kind = "dm"
            target = channel
        elif is_thread and _get_session(channel.id) is not None:
            kind = "forum_post" if is_forum else "thread_msg"
            target = channel
            thread_id = channel.id
        elif mentioned and not is_thread:
            # Mentioned in a channel -> create a thread from that message as the session.
            kind = "mention"
            thread = await self._create_session_thread(message)
            if thread is None:
                target = channel  # fallback: process in the channel itself
            else:
                target = thread
                thread_id = thread.id
        elif mentioned and is_thread:
            # Mentioned inside a thread that is not a session yet -> adopt it.
            kind = "forum_post" if is_forum else "thread_msg"
            target = channel
            thread_id = channel.id
            _save_session(channel.id, {
                "channel_id": channel.parent_id or channel.id,
                "guild_id": message.guild.id if message.guild else None,
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
            # Do NOT rename an adopted thread/forum post here. The bot has
            # no brain: naming it after the raw prompt just truncates the
            # prompt at 100 chars, which reads terribly. The worker (Muse)
            # renames it to a short, concise English title on the first job
            # via a control rename file; until then the starter title stays.
        elif is_forum:
            return  # do not butt into forum chatter that is not for us
        else:
            return  # not for us

        # Commands are not burst-coalesced. Flush any pending burst first
        # so job order stays correct (a normal message then /done must not swap).
        if command is not None:
            await self._flush_burst((target.id, message.author.id))
            await self._write_job(message, kind, command, target, thread_id)
            return
        if burst:
            await self._add_to_burst(message, kind, target, thread_id)
            return
        await self._write_job(message, kind, None, target, thread_id)

    async def _write_job(self, message, kind, command, target, thread_id,
                         fragments=None, attachments=None, reacted=False):
        job_id = str(message.id)
        if attachments is None:
            attachments = await self._download_attachments(message, job_id)
        if fragments and len(fragments) > 1:
            content = "\n".join(f["content"] for f in fragments if f["content"])
        else:
            content = message.content or ""
        history = await self._fetch_history(message.channel, message.id)
        job = {
            "job_id": job_id,
            "kind": kind,
            "command": command,
            "content": content,
            "author_id": message.author.id,
            "author_name": getattr(message.author, "display_name", None) or message.author.name,
            "channel_id": target.id,
            "thread_id": thread_id,
            "trigger_channel_id": message.channel.id,
            "trigger_message_id": message.id,
            "guild_id": message.guild.id if message.guild else None,
            "attachments": attachments,
            "history": history,
            "burst_fragments": fragments if fragments and len(fragments) > 1 else None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        bridge.atomic_write_json(INBOX / f"{job_id}.json", job)
        _mark_processed(message.id)
        if fragments:
            for frag in fragments:
                _mark_processed(frag["message_id"])
        log("info", f"inbox job={job_id} kind={kind} command={command} author={message.author.id} "
                    f"thread={thread_id} attachments={len(attachments)} "
                    f"fragments={len(fragments) if fragments else 1}")
        if not reacted:
            try:
                await message.add_reaction("👀")
            except Exception as exc:
                log("warning", f"react 👀 failed msg={message.id}: {exc}")
            self._start_typing(job_id, target)

    # -- burst coalescing -----------------------------------------------------
    # Fragments are NOT marked processed until the job is written: if the
    # bot dies mid-burst, startup catchup replays the fragments. If the job
    # is written but the bot dies before marking, the replay produces the
    # same job_id and the dedup ledger suppresses the second reply.

    async def _add_to_burst(self, message, kind, target, thread_id):
        key = (target.id, message.author.id)
        burst = self.bursts.get(key)
        if burst is not None and message.id in burst["fragment_ids"]:
            return  # gateway replay; never duplicate the same fragment
        attachments = await self._download_attachments(message, str(message.id))
        if burst is None:
            burst = {
                "first": message,
                "kind": kind,
                "target": target,
                "thread_id": thread_id,
                "fragments": [],
                "fragment_ids": set(),
                "attachments": [],
                "started_at": time.monotonic(),
                "timer": None,
            }
            self.bursts[key] = burst
            try:
                await message.add_reaction("👀")
            except Exception as exc:
                log("warning", f"react 👀 failed msg={message.id}: {exc}")
            self._start_typing(str(message.id), target)
        burst["fragments"].append({
            "message_id": message.id,
            "content": message.content or "",
            "timestamp": message.created_at.isoformat() if message.created_at else None,
        })
        burst["fragment_ids"].add(message.id)
        burst["attachments"].extend(attachments)
        if burst["timer"] is not None and not burst["timer"].done():
            burst["timer"].cancel()
        elapsed = time.monotonic() - burst["started_at"]
        wait = max(0.5, min(BURST_QUIET_SECONDS, BURST_MAX_SECONDS - elapsed))
        burst["timer"] = asyncio.create_task(self._burst_timer(key, wait))
        log("info", f"burst fragment msg={message.id} target={target.id} "
                    f"total={len(burst['fragments'])} flush_in={wait:.0f}s")

    async def _burst_timer(self, key, wait: float):
        try:
            await asyncio.sleep(wait)
        except asyncio.CancelledError:
            return
        await self._flush_burst(key)

    async def _flush_burst(self, key):
        burst = self.bursts.pop(key, None)
        if burst is None:
            return
        timer = burst.get("timer")
        if timer is not None and not timer.done() and timer is not asyncio.current_task():
            timer.cancel()
        await self._write_job(
            burst["first"], burst["kind"], None, burst["target"],
            burst["thread_id"], fragments=burst["fragments"],
            attachments=burst["attachments"], reacted=True,
        )

    async def _fetch_history(self, channel, before_id: int) -> list[dict]:
        """Last 8 messages before the trigger (context for the worker).
        A history failure must never fail the job."""
        out: list[dict] = []
        try:
            async for msg in channel.history(
                    limit=HISTORY_LIMIT, before=discord.Object(id=before_id)):
                out.append({
                    "id": msg.id,
                    "author": getattr(msg.author, "display_name", None) or msg.author.name,
                    "author_id": msg.author.id,
                    "bot": msg.author.bot,
                    "text": (msg.content or "")[:HISTORY_TEXT_MAX],
                    "ts": msg.created_at.isoformat() if msg.created_at else None,
                })
        except Exception as exc:
            log("warning", f"history failed channel={channel.id}: {exc}")
            return []
        out.reverse()  # oldest-first
        return out

    async def _reply_or_send(self, message: discord.Message, text: str):
        nonce = bridge.make_nonce(f"help-{message.id}")
        try:
            return await message.reply(text, nonce=nonce, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False))
        except discord.NotFound:
            return await message.channel.send(text, nonce=nonce, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False))

    # Placeholder name for a thread the bot creates from a channel mention.
    # Deliberately NOT derived from the prompt: truncating a long prompt at
    # 100 chars makes an ugly title, and the bot cannot summarize or
    # translate. The worker renames the thread to a short, concise English
    # title on the first job (control rename file); if that never happens,
    # a clean placeholder beats a mangled prompt.
    PLACEHOLDER_THREAD_NAME = "New chat with Muse"

    async def _create_session_thread(self, message: discord.Message):
        name = self.PLACEHOLDER_THREAD_NAME
        thread = None
        for duration in (10080, 1440):  # 10080 needs boost tier 2; fallback 1 day
            try:
                thread = await message.create_thread(
                    name=name, auto_archive_duration=duration
                )
                break
            except discord.HTTPException as exc:
                log("warning", f"create_thread duration={duration} failed msg={message.id}: {exc}")
                thread = None
        if thread is None:
            return None
        try:
            await thread.join()
        except Exception as exc:
            log("warning", f"join thread {thread.id} failed: {exc}")
        _save_session(thread.id, {
            "channel_id": message.channel.id,
            "guild_id": message.guild.id if message.guild else None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        log("info", f"session thread created id={thread.id} name={thread.name!r} from msg={message.id}")
        return thread

    async def _download_attachments(self, message: discord.Message, job_id: str) -> list[dict]:
        out: list[dict] = []
        for i, att in enumerate(message.attachments):
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(att.filename).name) or f"file_{i}"
            local = ATTACHMENTS / f"{job_id}_{i}_{safe}"
            entry = {
                "filename": att.filename,
                "size": att.size,
                "content_type": att.content_type,
                "local_path": str(local),
            }
            try:
                # Cap downloads: an unbounded save lets one huge file
                # fill the disk. The job still goes through with an
                # error entry the worker can explain.
                if att.size and att.size > 100 * 1024 * 1024:
                    raise ValueError(
                        f"attachment too large ({att.size // (1024*1024)} MiB > 100 MiB cap)")
                await att.save(local)
                log("info", f"attachment downloaded job={job_id} file={att.filename} size={att.size}")
                await self._enrich_attachment(entry, local)
            except Exception as exc:
                entry["local_path"] = None
                entry["error"] = f"{type(exc).__name__}: {exc}"
                log("error", f"attachment download failed job={job_id} file={att.filename}: {exc}")
            out.append(entry)
        return out

    async def _enrich_attachment(self, entry: dict, local: Path) -> None:
        """Extract document text / video frames so the worker can
        read attachment contents directly. Failures here must never fail
        the job."""
        try:
            name = (entry.get("filename") or "").lower()
            ctype = (entry.get("content_type") or "").lower()
            if name.endswith(".pdf") or ctype == "application/pdf":
                text = await self._pdftotext(local)
                if text:
                    txt_path = local.with_suffix(local.suffix + ".txt")
                    txt_path.write_text(text, encoding="utf-8", errors="ignore")
                    entry["extracted_text_path"] = str(txt_path)
                    entry["extracted_text"] = text[:EXTRACT_TEXT_MAX]
            elif name.endswith(".docx"):
                text = bridge.extract_docx_text(local)
                if text:
                    entry["extracted_text"] = text[:EXTRACT_TEXT_MAX]
            elif ctype.startswith("text/") or name.endswith(
                    (".txt", ".md", ".csv", ".json", ".log")):
                text = local.read_text(encoding="utf-8", errors="ignore")
                if text:
                    entry["extracted_text"] = text[:EXTRACT_TEXT_MAX]
            elif ctype.startswith("video/") or name.endswith(
                    (".mp4", ".mov", ".webm", ".gif", ".mkv")):
                frames = await self._video_frames(local)
                if frames:
                    entry["frames"] = frames
        except Exception as exc:
            log("warning", f"enrich attachment failed {entry.get('filename')}: {exc}")

    async def _pdftotext(self, local: Path) -> str:
        try:
            proc = await asyncio.create_subprocess_exec(
                "pdftotext", "-layout", str(local), "-",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            return out.decode("utf-8", "ignore")
        except Exception as exc:
            log("warning", f"pdftotext failed {local.name}: {exc}")
            return ""

    async def _video_frames(self, local: Path) -> list[str]:
        """Sample video/GIF frames via ffmpeg (max 4 frames, width <=1024)."""
        duration = 0.0
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "csv=p=0", str(local),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            duration = float(out.decode().strip() or 0)
        except Exception:
            duration = 0.0
        if duration > 2:
            stamps = [duration * f for f in (0.1, 0.4, 0.7, 0.95)]
        else:
            stamps = [0.0]
        frames: list[str] = []
        for i, ts in enumerate(stamps):
            frame_path = local.with_name(f"{local.stem}_frame{i}.jpg")
            try:
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-v", "error", "-ss", f"{ts:.2f}",
                    "-i", str(local), "-frames:v", "1",
                    "-vf", "scale='min(1024,iw)':-2", str(frame_path),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL)
                await asyncio.wait_for(proc.communicate(), timeout=30)
                if frame_path.exists() and frame_path.stat().st_size > 0:
                    frames.append(str(frame_path))
            except Exception as exc:
                log("warning", f"video frame failed {local.name}@{ts:.1f}s: {exc}")
        return frames

    # -- typing indicator ------------------------------------------------------

    def _start_typing(self, job_id: str, target) -> None:
        async def typing_loop():
            started = time.monotonic()
            notice_done = not STILL_WORKING_AFTER_SECONDS
            while True:
                elapsed = time.monotonic() - started
                if elapsed >= TYPING_MAX_SECONDS and notice_done:
                    return
                if (OUTBOX_DONE / f"{job_id}.json").exists() or (OUTBOX_FAILED / f"{job_id}.json").exists():
                    return
                if not notice_done and elapsed >= STILL_WORKING_AFTER_SECONDS:
                    notice_done = True
                    # A ready outbox means the reply is about to land;
                    # a "still working" notice right before it is noise.
                    if not (OUTBOX / f"{job_id}.json").exists():
                        try:
                            await target.send(
                                random.choice(STILL_WORKING_MESSAGES),
                                nonce=bridge.make_nonce(f"still-{job_id}"),
                                allowed_mentions=discord.AllowedMentions(
                                    everyone=False, roles=False),
                            )
                            log("info", f"still-working notice sent job={job_id} "
                                        f"after {elapsed:.0f}s")
                        except Exception as exc:
                            log("warning", f"still-working notice failed "
                                           f"job={job_id}: {exc}")
                    continue
                # Wake up in time to send the notice on schedule instead
                # of up to 9 seconds late.
                nap = 9
                if not notice_done:
                    nap = min(9, max(0.1, STILL_WORKING_AFTER_SECONDS - elapsed))
                try:
                    async with target.typing():
                        await asyncio.sleep(nap)
                except asyncio.CancelledError:
                    raise
                except (discord.Forbidden, discord.NotFound):
                    return  # target gone or no access; typing will never work
                except Exception:
                    await asyncio.sleep(5)
        task = asyncio.create_task(typing_loop())
        self.typing_tasks[job_id] = task

    def _stop_typing(self, job_id: str) -> None:
        task = self.typing_tasks.pop(job_id, None)
        if task is not None and not task.done():
            task.cancel()

    # -- catchup: startup + periodic gap repair --------------------------------------------------------

    async def _catchup(self, hours: int = 3, cap: int = 20, quiet: bool = False):
        # Startup catchup replays messages that arrived while offline.
        # The same scan runs every 10 minutes over the last hour (gap
        # repair): a websocket can drop silently without a disconnect
        # event, and the REST scan repairs the gap. processed_ids dedup
        # makes re-scanning safe; a message caught mid-burst produces the
        # same job_id, which the sent ledger absorbs.
        if self._catchup_running:
            return
        self._catchup_running = True
        try:
            await self._catchup_inner(hours, cap, quiet)
        finally:
            self._catchup_running = False

    async def _catchup_inner(self, hours: int, cap: int, quiet: bool):
        await asyncio.sleep(2)  # let the guild cache settle
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        done = 0
        try:
            for guild in self.guilds:
                for channel in guild.text_channels:
                    if done >= cap:
                        break
                    try:
                        async for msg in channel.history(limit=30, after=cutoff, oldest_first=True):
                            if done >= cap:
                                break
                            if msg.author.bot or msg.author.id not in ALLOWED_USER_IDS:
                                continue
                            if _is_processed(msg.id):
                                continue
                            if self.user in msg.mentions and msg.thread is None:
                                await self.process_message(msg, burst=False)
                                done += 1
                    except discord.Forbidden:
                        continue  # private channel we cannot read; expected, stay quiet
                    except Exception as exc:
                        log("warning", f"catchup channel {channel.id} failed: {exc}")
                # Active threads incl. forum posts: a forum post tagging
                # the bot while it was offline is not a text channel and
                # not yet a session, so without this scan it was missed
                # forever. Session threads are handled below.
                sessions = _read_state(SESSIONS_FILE, {})
                for thread in guild.threads:
                    if done >= cap:
                        break
                    if str(thread.id) in sessions:
                        continue
                    try:
                        async for msg in thread.history(limit=20, after=cutoff, oldest_first=True):
                            if done >= cap:
                                break
                            if msg.author.bot or msg.author.id not in ALLOWED_USER_IDS:
                                continue
                            if _is_processed(msg.id):
                                continue
                            if self.user in msg.mentions:
                                await self.process_message(msg, burst=False)
                                done += 1
                    except discord.Forbidden:
                        continue
                    except Exception as exc:
                        log("warning", f"catchup thread {thread.id} failed: {exc}")
            # New messages in session threads.
            for thread_id in list(_read_state(SESSIONS_FILE, {}).keys()):
                if done >= cap:
                    break
                thread = self.get_channel(int(thread_id))
                if thread is None:
                    try:
                        thread = await self.fetch_channel(int(thread_id))
                    except Exception:
                        continue
                try:
                    async for msg in thread.history(limit=20, after=cutoff, oldest_first=True):
                        if done >= cap:
                            break
                        if msg.author.bot or msg.author.id not in ALLOWED_USER_IDS:
                            continue
                        if _is_processed(msg.id):
                            continue
                        await self.process_message(msg, burst=False)
                        done += 1
                except Exception as exc:
                    log("warning", f"catchup thread {thread_id} failed: {exc}")
            # DMs that arrived while offline.
            for ch in list(self.private_channels):
                if done >= cap:
                    break
                if not isinstance(ch, discord.DMChannel):
                    continue
                if ch.recipient is None or ch.recipient.id not in ALLOWED_USER_IDS:
                    continue
                try:
                    async for msg in ch.history(limit=20, after=cutoff, oldest_first=True):
                        if done >= cap:
                            break
                        if msg.author.bot or _is_processed(msg.id):
                            continue
                        await self.process_message(msg, burst=False)
                        done += 1
                except Exception as exc:
                    log("warning", f"catchup DM {ch.id} failed: {exc}")
        except Exception as exc:
            log("error", f"catchup failed: {exc}")
        if done or not quiet:
            log("info", f"catchup done, {done} messages processed "
                        f"(last {hours} hour(s), max {cap})")

    # -- queue polling -----------------------------------------------------------

    @tasks.loop(seconds=5)
    async def poll_queues(self):
        await self._poll_outbox()
        await self._poll_control()

    @poll_queues.before_loop
    async def _before_poll(self):
        await self.wait_until_ready()

    # -- fail-fast when reconnect wedges -------------------------------------

    @tasks.loop(seconds=10)
    async def fail_fast_watch(self):
        try:
            self._check_fail_fast()
        except SystemExit:
            raise
        except Exception as exc:
            log("error", f"fail_fast_watch failed: {type(exc).__name__}: {exc}")

    @fail_fast_watch.before_loop
    async def _before_fail_fast(self):
        await self.wait_until_ready()

    @tasks.loop(minutes=10)
    async def gap_repair(self):
        try:
            await self._catchup(hours=1, cap=20, quiet=True)
        except Exception as exc:
            log("warning", f"gap repair failed: {type(exc).__name__}: {exc}")

    @gap_repair.before_loop
    async def _before_gap_repair(self):
        await self.wait_until_ready()

    @tasks.loop(hours=6)
    async def update_check(self):
        try:
            await self._check_for_update()
        except Exception as exc:
            log("warning", f"update check failed: {type(exc).__name__}: {exc}")

    @update_check.before_loop
    async def _before_update_check(self):
        await self.wait_until_ready()
        await asyncio.sleep(300)  # first check 5 minutes after startup

    async def _check_for_update(self):
        # Persist the last check time: without it every restart checks
        # again 5 minutes after boot, and frequent restarts burn the
        # unauthenticated GitHub rate limit (observed HTTP 403s), after
        # which no update notice can ever get through.
        state = _read_state(UPDATE_NOTICE_FILE, {})
        if not isinstance(state, dict):
            state = {}
        try:
            last_check = float(state.get("last_check") or 0)
        except (TypeError, ValueError):
            last_check = 0
        if time.time() - last_check < 6 * 3600:
            return
        state["last_check"] = int(time.time())
        bridge.atomic_write_json(UPDATE_NOTICE_FILE, state)
        try:
            current = VERSION_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            return  # no VERSION file: nothing to compare against
        import aiohttp  # discord.py dependency

        url = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                url,
                proxy=PROXY_URL,
                headers={"Accept": "application/vnd.github+json",
                         "User-Agent": "muse-discord-chat"},
            ) as resp:
                if resp.status != 200:
                    log("warning", f"update check: GitHub returned {resp.status}"
                                   + (" (rate limited; will retry in 6h)"
                                      if resp.status in (403, 429) else ""))
                    return
                release = await resp.json()
        latest = str(release.get("tag_name", "")).lstrip("v")
        if not latest or _version_tuple(latest) <= _version_tuple(current):
            return
        if state.get("notified") == latest:
            return  # already told the owner about this version
        owner_id = sorted(ALLOWED_USER_IDS)[0]
        user = self.get_user(owner_id) or await self.fetch_user(owner_id)
        await user.send(
            f"**muse-discord-chat v{latest} is out** (you run v{current}).\n"
            f"{release.get('html_url', '')}\n"
            "To update, send this to your Muse:\n"
            "```text\n"
            "Update muse-discord-chat by following UPDATING.md in the gateway directory.\n"
            "```"
        )
        state["notified"] = latest
        bridge.atomic_write_json(UPDATE_NOTICE_FILE, state)
        log("info", f"update notice sent: v{current} -> v{latest}")

    def _check_fail_fast(self) -> bool:
        """True if fail-fast triggered (process exits). Also used by unit tests."""
        if not self._ever_connected or self._disconnected_since is None:
            return False
        elapsed = (datetime.now(timezone.utc) - self._disconnected_since).total_seconds()
        if elapsed <= FAIL_FAST_AFTER_SECONDS:
            return False
        log("critical", f"fail-fast: disconnected {elapsed:.0f}s without reconnect "
                        f"(> {FAIL_FAST_AFTER_SECONDS}s), exiting so systemd restarts")
        try:
            _fh.flush()
        except Exception:
            pass
        os._exit(1)
        return True  # unreachable; for clarity

    async def _poll_outbox(self):
        for path in sorted(OUTBOX.glob("*.json")):
            try:
                await self._send_outbox(path)
            except Exception as exc:
                log("error", f"outbox {path.name} unexpected failure: {type(exc).__name__}: {exc}")

    async def _poll_control(self):
        for path in sorted(CONTROL.glob("*.json")):
            job_id = path.stem
            try:
                data = bridge.read_json(path, None)
                if not isinstance(data, dict):
                    raise ValueError("control JSON is corrupt / not an object")
                result = await self._apply_control(data)
                log("info", f"control {path.name} applied: {data.get('action')} ({result})")
            except Exception as exc:
                log("error", f"control {path.name} failed: {type(exc).__name__}: {exc}")
            finally:
                # Each file is processed at most once, including failed/corrupt ones.
                try:
                    os.replace(path, CONTROL_DONE / path.name)
                except OSError as exc:
                    log("error", f"control {path.name} could not be moved to control_done: {exc}")

    async def _apply_control(self, data: dict) -> str:
        action = data.get("action")
        thread_id = data.get("thread_id")
        if not thread_id:
            raise ValueError("control without thread_id")
        if action == "rename" and _already_renamed(thread_id):
            # Titles are set once per thread (see rename-once ledger).
            # Not an error: the file is consumed to control_done so a
            # worker that still emits topic-change renames cannot
            # disturb a forum the user has organized.
            log("info", f"rename skipped thread={thread_id}: already titled "
                        "once, keeping the existing title")
            return "rename skipped, already titled once"
        thread = self.get_channel(int(thread_id))
        if thread is None:
            try:
                thread = await self.fetch_channel(int(thread_id))
            except discord.NotFound:
                _delete_session(int(thread_id))
                raise PermanentFail("target gone (10003/10008), session deleted")
        if action == "rename":
            name = str(data.get("name") or "")[:100]
            if not name:
                raise ValueError("rename without a name")
            try:
                await thread.edit(name=name)
            except discord.Forbidden as exc:
                log("error", f"rename thread {thread_id} 50013/Forbidden, not retrying: {exc}")
                raise PermanentFail("rename rejected (50013)")
            except discord.NotFound:
                _delete_session(int(thread_id))
                raise PermanentFail("target gone (10003/10008), session deleted")
            # Mark only after Discord accepted the rename: a rejected
            # first rename must not burn the thread's one title.
            _mark_renamed(thread_id)
            return f"renamed to {name!r}"
        elif action == "archive":
            try:
                await thread.edit(archived=True)
            except discord.Forbidden as exc:
                log("error", f"archive thread {thread_id} 50013/Forbidden, not retrying: {exc}")
                raise PermanentFail("archive rejected (50013)")
            except discord.NotFound:
                _delete_session(int(thread_id))
                raise PermanentFail("target gone (10003/10008), session deleted")
            return "archived"
        else:
            raise ValueError(f"unknown control action: {action!r}")

    # -- sending the outbox ------------------------------------------------------

    async def _send_outbox(self, path: Path):
        job_id = path.stem
        # Dedup ledger: an already-sent job is never sent again, even if
        # a second worker writes the same outbox file later.
        if _already_sent(job_id):
            log("warning", f"duplicate outbox suppressed job={job_id} (already in sent ledger)")
            self._stop_typing(job_id)
            try:
                os.replace(path, OUTBOX_DONE / path.name)
            except OSError as exc:
                log("error", f"duplicate outbox {path.name} could not be moved: {exc}")
            return
        job = bridge.read_json(path, None)
        if not isinstance(job, dict):
            await self._fail_outbox(path, job_id, job, "outbox JSON is corrupt")
            return
        if job.get("status") != "ready":
            await self._fail_outbox(path, job_id, job, f"status is not ready: {job.get('status')!r}")
            return
        content = job.get("content") or ""
        embeds_raw = job.get("embeds") or []
        files_raw = job.get("files") or []
        # Malformed shapes must fail the outbox once, not raise here and
        # be retried every 5 seconds forever (the poll loop only logs).
        if not isinstance(content, str):
            content = str(content)
        if not isinstance(embeds_raw, list) or not isinstance(files_raw, list):
            await self._fail_outbox(path, job_id, job, "embeds/files is not a list")
            return
        embeds_raw = [e for e in embeds_raw if isinstance(e, dict)]
        files_raw = [f for f in files_raw if isinstance(f, dict)]
        target_raw = job.get("target_channel_id") or job.get("thread_id")
        if target_raw is not None and not str(target_raw).isdigit():
            await self._fail_outbox(path, job_id, job,
                                    f"target_channel_id is not a numeric id: {target_raw!r}")
            return
        if not content and not embeds_raw and not files_raw:
            await self._fail_outbox(path, job_id, job, "outbox payload is empty (no text/embed/file)")
            return

        # Secret scan: a reply
        # containing a secret pattern is held whole — never sent, never
        # silently altered. Its failure record is redacted so the secret
        # is not stored either.
        scan_texts = [("content", content)]
        for i, emb in enumerate(embeds_raw):
            if not isinstance(emb, dict):
                continue
            scan_texts.append((f"embeds[{i}].title", emb.get("title") or ""))
            scan_texts.append((f"embeds[{i}].description", emb.get("description") or ""))
            scan_texts.append((f"embeds[{i}].footer", (emb.get("footer") or {}).get("text") or ""))
            scan_texts.append((f"embeds[{i}].author", (emb.get("author") or {}).get("name") or ""))
            for j, field in enumerate(emb.get("fields") or []):
                if isinstance(field, dict):
                    scan_texts.append((f"embeds[{i}].fields[{j}].name", field.get("name") or ""))
                    scan_texts.append((f"embeds[{i}].fields[{j}].value", field.get("value") or ""))
        for i, f in enumerate(files_raw):
            if isinstance(f, dict):
                scan_texts.append((f"files[{i}].filename", f.get("filename") or ""))
        hit = bridge.scan_secrets(scan_texts, TOKEN)
        if hit:
            log("error", f"secret scan held job={job_id} location={hit} (value not logged)")
            await self._fail_outbox(
                path, job_id, job,
                f"reply held by secret scan (secret pattern detected in {hit})",
                redact=True)
            return

        target_id = job.get("target_channel_id") or job.get("thread_id")
        target = self.get_channel(int(target_id)) if target_id else None
        if target is None and target_id:
            try:
                target = await self.fetch_channel(int(target_id))
            except discord.NotFound:
                if job.get("thread_id"):
                    _delete_session(int(job["thread_id"]))
                await self._fail_outbox(path, job_id, job, "target gone (10003/10008), session deleted")
                return
            except Exception as exc:
                await self._fail_outbox(path, job_id, job, f"target could not be fetched: {exc}")
                return
        if target is None:
            await self._fail_outbox(path, job_id, job, "target_channel_id is empty")
            return

        # Archived target thread: unarchive first (locked -> fail).
        if isinstance(target, discord.Thread) and target.archived:
            if target.locked:
                await self._fail_outbox(path, job_id, job, "target thread is archived and locked")
                return
            try:
                await target.edit(archived=False)
                log("info", f"thread {target.id} unarchived for job={job_id}")
            except Exception as exc:
                await self._fail_outbox(path, job_id, job, f"could not unarchive thread: {exc}")
                return

        guild = getattr(target, "guild", None)
        tier = guild.premium_tier if guild is not None else 0
        limit_bytes = bridge.guild_file_limit_bytes(tier)

        # Prepare files: check existence + size, max 10 per message.
        file_groups: list[list[discord.File]] = []
        try:
            files: list[discord.File] = []
            for f in files_raw:
                local = f.get("local_path")
                if not local or not Path(local).exists():
                    raise PermanentFail(f"reply file does not exist: {f.get('filename')}")
                if Path(local).stat().st_size > limit_bytes:
                    raise PermanentFail(
                        f"file {f.get('filename')} exceeds the {limit_bytes // (1024*1024)} MiB upload limit (tier {tier})"
                    )
                # Scan small file CONTENTS too, not just the filename:
                # attaching a copy of a secrets file must be held the
                # same way secret-bearing text is.
                if Path(local).stat().st_size <= 2 * 1024 * 1024:
                    body = Path(local).read_bytes().decode("utf-8", "ignore")
                    hit = bridge.scan_secrets(
                        [(f"files content {f.get('filename')}", body)], TOKEN)
                    if hit:
                        raise PermanentFail(
                            "reply file held by secret scan "
                            f"(secret pattern detected in {hit})")
                files.append(discord.File(local, filename=f.get("filename") or Path(local).name))
            for i in range(0, len(files), bridge.MAX_FILES_PER_MESSAGE):
                file_groups.append(files[i:i + bridge.MAX_FILES_PER_MESSAGE])
        except PermanentFail as exc:
            await self._fail_outbox(path, job_id, job, str(exc))
            return

        embeds = _to_discord_embeds(bridge.fit_embeds(embeds_raw))
        chunks = bridge.split_message(content) if content else []
        # Assemble send parts: text + embeds in the first part, files spread out.
        parts: list[dict] = []
        if chunks:
            for i, chunk in enumerate(chunks):
                parts.append({
                    "content": chunk,
                    "embeds": embeds if i == 0 else [],
                    "files": file_groups[i] if i < len(file_groups) else [],
                })
        else:
            for i, group in enumerate(file_groups):
                parts.append({
                    "content": None,
                    "embeds": embeds if i == 0 else [],
                    "files": group,
                })
        if not parts and embeds:
            parts.append({"content": None, "embeds": embeds, "files": []})
        if not parts:
            await self._fail_outbox(path, job_id, job, "outbox payload is empty after preparation")
            return

        trigger_channel_id = job.get("trigger_channel_id")
        trigger_message_id = job.get("trigger_message_id")
        reply_first = bool(
            trigger_message_id and trigger_channel_id
            and int(trigger_channel_id) == int(target.id)
        )

        try:
            for idx, part in enumerate(parts):
                is_first = idx == 0
                if is_first and reply_first:
                    await self._send_with_healing(
                        target, part, job_id, idx, reply_to=int(trigger_message_id)
                    )
                else:
                    await self._send_with_healing(target, part, job_id, idx, reply_to=None)
        except PermanentFail as exc:
            await self._fail_outbox(path, job_id, job, str(exc))
            return
        except Exception as exc:
            await self._fail_outbox(path, job_id, job, f"{type(exc).__name__}: {exc}")
            return

        _mark_sent(job_id)
        os.replace(path, OUTBOX_DONE / path.name)
        log("info", f"outbox sent job={job_id} target={target.id} parts={len(parts)}")
        self._stop_typing(job_id)
        # On success: remove 👀, add ✅ on the trigger message.
        if trigger_message_id and trigger_channel_id:
            try:
                trig_channel = self.get_channel(int(trigger_channel_id))
                if trig_channel is None:
                    trig_channel = await self.fetch_channel(int(trigger_channel_id))
                trig = await trig_channel.fetch_message(int(trigger_message_id))
                try:
                    await trig.remove_reaction("👀", self.user)
                except Exception:
                    pass
                await trig.add_reaction("✅")
            except Exception as exc:
                log("warning", f"✅ reaction failed job={job_id}: {exc}")

    async def _send_with_healing(self, target, part: dict, job_id: str, index: int,
                                 reply_to: int | None):
        """Send one part with self-healing (max 1 retry per kind):
        50035 -> trim embeds + split text, retry once;
        429 -> wait retry_after (max 60s), retry once;
        50001/50013/50007/40005/413 -> permanent failure;
        10003/10008 -> delete session + fail.
        Deterministic nonce per job+part (enforce_nonce): an ambiguous
        retry never creates a duplicate message on Discord."""
        content = part.get("content")
        embeds = part.get("embeds") or []
        files = part.get("files") or []
        nonce = bridge.make_nonce(job_id, index)
        mentions = discord.AllowedMentions(everyone=False, roles=False)
        tried_50035 = False
        tried_429 = False
        while True:
            try:
                if reply_to is not None:
                    trig = await target.fetch_message(reply_to)
                    return await trig.reply(
                        content, embeds=embeds, files=files or None,
                        nonce=nonce, allowed_mentions=mentions,
                    )
                return await target.send(
                    content, embeds=embeds or None, files=files or None,
                    nonce=nonce, allowed_mentions=mentions,
                )
            except discord.NotFound:
                if reply_to is not None:
                    # Trigger message deleted -> send normally.
                    log("warning", f"reply failed (trigger deleted) job={job_id}, sending normally")
                    reply_to = None
                    continue
                raise PermanentFail("target gone (10003/10008)")
            except discord.HTTPException as exc:
                code = getattr(exc, "code", None)
                status = getattr(exc, "status", None)
                if code in (10003, 10008) or status == 404:
                    raise PermanentFail("target gone (10003/10008)")
                if code in (50001, 50013):
                    raise PermanentFail(f"no access/permission ({code}), do not retry")
                if code == 50007:
                    raise PermanentFail("DMs closed (50007)")
                if code in (40005, 413):
                    raise PermanentFail(f"file too large ({code})")
                if status == 429 and not tried_429:
                    tried_429 = True
                    wait = min(float(getattr(exc, "retry_after", 5) or 5), 60)
                    log("warning", f"429 job={job_id}, waiting {wait:.1f}s then retrying once")
                    await asyncio.sleep(wait)
                    continue
                if code == 50035 and not tried_50035:
                    tried_50035 = True
                    log("warning", f"50035 job={job_id}, trimming embeds + splitting text then retrying once")
                    embeds = []
                    if content and len(content) > 1500:
                        # Send EVERY chunk: keeping only the first 1500
                        # chars silently dropped the rest of the reply.
                        chunks = bridge.split_message(content, 1500)
                        sent = None
                        for heal_idx, chunk in enumerate(chunks):
                            sent = await target.send(
                                chunk,
                                files=files or None if heal_idx == 0 else None,
                                nonce=bridge.make_nonce(
                                    f"{job_id}-{index}-heal", heal_idx),
                                allowed_mentions=mentions,
                            )
                        return sent
                    content = content[:1500] if content else content
                    continue
                raise PermanentFail(f"HTTP {status} code={code}: {exc}")

    async def _fail_outbox(self, path: Path, job_id: str, job, reason: str,
                           redact: bool = False):
        log("error", f"outbox failed job={job_id}: {reason}")
        self._stop_typing(job_id)
        if redact:
            # Secret scan: never store the secret-bearing reply body in
            # outbox_failed; failure metadata only.
            failed = {"job_id": job_id}
        else:
            failed = dict(job) if isinstance(job, dict) else {"job_id": job_id}
        failed["error"] = reason
        failed["status"] = "failed"
        failed["failed_at"] = datetime.now(timezone.utc).isoformat()
        bridge.atomic_write_json(OUTBOX_FAILED / f"{job_id}.json", failed)
        try:
            os.unlink(path)
        except OSError:
            pass
        # NEVER stay silent: react ❌ + post an error notice in the thread.
        target_id = (job or {}).get("target_channel_id") or (job or {}).get("thread_id")
        trig_channel_id = (job or {}).get("trigger_channel_id")
        trig_msg_id = (job or {}).get("trigger_message_id")
        if trig_msg_id and trig_channel_id:
            try:
                ch = self.get_channel(int(trig_channel_id)) or await self.fetch_channel(int(trig_channel_id))
                trig = await ch.fetch_message(int(trig_msg_id))
                await trig.add_reaction("❌")
            except Exception as exc:
                log("warning", f"❌ reaction failed job={job_id}: {exc}")
        if target_id:
            try:
                target = self.get_channel(int(target_id)) or await self.fetch_channel(int(target_id))
                await target.send(ERROR_TEXT.format(reason=reason),
                                  allowed_mentions=discord.AllowedMentions(everyone=False, roles=False))
            except Exception as exc:
                log("error", f"error notice failed job={job_id}: {exc}")


def main():
    if not TOKEN:
        log("error", "DISCORD_BOT_TOKEN is empty in .env — bot cannot start")
        raise SystemExit(1)
    if not ALLOWED_USER_IDS:
        log("error", "ALLOWED_USER_IDS is empty in .env — bot cannot start")
        raise SystemExit(1)
    log("info", f"starting gateway: allowlist={sorted(ALLOWED_USER_IDS)} guild={GUILD_ID} proxy={'yes' if PROXY_URL else 'no'}")
    bot = GatewayBot()
    try:
        bot.run(TOKEN, log_handler=None)
    except discord.LoginFailure:
        # Token rejected: restarting will not help. Log it clearly so the
        # installer/watchdog stops restarting and wakes the agent.
        log("critical", "token rejected by Discord (LoginFailure) — fix .env / reset the token in the portal")
        raise SystemExit(1)
    except discord.PrivilegedIntentsRequired:
        log("critical", "intent rejected by Discord (PrivilegedIntentsRequired) — enable MESSAGE CONTENT INTENT in the portal")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
