"""Unit tests for the safety features (dedup ledger, secret scan,
nonce, document extraction) — no Discord connection needed.

Run: venv/bin/python test_safety.py

Covered: secret scan (bridge), deterministic nonce, DOCX extraction,
the dedup ledger + duplicate outbox suppression, and holding
secret-pattern replies (with redacted failure records). bot.log is
mocked so the real log stays clean; all test files live in temp dirs.
"""
import asyncio
import base64
import json
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot
import bridge

FAKE_TOKEN = "MTIzNDU2Nzg5MDEyMzQ1Njc4OTA.Gabcde." + "A" * 38


def test_secret_scan():
    clean = [("content", "Hi there, the report is done. Commit abc1234, 12 files changed.")]
    assert bridge.scan_secrets(clean, FAKE_TOKEN) is None
    cases = {
        "raw token": f"here is the token {FAKE_TOKEN} ok",
        "reversed token": FAKE_TOKEN[::-1],
        "token base64": base64.b64encode(FAKE_TOKEN.encode()).decode(),
        "token hex": FAKE_TOKEN.encode().hex(),
        "squashed token": " ".join(FAKE_TOKEN.replace(".", " ")),
        "discord token shape": "MTIzNDU2Nzg5MDEyMzQ1Njc4OTA.Gabcde." + "B" * 38,
        "pem private key": "-----BEGIN RSA PRIVATE KEY-----\nMIIB...",
    }
    for name, text in cases.items():
        hit = bridge.scan_secrets([("content", text)], FAKE_TOKEN)
        assert hit == "content", f"{name}: not detected"
        assert FAKE_TOKEN not in str(hit), f"{name}: label leaks the value"
    # Correct location label for embeds.
    hit = bridge.scan_secrets(
        [("content", "safe"), ("embeds[0].description", FAKE_TOKEN)], FAKE_TOKEN)
    assert hit == "embeds[0].description", hit
    print("OK secret scan: 7 patterns caught, clean text passes, label carries no value")


def test_nonce():
    a = bridge.make_nonce("123456", 0)
    assert a == bridge.make_nonce("123456", 0), "nonce is not deterministic"
    assert a != bridge.make_nonce("123456", 1), "part nonce must differ"
    assert a != bridge.make_nonce("654321", 0), "job nonce must differ"
    assert len(a) <= 25, "Discord nonce max 25 chars"
    print("OK nonce: deterministic, differs per job/part, <=25 chars")


def test_docx():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "test.docx"
        xml = (
            '<?xml version="1.0"?><w:document><w:body>'
            "<w:p><w:r><w:t>Paragraph one &amp; two</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>Second </w:t></w:r><w:r><w:t>line</w:t></w:r></w:p>"
            "</w:body></w:document>"
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("word/document.xml", xml)
        text = bridge.extract_docx_text(path)
        assert text == "Paragraph one & two\nSecond line", repr(text)
        assert bridge.extract_docx_text(Path(td) / "missing.docx") == ""
    print("OK docx: text extraction + XML entities, corrupt file -> empty string")


async def test_ledger_and_outbox():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        ledger = td / "sent_ledger.json"
        outbox = td / "outbox"; outbox.mkdir()
        done = td / "outbox_done"; done.mkdir()
        failed = td / "outbox_failed"; failed.mkdir()
        with mock.patch.object(bot, "log"), \
                mock.patch.object(bot, "SENT_LEDGER_FILE", ledger), \
                mock.patch.object(bot, "OUTBOX_DONE", done), \
                mock.patch.object(bot, "OUTBOX_FAILED", failed):
            # Basic ledger.
            assert bot._already_sent("111") is False
            bot._mark_sent("111")
            assert bot._already_sent("111") is True
            bot._mark_sent("111")  # idempotent
            assert json.loads(ledger.read_text()) == ["111"]

            b = bot.GatewayBot()

            # Duplicate outbox for an already-sent job: suppressed,
            # moved to done, never resent.
            dup = outbox / "111.json"
            dup.write_text(json.dumps(
                {"job_id": "111", "status": "ready", "content": "hello again"}))
            await b._send_outbox(dup)
            assert not dup.exists() and (done / "111.json").exists()
            print("OK ledger: duplicate outbox suppressed without resending")

            # Secret-pattern reply: held, failure record redacted.
            bad = outbox / "222.json"
            bad.write_text(json.dumps({
                "job_id": "222", "status": "ready",
                "content": f"here is the token {FAKE_TOKEN}",
            }))
            await b._send_outbox(bad)
            record = json.loads((failed / "222.json").read_text())
            assert record["status"] == "failed"
            assert "secret scan" in record["error"], record
            assert "content" not in record, "secret body was stored!"
            assert FAKE_TOKEN not in json.dumps(record)
            print("OK outbox secret scan: held + failure record redacted")


async def test_adopted_thread_rename():
    # Prompt -> thread/forum-post title derivation.
    name = bot.GatewayBot._thread_name_from_prompt
    assert name("<@123> tes dari discord") == "tes dari discord"
    assert name("<@!123>   multi\n line  prompt ") == "multi line prompt"
    assert name("<@123>") == "Chat with Muse"
    assert len(name("x" * 200)) == 100

    class FakeThread:
        def __init__(self, thread_name, fail=False):
            self.id = 42
            self.name = thread_name
            self.fail = fail
            self.edits = []

        async def edit(self, name=None):
            if self.fail:
                raise RuntimeError("missing Manage Threads")
            self.edits.append(name)
            self.name = name

    class FakeMessage:
        content = "<@123> judul dari prompt"

    b = bot.GatewayBot()
    with mock.patch.object(bot, "log"):
        # Forum post adopted with a starter title -> renamed to prompt.
        forum_post = FakeThread("judul awal")
        await b._rename_adopted_thread(forum_post, FakeMessage())
        assert forum_post.edits == ["judul dari prompt"], forum_post.edits
        # Already named after the prompt -> no edit (rename rate limit).
        same = FakeThread("judul dari prompt")
        await b._rename_adopted_thread(same, FakeMessage())
        assert same.edits == []
        # Rename failure is swallowed; the job must still go through.
        broken = FakeThread("judul awal", fail=True)
        await b._rename_adopted_thread(broken, FakeMessage())
    print("OK adopted thread/forum rename: prompt title, no-op if same, "
          "failure swallowed")


async def amain():
    test_secret_scan()
    test_nonce()
    test_docx()
    await test_ledger_and_outbox()
    await test_adopted_thread_rename()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(amain())
