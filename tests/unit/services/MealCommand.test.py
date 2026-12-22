import asyncio
import importlib
import io
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from src.interfaces.commands.meal.MealCommand import MealCommands, _UploadedPhoto


def _meal_data() -> dict:
    return {
        "title": "🍚 점심",
        "menu": "- 테스트 급식",
        "cal_info": "700 Kcal",
        "date": "20260822",
        "meal_code": "2",
    }


@pytest.fixture
async def command():
    meal_command = MealCommands(MagicMock(), MagicMock())
    meal_command.meal_service._now = lambda: datetime(
        2026, 8, 22, 12, tzinfo=ZoneInfo("Asia/Seoul")
    )
    meal_command.api.get_meal_week = AsyncMock(
        return_value={"week_start": "20260817", "meals": [_meal_data()]}
    )
    image_cache = importlib.import_module(
        "src.interfaces.commands.meal.MealCommand"
    )._IMG_CACHE
    image_cache.clear()
    yield meal_command
    await meal_command.cog_unload()
    image_cache.clear()


@pytest.mark.asyncio
async def test_primary_meal_uses_the_preloaded_response(command):
    await command.meal_service._wait_for_week("20260817")
    command.api.get_meal_week.reset_mock()

    result = await command._get_meal("auto", "today", None)

    assert result == _meal_data()
    command.api.get_meal_week.assert_not_awaited()


@pytest.mark.asyncio
async def test_primary_meal_serves_stale_data_without_waiting_for_api(command):
    await command.meal_service._wait_for_week("20260817")
    command.meal_service._weeks["20260817"].expires_at = 0
    command.api.get_meal_week.reset_mock()
    command.api.get_meal_week.side_effect = RuntimeError("API unavailable")

    result = await command._get_meal("auto", "today", None)

    assert result == _meal_data()
    command.api.get_meal_week.assert_not_awaited()


@pytest.mark.asyncio
async def test_meal_image_work_does_not_delay_the_initial_reply(command):
    image_started = asyncio.Event()
    image_can_finish = asyncio.Event()

    async def attach_image(*_args):
        image_started.set()
        await image_can_finish.wait()

    command._get_meal = AsyncMock(return_value=_meal_data())
    command._attach_meal_image = attach_image
    ctx = MagicMock()
    ctx.reply = AsyncMock(return_value=MagicMock())

    await command._send_meal(ctx, "auto", "today")
    await image_started.wait()

    ctx.reply.assert_awaited_once()
    assert len(command._image_tasks) == 1

    image_can_finish.set()
    await asyncio.gather(*command._image_tasks)


async def test_concurrent_photo_lookups_share_one_request(command):
    command.api.get_meal_image = AsyncMock(
        return_value={"image_url": "https://photo.test/1"}
    )

    results = await asyncio.gather(
        *(command._get_image_url("20260822", "2") for _ in range(8))
    )

    assert results == ["https://photo.test/1"] * 8
    assert await command._get_image_url("20260822", "2") == results[0]
    command.api.get_meal_image.assert_awaited_once_with("20260822", "2")


async def test_concurrent_photos_download_and_resize_once(command, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    response = AsyncMock()
    response.status = 200
    response.__aenter__.return_value = response

    async def read(chunk_size):
        entered.set()
        await release.wait()
        yield b"source "
        yield b"image"

    response.content.iter_chunked = read
    session = MagicMock()
    session.get.return_value = response
    module = importlib.import_module("src.interfaces.commands.meal.MealCommand")
    monkeypatch.setattr(module, "get_http_session", AsyncMock(return_value=session))
    command._resize_to_jpeg = MagicMock(return_value=b"jpeg")

    requests = [
        asyncio.create_task(command._get_resized_image("https://photo.test/1"))
        for _ in range(8)
    ]
    await entered.wait()
    release.set()
    assert await asyncio.gather(*requests) == [b"jpeg"] * 8
    assert await command._get_resized_image("https://photo.test/1") == b"jpeg"
    session.get.assert_called_once()
    command._resize_to_jpeg.assert_called_once_with(b"source image")


async def test_photo_failure_keeps_the_menu_reply(command):
    command._get_meal = AsyncMock(return_value=_meal_data())
    command.api.get_meal_image = AsyncMock(side_effect=RuntimeError("photo offline"))
    ctx = MagicMock()
    ctx.reply = AsyncMock(return_value=MagicMock())
    ctx.send = AsyncMock()

    await command._send_meal(ctx, "auto", "today")
    await asyncio.gather(*command._image_tasks)

    ctx.reply.assert_awaited_once()
    ctx.send.assert_not_awaited()


async def test_photo_burst_is_bounded_while_every_menu_is_replied(command):
    release = asyncio.Event()

    async def slow_image(*_args):
        await release.wait()

    command._get_meal = AsyncMock(return_value=_meal_data())
    command._attach_meal_image = slow_image
    ctx = MagicMock()
    ctx.reply = AsyncMock(return_value=MagicMock())
    await asyncio.gather(
        *(command._send_meal(ctx, "auto", "today") for _ in range(100))
    )
    assert ctx.reply.await_count == 100
    assert len(command._image_tasks) == 8
    release.set()
    await asyncio.gather(*command._image_tasks)


async def test_uploaded_photo_is_included_in_the_first_reply_without_another_upload(
    command,
):
    command._get_meal = AsyncMock(return_value=_meal_data())
    command.api.get_meal_image = AsyncMock(
        return_value={"image_url": "https://photo.test/1"}
    )
    command._get_resized_image = AsyncMock(return_value=b"jpeg")
    attachment = MagicMock(url="https://cdn.discordapp.com/attachments/meal.jpg")
    edited = MagicMock(attachments=[attachment])
    message = MagicMock()
    message.edit = AsyncMock(return_value=edited)
    ctx = MagicMock()
    ctx.reply = AsyncMock(return_value=message)

    await command._send_meal(ctx, "auto", "today")
    await asyncio.gather(*command._image_tasks)
    assert message.edit.await_count == 1
    command._image_tasks.clear()
    await command._send_meal(ctx, "auto", "today")
    assert ctx.reply.call_args.kwargs["embed"].image.url == attachment.url
    assert not command._image_tasks
    assert message.edit.await_count == 1
    command._get_resized_image.assert_awaited_once()
    command.api.get_meal_image.assert_awaited_once()


async def test_prefetch_shares_the_photo_download_and_never_blocks_a_menu(
    command, monkeypatch
):
    command.api.get_meal_image = AsyncMock(
        return_value={"image_url": "https://photo.test/1"}
    )
    started, release = asyncio.Event(), asyncio.Event()
    response = AsyncMock(status=200)
    response.__aenter__.return_value = response

    async def download(chunk_size):
        started.set()
        await release.wait()
        yield b"source"

    response.content.iter_chunked = download
    session = MagicMock()
    session.get.return_value = response
    module = importlib.import_module("src.interfaces.commands.meal.MealCommand")
    monkeypatch.setattr(module, "get_http_session", AsyncMock(return_value=session))
    command._resize_to_jpeg = MagicMock(return_value=b"jpeg")
    command.api.get_meal_week.side_effect = lambda monday: {
        "week_start": monday,
        "meals": [_meal_data()] if monday == "20260817" else [],
    }
    await command.cog_load()
    await asyncio.wait_for(started.wait(), timeout=1)

    message = MagicMock(edit=AsyncMock(return_value=MagicMock(attachments=[])))
    ctx = MagicMock(reply=AsyncMock(return_value=message))
    await asyncio.wait_for(command._send_meal(ctx, "auto", "today"), timeout=1)
    ctx.reply.assert_awaited_once()
    message.edit.assert_not_awaited()
    release.set()
    await asyncio.gather(command._prefetch_task, *command._image_tasks)
    message.edit.assert_awaited_once()
    command.api.get_meal_image.assert_awaited_once_with("20260822", "2")
    session.get.assert_called_once()
    command._resize_to_jpeg.assert_called_once_with(b"source")


async def test_prefetch_skips_missing_menus_and_throttles_broken_images(
    command, monkeypatch
):
    command.meal_service.get_meal = AsyncMock(return_value={"menu": "급식이 없습니다."})
    command.api.get_meal_image = AsyncMock(
        return_value={"image_url": "https://photo.test/broken"}
    )
    await command._prefetch_primary_photo()
    command.api.get_meal_image.assert_not_awaited()
    command.meal_service.get_meal.return_value = _meal_data()
    session = MagicMock()
    session.get.return_value.__aenter__.return_value.status = 503
    module = importlib.import_module("src.interfaces.commands.meal.MealCommand")
    monkeypatch.setattr(module, "get_http_session", AsyncMock(return_value=session))
    await command._prefetch_primary_photo()
    await command._prefetch_primary_photo()
    session.get.assert_called_once()
    url = "https://photo.test/broken"
    assert command._image_failures[url][1] == 1
    command._image_failures[url] = (0, 1)
    await command._prefetch_primary_photo()
    assert session.get.call_count == 2
    assert command._image_failures[url][0] > time.monotonic() + 250


async def test_prefetch_throttles_missing_photos_without_delaying_on_demand_lookup(
    command,
):
    key = ("20260822", "2")
    command.api.get_meal_image = AsyncMock(return_value={"image_url": None})
    await command._prefetch_primary_photo()
    command._image_urls[key] = (time.monotonic() - 60, None)
    await command._prefetch_primary_photo()
    command.api.get_meal_image.assert_awaited_once()
    command.api.get_meal_image.return_value = {"image_url": "https://photo.test/new"}
    assert await command._get_image_url(*key) == "https://photo.test/new"


async def test_oversized_photo_stops_streaming_before_resize(command, monkeypatch):
    async def chunks(size):
        yield b"abcd"
        yield b"e"
        pytest.fail("read past the image size limit")

    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.content.iter_chunked = chunks
    module = importlib.import_module("src.interfaces.commands.meal.MealCommand")
    monkeypatch.setattr(module, "_IMG_MAX_BYTES", 4)
    monkeypatch.setattr(module, "get_http_session", AsyncMock(return_value=session))
    command._resize_to_jpeg = MagicMock()
    assert await command._get_resized_image("https://photo.test/huge") is None
    command._resize_to_jpeg.assert_not_called()


async def test_prefetch_revalidates_the_source_before_reusing_discord_photo(command):
    key = ("20260822", "2")
    source = "https://photo.test/1"
    cdn = "https://cdn.discordapp.com/attachments/1/2/meal.jpg"
    command.api.get_meal_image = AsyncMock(return_value={"image_url": source})
    command._get_resized_image = AsyncMock(return_value=b"jpeg")
    attachment = MagicMock(url=cdn + "?ex=abcd&is=1234&hm=signature")
    message = MagicMock(
        edit=AsyncMock(return_value=MagicMock(attachments=[attachment]))
    )
    ctx = MagicMock(reply=AsyncMock(return_value=message))
    await command._send_meal(ctx, "auto", "today")
    await asyncio.gather(*command._image_tasks)

    command._image_urls[key] = (time.monotonic() - 301, source)
    assert command._cached_uploaded_image(_meal_data()) is None
    await command._prefetch_primary_photo()
    await command._send_meal(ctx, "auto", "today")
    assert ctx.reply.call_args.kwargs["embed"].image.url == cdn
    message.edit.assert_awaited_once()
    command._get_resized_image.assert_awaited_once()

    command._image_urls[key] = (time.monotonic() - 301, source)
    command.api.get_meal_image.return_value = {"image_url": "https://photo.test/2"}
    await command._prefetch_primary_photo()
    command._get_resized_image.assert_awaited_with("https://photo.test/2")
    assert command._cached_uploaded_image(_meal_data()) is None
    await command.on_raw_message_delete(MagicMock(message_id=message.id))
    assert not command._uploaded_images


async def test_unload_cancels_prefetch_and_shared_lookup(command):
    started = asyncio.Event()

    async def lookup(*args):
        started.set()
        await asyncio.Event().wait()

    command.api.get_meal_image = lookup
    command._refresh_task = asyncio.create_task(command._maintain_primary_meal())
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.wait_for(command.cog_unload(), timeout=1)
    assert command._prefetch_task.cancelled()
    assert not command._image_lookups


async def test_expired_uploaded_photo_is_not_reused(command):
    key = ("20260822", "2")
    command._image_urls[key] = (time.monotonic(), "https://photo.test/1")
    command._uploaded_images[key] = _UploadedPhoto(
        source="https://photo.test/1",
        url="https://expired.test",
        message_id=1,
        channel_id=2,
        expires_at=time.monotonic() - 1,
    )
    assert command._cached_uploaded_image(_meal_data()) is None
    assert not command._uploaded_images


def test_resize_preserves_aspect_ratio_and_produces_a_small_jpeg():
    raw = io.BytesIO()
    Image.new("RGB", (4000, 2000), "white").save(raw, format="JPEG")

    jpeg = MealCommands._resize_to_jpeg(raw.getvalue())

    with Image.open(io.BytesIO(jpeg)) as image:
        assert image.format == "JPEG"
        assert image.size == (1280, 640)


def test_reply_e2e_uses_discord_timestamps_and_ignores_missing_ones():
    from datetime import timedelta, timezone
    from types import SimpleNamespace

    from src.infrastructure.metrics import MEAL_REPLY_E2E
    from src.interfaces.commands.meal.MealCommand import _observe_reply_e2e

    def total():
        return MEAL_REPLY_E2E.collect()[0].samples

    def sample(name):
        return next(s.value for s in total() if s.name == name)

    asked = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
    ctx = SimpleNamespace(message=SimpleNamespace(created_at=asked))
    reply = SimpleNamespace(created_at=asked + timedelta(milliseconds=240))
    count, summed = sample("jee6_bot_meal_reply_e2e_seconds_count"), sample(
        "jee6_bot_meal_reply_e2e_seconds_sum"
    )

    _observe_reply_e2e(ctx, reply)
    _observe_reply_e2e(SimpleNamespace(), reply)
    _observe_reply_e2e(ctx, MagicMock())

    assert sample("jee6_bot_meal_reply_e2e_seconds_count") == count + 1
    assert sample("jee6_bot_meal_reply_e2e_seconds_sum") - summed == pytest.approx(0.24)
