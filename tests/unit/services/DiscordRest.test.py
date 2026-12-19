import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from src.infrastructure.discord import rest


async def test_discord_only_warms_idle_rest_connections_and_stops_on_close(monkeypatch):
    bot = discord.Client(intents=discord.Intents.none())
    idle = rest._IDLE_SECONDS
    now = 0
    started = asyncio.Event()
    waits = asyncio.Queue()
    resume = asyncio.Event()

    async def sleep(delay):
        waits.put_nowait(delay)
        await resume.wait()
        resume.clear()

    clock = MagicMock(wraps=asyncio)
    clock.get_running_loop.return_value = SimpleNamespace(time=lambda: now)
    clock.sleep = sleep
    monkeypatch.setattr(rest, "asyncio", clock)

    async def start(token):
        bot.http.http_trace.freeze()
        bot._handle_ready()
        started.set()
        await asyncio.Event().wait()

    bot.start = start
    bot.http.get_gateway = AsyncMock(side_effect=[OSError("offline"), "ok"])
    task = asyncio.create_task(rest.start_discord(bot, "local-test"))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert await asyncio.wait_for(waits.get(), timeout=1) == idle
        assert bot.http.connector._keepalive_timeout > idle

        now = idle - 10
        activity = bot.http.http_trace.on_request_end
        api = discord.http.Route.BASE
        await activity.send(
            None, None, SimpleNamespace(url=f"{api}/channels/1/messages")
        )
        now = idle
        await activity.send(
            None, None, SimpleNamespace(url="https://cdn.discordapp.com/x")
        )
        resume.set()
        assert await asyncio.wait_for(waits.get(), timeout=1) == idle - 10
        bot.http.get_gateway.assert_not_awaited()

        # One failed keep-alive must neither stop the task nor cause a busy loop.
        now += idle - 10
        for attempt in (1, 2):
            resume.set()
            assert await asyncio.wait_for(waits.get(), timeout=1) == idle
            assert bot.http.get_gateway.await_count == attempt
            now += idle
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert bot.is_closed() and bot.http.connector.closed
    assert not any(
        t.get_name() == "discord-rest-keep-warm" for t in asyncio.all_tasks()
    )


async def test_failed_discord_startup_closes_connector():
    bot = discord.Client(intents=discord.Intents.none())
    bot.start = AsyncMock(side_effect=RuntimeError("login failed"))
    with pytest.raises(RuntimeError, match="login failed"):
        await rest.start_discord(bot, "local-test")
    assert bot.is_closed() and bot.http.connector.closed
