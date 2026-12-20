"""send_channel.py — send a proactive message to a Discord channel.

Used by Muse to send notifications / reports to a channel without
waiting for a mention. The token is read from .env (chmod 600).

Examples:
  venv/bin/python send_channel.py 123456789012345678 'Report text'
  venv/bin/python send_channel.py 123456789012345678 --file report.md
Never hardcode a channel ID in this script.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import urllib.parse
from pathlib import Path

import discord

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge  # noqa: E402

BASE = Path(__file__).resolve().parent
ENV = bridge.load_dotenv(BASE / ".env")
TOKEN = ENV.get("DISCORD_BOT_TOKEN", "")


def _proxy_url() -> str | None:
    raw = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
    if not raw:
        return None
    u = urllib.parse.urlparse(raw)
    if not u.hostname:
        return None
    return f"{u.scheme or 'http'}://{u.hostname}:{u.port or 3128}"


async def main():
    parser = argparse.ArgumentParser(description="Send a proactive message to a Discord channel")
    parser.add_argument("channel_id", type=int, help="Target channel ID")
    parser.add_argument("text", nargs="?", default="", help="Message text")
    parser.add_argument("--file", dest="file", default=None, help="Send a file's contents as the text")
    args = parser.parse_args()

    if not TOKEN:
        print("DISCORD_BOT_TOKEN is empty in .env", file=sys.stderr)
        raise SystemExit(1)
    text = args.text
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    if not text.strip():
        print("no text to send", file=sys.stderr)
        raise SystemExit(1)
    # Same secret scan as bot.py: never send a secret pattern (tokens
    # etc.) to Discord, even through the proactive path.
    hit = bridge.scan_secrets([("text", text)], TOKEN)
    if hit:
        print(f"held by secret scan: secret pattern detected in {hit} (value not shown)",
              file=sys.stderr)
        raise SystemExit(1)

    intents = discord.Intents.default()
    client = discord.Client(intents=intents, proxy=_proxy_url(), proxy_auth=None)
    outcome: dict = {}

    @client.event
    async def on_ready():
        try:
            channel = client.get_channel(args.channel_id)
            if channel is None:
                channel = await client.fetch_channel(args.channel_id)
            chunks = bridge.split_message(text)
            for chunk in chunks:
                await channel.send(
                    chunk,
                    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False),
                )
            print(f"sent to channel {args.channel_id} ({len(chunks)} messages)")
        except Exception as exc:
            # Record, do not raise SystemExit here: inside an event
            # handler it can be swallowed and the process exits 0,
            # making callers believe the notice was sent.
            outcome["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            await client.close()

    await client.start(TOKEN)
    if "error" in outcome:
        print(f"send failed: {outcome['error']}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
