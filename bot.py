import asyncio
import hashlib
import logging
import os
import tempfile
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.environ["BOT_TOKEN"]
BASE_URL = os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL")
PORT = int(os.getenv("PORT", "8080"))
WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]

BOT_NAME = "Відео->Гіф для Софи"
DOWNLOAD_LIMIT = 20 * 1024 * 1024  # Bot API: bots can download files up to 20 MB
UPLOAD_LIMIT = 50 * 1024 * 1024  # Bot API: bots can upload files up to 50 MB
FFMPEG_TIMEOUT = 300

jobs = asyncio.Semaphore(int(os.getenv("MAX_JOBS", "2")))
router = Router()
gif_button = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="📎 Отримати .gif файлом", callback_data="gif")]]
)


async def ffmpeg(*args: str) -> None:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), FFMPEG_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise
    if proc.returncode:
        raise RuntimeError(err.decode(errors="replace")[-500:])


async def to_animation(src: Path, dst: Path) -> None:
    """Silent H.264 MP4 — this is what Telegram shows as a GIF. Visually lossless."""
    for crf in ("16", "23", "28"):
        await ffmpeg(
            "-i", str(src), "-map", "0:v:0", "-an",
            "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264", "-preset", "medium", "-crf", crf,
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst),
        )
        if dst.stat().st_size <= UPLOAD_LIMIT:
            return
    raise RuntimeError("result is too large")


async def to_gif(src: Path, dst: Path) -> None:
    """Real .gif with an optimised per-clip palette (GIF is limited to 256 colours)."""
    for fps, width in ((15, 640), (12, 480), (10, 320)):
        await ffmpeg(
            "-i", str(src),
            "-filter_complex",
            f"[0:v:0]fps={fps},scale='min({width},iw)':-2:flags=lanczos,split[a][b];"
            "[a]palettegen=stats_mode=diff[p];"
            "[b][p]paletteuse=dither=sierra2_4a:diff_mode=rectangle[out]",
            "-map", "[out]", "-loop", "0", str(dst),
        )
        if dst.stat().st_size <= UPLOAD_LIMIT:
            return
    raise RuntimeError("result is too large")


async def download(message: Message, file_id: str, size: int | None, dst: Path) -> bool:
    if size and size > DOWNLOAD_LIMIT:
        await message.reply("😕 Файл більший за 20 МБ — Telegram не дозволяє ботам його завантажити.")
        return False
    await message.bot.download(file_id, destination=dst)
    return True


@router.message(CommandStart())
@router.message(Command("help"))
async def start(message: Message) -> None:
    await message.answer(
        f"👋 Привіт! Я — <b>{BOT_NAME}</b>.\n\n"
        "Надішли мені відео (або кружечок) — я поверну його як гіф, без втрати якості.\n"
        "Максимальний розмір відео — 20 МБ."
    )


@router.message(F.video | F.video_note | (F.document.mime_type.startswith("video/") & ~F.animation))
async def on_video(message: Message) -> None:
    media = message.video or message.video_note or message.document
    status = await message.reply("⏳ Роблю гіф…")
    try:
        async with jobs:
            with tempfile.TemporaryDirectory() as tmp:
                src, dst = Path(tmp, "in"), Path(tmp, "out.mp4")
                if not await download(message, media.file_id, media.file_size, src):
                    return
                await to_animation(src, dst)
                await message.reply_animation(
                    FSInputFile(dst, filename="sofa.mp4"),
                    width=getattr(media, "width", None),
                    height=getattr(media, "height", None),
                    reply_markup=gif_button,
                )
    except Exception:
        logging.exception("video conversion failed")
        await message.reply("😕 Не вдалося перетворити це відео. Спробуй інше.")
    finally:
        await status.delete()


@router.message(F.animation)
async def on_animation(message: Message) -> None:
    await send_gif_file(message, message.animation)


@router.callback_query(F.data == "gif")
async def on_gif_button(call: CallbackQuery) -> None:
    animation = call.message and call.message.animation
    await call.answer()
    if animation:
        await send_gif_file(call.message, animation)


async def send_gif_file(message: Message, animation) -> None:
    status = await message.reply("⏳ Роблю .gif файл…")
    try:
        async with jobs:
            with tempfile.TemporaryDirectory() as tmp:
                src, dst = Path(tmp, "in"), Path(tmp, "out.gif")
                if not await download(message, animation.file_id, animation.file_size, src):
                    return
                await to_gif(src, dst)
                await message.reply_document(FSInputFile(dst, filename="sofa.gif"))
    except Exception:
        logging.exception("gif conversion failed")
        await message.reply("😕 Не вдалося зробити .gif файл.")
    finally:
        await status.delete()


async def health(_: web.Request) -> web.Response:
    return web.Response(text="ok")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    # The HTTP server is always up: free hosts want an open port / health check.
    app = web.Application()
    app.router.add_get("/", health)
    if BASE_URL:
        SimpleRequestHandler(dp, bot, secret_token=WEBHOOK_SECRET).register(app, path=WEBHOOK_PATH)
        setup_application(app, dp, bot=bot)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    if BASE_URL:
        await bot.set_webhook(
            BASE_URL.rstrip("/") + WEBHOOK_PATH,
            secret_token=WEBHOOK_SECRET,
            drop_pending_updates=True,
        )
        logging.info("Webhook mode: %s", BASE_URL)
        await asyncio.Event().wait()
    else:
        await bot.delete_webhook()
        logging.info("Polling mode")
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
