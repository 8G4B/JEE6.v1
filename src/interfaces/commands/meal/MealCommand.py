from discord.ext import commands
import logging
import re
import io
import os
import asyncio
import time
import aiohttp
import discord
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Optional
from PIL import Image
from src.interfaces.commands.Base import BaseCommand
from src.utils.embeds.MealEmbed import MealEmbed
from src.clients.ApiGatewayClient import ApiGatewayClient
from src.clients.HttpClient import get_http_session
from src.services.MealScheduleService import MealScheduleService
from src.infrastructure.metrics import MEAL_REPLY_DURATION, MEAL_REPLY_E2E

logger = logging.getLogger(__name__)


def _observe_reply_e2e(ctx, reply) -> None:
    # Both IDs are stamped by Discord, so this covers gateway delivery and the
    # REST round trip that the handler timer cannot see. A metric must never
    # turn a sent reply into an error, so anything unexpected is skipped.
    asked = getattr(getattr(ctx, "message", None), "created_at", None)
    sent = getattr(reply, "created_at", None)
    if isinstance(asked, datetime) and isinstance(sent, datetime):
        MEAL_REPLY_E2E.observe(max(0.0, (sent - asked).total_seconds()))

# -d / --date 플래그와 그 값(0610, 06-10, 2026-06-10 등)을 잡아낸다.
_DATE_FLAG_RE = re.compile(r"(?:^|\s)(?:--date|-d)(?:[=\s]+(\S+))?")

# 급식 사진 원본은 18MB대로 커서 Discord 임베드 프록시/업로드 한도에 걸린다.
# 받아서 작게 리사이즈한 뒤 첨부로 올린다. URL 기준으로 결과(JPEG bytes)를 캐시.
_IMG_MAX_SIDE = 1280
_IMG_MAX_BYTES = 32 * 1024 * 1024
_IMG_CACHE: dict[str, bytes] = {}
_IMG_CACHE_MAX = 64
_IMG_TIMEOUT = aiohttp.ClientTimeout(total=60, sock_connect=5, sock_read=15)
_IMG_RETRY_DELAYS = (60, 300, 1800)
_PHOTO_URL_TTL = 300
_UPLOAD_TTL = 12 * 3600
# 급식 사진 서버는 비브라우저 User-Agent(aiohttp 기본값 등)를 400으로 차단한다.
_IMG_HEADERS = {"User-Agent": "Mozilla/5.0"}
_MEAL_REFRESH_INTERVAL = 15
_MAX_IMAGE_TASKS = 8


@dataclass(frozen=True)
class _UploadedPhoto:
    source: str
    url: str
    message_id: int
    channel_id: int
    expires_at: float


class MealCommands(BaseCommand):
    def __init__(self, bot, container):
        super().__init__(bot, container)
        self.api = ApiGatewayClient()
        self.meal_service = MealScheduleService(
            self.api, cache_path=os.getenv("MEAL_CACHE_PATH")
        )
        self._refresh_task: Optional[asyncio.Task] = None
        self._prefetch_task: Optional[asyncio.Task] = None
        self._image_tasks: set[asyncio.Task] = set()
        self._image_downloads: dict[str, asyncio.Task] = {}
        self._image_failures: dict[str, tuple[float, int]] = {}
        self._image_lookups: dict[tuple[str, str], asyncio.Task] = {}
        self._image_urls: dict[tuple[str, str], tuple[float, Optional[str]]] = {}
        self._uploaded_images: dict[tuple[str, str], _UploadedPhoto] = {}
        self._image_slots = asyncio.Semaphore(2)

    async def cog_load(self) -> None:
        await self.meal_service.restore()
        await self.meal_service.warm()
        self._refresh_task = asyncio.create_task(
            self._maintain_primary_meal(),
            name="bot-meal-cache-refresh",
        )

    async def cog_unload(self) -> None:
        tasks = [
            task
            for task in [
                self._refresh_task,
                self._prefetch_task,
                *self._image_tasks,
                *self._image_downloads.values(),
                *self._image_lookups.values(),
            ]
            if task
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.meal_service.close()

    async def _get_meal(
        self,
        meal_type: str,
        day: str,
        date: Optional[str],
    ) -> dict:
        return await self.meal_service.get_meal(meal_type, day, date)

    async def _maintain_primary_meal(self) -> None:
        while True:
            # Never let a slow photo download delay the next menu refresh.
            if self._prefetch_task is None or self._prefetch_task.done():
                self._prefetch_task = asyncio.create_task(
                    self._prefetch_primary_photo(), name="meal-photo-prefetch"
                )
            await asyncio.sleep(_MEAL_REFRESH_INTERVAL)
            try:
                await self.meal_service.warm()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("기본 급식 응답 캐시 갱신 실패", exc_info=True)

    async def _prefetch_primary_photo(self) -> None:
        try:
            data = await self.meal_service.get_meal()
            if not data.get("date"):
                return
            url = await self._get_image_url(
                data["date"], data["meal_code"], prefetch=True
            )
            if url and not self._cached_uploaded_image(data):
                await self._get_resized_image(url)
        except Exception:
            logger.debug("급식 사진 미리 받기 실패", exc_info=True)

    def _attach_meal_image_in_background(self, msg, embed, data: dict) -> None:
        # Keep a burst of photo edits from exhausting Discord's global rate limit.
        if not data.get("date") or len(self._image_tasks) >= _MAX_IMAGE_TASKS:
            return
        task = asyncio.create_task(
            self._attach_meal_image(msg, embed, data),
            name="attach-meal-image",
        )
        self._image_tasks.add(task)
        task.add_done_callback(self._image_tasks.discard)

    def _cached_uploaded_image(self, data: dict) -> Optional[str]:
        key = (data.get("date"), data.get("meal_code"))
        photo = self._uploaded_images.get(key)
        if photo is None:
            return None
        now = time.monotonic()
        if now >= photo.expires_at:
            self._uploaded_images.pop(key, None)
            return None
        # Only use an upload while the school still lists the same photo.
        source = self._image_urls.get(key)
        if source is None or source[1] != photo.source:
            return None
        if now >= source[0] + _PHOTO_URL_TTL:
            return None
        return photo.url

    def _forget_uploads(self, *, message_ids=(), channel_id=None) -> None:
        for key, photo in list(self._uploaded_images.items()):
            if photo.message_id in message_ids or photo.channel_id == channel_id:
                del self._uploaded_images[key]

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload) -> None:
        self._forget_uploads(message_ids={payload.message_id})

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload) -> None:
        self._forget_uploads(message_ids=payload.message_ids)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel) -> None:
        self._forget_uploads(channel_id=channel.id)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # A new gateway session may have missed attachment deletions.
        self._uploaded_images.clear()

    def _parse_date_option(self, options: str) -> Optional[str]:
        """명령 옵션에서 날짜를 뽑아 YYYYMMDD로 반환. 날짜 미지정이면 None, 잘못되면 ValueError."""
        text = (options or "").strip()
        if not text:
            return None
        flag = _DATE_FLAG_RE.search(text)
        if not flag:
            return None  # 날짜 플래그가 없으면 그냥 무시
        value = flag.group(1)
        if not value:
            raise ValueError("날짜를 입력해주세요. 예: `-d 0610`")
        return self._normalize_date(value)

    def _normalize_date(self, raw: str) -> str:
        year = datetime.now(ZoneInfo("Asia/Seoul")).year
        try:
            if raw.isdigit():
                if len(raw) == 8:
                    y, mo, d = int(raw[:4]), int(raw[4:6]), int(raw[6:8])
                elif len(raw) == 4:
                    y, mo, d = year, int(raw[:2]), int(raw[2:])
                else:
                    raise ValueError
            else:
                parts = [p for p in re.split(r"[-./]", raw) if p]
                if len(parts) == 3:
                    y, mo, d = int(parts[0]), int(parts[1]), int(parts[2])
                elif len(parts) == 2:
                    y, mo, d = year, int(parts[0]), int(parts[1])
                else:
                    raise ValueError
            dt = datetime(y, mo, d)
        except (ValueError, TypeError):
            raise ValueError(
                f"`{raw}` 는 올바른 날짜가 아니에요. 예: `0610`, `06-10`, `2026-06-10`"
            )
        if dt.year != year:
            raise ValueError(f"올해({year}년) 날짜만 조회할 수 있어요.")
        return dt.strftime("%Y%m%d")

    async def _send_meal(self, ctx, meal_type: str, day: str, options: str = ""):
        started_at = time.perf_counter()
        try:
            date = self._parse_date_option(options)
        except ValueError as e:
            await ctx.reply(embed=MealEmbed.create_error_embed(str(e)))
            return

        try:
            data = await self._get_meal(meal_type, day, date)

            if data.get("error"):
                await ctx.reply(embed=MealEmbed.create_error_embed(data["error"]))
                return
            if not data.get("menu"):
                await ctx.reply(
                    embed=MealEmbed.create_error_embed(
                        "급식 정보를 가져올 수 없습니다."
                    )
                )
                return

            embed = MealEmbed.create_meal_embed(
                data["title"], data["menu"], data.get("cal_info", "")
            )
            uploaded_image = self._cached_uploaded_image(data)
            if uploaded_image:
                embed.set_image(url=uploaded_image)
            # 급식을 먼저 보여주고, 사진은 기다리지 않는다.
            msg = await ctx.reply(embed=embed)
            MEAL_REPLY_DURATION.observe(time.perf_counter() - started_at)
            _observe_reply_e2e(ctx, msg)
            if not uploaded_image:
                self._attach_meal_image_in_background(msg, embed, data)
        except Exception as e:
            logger.error(e)
            await ctx.send(embed=MealEmbed.create_error_embed(e))

    async def _attach_meal_image(self, msg, embed, data: dict):
        # 사진이 준비되면 메시지를 수정해 끼워넣는다. 실패해도 급식 메시지엔 영향 없음.
        date, meal_code = data.get("date"), data.get("meal_code")
        if not (date and meal_code):
            return
        try:
            image_url = await self._get_image_url(date, meal_code)
            if not image_url:
                return

            # A source URL refresh may have revalidated a previous upload.
            uploaded = self._cached_uploaded_image(data)
            if uploaded:
                embed.set_image(url=uploaded)
                await msg.edit(embed=embed)
                return

            jpeg = await self._get_resized_image(image_url)
            if not jpeg:
                return

            file = discord.File(io.BytesIO(jpeg), filename="meal.jpg")
            embed.set_image(url="attachment://meal.jpg")
            edited = await msg.edit(embed=embed, attachments=[file])
            if edited.attachments:
                key = (date, meal_code)
                if (
                    key not in self._uploaded_images
                    and len(self._uploaded_images) >= _IMG_CACHE_MAX
                ):
                    self._uploaded_images.pop(next(iter(self._uploaded_images)))
                # Discord refreshes attachment signatures for embed URLs
                # supplied without query parameters.
                url = edited.attachments[0].url.partition("?")[0]
                self._uploaded_images[key] = _UploadedPhoto(
                    source=image_url,
                    url=url,
                    message_id=msg.id,
                    channel_id=msg.channel.id,
                    expires_at=time.monotonic() + _UPLOAD_TTL,
                )
        except Exception as e:
            logger.warning(f"급식 사진 첨부 실패: {e}")

    async def _get_image_url(
        self, date: str, meal_code: str, *, prefetch: bool = False
    ) -> Optional[str]:
        key = (date, meal_code)
        cached = self._image_urls.get(key)
        if cached is not None:
            checked_at, url = cached
            # The gateway caches the board for five minutes. Only an actual
            # request should recheck a missing photo more frequently.
            ttl = _PHOTO_URL_TTL if url or prefetch else 30
            if time.monotonic() < checked_at + ttl:
                return url
        task = self._image_lookups.get(key)
        if task is None:
            task = asyncio.create_task(self._load_image_url(key))
            self._image_lookups[key] = task
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return await asyncio.shield(task)

    async def _load_image_url(self, key: tuple[str, str]) -> Optional[str]:
        try:
            result = await self.api.get_meal_image(*key)
            image_url = result.get("image_url")
            if key not in self._image_urls and len(self._image_urls) >= _IMG_CACHE_MAX:
                self._image_urls.pop(next(iter(self._image_urls)))
            self._image_urls[key] = (time.monotonic(), image_url)
            return image_url
        finally:
            self._image_lookups.pop(key, None)

    async def _get_resized_image(self, image_url: str) -> Optional[bytes]:
        cached = _IMG_CACHE.get(image_url)
        if cached is not None:
            return cached
        failure = self._image_failures.get(image_url)
        if failure and time.monotonic() < failure[0]:
            return None

        task = self._image_downloads.get(image_url)
        if task is None:
            task = asyncio.create_task(self._download_resized_image(image_url))
            self._image_downloads[image_url] = task
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return await asyncio.shield(task)

    async def _download_resized_image(self, image_url: str) -> Optional[bytes]:
        try:
            async with self._image_slots:
                session = await get_http_session()
                async with session.get(
                    image_url, timeout=_IMG_TIMEOUT, headers=_IMG_HEADERS
                ) as resp:
                    if resp.status != 200:
                        logger.warning(f"급식 사진 다운로드 실패: HTTP {resp.status}")
                        return None
                    raw = bytearray()
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        if len(raw) + len(chunk) > _IMG_MAX_BYTES:
                            logger.warning("급식 사진 원본 크기 초과")
                            return None
                        raw.extend(chunk)

                jpeg = await asyncio.to_thread(self._resize_to_jpeg, raw)
                if jpeg:
                    if len(_IMG_CACHE) >= _IMG_CACHE_MAX:
                        _IMG_CACHE.pop(next(iter(_IMG_CACHE)))
                    _IMG_CACHE[image_url] = jpeg
                return jpeg
        finally:
            self._image_downloads.pop(image_url, None)
            # Avoid downloading a broken multi-megabyte file every refresh.
            _, failures = self._image_failures.pop(image_url, (0, 0))
            if image_url not in _IMG_CACHE:
                if len(self._image_failures) >= _IMG_CACHE_MAX:
                    self._image_failures.pop(next(iter(self._image_failures)))
                delay = _IMG_RETRY_DELAYS[min(failures, len(_IMG_RETRY_DELAYS) - 1)]
                self._image_failures[image_url] = (
                    time.monotonic() + delay,
                    failures + 1,
                )

    @staticmethod
    def _resize_to_jpeg(raw: bytes | bytearray) -> Optional[bytes]:
        try:
            with Image.open(io.BytesIO(raw)) as img:
                # Ask JPEG decoders to shrink before materializing full RGB pixels.
                img.draft("RGB", (_IMG_MAX_SIDE, _IMG_MAX_SIDE))
                img.thumbnail((_IMG_MAX_SIDE, _IMG_MAX_SIDE))
                rgb = img.convert("RGB")
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=85)
                return buf.getvalue()
        except Exception as e:
            logger.warning(f"급식 사진 리사이즈 실패: {e}")
            return None

    @commands.command(
        name="급식",
        aliases=["밥", "meal", "ㄱㅅ"],
        description="현재 시간에 맞는 급식 조회",
    )
    async def meal(self, ctx, *, options: str = ""):
        await self._send_meal(ctx, "auto", "today", options)

    @commands.command(
        name="급식.아침",
        aliases=["급식.조식", "meal.breakfast", "ㄱㅅ.ㅇㅊ", "아침"],
        description="아침 급식 조회",
    )
    async def breakfast(self, ctx, *, options: str = ""):
        await self._send_meal(ctx, "breakfast", "today", options)

    @commands.command(
        name="급식.점심",
        aliases=["급식.중식", "meal.lunch", "ㄱㅅ.ㅈㅅ", "점심"],
        description="점심 급식 조회",
    )
    async def lunch(self, ctx, *, options: str = ""):
        await self._send_meal(ctx, "lunch", "today", options)

    @commands.command(
        name="급식.저녁",
        aliases=["급식.석식", "meal.dinner", "ㄱㅅ.ㅈㄴ", "저녁"],
        description="저녁 급식 조회",
    )
    async def dinner(self, ctx, *, options: str = ""):
        await self._send_meal(ctx, "dinner", "today", options)

    @commands.command(
        name="급식.내일아침",
        aliases=["급식.내일조식", "meal.tomorrow_breakfast", "ㄱㅅ.ㄴㅇㅊ", "내일아침"],
        description="내일 아침 급식 조회",
    )
    async def tomorrow_breakfast(self, ctx, *, options: str = ""):
        await self._send_meal(ctx, "breakfast", "tomorrow", options)

    @commands.command(
        name="급식.내일점심",
        aliases=["급식.내일중식", "meal.tomorrow_lunch", "ㄱㅅ.ㄴㅈㅅ", "내일점심"],
        description="내일 점심 급식 조회",
    )
    async def tomorrow_lunch(self, ctx, *, options: str = ""):
        await self._send_meal(ctx, "lunch", "tomorrow", options)

    @commands.command(
        name="급식.내일저녁",
        aliases=["급식.내일석식", "meal.tomorrow_dinner", "ㄱㅅ.ㄴㅓㄴ", "내일저녁"],
        description="내일 저녁 급식 조회",
    )
    async def tomorrow_dinner(self, ctx, *, options: str = ""):
        await self._send_meal(ctx, "dinner", "tomorrow", options)
