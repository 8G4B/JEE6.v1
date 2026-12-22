import asyncio
import gc
import logging
import socket

import aiohttp
import discord

logger = logging.getLogger(__name__)

# Leave room for scheduling jitter before aiohttp discards an idle connection.
_IDLE_SECONDS = 120
_KEEPALIVE_SECONDS = 150


async def start_discord(bot: discord.Client, token: str) -> None:
    """Keep a REST connection available for the first reply after a quiet spell."""
    loop = asyncio.get_running_loop()
    last_request = loop.time()

    async def record_activity(session, context, params):
        nonlocal last_request
        # WebSocket and CDN traffic use different connections.
        if str(params.url).startswith(f"{discord.http.Route.BASE}/"):
            last_request = loop.time()

    async def keep_warm():
        await bot.wait_until_ready()
        # Startup objects (cogs, caches, discord.py state) live for the whole
        # process. Freezing them keeps a full collection from rescanning them,
        # which would otherwise stall the event loop for tens of milliseconds.
        gc.collect()
        gc.freeze()
        while not bot.is_closed():
            delay = last_request + _IDLE_SECONDS - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            try:
                # Use discord.py's own session and rate limiter. Ordinary bot
                # traffic postpones this GET, and replies never wait for it.
                await bot.http.get_gateway()
            except Exception:
                logger.debug("Discord 연결 유지 실패", exc_info=True)
            await asyncio.sleep(_IDLE_SECONDS)

    # discord.py 2.3.2 takes ownership at static_login. The outer context also
    # closes the connector if startup fails before the HTTP session is created.
    async with aiohttp.TCPConnector(
        limit=0,
        family=socket.AF_INET,
        keepalive_timeout=_KEEPALIVE_SECONDS,
        ttl_dns_cache=300,
    ) as connector, bot:
        bot.http.connector = connector
        trace = bot.http.http_trace or aiohttp.TraceConfig()
        trace.on_request_end.append(record_activity)
        bot.http.http_trace = trace
        task = asyncio.create_task(keep_warm(), name="discord-rest-keep-warm")
        try:
            await bot.start(token)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
