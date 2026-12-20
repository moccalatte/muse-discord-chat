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


async def test_thread_titles():
    # The bot must never turn a raw prompt into a thread/forum title:
    # truncating at 100 chars produced mangled titles. New threads get a
    # clean placeholder; the worker renames to a short English title.
    assert bot.GatewayBot.PLACEHOLDER_THREAD_NAME == "New chat with Muse"
    assert not hasattr(bot.GatewayBot, "_thread_name_from_prompt")
    assert not hasattr(bot.GatewayBot, "_rename_adopted_thread")

    # A thread created from a channel mention uses the placeholder, even
    # for a long prompt.
    created = {}

    class FakeThread:
        id = 42
        name = None

        async def join(self):
            pass

    class FakeMessage:
        id = 7
        guild = None
        channel = type("C", (), {"id": 9})()
        content = ("<@123> cron muse usecases masih jalan kan? pindahin ke "
                   "thread discord ini aja kedepannya, saya mau pensiunkan "
                   "channel lama")

        async def create_thread(self, name=None, auto_archive_duration=None):
            created["name"] = name
            return FakeThread()

    b = bot.GatewayBot()
    with mock.patch.object(bot, "log"), \
            mock.patch.object(bot, "_save_session"):
        thread = await b._create_session_thread(FakeMessage())
    assert thread is not None
    assert created["name"] == "New chat with Muse", created
    print("OK thread titles: placeholder only, prompt never becomes title")


async def test_still_working():
    # After the delay with no reply, exactly one casual notice is posted;
    # a ready outbox (reply about to land) or STILL_WORKING_SECONDS=0
    # means no notice at all.
    class FakeTyping:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class FakeTarget:
        def __init__(self):
            self.sent = []

        def typing(self):
            return FakeTyping()

        async def send(self, content, **kwargs):
            self.sent.append(content)

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        dirs = {name: base / name for name in ("outbox", "done", "failed")}
        for d in dirs.values():
            d.mkdir()
        patches = [
            mock.patch.object(bot, "log"),
            mock.patch.object(bot, "OUTBOX", dirs["outbox"]),
            mock.patch.object(bot, "OUTBOX_DONE", dirs["done"]),
            mock.patch.object(bot, "OUTBOX_FAILED", dirs["failed"]),
            mock.patch.object(bot, "STILL_WORKING_AFTER_SECONDS", 1),
            mock.patch.object(bot, "TYPING_MAX_SECONDS", 60),
        ]
        for p in patches:
            p.start()
        try:
            b = bot.GatewayBot()
            # 1. No reply within the delay -> one notice, never two.
            target = FakeTarget()
            b._start_typing("job1", target)
            await asyncio.sleep(2.5)
            assert len(target.sent) == 1, target.sent
            assert target.sent[0] in bot.STILL_WORKING_MESSAGES
            b._stop_typing("job1")
            # 2. Reply already ready before the delay -> silence.
            (dirs["outbox"] / "job2.json").write_text("{}")
            target = FakeTarget()
            b._start_typing("job2", target)
            await asyncio.sleep(1.8)
            assert target.sent == [], target.sent
            b._stop_typing("job2")
            # 3. Disabled -> silence.
            with mock.patch.object(bot, "STILL_WORKING_AFTER_SECONDS", 0):
                target = FakeTarget()
                b._start_typing("job3", target)
                await asyncio.sleep(1.5)
                assert target.sent == [], target.sent
                b._stop_typing("job3")
            await asyncio.sleep(0.1)
        finally:
            for p in patches:
                p.stop()
    print("OK still-working: one notice after delay, silent when reply "
          "ready or disabled")


async def test_rename_once():
    # Titles are set once per thread: first rename applies, later ones
    # are skipped (forum organization must not be disturbed). Seeding
    # marks already-renamed/mirrored threads so the fix bites at once.
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        control_done = base / "control_done"; control_done.mkdir()
        (control_done / "rename-1.json").write_text(json.dumps(
            {"action": "rename", "thread_id": 111, "name": "Old title"}))
        sidechat_map = base / "sidechat_map.json"
        sidechat_map.write_text(json.dumps(
            {"222": {"chat_id": "x", "last_topic": "Mirrored topic"}}))
        renamed_file = base / "renamed_threads.json"
        edits = []

        class FakeThread:
            def __init__(self, tid):
                self.id = tid
            async def edit(self, name=None, archived=None):
                edits.append((self.id, name, archived))

        with mock.patch.object(bot, "log"), \
                mock.patch.object(bot, "RENAMED_FILE", renamed_file), \
                mock.patch.object(bot, "CONTROL_DONE", control_done), \
                mock.patch.object(bot, "SIDECHAT_MAP_FILE", sidechat_map):
            # Seeding: control_done history + sidechat_map both count.
            assert sorted(bot._renamed_threads()) == ["111", "222"]
            assert json.loads(renamed_file.read_text()) == ["111", "222"]

            b = bot.GatewayBot()
            b.get_channel = lambda tid: FakeThread(tid)
            # Already-titled threads: skipped, no Discord edit.
            r = await b._apply_control(
                {"action": "rename", "thread_id": 111, "name": "New topic"})
            assert "skipped" in r and edits == [], (r, edits)
            # Brand-new thread: first rename applies and is recorded.
            r = await b._apply_control(
                {"action": "rename", "thread_id": 333, "name": "First title"})
            assert edits == [(333, "First title", None)], edits
            assert "333" in json.loads(renamed_file.read_text())
            # Second rename for the same thread: skipped.
            r = await b._apply_control(
                {"action": "rename", "thread_id": 333, "name": "Topic changed"})
            assert "skipped" in r and len(edits) == 1, (r, edits)
            # Archive is unaffected by the rename ledger.
            r = await b._apply_control({"action": "archive", "thread_id": 333})
            assert r == "archived" and edits[-1] == (333, None, True), edits
    print("OK rename-once: seeding (history+map), first applies, "
          "later renames skipped, archive unaffected")


def test_split_and_embeds():
    # split_message must never drop characters to fit the (i/n) marker.
    text = "x" * 1995 + " " + "y" * 100
    chunks = bridge.split_message(text)
    assert all(len(c) <= 2000 for c in chunks), [len(c) for c in chunks]
    joined = "".join(c.rsplit(" (", 1)[0] for c in chunks)
    assert joined.count("x") == 1995 and joined.count("y") == 100, joined[:50]
    long_words = " ".join(f"word{i}" for i in range(800))
    chunks = bridge.split_message(long_words)
    assert all(len(c) <= 2000 for c in chunks)
    assert "".join(c.rsplit(" (", 1)[0] for c in chunks).replace(" ", "") \
        == long_words.replace(" ", "")
    # Digit-boundary: reserving marker room can push 9 -> 10 chunks and
    # widen the marker; chunks must still stay within the limit.
    for n in (17947, 17999, 19999, 25000):
        chunks = bridge.split_message("x" * n)
        assert all(len(c) <= 2000 for c in chunks), (n, [len(c) for c in chunks])
        assert "".join(c.rsplit(" (", 1)[0] for c in chunks) == "x" * n
    # fit_embeds: the 6000 cap is per message across ALL embeds.
    fitted = bridge.fit_embeds(
        [{"title": "t", "description": "d" * 4000} for _ in range(3)])
    assert bridge.embeds_valid(fitted), sum(bridge._embed_len(e) for e in fitted)
    print("OK split/embeds: no characters lost, embed total within 6000")


def test_corrupt_state_backup():
    # A corrupt state file is preserved, not silently overwritten.
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "sessions.json"
        path.write_text("{not json")
        out = bridge.atomic_update_json(path, {}, lambda d: {**d, "1": {}})
        assert out == {"1": {}}
        backups = list(Path(td).glob("sessions.json.corrupt-*"))
        assert len(backups) == 1 and backups[0].read_text() == "{not json"
    print("OK corrupt state: original preserved as .corrupt-* backup")


async def test_malformed_outbox_and_file_scan():
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        outbox = base / "outbox"; outbox.mkdir()
        done = base / "done"; done.mkdir()
        failed = base / "failed"; failed.mkdir()
        ledger = base / "ledger.json"
        secret_file = base / "notes.txt"
        secret_file.write_text(f"the token is {FAKE_TOKEN}")
        with mock.patch.object(bot, "log"), \
                mock.patch.object(bot, "SENT_LEDGER_FILE", ledger), \
                mock.patch.object(bot, "OUTBOX_DONE", done), \
                mock.patch.object(bot, "OUTBOX_FAILED", failed), \
                mock.patch.object(bot, "TOKEN", FAKE_TOKEN):
            b = bot.GatewayBot()
            # Non-numeric target: fails once into outbox_failed instead
            # of raising and being retried every poll forever.
            bad = outbox / "901.json"
            bad.write_text(json.dumps({
                "job_id": "901", "status": "ready", "content": "hi",
                "target_channel_id": "not-a-number"}))
            await b._send_outbox(bad)
            assert not bad.exists() and (failed / "901.json").exists()
            # Secret inside an attached file's contents: held.
            leak = outbox / "902.json"
            leak.write_text(json.dumps({
                "job_id": "902", "status": "ready", "content": "see file",
                "target_channel_id": 123,
                "files": [{"local_path": str(secret_file),
                           "filename": "notes.txt"}]}))
            # Target resolution would need Discord; stub it to a thread-
            # like object so file preparation is what decides.
            class FakeTarget:
                id = 123
                guild = None
            b.get_channel = lambda tid: FakeTarget()
            await b._send_outbox(leak)
            record = json.loads((failed / "902.json").read_text())
            assert "secret scan" in record["error"], record
            assert FAKE_TOKEN not in json.dumps(record)
    print("OK malformed outbox fails once; secret in file contents held")


async def amain():
    test_secret_scan()
    test_nonce()
    test_docx()
    test_split_and_embeds()
    test_corrupt_state_backup()
    await test_ledger_and_outbox()
    await test_thread_titles()
    await test_rename_once()
    await test_malformed_outbox_and_file_scan()
    await test_still_working()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(amain())
