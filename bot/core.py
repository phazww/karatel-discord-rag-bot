"""
Точка входа и ядро Discord-бота КарательБот.

Отвечает за:
  - Создание и конфигурацию экземпляра commands.Bot (disnake).
  - Регистрацию Persistent Views (переживают рестарт).
  - Загрузку Cog-расширений.
  - Lifecycle: инициализация БД при старте, закрытие при остановке.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

# Добавляем корень проекта в sys.path ДО остальных импортов
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import disnake  # noqa: E402
from disnake.ext import commands  # noqa: E402

from config import get_settings  # noqa: E402
from database import close_db, init_db  # noqa: E402

logger = logging.getLogger("karatel.core")

# ── Константы ────────────────────────────────────────────────

# Расширения (Cogs) для автозагрузки
_EXTENSIONS: tuple[str, ...] = (
    "bot.cogs.menu_cog",
    "bot.cogs.ticket_cog",
    "bot.cogs.parse_cog",
)


# ── Фабрика бота ────────────────────────────────────────────


def create_bot() -> commands.Bot:
    """
    Создаёт и конфигурирует экземпляр бота.

    Returns:
        Настроенный commands.Bot с зарегистрированными событиями.
    """
    cfg = get_settings()

    intents = disnake.Intents.default()
    intents.message_content = True
    intents.members = True

    # Slash-команды глобально (обновляются до 1 часа)

    bot = commands.Bot(
        command_prefix="!",
        intents=intents,
        owner_id=cfg.owner_id,
        test_guilds=None,
        reload=False,
    )

    # ── Events ───────────────────────────────────────────────

    @bot.event
    async def on_ready() -> None:
        """Вызывается после полного подключения к Discord."""
        assert bot.user is not None
        logger.info(
            "Бот запущен: %s (ID: %d) | Серверов: %d",
            bot.user.name,
            bot.user.id,
            len(bot.guilds),
        )

        # Инициализация БД (создание таблиц если не существуют)
        try:
            await init_db()
            logger.info("BD initialized.")
        except Exception as exc:
            logger.error("DB init failed (bot continues): %s", exc)

        # Запуск Webhook сервера
        try:
            from bot.webhook import start_webhook_server
            await start_webhook_server(bot)
        except Exception as exc:
            logger.error("Webhook server start failed: %s", exc)

        # Регистрация Persistent Views
        _register_persistent_views(bot)
        logger.info("Persistent Views зарегистрированы.")

        # Статус бота
        await bot.change_presence(
            activity=disnake.Activity(
                type=disnake.ActivityType.watching,
                name="за порядком | /start",
            ),
        )

    @bot.event
    async def on_close() -> None:
        """Корректное завершение при остановке бота."""
        logger.info("Бот останавливается, закрытие пула БД и Webhook…")
        try:
            from bot.webhook import stop_webhook_server
            await stop_webhook_server()
        except BaseException:
            pass
        await close_db()

    # ── Загрузка расширений ──────────────────────────────────

    for ext in _EXTENSIONS:
        try:
            bot.load_extension(ext)
            logger.info("Загружен Cog: %s", ext)
        except Exception as exc:
            logger.error("Не удалось загрузить Cog '%s': %s", ext, exc)

    return bot


# ── Persistent Views ────────────────────────────────────────


def _register_persistent_views(bot: commands.Bot) -> None:
    """
    Регистрирует все Persistent Views, чтобы кнопки
    продолжали работать после рестарта бота.

    Импорт здесь — для избежания циклических зависимостей.
    """
    from bot.cogs.menu_cog import (  # noqa: PLC0415
        AgreementView,
        BackToMenuView,
        KnowledgeBaseView,
        MainMenuView,
    )
    from bot.cogs.ticket_cog import PaywallView, AdditionalInfoView  # noqa: PLC0415

    bot.add_view(AgreementView())
    bot.add_view(MainMenuView())
    bot.add_view(KnowledgeBaseView())
    bot.add_view(BackToMenuView())
    bot.add_view(PaywallView())
    bot.add_view(AdditionalInfoView())


# ── Slash-команда /start ─────────────────────────────────────
# Регистрируется напрямую на боте (до загрузки cogs),
# чтобы гарантировать её доступность.


def register_start_command(bot: commands.Bot) -> None:
    """Регистрирует глобальную slash-команду /start."""

    @bot.slash_command(
        name="start",
        description="Главное меню КарательБота — справка и навигация.",
    )
    async def cmd_start(inter: disnake.ApplicationCommandInteraction) -> None:
        from bot.cogs.ticket_cog import MainMenuView, build_welcome_embed  # noqa: PLC0415

        embed = build_welcome_embed(inter.author)
        await inter.response.send_message(
            embed=embed,
            view=MainMenuView(),
            ephemeral=True,
        )


# ── Настройка логирования ────────────────────────────────────


def setup_logging() -> None:
    """Настраивает корневой логгер: консоль (UTF-8) + файл с ротацией (ТЗ §1).

    ТЗ §1: daily + maxsize (50МБ) + rotate 7 дней.
    Два файловых хендлера:
      1. TimedRotatingFileHandler — ежесуточная ротация в midnight.
      2. RotatingFileHandler — аварийная ротация при 50 МБ (до midnight).
    """
    from logging.handlers import RotatingFileHandler as _RFH
    from logging.handlers import TimedRotatingFileHandler as _TRFH

    fmt = "%(asctime)s | %(levelname)-8s | %(name)-22s | %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter(fmt, datefmt=datefmt)

    # 1. Console handler (UTF-8 для Windows)
    console = logging.StreamHandler(
        open(sys.stdout.fileno(), mode="w", encoding="utf-8", closefd=False),  # noqa: SIM115
    )
    console.setFormatter(formatter)

    # 2. Daily file handler — ежедневная ротация в midnight, 7 бэкапов
    log_path = _PROJECT_ROOT / "karatel.log"
    daily_handler = _TRFH(
        filename=str(log_path),
        when="midnight",
        interval=1,
        backupCount=7,
        encoding="utf-8",
        utc=True,
    )
    daily_handler.setFormatter(formatter)

    # 3. Maxsize file handler — аварийная ротация при 50 МБ
    maxsize_handler = _RFH(
        filename=str(log_path),
        maxBytes=50 * 1024 * 1024,  # 50 МБ
        backupCount=7,
        encoding="utf-8",
    )
    maxsize_handler.setFormatter(formatter)

    logging.basicConfig(
        level=logging.INFO,
        handlers=[console, daily_handler, maxsize_handler],
    )
    # Тишина для шумных библиотек
    logging.getLogger("disnake").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)


# ── Точка входа ──────────────────────────────────────────────


def main() -> None:
    """Запускает бота."""
    setup_logging()
    cfg = get_settings()

    bot = create_bot()

    logger.info("Запуск бота…")
    bot.run(cfg.discord_token.get_secret_value())


if __name__ == "__main__":
    main()
