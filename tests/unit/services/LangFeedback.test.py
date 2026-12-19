import asyncio
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.interfaces.commands.lang import LangCommand as lang
from src.interfaces.commands.meal.MealCommand import MealCommands


@pytest.mark.parametrize(
    "signal", ["cmd_fallback", "ignored_then_retry", "wrong_response"]
)
async def test_meal_replies_while_feedback_is_committing(monkeypatch, signal):
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    db = MagicMock()
    workers = []

    @contextmanager
    def slow_session():
        workers.append(threading.get_ident())
        yield db
        loop.call_soon_threadsafe(started.set)
        release.wait(timeout=5)

    monkeypatch.setattr(lang, "get_db_session", slow_session)
    monkeypatch.setattr(lang, "LangService", MagicMock())
    bot = MagicMock()
    bot.get_command.return_value = None
    cog = lang.LangCommand(bot, MagicMock())
    cog._enabled_channels, cog._cache_loaded = {2}, True
    message = MagicMock(id=4, content="!정보", created_at=datetime.now())
    message.guild.id, message.channel.id = 1, 2
    message.author.id, message.author.bot = 3, False

    if signal == "wrong_response":
        bot.user.id = message.author.id
        cog._track_reply(message.id, "질문")
        reaction = MagicMock(message=message, emoji=lang.WRONG_EMOJI)
        listener = cog.on_reaction_add(reaction, MagicMock(bot=False, id=5))
    else:
        if signal == "ignored_then_retry":
            message.content = "다시 시도"
            cog._last_ignored[2] = {3: message.created_at - timedelta(seconds=1)}
            cog.lang_service.process_message = AsyncMock(
                return_value={"content": "IGNORE"}
            )
        listener = cog.on_message(message)

    task = asyncio.create_task(listener)
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert workers[0] != threading.get_ident()
        assert not cog._last_ignored.get(2) and not cog._reply_map

        meal = MealCommands(bot, MagicMock())
        meal._get_meal = AsyncMock(return_value={"title": "점심", "menu": "밥"})
        ctx = MagicMock(content="!밥", reply=AsyncMock())
        ctx.channel.id, ctx.author.bot = 2, False
        bot.get_command.return_value = MagicMock(cog_name=meal.qualified_name)
        await cog.on_message(ctx)
        await meal.meal.callback(meal, ctx)
        ctx.reply.assert_awaited_once()
        assert not task.done()
    finally:
        release.set()
        await task

    db.add.assert_called_once()
    feedback = db.add.call_args.args[0]
    assert feedback.signal == signal
    assert feedback.parsed_action == "signal"
    assert feedback.user_id == (5 if signal == "wrong_response" else 3)
    assert feedback.label == ("wrong" if signal == "wrong_response" else None)
