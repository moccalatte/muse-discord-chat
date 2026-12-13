"""Unit tests for fail-fast logic + discord.py logging — no Discord
connection needed.

Run: venv/bin/python test_failfast.py

Note: bot.log is mocked during the tests so fake "gateway disconnect"
lines never reach the real gateway.log (the watchdog reads those
lines). The only test line that reaches the real log is
"discord gateway log test" from the discord logger — which is exactly
the proof that the file output works.
"""
import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot


async def amain():
    with mock.patch.object(bot, "log") as mock_log:
        # 1. Discord logger configured: INFO + FileHandler to gateway.log.
        lg = logging.getLogger("discord")
        assert lg.level == logging.INFO, f"level discord logger {lg.level}"
        assert any(isinstance(h, logging.FileHandler) for h in lg.handlers), lg.handlers
        logging.getLogger("discord.gateway").info("discord gateway log test")
        size = os.path.getsize(bot.LOG_FILE)
        with open(bot.LOG_FILE, "rb") as f:
            f.seek(max(0, size - 50000))
            tail = f.read().decode("utf-8", "ignore")
        assert "discord gateway log test" in tail, "discord log did not reach gateway.log"
        print("OK 1/5 discord logger at INFO + reaches gateway.log")

        b = bot.GatewayBot()

        # 2. Never connected -> no fail-fast.
        assert b._check_fail_fast() is False
        print("OK 2/5 never connected -> safe")

        # 3. Disconnected 30s ago -> no fail-fast yet.
        b._ever_connected = True
        b._disconnected_since = datetime.now(timezone.utc) - timedelta(seconds=30)
        assert b._check_fail_fast() is False
        print("OK 3/5 disconnected 30s -> safe")

        # 4. Disconnected 130s ago -> os._exit(1) + critical log.
        b._disconnected_since = datetime.now(timezone.utc) - timedelta(seconds=130)
        with mock.patch.object(bot.os, "_exit", side_effect=SystemExit(1)) as m:
            try:
                b._check_fail_fast()
                raise AssertionError("should have exited")
            except SystemExit:
                pass
            m.assert_called_once_with(1)
        assert any(
            c.args and c.args[0] == "critical" for c in mock_log.call_args_list
        ), "critical log was not called"
        print("OK 4/5 disconnected 130s -> os._exit(1) + critical log")

        # 5. on_disconnect records the time, on_resumed clears it.
        b._ever_connected = True
        b._disconnected_since = None
        await b.on_disconnect()
        assert b._disconnected_since is not None
        assert b._check_fail_fast() is False  # just disconnected
        await b.on_resumed()
        assert b._disconnected_since is None
        assert b._check_fail_fast() is False
        print("OK 5/5 on_disconnect records, on_resumed clears")

    print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(amain())
