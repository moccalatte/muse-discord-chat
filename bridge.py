"""bridge.py — file-queue helpers for the Muse Discord gateway.

Stdlib only. Used by bot.py (Discord I/O) and as a reference by the
Muse inbox worker. Rules enforced here:

- All JSON writes are atomic: write a temp file, then os.replace().
- State shared by two processes (bot + Muse) uses file locks (fcntl).
- Verified Discord limits (never guess these):
  text max 2000 chars/message, embeds max 10/message and 6000 chars
  total/message, files max 10/message, upload limit from boost tier.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import html
import json
import os
import re
import tempfile
import time
import zipfile
from pathlib import Path

# --- Discord limits (verified) ---------------------------------------------

MAX_MESSAGE_LEN = 2000
MAX_EMBEDS_PER_MESSAGE = 10
MAX_EMBED_TOTAL = 6000
MAX_EMBED_TITLE = 256
MAX_EMBED_DESCRIPTION = 4096
MAX_EMBED_FOOTER = 2048
MAX_EMBED_AUTHOR = 256
MAX_EMBED_FIELD_NAME = 256
MAX_EMBED_FIELD_VALUE = 1024
MAX_EMBED_FIELDS = 25
MAX_FILES_PER_MESSAGE = 10

# Guild premium_tier -> MiB. Tier 0/1 = 10 MiB, tier 2 = 50 MiB,
# tier 3 = 100 MiB. Floor of 10 MiB if the tier cannot be read.
_TIER_LIMIT_MIB = {0: 10, 1: 10, 2: 50, 3: 100}


def guild_file_limit_bytes(premium_tier) -> int:
    """Per-file upload limit (bytes) from the guild boost tier at runtime."""
    try:
        mib = _TIER_LIMIT_MIB.get(int(premium_tier), 10)
    except (TypeError, ValueError):
        mib = 10
    return mib * 1024 * 1024


# --- .env -------------------------------------------------------------------

def load_dotenv(path: str | Path) -> dict[str, str]:
    """Minimal .env parser: KEY=value, ignoring comments and blank lines."""
    out: dict[str, str] = {}
    p = Path(path)
    if not p.exists():
        return out
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            out[key] = value
    return out


# --- atomic writes + locks ---------------------------------------------------

@contextlib.contextmanager
def file_lock(lock_path: str | Path):
    """Exclusive inter-process lock (fcntl) for one state file."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def atomic_write_json(path: str | Path, data) -> None:
    """Write JSON atomically (temp + os.replace) in the same directory."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: str | Path, default):
    """Read JSON; if the file is missing/corrupt return default (never crash)."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def atomic_update_json(path: str | Path, default, mutate):
    """Read + mutate + atomic write under lock. `mutate` receives and
    returns the modified dict/list. If the existing file is corrupt,
    it is preserved as <name>.corrupt-<epoch> instead of being silently
    overwritten with the default (which would lose e.g. all sessions)."""
    path = Path(path)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with file_lock(lock_path):
        data = default
        if path.exists():
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                backup = path.with_name(
                    f"{path.name}.corrupt-{int(time.time())}")
                try:
                    os.replace(path, backup)
                except OSError:
                    pass
        data = mutate(data)
        atomic_write_json(path, data)
        return data


# --- message splitting -------------------------------------------------------

def _split_hard(text: str, limit: int) -> list[str]:
    return [text[i:i + limit] for i in range(0, len(text), limit)] or [""]


def _split_plain(text: str, limit: int) -> list[str]:
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut <= 0:
            cut = rest.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(rest[:cut])
        rest = rest[cut:].lstrip("\n").lstrip(" ") if rest[cut:cut + 1] in ("\n", " ") else rest[cut:]
        if not rest:
            break
    if rest:
        chunks.append(rest)
    final: list[str] = []
    for chunk in chunks:
        final.extend(_split_hard(chunk, limit) if len(chunk) > limit else [chunk])
    return final


def split_message(text: str, limit: int = MAX_MESSAGE_LEN) -> list[str]:
    """Split text into chunks <= limit: at newlines, then spaces, then
    hard cuts. Multiple chunks get an ' (i/n)' marker and stay
    <= limit (the marker is counted). Content is never trimmed to make
    room for the marker — the split is redone with the marker width
    reserved, so no characters are lost."""
    if not text:
        return [""]
    if len(text) <= limit:
        return [text]
    chunks = _split_plain(text, limit)
    if len(chunks) == 1:
        return chunks
    # Reserve room for the widest marker, e.g. " (12/12)". Reserving
    # can itself push the chunk count across a digit boundary
    # (9 -> 10 chunks widens the marker by 2), so iterate until the
    # count — and therefore the marker width — is stable; otherwise
    # chunks can come out 1-2 chars over the limit.
    while True:
        reserve = len(f" ({len(chunks)}/{len(chunks)})")
        resplit = _split_plain(text, limit - reserve)
        if len(resplit) == len(chunks):
            chunks = resplit
            break
        chunks = resplit
    n = len(chunks)
    return [f"{chunk} ({i}/{n})" for i, chunk in enumerate(chunks, 1)]


# --- embed -------------------------------------------------------------------

def _embed_len(embed: dict) -> int:
    total = 0
    total += len(embed.get("title") or "")
    total += len(embed.get("description") or "")
    total += len((embed.get("footer") or {}).get("text") or "")
    total += len((embed.get("author") or {}).get("name") or "")
    for field in embed.get("fields") or []:
        total += len(field.get("name") or "")
        total += len(field.get("value") or "")
    return total


def _trim(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def fit_embeds(embeds) -> list[dict]:
    """Validate locally before sending; if invalid, trim
    (description, field values, footer, title) until the total is
    <= 6000. Returns embeds that satisfy the limits (max 10)."""
    if not embeds:
        return []
    out: list[dict] = []
    for raw in list(embeds)[:MAX_EMBEDS_PER_MESSAGE]:
        if not isinstance(raw, dict):
            continue
        emb: dict = {
            "title": _trim(str(raw.get("title") or ""), MAX_EMBED_TITLE) or None,
            "description": _trim(str(raw.get("description") or ""), MAX_EMBED_DESCRIPTION) or None,
            "color": raw.get("color"),
            "footer": {"text": _trim(str((raw.get("footer") or {}).get("text") or ""), MAX_EMBED_FOOTER)} if (raw.get("footer") or {}).get("text") else None,
            "author": {"name": _trim(str((raw.get("author") or {}).get("name") or ""), MAX_EMBED_AUTHOR)} if (raw.get("author") or {}).get("name") else None,
            "fields": [],
        }
        for field in (raw.get("fields") or [])[:MAX_EMBED_FIELDS]:
            if not isinstance(field, dict):
                continue
            emb["fields"].append({
                "name": _trim(str(field.get("name") or ""), MAX_EMBED_FIELD_NAME),
                "value": _trim(str(field.get("value") or ""), MAX_EMBED_FIELD_VALUE),
                "inline": bool(field.get("inline", False)),
            })
        # Trim until the total is <= 6000: description first, then
        # fields, footer, title.
        while _embed_len(emb) > MAX_EMBED_TOTAL:
            desc = emb.get("description") or ""
            if len(desc) > 100:
                emb["description"] = _trim(desc, len(desc) - 500)
                continue
            trimmed = False
            for field in emb["fields"]:
                if len(field["value"]) > 100:
                    field["value"] = _trim(field["value"], len(field["value"]) - 200)
                    trimmed = True
                    break
            if trimmed:
                continue
            footer = (emb.get("footer") or {}).get("text") or ""
            if len(footer) > 100:
                emb["footer"]["text"] = _trim(footer, len(footer) - 200)
                continue
            title = emb.get("title") or ""
            if len(title) > 10:
                emb["title"] = _trim(title, len(title) - 50)
                continue
            break
        out.append({k: v for k, v in emb.items() if v is not None and v != []})
    # Discord's 6000-char cap is per MESSAGE, summed over all embeds —
    # trimming each embed to 6000 individually still leaves an invalid
    # payload when several large embeds ride together (observed: three
    # 4000-char descriptions fitted to 12003 total). Trim across the
    # whole set, largest description first; drop trailing embeds last.
    while out and sum(_embed_len(e) for e in out) > MAX_EMBED_TOTAL:
        target = max(out, key=lambda e: len(e.get("description") or ""))
        desc = target.get("description") or ""
        if len(desc) > 100:
            target["description"] = _trim(desc, len(desc) - 500)
            continue
        trimmed = False
        for emb in out:
            for field in emb.get("fields") or []:
                if len(field["value"]) > 100:
                    field["value"] = _trim(field["value"], len(field["value"]) - 200)
                    trimmed = True
                    break
            if trimmed:
                break
        if trimmed:
            continue
        if len(out) > 1:
            out.pop()
            continue
        break
    return out


def embeds_valid(embeds) -> bool:
    """Quick check: embed count and total characters within limits."""
    if len(embeds or []) > MAX_EMBEDS_PER_MESSAGE:
        return False
    return sum(_embed_len(e) for e in (embeds or [])) <= MAX_EMBED_TOTAL


# --- dedup nonce (Discord enforce_nonce) -----------------------------------

def make_nonce(job_id: str, index: int = 0) -> str:
    """Deterministic nonce per job+part. discord.py automatically sets
    enforce_nonce=True when a nonce is given: an ambiguous send retry
    (e.g. a timeout even though the message landed) returns the same
    message from Discord instead of creating a duplicate."""
    return hashlib.sha256(f"{job_id}:{index}".encode()).hexdigest()[:25]


# --- secret scan -----------------------------------------------------------
# Before sending, every payload string is checked: the bot token in
# several forms (raw, reversed, base64, hex, squashed to alphanumeric),
# Discord-token-shaped strings, and PEM private-key headers. A hit
# cancels the whole send; it is never silently altered.

_DISCORD_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}")
_MFA_TOKEN_RE = re.compile(r"mfa\.[A-Za-z0-9_-]{84,}")
_PEM_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def _squash(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", text or "")


def scan_secrets(texts, token: str = "") -> str | None:
    """texts: iterable of (label, text). Returns the location label of
    the first hit (WITHOUT the secret value), or None if clean."""
    variants: list[str] = []
    squashed_token = ""
    if token:
        variants = [
            token,
            token[::-1],
            base64.b64encode(token.encode()).decode(),
            token.encode().hex(),
        ]
        squashed_token = _squash(token)
    for label, text in texts:
        if not text:
            continue
        text = str(text)
        for variant in variants:
            if variant and variant in text:
                return label
        if squashed_token and squashed_token in _squash(text):
            return label
        if (_DISCORD_TOKEN_RE.search(text)
                or _MFA_TOKEN_RE.search(text)
                or _PEM_RE.search(text)):
            return label
    return None


# --- document text extraction ----------------------------------------------

def extract_docx_text(path: str | Path) -> str:
    """Extract DOCX text with stdlib only (zip + word/document.xml).
    Returns "" on failure — the caller must not crash because of it."""
    try:
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml").decode("utf-8", "ignore")
    except Exception:
        return ""
    paras: list[str] = []
    for para in re.split(r"</w:p>", xml):
        texts = re.findall(r"<w:t[^>]*>(.*?)</w:t>", para, re.S)
        if texts:
            paras.append(html.unescape("".join(texts)))
    return "\n".join(paras)
