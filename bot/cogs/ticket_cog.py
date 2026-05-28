"""
Cog: Тикеты, Paywall и AI-пайплайн КарательБота.

Содержит:
  - Persistent Views (MainMenuView, PaywallView) — переживают рестарт.
  - Логику создания / продолжения тикетов.
  - Антифлуд (in-memory rate limiter, 1 запрос / 10 сек).
  - Paywall: проверка дневного лимита токенов + автосброс.
  - OCR-обработку вложений (скриншоты → pytesseract).
  - RAG-пайплайн: Document → контекст → DeepSeek → ответ + реклама.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

import disnake
from disnake.ext import commands, tasks
from sqlalchemy import func, select

from ai.deepseek_service import AIResponse, KaratelAI
from ai.ocr_service import (
    ALLOWED_IMAGE_EXTENSIONS,
    MAX_IMAGE_SIZE_BYTES,
    process_image,
)
from config import get_settings
from database import get_session_factory
from models import (
    AdPool,
    Document,
    Message,
    MessageRole,
    Ticket,
    TicketStatus,
    User,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("karatel.tickets")

# ── Константы ────────────────────────────────────────────────

_RATE_LIMIT_SEC: float = 10.0  # Антифлуд: минимальный интервал между запросами
_BRAND_COLOR: int = 0xDE2626   # Blurple Discord
_ERROR_COLOR: int = 0xED4245   # Красный
_SUCCESS_COLOR: int = 0x57F287  # Зелёный
_WARN_COLOR: int = 0xFEE75C    # Жёлтый
_MAX_RULES_CONTEXT_CHARS: int = 8_000  # Лимит контекста правил для DeepSeek (~2000 токенов)

# ── In-memory Rate Limiter ───────────────────────────────────

# {discord_id: timestamp последнего запроса}
_last_request: dict[int, float] = {}
# {discord_id: [timestamp, ...]} — история сообщений за последнюю минуту
_msg_timestamps: dict[int, list[float]] = {}

_FREE_MSG_PER_MINUTE = 10  # лимит сообщений/мин для FREE


def _check_rate_limit(user_id: int, role_level: int = 0) -> float:
    """
    Проверяет антифлуд (cooldown) + лимит сообщений в минуту (для FREE).

    Returns:
        0.0 — если запрос разрешён.
        >0   — сколько секунд осталось до разрешённого запроса.
    """
    now = time.monotonic()

    # 1) Cooldown между запросами (для всех)
    last = _last_request.get(user_id, 0.0)
    elapsed = now - last
    if elapsed < _RATE_LIMIT_SEC:
        return _RATE_LIMIT_SEC - elapsed

    # 2) Per-minute limit (только FREE)
    if role_level < 2:
        timestamps = _msg_timestamps.get(user_id, [])
        # Убираем старше 60 секунд
        timestamps = [t for t in timestamps if now - t < 60.0]
        if len(timestamps) >= _FREE_MSG_PER_MINUTE:
            oldest = timestamps[0]
            wait = 60.0 - (now - oldest)
            return max(wait, 1.0)
        timestamps.append(now)
        _msg_timestamps[user_id] = timestamps

    _last_request[user_id] = now
    return 0.0


# ── Приоритетная очередь запросов к DeepSeek ─────────────────

_MAX_CONCURRENT_AI = 5  # макс одновременных запросов к DeepSeek
_ai_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_AI)
_ai_queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
_ai_queue_counter = 0  # для стабильной сортировки при одинаковом приоритете


def _role_to_priority(role_level: int) -> int:
    """PRO=1, LITE=2, FREE=3 — чем меньше, тем выше приоритет."""
    if role_level >= 3:
        return 1
    if role_level == 2:
        return 2
    return 3


async def _enqueue_ai_call(role_level: int, coro):
    """
    Ставит запрос к AI в очередь с приоритетом.
    PRO обрабатываются первыми, FREE — последними.
    """
    global _ai_queue_counter
    _ai_queue_counter += 1

    priority = _role_to_priority(role_level)
    future: asyncio.Future = asyncio.get_event_loop().create_future()

    await _ai_queue.put((priority, _ai_queue_counter, future, coro))

    # Запускаем worker если нужно
    asyncio.ensure_future(_ai_worker())

    return await future


async def _ai_worker():
    """Обрабатывает запросы из очереди с ограничением concurrency."""
    try:
        priority, counter, future, coro = await asyncio.wait_for(
            _ai_queue.get(), timeout=0.1,
        )
    except asyncio.TimeoutError:
        return

    try:
        async with _ai_semaphore:
            result = await coro
            if not future.done():
                future.set_result(result)
    except Exception as e:
        if not future.done():
            future.set_exception(e)


# ── Вспомогательные функции ──────────────────────────────────







def _build_paywall_embed() -> disnake.Embed:
    """Embed для случая исчерпанного лимита."""
    embed = disnake.Embed(
        title="❌  Дневной лимит исчерпан",
        description=(
            "Ваш дневной лимит консультаций **исчерпан**.\n\n"
            "Лимит обновится в **00:00 МСК**.\n\n"
            "Для увеличения лимита оформите подписку в Личном кабинете:\n"
            "• LITE — 150 000 токенов в день\n"
            "• PRO — 500 000 токенов в день + OCR"
        ),
        color=_ERROR_COLOR,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text="Лимит обновляется ежедневно в 00:00 МСК")
    return embed


def _build_profile_embed(user: User) -> disnake.Embed:
    """Embed с информацией профиля пользователя."""
    cfg = get_settings()

    if user.role_level >= 3:
        limit = cfg.daily_token_limit_pro
        tier = "👑 PRO"
        volume_str = f"{limit:,} токенов"
        ticket_limit = "Безлимит"
    elif user.role_level == 2:
        limit = cfg.daily_token_limit_lite
        tier = "🔥 LITE"
        volume_str = f"{limit:,} токенов"
        ticket_limit = "Безлимит"
    else:
        limit = cfg.daily_token_limit_free
        tier = "🆓 FREE"
        volume_str = f"{limit:,} токенов"
        ticket_limit = f"{user.tickets_opened_today} / 3"

    used = user.tokens_used_today
    pct = min(100, int(used / limit * 100)) if limit > 0 else 0
    bar_filled = min(10, int(pct / 10))
    remaining_pct = max(0, 100 - pct)
    bar_display = "▰" * (10 - bar_filled) + "▱" * bar_filled

    # Подписка
    if user.subscription_expires_at:
        from datetime import timezone as tz
        if user.subscription_expires_at.year >= 2099:
            exp_line = "✅ Активна"
        elif user.subscription_expires_at > datetime.now(tz.utc):
            exp_line = f"✅ до {user.subscription_expires_at.strftime('%d.%m.%Y')}"
        else:
            exp_line = "⚠️ Истекла"
    elif user.role_level >= 2:
        exp_line = "✅ Активна"
    else:
        exp_line = "Не оформлена"

    embed = disnake.Embed(
        title="👤  ЛИЧНЫЙ КАБИНЕТ",
        description=(
            "**━━━━━━━━━━━━━━━━━━━**\n\n"
            f"💎 Тариф · **{tier}**\n\n"
            f"⚡ Объём в день · **{volume_str}**\n\n"
            f"🎫 Тикетов сегодня · **{ticket_limit}**\n\n"
            f"📅 Подписка · **{exp_line}**\n\n"
            f"📊 Лимит · {bar_display} **{remaining_pct}%**\n\n"
            "**━━━━━━━━━━━━━━━━━━━**"
        ),
        color=_BRAND_COLOR,
    )
    if user.current_ticket_id:
        embed.add_field(
            name="🎟️ Активный тикет",
            value=f"`{user.current_ticket_id}`",
            inline=False,
        )
    embed.set_footer(text="КарательБот • Majestic RP")
    return embed


def _generate_ticket_id() -> str:
    """Генерирует ticket_id в формате ТЗ: T{timestamp}{hex}."""
    ts = int(datetime.now(timezone.utc).timestamp())
    return f"T{ts}{uuid.uuid4().hex[:4].upper()}"


# ── DB helpers ───────────────────────────────────────────────


async def _get_or_create_user(session: AsyncSession, discord_id: int) -> User:
    """Получает или создаёт пользователя в БД."""
    stmt = select(User).where(User.discord_id == discord_id)
    result = await session.execute(stmt)
    user = result.scalar_one_or_none()

    if user is None:
        user = User(discord_id=discord_id)
        session.add(user)
        await session.flush()
        logger.info("Создан новый пользователь: %d", discord_id)

    return user


async def _reset_tokens_if_needed(user: User) -> bool:
    """
    Сбрасывает счётчик токенов, если last_token_reset < сегодня (MSK).

    Returns:
        True если произошёл сброс.
    """
    _MSK = timezone(timedelta(hours=3))
    today_msk = datetime.now(_MSK).date()
    if user.last_token_reset < today_msk:
        user.tokens_used_today = 0
        user.tickets_opened_today = 0
        user.last_token_reset = today_msk
        logger.info("Сброс лимита токенов для юзера %d (MSK).", user.discord_id)
        return True
    return False


async def _check_paywall(user: User) -> bool:
    """
    Проверяет, заблокирован ли пользователь paywall'ом.

    Returns:
        True — пользователь заблокирован (лимит исчерпан).
    """
    cfg = get_settings()

    # Автосброс при новом дне
    await _reset_tokens_if_needed(user)

    # Определяем лимит по уровню
    if user.role_level >= 3:
        limit = cfg.daily_token_limit_pro
    elif user.role_level == 2:
        limit = cfg.daily_token_limit_lite
    else:
        limit = cfg.daily_token_limit_free

    return user.tokens_used_today >= limit


async def create_ticket_for_user(
    inter: disnake.MessageInteraction | disnake.ApplicationCommandInteraction,
) -> None:
    """
    Создаёт тикет для пользователя (вызывается из menu_cog).
    Проверяет paywall, активный тикет, сервер.
    """
    await inter.response.defer(ephemeral=True)

    factory = get_session_factory()
    async with factory() as session:
        try:
            user = await _get_or_create_user(session, inter.author.id)

            # Проверяем paywall
            if await _check_paywall(user):
                await session.commit()
                await inter.followup.send(
                    embed=_build_paywall_embed(),
                    view=PaywallView(),
                    ephemeral=True,
                )
                return

            # Проверяем выбран ли сервер
            if not user.current_server:
                await session.commit()
                embed = disnake.Embed(
                    description=(
                        "⚠️ Сначала выберите сервер через "
                        "**🌍 Выбрать сервер** в главном меню."
                    ),
                    color=_WARN_COLOR,
                )
                await inter.followup.send(embed=embed, ephemeral=True)
                return

            # Проверяем существующий тикет
            if user.current_ticket_id:
                stmt = select(Ticket).where(
                    Ticket.ticket_id == user.current_ticket_id,
                    Ticket.status.in_([
                        TicketStatus.OPEN,
                        TicketStatus.IN_PROGRESS,
                    ]),
                )
                result = await session.execute(stmt)
                active_ticket = result.scalar_one_or_none()

                if active_ticket and active_ticket.channel_id:
                    # Проверяем что канал ещё существует
                    ch = inter.guild.get_channel(active_ticket.channel_id)
                    if ch:
                        await session.commit()
                        embed = disnake.Embed(
                            title="💬  Активный тикет найден",
                            description=(
                                f"Тикет: `{active_ticket.ticket_id}`\n"
                                f"Сервер: **{active_ticket.server}**\n\n"
                                f"Перейдите в канал <#{active_ticket.channel_id}> для продолжения.\n"
                                "Для нового тикета закройте текущий."
                            ),
                            color=_WARN_COLOR,
                        )
                        await inter.followup.send(
                            embed=embed,
                            view=CloseTicketView(active_ticket.ticket_id),
                            ephemeral=True,
                        )
                        return
                    else:
                        # Канал удалён — закрываем тикет, разрешаем новый
                        active_ticket.status = TicketStatus.CLOSED
                        user.current_ticket_id = None
                        await session.flush()
                        logger.info("Stale ticket %s: канал удалён, закрыт.", active_ticket.ticket_id)
                elif not active_ticket:
                    # Тикет закрыт/не найден — сбрасываем
                    user.current_ticket_id = None
                    await session.flush()

            # Создаём новый тикет
            now = datetime.now(timezone.utc)
            user.ticket_count += 1
            ticket_id = _generate_ticket_id()
            display_name = (
                f"Обращение №{user.ticket_count} "
                f"от {now.strftime('%d.%m.%Y')}"
            )

            ticket = Ticket(
                ticket_id=ticket_id,
                user_id=inter.author.id,
                server=user.current_server,
                status=TicketStatus.OPEN,
                display_name=display_name,
                last_activity=now,
            )
            session.add(ticket)
            user.current_ticket_id = ticket_id
            await session.flush()

            # Создаём приватный канал в Discord
            guild = inter.guild
            cfg = get_settings()
            category = guild.get_channel(cfg.ticket_category_id) if cfg.ticket_category_id else None

            overwrites = {
                guild.default_role: disnake.PermissionOverwrite(view_channel=False),
                inter.author: disnake.PermissionOverwrite(
                    view_channel=True, send_messages=True,
                    attach_files=True, read_message_history=True,
                ),
                guild.me: disnake.PermissionOverwrite(
                    view_channel=True, send_messages=True,
                    manage_channels=True, attach_files=True,
                ),
            }

            channel_name = f"ticket-{user.ticket_count:04d}"
            ticket_channel = await guild.create_text_channel(
                name=channel_name,
                category=category,
                overwrites=overwrites,
                topic=f"Тикет {ticket_id} | {inter.author} | {user.current_server}",
                reason=f"Тикет {ticket_id} от {inter.author}",
            )

            ticket.channel_id = ticket_channel.id
            await session.commit()

            # Приветственное сообщение в канале
            welcome_embed = disnake.Embed(
                title="✅  Тикет создан",
                description=(
                    f"**{display_name}**\n"
                    f"ID: `{ticket_id}`\n"
                    f"Сервер: **{user.current_server}**\n\n"
                    "💬 Задайте свой вопрос прямо здесь.\n"
                    "Я отвечу с помощью базы знаний Majestic RP.\n\n"
                    "⏱ Тикет автоматически закроется через "
                    "10 мин бездействия."
                ),
                color=_SUCCESS_COLOR,
                timestamp=now,
            )
            welcome_embed.set_footer(text=f"ID обращения: {ticket_id}")
            await ticket_channel.send(embed=welcome_embed)

            # Уведомляем пользователя в меню
            await inter.followup.send(
                embed=disnake.Embed(
                    description=f"✅ Тикет создан! Перейдите в {ticket_channel.mention}",
                    color=_SUCCESS_COLOR,
                ),
                ephemeral=True,
            )

        except Exception as exc:
            await session.rollback()
            logger.error("create_ticket error: %s", exc, exc_info=True)
            await inter.followup.send(
                embed=disnake.Embed(
                    title="⚠️  Ошибка",
                    description="Не удалось создать тикет.",
                    color=_ERROR_COLOR,
                ),
                ephemeral=True,
            )


# ── Persistent Views ────────────────────────────────────────


class AdCreateModal(disnake.ui.Modal):
    def __init__(self) -> None:
        components = [
            disnake.ui.TextInput(
                label="Текст рекламы",
                placeholder="Спонсорское объявление...",
                custom_id="ad_text",
                style=disnake.TextInputStyle.paragraph,
                max_length=100,
            )
        ]
        super().__init__(title="Добавление рекламы", custom_id="modal_ad_create", components=components)

    async def callback(self, inter: disnake.ModalInteraction) -> None:
        text_val = inter.text_values["ad_text"]
        from database import get_session_factory
        factory = get_session_factory()
        async with factory() as session:
            session.add(AdPool(ad_text=text_val, is_active=True))
            await session.commit()
            _reset_ad_cache()
            await inter.response.send_message(f"✅ Добавлено: {text_val}", ephemeral=True)


class AdManageView(disnake.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    @disnake.ui.button(label="➕ Добавить", style=disnake.ButtonStyle.success, custom_id="ad:add")
    async def btn_add(self, button: disnake.ui.Button, inter: disnake.MessageInteraction) -> None:
        await inter.response.send_modal(AdCreateModal())

    @disnake.ui.button(label="❌ Удалить", style=disnake.ButtonStyle.danger, custom_id="ad:del")
    async def btn_del(self, button: disnake.ui.Button, inter: disnake.MessageInteraction) -> None:
        await self._show_select(inter, "delete")

    @disnake.ui.button(label="🔄 Вкл/Выкл", style=disnake.ButtonStyle.primary, custom_id="ad:toggle")
    async def btn_toggle(self, button: disnake.ui.Button, inter: disnake.MessageInteraction) -> None:
        await self._show_select(inter, "toggle")

    @disnake.ui.button(label="📋 Список", style=disnake.ButtonStyle.secondary, custom_id="ad:list")
    async def btn_list(self, button: disnake.ui.Button, inter: disnake.MessageInteraction) -> None:
        from database import get_session_factory
        factory = get_session_factory()
        async with factory() as session:
            res = await session.execute(select(AdPool).order_by(AdPool.id))
            ads = res.scalars().all()
            if not ads:
                await inter.response.send_message("Пусто.", ephemeral=True)
                return
            msg = ""
            for ad in ads:
                stat = "✅ Вкл" if ad.is_active else "❌ Выкл"
                msg += f"**ID {ad.id}** | {stat} | `{ad.ad_text}`\n"
            await inter.response.send_message(msg, ephemeral=True)

    async def _show_select(self, inter: disnake.MessageInteraction, action: str):
        await inter.response.defer(ephemeral=True)
        from database import get_session_factory
        factory = get_session_factory()
        async with factory() as session:
            res = await session.execute(select(AdPool).order_by(AdPool.id))
            ads = res.scalars().all()
            if not ads:
                await inter.followup.send("Нет объявлений.", ephemeral=True)
                return
            await inter.followup.send(
                "Выберите объявление:",
                view=AdSelectView(ads, action),
                ephemeral=True
            )


class AdSelectMenu(disnake.ui.Select):
    def __init__(self, ads: list[AdPool], action: str):
        self.action = action
        opts = []
        for ad in ads:
            stat = "Вкл" if ad.is_active else "Выкл"
            label = f"[{stat}] ID:{ad.id} - {ad.ad_text}"
            if len(label) > 100: label = label[:97] + "..."
            opts.append(disnake.SelectOption(label=label, value=str(ad.id)))
        super().__init__(placeholder="Выберите объявление...", options=opts[:25]) # max 25 options in discord

    async def callback(self, inter: disnake.MessageInteraction):
        await inter.response.defer(ephemeral=True)
        ad_id = int(self.values[0])
        from database import get_session_factory
        factory = get_session_factory()
        async with factory() as session:
            res = await session.execute(select(AdPool).where(AdPool.id == ad_id))
            ad = res.scalar_one_or_none()
            if not ad:
                await inter.followup.send("Не найдено.", ephemeral=True)
                return
            if self.action == "delete":
                await session.delete(ad)
                msg = f"🗑 Удалено: {ad.ad_text}"
            elif self.action == "toggle":
                ad.is_active = not ad.is_active
                msg = f"🔄 Статус изменен на {'✅ Вкл' if ad.is_active else '❌ Выкл'}"
            await session.commit()
            _reset_ad_cache()
            await inter.followup.send(msg, ephemeral=True)

class AdSelectView(disnake.ui.View):
    def __init__(self, ads: list[AdPool], action: str):
        super().__init__(timeout=300)
        self.add_item(AdSelectMenu(ads, action))


class MainMenuView(disnake.ui.View):
    """
    Главное меню бота. Persistent — переживает рестарт.
    Все custom_id статичные.
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @disnake.ui.button(
        label="💬 Задать вопрос",
        style=disnake.ButtonStyle.primary,
        custom_id="main:ask_question",
    )
    async def btn_ask_question(
        self,
        button: disnake.ui.Button[MainMenuView],
        inter: disnake.MessageInteraction,
    ) -> None:
        """Создание или продолжение тикета."""
        await inter.response.defer(ephemeral=True)

        factory = get_session_factory()
        async with factory() as session:
            try:
                user = await _get_or_create_user(session, inter.author.id)

                # Проверяем paywall
                if await _check_paywall(user):
                    await session.commit()
                    await inter.followup.send(
                        embed=_build_paywall_embed(),
                        view=PaywallView(),
                        ephemeral=True,
                    )
                    return

                if user.role_level == 1 and user.tickets_opened_today >= 3:
                    await session.commit()
                    embed = disnake.Embed(
                        title="🚫 Лимит тикетов исчерпан",
                        description="На тарифе FREE доступно создание только 3 тикетов в сутки.\nОбновление лимита в 00:00 (UTC).",
                        color=_ERROR_COLOR,
                    )
                    await inter.followup.send(embed=embed, ephemeral=True)
                    return

                # Проверяем существующий активный тикет
                if user.current_ticket_id:
                    stmt = select(Ticket).where(
                        Ticket.ticket_id == user.current_ticket_id,
                        Ticket.status.in_([
                            TicketStatus.OPEN,
                            TicketStatus.IN_PROGRESS,
                        ]),
                    )
                    result = await session.execute(stmt)
                    active_ticket = result.scalar_one_or_none()

                    if active_ticket and active_ticket.channel_id:
                        await session.commit()
                        embed = disnake.Embed(
                            title="💬  Активный тикет найден",
                            description=(
                                f"У вас уже есть открытый тикет: "
                                f"`{active_ticket.ticket_id}`\n\n"
                                f"Перейдите в канал <#{active_ticket.channel_id}> "
                                "для продолжения диалога.\n\n"
                                "Чтобы закрыть тикет и начать новый, "
                                "нажмите кнопку ниже."
                            ),
                            color=_WARN_COLOR,
                        )
                        await inter.followup.send(
                            embed=embed,
                            view=CloseTicketView(active_ticket.ticket_id),
                            ephemeral=True,
                        )
                        return

                # Создаём новый тикет
                ticket_id = _generate_ticket_id()
                now = datetime.now(timezone.utc)
                ticket = Ticket(
                    ticket_id=ticket_id,
                    user_id=inter.author.id,
                    server=user.current_server or "unknown",
                    status=TicketStatus.OPEN,
                    last_activity=now,
                )
                session.add(ticket)

                user.current_ticket_id = ticket_id
                user.tickets_opened_today += 1
                user.ticket_count += 1

                await session.flush()

                # Создаём приватный канал
                guild = inter.guild
                cfg = get_settings()
                category = guild.get_channel(cfg.ticket_category_id) if cfg.ticket_category_id else None
                overwrites = {
                    guild.default_role: disnake.PermissionOverwrite(view_channel=False),
                    inter.author: disnake.PermissionOverwrite(
                        view_channel=True, send_messages=True,
                        attach_files=True, read_message_history=True,
                    ),
                    guild.me: disnake.PermissionOverwrite(
                        view_channel=True, send_messages=True,
                        manage_channels=True, attach_files=True,
                    ),
                }
                channel_name = f"ticket-{user.ticket_count:04d}"
                ticket_channel = await guild.create_text_channel(
                    name=channel_name, category=category, overwrites=overwrites,
                    topic=f"Тикет {ticket_id} | {inter.author} | {ticket.server}",
                )
                ticket.channel_id = ticket_channel.id
                await session.commit()

                # Приветствие в канале
                welcome = disnake.Embed(
                    title="✅  Тикет создан",
                    description=(
                        f"Ваш тикет: `{ticket_id}`\n\n"
                        "💬 Задайте свой вопрос прямо здесь.\n"
                        "Я отвечу с помощью базы знаний Majestic RP."
                    ),
                    color=_SUCCESS_COLOR,
                    timestamp=now,
                )
                welcome.set_footer(text="Тикет закроется через 10 мин бездействия")
                await ticket_channel.send(content=inter.author.mention, embed=welcome)

                await inter.followup.send(
                    embed=disnake.Embed(
                        description=f"✅ Тикет создан! Перейдите в {ticket_channel.mention}",
                        color=_SUCCESS_COLOR,
                    ),
                    ephemeral=True,
                )

            except Exception as exc:
                await session.rollback()
                logger.error("Ошибка при создании тикета: %s", exc, exc_info=True)
                await inter.followup.send(
                    embed=disnake.Embed(
                        title="⚠️  Ошибка",
                        description="Не удалось создать тикет. Попробуйте позже.",
                        color=_ERROR_COLOR,
                    ),
                    ephemeral=True,
                )

    @disnake.ui.button(
        label="💳 Купить подписку",
        style=disnake.ButtonStyle.success,
        custom_id="main:buy_subscription",
    )
    async def btn_buy_subscription(
        self,
        button: disnake.ui.Button[MainMenuView],
        inter: disnake.MessageInteraction,
    ) -> None:
        """Информация о подписке."""
        embed = disnake.Embed(
            title="💳  Каратель 2 — Premium",
            description=(
                "Расширьте возможности бота:\n\n"
                "**Бесплатный план:**\n"
                "• 5 000 токенов / день\n"
                "• Стандартная скорость ответов\n\n"
                "**Каратель 2 (Premium):**\n"
                "• 50 000 токенов / день\n"
                "• Приоритетная обработка\n"
                "• Доступ к расширенной базе знаний\n\n"
                "Для оформления подписки свяжитесь с администратором."
            ),
            color=_BRAND_COLOR,
        )
        await inter.response.send_message(embed=embed, ephemeral=True)

    @disnake.ui.button(
        label="📢 Управление рекламой",
        style=disnake.ButtonStyle.danger,
        custom_id="main:ad_manage",
        row=1,
    )
    async def btn_ad_manage(
        self,
        button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        from config import get_settings
        cfg = get_settings()
        if inter.author.id != cfg.owner_id:
            await inter.response.send_message("⛔ У вас нет доступа к этому меню.", ephemeral=True)
            return
        await inter.response.send_message("⚙️ **Управление рекламой**", view=AdManageView(), ephemeral=True)

    @disnake.ui.button(
        label="⚙️ Панель парсинга",
        style=disnake.ButtonStyle.danger,
        custom_id="main:parse_manage",
        row=1,
    )
    async def btn_parse_manage(
        self,
        button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        from config import get_settings
        cfg = get_settings()
        if inter.author.id != cfg.owner_id:
            await inter.response.send_message("⛔ У вас нет доступа к этому меню.", ephemeral=True)
            return
        # Lazy import ParseView
        from bot.cogs.parse_cog import ParseView
        await inter.response.send_message("⚙️ **Панель парсинга (Playwright)**", view=ParseView(), ephemeral=True)

    @disnake.ui.button(
        label="👤 Мой профиль",
        style=disnake.ButtonStyle.secondary,
        custom_id="main:my_profile",
    )
    async def btn_my_profile(
        self,
        button: disnake.ui.Button[MainMenuView],
        inter: disnake.MessageInteraction,
    ) -> None:
        """Отображение профиля пользователя."""
        await inter.response.defer(ephemeral=True)

        factory = get_session_factory()
        async with factory() as session:
            try:
                user = await _get_or_create_user(session, inter.author.id)
                await _reset_tokens_if_needed(user)
                await session.commit()

                embed = _build_profile_embed(user)
                await inter.followup.send(embed=embed, ephemeral=True)

            except Exception as exc:
                await session.rollback()
                logger.error("Ошибка при получении профиля: %s", exc)
                await inter.followup.send(
                    embed=disnake.Embed(
                        title="⚠️  Ошибка",
                        description="Не удалось загрузить профиль.",
                        color=_ERROR_COLOR,
                    ),
                    ephemeral=True,
                )


class PaywallView(disnake.ui.View):
    """
    View с кнопкой покупки подписки. Persistent.
    Отображается при исчерпании лимита.
    """

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @disnake.ui.button(
        label="⬆️ Купить подписку",
        style=disnake.ButtonStyle.success,
        custom_id="paywall:buy",
    )
    async def btn_buy(
        self,
        button: disnake.ui.Button[PaywallView],
        inter: disnake.MessageInteraction,
    ) -> None:
        factory = get_session_factory()
        async with factory() as session:
            res = await session.execute(
                select(User).where(User.discord_id == inter.author.id)
            )
            user = res.scalar_one_or_none()
            role = user.role_level if user else 1

        if role >= 3:
            # PRO — лимит исчерпан, но выше некуда
            desc = (
                "У вас уже максимальный тариф **PRO**.\n\n"
                "Дневной лимит обновится в **00:00 МСК**."
            )
        elif role == 2:
            # LITE → предлагаем PRO
            desc = (
                "У вас тариф **LITE**. Повысьте до **PRO** для:\n\n"
                "• **5x** объём токенов в день\n"
                "• **OCR** — распознавание скриншотов\n"
                "• Приоритетная поддержка\n\n"
                "Для оформления свяжитесь с администратором.\n"
                "После оплаты лимит обновится автоматически."
            )
        else:
            # FREE → предлагаем LITE и PRO
            desc = (
                "У вас тариф **FREE**. Доступные апгрейды:\n\n"
                "**LITE** — 3x объём токенов в день\n"
                "**PRO** — 5x объём + OCR + приоритет\n\n"
                "Для оформления свяжитесь с администратором.\n"
                "После оплаты лимит обновится автоматически."
            )

        embed = disnake.Embed(
            title="💳  Подписка КарательБот",
            description=desc,
            color=_SUCCESS_COLOR,
        )
        await inter.response.send_message(embed=embed, ephemeral=True)


class ContinueDialogView(disnake.ui.View):
    """
    Кнопка «Продолжить диалог» в предупреждении за 1 мин (ТЗ §8.5).
    Сбрасывает таймер неактивности тикета.
    """

    def __init__(self, ticket_id: str) -> None:
        super().__init__(timeout=120)
        self._ticket_id = ticket_id

    @disnake.ui.button(
        label="💬 Продолжить диалог",
        style=disnake.ButtonStyle.success,
    )
    async def btn_continue(
        self,
        button: disnake.ui.Button,
        inter: disnake.MessageInteraction,
    ) -> None:
        factory = get_session_factory()
        async with factory() as session:
            try:
                stmt = select(Ticket).where(Ticket.ticket_id == self._ticket_id)
                result = await session.execute(stmt)
                ticket = result.scalar_one_or_none()

                if ticket and ticket.status in (TicketStatus.OPEN, TicketStatus.IN_PROGRESS):
                    ticket.last_activity = datetime.now(timezone.utc)
                    await session.commit()

                    embed = disnake.Embed(
                        description="✅ Диалог продолжен. Активность зафиксирована. Таймер сброшен.",
                        color=_SUCCESS_COLOR,
                    )
                    await inter.response.send_message(embed=embed)
                else:
                    await inter.response.send_message(
                        embed=disnake.Embed(
                            description="⚠️ Тикет уже закрыт.",
                            color=_WARN_COLOR,
                        ),
                    )
            except Exception as exc:
                logger.error("ContinueDialog error: %s", exc)
                await inter.response.send_message("⚠️ Ошибка.", ephemeral=True)


class CloseTicketView(disnake.ui.View):
    """
    View для закрытия текущего тикета.
    Не persistent (динамический ticket_id).
    """

    def __init__(self, ticket_id: str) -> None:
        super().__init__(timeout=300)  # 5 минут
        self._ticket_id = ticket_id

    @disnake.ui.button(
        label="🔒 Закрыть тикет",
        style=disnake.ButtonStyle.danger,
        custom_id="ticket:close_current",
    )
    async def btn_close(
        self,
        button: disnake.ui.Button[CloseTicketView],
        inter: disnake.MessageInteraction,
    ) -> None:
        await inter.response.defer(ephemeral=True)

        factory = get_session_factory()
        async with factory() as session:
            try:
                stmt = select(Ticket).where(Ticket.ticket_id == self._ticket_id)
                result = await session.execute(stmt)
                ticket = result.scalar_one_or_none()

                if ticket:
                    ticket.status = TicketStatus.CLOSED
                    ticket.closed_at = datetime.now(timezone.utc)

                # Сбрасываем current_ticket_id у юзера
                user = await _get_or_create_user(session, inter.author.id)
                user.current_ticket_id = None

                await session.commit()

                embed = disnake.Embed(
                    title="🔒  Тикет закрыт",
                    description=(
                        f"Тикет `{self._ticket_id}` закрыт.\n"
                        "Вы можете создать новый через меню."
                    ),
                    color=_SUCCESS_COLOR,
                )
                await inter.followup.send(embed=embed, ephemeral=True)

                # Удаляем тикет-канал из Discord
                if ticket and ticket.channel_id:
                    try:
                        ch = inter.guild.get_channel(ticket.channel_id) if inter.guild else None
                        if ch is None and inter.guild:
                            try:
                                ch = await inter.guild.fetch_channel(ticket.channel_id)
                            except Exception:
                                ch = None
                        if ch:
                            await asyncio.sleep(5)
                            await ch.delete(reason=f"Тикет {self._ticket_id} закрыт пользователем")
                            logger.info("Канал %s удалён (закрыт пользователем).", ch.name)
                    except Exception as e:
                        logger.error("Ошибка удаления канала %d: %s", ticket.channel_id, e)

            except Exception as exc:
                await session.rollback()
                logger.error("Ошибка при закрытии тикета: %s", exc)
                await inter.followup.send(
                    embed=disnake.Embed(
                        title="⚠️  Ошибка",
                        description="Не удалось закрыть тикет.",
                        color=_ERROR_COLOR,
                    ),
                    ephemeral=True,
                )


class AdditionalTextModal(disnake.ui.Modal):
    def __init__(self, ticket_id: str, max_len: int = 2000) -> None:
        self.ticket_id = ticket_id
        components = [
            disnake.ui.TextInput(
                label="Дополнительный текст",
                placeholder="Вставьте сюда уточняющую информацию, логи, описания...",
                custom_id="additional_text_input",
                style=disnake.TextInputStyle.paragraph,
                min_length=10,
                max_length=max_len,
            )
        ]
        super().__init__(
            title="Дозагрузка текста",
            custom_id=f"modal_add_text_{ticket_id}",
            components=components,
        )

    async def callback(self, inter: disnake.ModalInteraction) -> None:
        await inter.response.defer(ephemeral=True)
        text_val = inter.text_values["additional_text_input"]
        
        # Мы используем lazy импорт фабрики, так как мы уже в ticket_cog.py
        from database import get_session_factory
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(Ticket).where(Ticket.ticket_id == self.ticket_id)
            result = await session.execute(stmt)
            ticket = result.scalar_one_or_none()
            if not ticket or ticket.status == TicketStatus.CLOSED:
                await inter.followup.send("Тикет уже закрыт.", ephemeral=True)
                return
            
            if ticket.added_docs_count >= 10:
                await inter.followup.send("⚠️ Превышен лимит (макс. 10 документов).", ephemeral=True)
                return
            if ticket.added_chars_total + len(text_val) > 50000:
                await inter.followup.send("⚠️ Превышен лимит символов (макс. 50 000).", ephemeral=True)
                return
            
            # Обновляем счетчики
            ticket.added_docs_count += 1
            ticket.added_chars_total += len(text_val)
            
            user_msg = Message(
                ticket_id=ticket.ticket_id,
                role=MessageRole.USER,
                content="(Добавлено через текстовое меню)",
                attached_context=text_val,
            )
            session.add(user_msg)
            await session.commit()
            
            await inter.followup.send(
                "✅ Текст успешно добавлен в контекст тикета! Напишите ваш уточняющий вопрос в чат.",
                ephemeral=True
            )


class AdditionalInfoView(disnake.ui.View):
    def __init__(self, ticket_id: str | None = None) -> None:
        super().__init__(timeout=None)
        self.ticket_id = ticket_id

    async def _resolve_ticket_id(self, inter: disnake.MessageInteraction) -> str | None:
        """Извлекает ticket_id из channel_id (для persistent mode после рестарта)."""
        if self.ticket_id:
            return self.ticket_id
        from database import get_session_factory
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(Ticket).where(Ticket.channel_id == inter.channel_id)
            res = await session.execute(stmt)
            ticket = res.scalar_one_or_none()
            if ticket:
                self.ticket_id = ticket.ticket_id
                return ticket.ticket_id
        return None

    @disnake.ui.button(label="📕 Доп. база знаний", style=disnake.ButtonStyle.primary, custom_id="add_info:upload_file")
    async def btn_upload_file(self, button: disnake.ui.Button, inter: disnake.MessageInteraction) -> None:
        from database import get_session_factory
        from models import User
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(User).where(User.discord_id == inter.author.id)
            res = await session.execute(stmt)
            user = res.scalar_one_or_none()
            if not user or user.role_level < 2:
                await inter.response.send_message(
                    "⚠️ Доп. база знаний доступна на тарифах **LITE** и **PRO**.",
                    ephemeral=True,
                )
                return

        await inter.response.send_message(
            "📕 Прикрепите текстовый файл (`.txt`) или скриншот (`.png`, `.jpg`) "
            "к вашему следующему сообщению в этот чат.\n\n"
            f"Лимит символов: **{'до 7 МБ (OCR)' if user.role_level >= 3 else 'до 2 000 символов'}**",
            ephemeral=True,
        )

    @disnake.ui.button(label="⏭️ Пропустить", style=disnake.ButtonStyle.secondary, custom_id="add_info:skip")
    async def btn_skip(self, button: disnake.ui.Button, inter: disnake.MessageInteraction) -> None:
        await inter.message.edit(view=None)
        await inter.response.send_message("Хорошо, жду ваших следующих вопросов.", ephemeral=True)

    @disnake.ui.button(label="📚 Мои загрузки", style=disnake.ButtonStyle.success, custom_id="add_info:my_docs")
    async def btn_my_docs(self, button: disnake.ui.Button, inter: disnake.MessageInteraction) -> None:
        await inter.response.defer(ephemeral=True)
        tid = await self._resolve_ticket_id(inter)
        if not tid:
            await inter.followup.send("Тикет не найден.", ephemeral=True)
            return
        from database import get_session_factory
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(Ticket).where(Ticket.ticket_id == tid)
            res = await session.execute(stmt)
            ticket = res.scalar_one_or_none()
            if not ticket:
                await inter.followup.send("Тикет не найден.", ephemeral=True)
                return
            embed = disnake.Embed(
                title="📚 Загруженная информация",
                description=(
                    f"**Документов:** {ticket.added_docs_count} / 10\n"
                    f"**Символов:** {ticket.added_chars_total:,} / 50,000"
                ),
                color=0x5865F2
            )
            await inter.followup.send(embed=embed, ephemeral=True)


# ── DB helpers (RAG) ─────────────────────────────────────────


async def _fetch_server_rules(
    session: AsyncSession,
    server_name: str | None,
) -> str:
    """
    Извлекает тексты документов (правила) из БД.
    Собирает документы для конкретного сервера + глобальные (server_name IS NULL).
    Ранжирует по релевантности к вопросу (если передан).
    Обрезает до _MAX_RULES_CONTEXT_CHARS.
    """
    stmt = (
        select(Document)
        .where(
            (Document.server_name == server_name)
            | (Document.server_name.is_(None))  # глобальные правила
        )
        .order_by(Document.doc_type, Document.id)
    )
    result = await session.execute(stmt)
    docs: list[Document] = list(result.scalars().all())

    if not docs:
        logger.warning(
            "Правила не найдены для сервера '%s'.", server_name,
        )
        return ""

    parts: list[str] = []
    total_len = 0
    for doc in docs:
        header = f"=== [{doc.doc_type.value.upper()}] {doc.title} ==="
        chunk = f"{header}\n{doc.content}"
        if total_len + len(chunk) > _MAX_RULES_CONTEXT_CHARS:
            remaining = _MAX_RULES_CONTEXT_CHARS - total_len
            if remaining > 100:
                parts.append(chunk[:remaining] + "\n[…обрезано]")
            break
        parts.append(chunk)
        total_len += len(chunk)

    logger.info(
        "Загружено %d/%d документов для контекста (%d символов).",
        len(parts), len(docs), total_len,
    )
    return "\n\n".join(parts)


def _split_into_chunks(text: str, chunk_size: int = 1000, overlap: int = 150) -> list[str]:
    """
    Разбивает текст на чанки по ~chunk_size символов.
    Разрезает по параграфам (\\n\\n) чтобы не рвать предложения.

    Оптимальный размер 800-1200 символов для точного семантического поиска.
    """
    if len(text) <= chunk_size:
        return [text]

    chunks: list[str] = []
    start = 0

    while start < len(text):
        end = start + chunk_size

        if end >= len(text):
            chunks.append(text[start:])
            break

        # Ищем ближайший разрыв параграфа для красивого среза
        cut = text.rfind("\n\n", start + chunk_size // 2, end + 200)
        if cut == -1:
            # Нет параграфа — ищем перенос строки
            cut = text.rfind("\n", start + chunk_size // 2, end + 100)
        if cut == -1:
            # Нет переноса — ищем точку + пробел
            cut = text.rfind(". ", start + chunk_size // 2, end + 50)
            if cut != -1:
                cut += 1  # включаем точку
        if cut == -1:
            cut = end

        chunks.append(text[start:cut])
        start = max(cut - overlap, start + 1)  # Перекрытие

    return chunks


def _extract_relevant_window(
    chunk_text: str,
    question: str,
    words: list[str],
    numbers: list[str],
    window_size: int = 3000,
) -> str:
    """
    Умная вырезка: находит самое релевантное место в большом чанке
    и возвращает окно window_size символов вокруг него.

    Приоритет поиска:
    1. Точное совпадение "статья N" / "ст. N" / "пункт N"
    2. Ключевые слова из вопроса (длиной >= 4 символов)
    3. Если ничего не найдено — возвращает начало чанка
    """
    import re as _re

    # Если чанк и так маленький — возвращаем целиком
    if len(chunk_text) <= window_size:
        return chunk_text

    chunk_lower = chunk_text.lower()
    best_pos: int | None = None
    best_priority = 999  # чем меньше, тем лучше

    # 1. Ищем номера статей (самый высокий приоритет)
    for num in numbers:
        for pattern in (f"статья {num}", f"ст. {num}", f"пункт {num}", f"п. {num}",
                        f"раздел {num}", f"глава {num}"):
            pos = chunk_lower.find(pattern)
            if pos != -1 and best_priority > 1:
                best_pos = pos
                best_priority = 1
                break

    # 2. Ищем ключевые слова из вопроса (>= 4 символов)
    if best_priority > 2:
        q_lower = question.lower()
        # Извлекаем значимые слова
        q_words = [w for w in _re.findall(r'[а-яёa-z]{4,}', q_lower)
                   if w not in {"какой", "какое", "какая", "какие", "этот",
                                "этих", "будет", "может", "можно", "нужно",
                                "если", "тогда", "очень", "такой", "более",
                                "менее", "после", "перед", "через", "также"}]
        for word in q_words:
            pos = chunk_lower.find(word)
            if pos != -1 and best_priority > 2:
                best_pos = pos
                best_priority = 2

    # 3. Ищем слова из words (alias-расширения)
    if best_priority > 3:
        for word in words:
            if len(word) >= 3:
                pos = chunk_lower.find(word)
                if pos != -1 and best_priority > 3:
                    best_pos = pos
                    best_priority = 3

    # Если ничего не нашли — начало чанка
    if best_pos is None:
        return chunk_text[:window_size] + "\n[…]"

    # Вырезаем окно вокруг найденной позиции
    half = window_size // 2
    start = max(0, best_pos - half)
    end = min(len(chunk_text), start + window_size)

    # Корректируем start если end упёрся в конец
    if end == len(chunk_text):
        start = max(0, end - window_size)

    fragment = chunk_text[start:end]

    # Добавляем маркеры обрезки
    prefix = "[…] " if start > 0 else ""
    suffix = " […]" if end < len(chunk_text) else ""

    return f"{prefix}{fragment}{suffix}"


async def _fetch_relevant_rules(
    session: AsyncSession,
    server_name: str | None,
    question: str,
) -> str:
    """
    Гибридный поиск по ВСЕЙ базе знаний сервера без фильтрации по типу.

    Pipeline:
      0) Article Direct Lookup (точные номера статей)
      1) pgvector semantic search (cosine similarity, top-30)
      2) PostgreSQL Full-Text Search (русский стеммер, top-30)
      3) Title matching (ILIKE по заголовкам)
      4) Reciprocal Rank Fusion (RRF) для объединения результатов
      5) Type tie-breaker: LAW > CHARTER > GLOBAL_RULE > SERVER_RULE
    """
    import re as _re

    from ai.embedding_service import embed_text
    from sqlalchemy import text as sa_text

    # ── Аббревиатуры → keywords (расширяют embedding запрос, БЕЗ type bias) ──
    _ALIASES: dict[str, list[str]] = {
        # ── Кодексы (аббревиатуры) ──
        "ук": ["уголовный кодекс"],
        "укшка": ["уголовный кодекс"],
        "уголовка": ["уголовный кодекс"],
        "пк": ["процессуальный кодекс"],
        "пкшка": ["процессуальный кодекс"],
        "процессуалка": ["процессуальный кодекс"],
        "ак": ["административный кодекс"],
        "акша": ["административный кодекс"],
        "административка": ["административный кодекс"],
        "кз": ["конституционный закон"],
        "кзшка": ["конституционный закон"],
        "дк": ["дорожный кодекс"],
        "дкшка": ["дорожный кодекс"],
        "дорожка": ["дорожный кодекс"],
        "эк": ["этический кодекс"],
        "экшка": ["этический кодекс"],
        "этичка": ["этический кодекс"],
        "этика": ["этический кодекс"],
        "гк": ["гражданский кодекс"],
        "коап": ["административные правонарушения"],
        "удо": ["удостоверение предъявление"],
        # ── Организации ──
        "ems": ["emergency медицинская служба"],
        "lspd": ["police полиция"],
        "fib": ["federal бюро расследований"],
        "gov": ["government правительство"],
        "sahp": ["highway patrol патруль"],
        "sang": ["national guard гвардия"],
        "sd": ["sheriff шериф"],
        # ── Правила (аббревиатуры) ──
        "опп": ["основные правила проекта"],
        "пвп": ["правила военного положения"],
        "пго": ["правила государственных организаций"],
        # ── RP-термины (русские) ──
        "дм": ["DM deathmatch убийство без причины"],
        "дэмка": ["DM deathmatch убийство без причины"],
        "рдм": ["RDM random deathmatch убийство без причины"],
        "тимкилл": ["teamkill убийство сотрудника"],
        "вдм": ["VDM vehicle deathmatch наезд"],
        "пг": ["powergaming PG паверплей преувеличение возможностей"],
        "паверплей": ["powergaming powerplay PG"],
        "мг": ["metagaming MG метагейминг"],
        "метагейм": ["metagaming MG метагейминг"],
        "метагейминг": ["metagaming MG"],
        "багюз": ["bug abuse багоюз"],
        "нонрп": ["non RP NRP нарушение отыгровки"],
        "деморган": ["demorgan наказание бан"],
        # ── RP-термины (латинские) ──
        "dm": ["deathmatch DM убийство без причины"],
        "rdm": ["random deathmatch RDM убийство без причины"],
        "vdm": ["vehicle deathmatch VDM наезд"],
        "pg": ["powergaming PG паверплей"],
        "mg": ["metagaming MG метагейминг"],
        "nrp": ["non RP NRP нарушение отыгровки"],
        "rp": ["roleplay отыгровка"],
        "tk": ["teamkill тимкилл убийство сотрудника"],
        "fly": ["fly hack нелегитимный полет"],
        "sb": ["speed boost ускорение"],
        "ck": ["character kill убийство персонажа"],
        # ── Правила (разговорные / слэнг) ──
        "основных": ["основные правила проекта"],
        "основные": ["основные правила проекта"],
        "банда": ["криминальные организации банда"],
        "банду": ["криминальные организации банда"],
        "банды": ["криминальные организации банда"],
        "гангстер": ["криминальные организации банда"],
        "мафия": ["криминальные организации войны"],
        "мафий": ["криминальные организации войны"],
        "мафии": ["криминальные организации войны"],
        "воевать": ["войны территорию"],
        "ограб": ["ограбления похищения"],
        "наркота": ["наркотики наркотических"],
        "наркотики": ["наркотических оборот"],
        "нарко": ["наркотических наркотики"],
        "варн": ["warn предупреждение WARN"],
        "варна": ["warn предупреждение WARN"],
        "лидерка": ["лидеров фракций лидерство"],
        "лидерство": ["лидеров фракций передача"],
        "тюрьма": ["деморган наказание"],
        "кпз": ["камера предварительного задержания"],
        "фракция": ["организация фракция"],
        "цех": ["цехов дилеров захват"],
        "теракт": ["терактов захватов"],
        "поставка": ["поставок перехват"],
        "захват": ["захватов цехов территорию"],
        "война": ["войны территорию"],
    }

    q_lower = question.lower()
    words = _re.findall(r'[а-яa-z0-9]+', q_lower)

    expanded_query = question  # расширенный запрос для embedding

    for word in words:
        if word in _ALIASES:
            expanded_query += " " + " ".join(_ALIASES[word])

    # Номера статей — расширение для формата "Статья N, Примечание M"
    numbers = _re.findall(r'\d+\.?\d*', question)
    for num in numbers:
        if "." in num:
            # "6.3" → "статья 6 примечание 3"
            parts = num.split(".", 1)
            article = parts[0]
            note = parts[1]
            expanded_query += f" статья {article} примечание {note}"
        else:
            expanded_query += f" статья {num}"

    # ── 0. Article Direct Lookup (мгновенный, 100% точность) ──
    # Если запрос содержит номера — ищем в articles таблице (все типы!)
    if numbers:
        direct_parts: list[str] = []
        direct_total_len = 0

        # Извлекаем ключевые слова ТОЛЬКО из раскрытых алиасов (не из вопроса!)
        _alias_words: set[str] = set()
        for word in words:
            if word in _ALIASES:
                for phrase in _ALIASES[word]:
                    for kw in _re.findall(r'[а-яё]{4,}', phrase.lower()):
                        if kw not in ("статья", "примечание", "кодекс", "закон"):
                            _alias_words.add(kw)
        alias_kws = list(_alias_words)[:3]

        # Fallback: если алиасов нет — используем длинные слова из запроса как title-хинты
        if not alias_kws:
            _TITLE_STOP = {
                "статья", "статьи", "примечание", "кодекс", "закон",
                "часть", "пункт", "какое", "какой", "какая", "какие",
                "скажи", "расскажи", "объясни", "покажи",
            }
            for w in words:
                if len(w) >= 5 and w not in _TITLE_STOP:
                    alias_kws.append(w)
            alias_kws = alias_kws[:3]

        for num in numbers[:3]:  # макс 3 номера
            # Строим SQL с фильтрацией по doc_title если есть alias keywords
            if alias_kws:
                title_conditions = " OR ".join(
                    f"doc_title ILIKE :kw{i}" for i in range(len(alias_kws))
                )
                params: dict = {
                    f"kw{i}": f"%{kw}%" for i, kw in enumerate(alias_kws)
                }
                params["srv"] = server_name

                if "." in num:
                    params["num"] = num
                    art_sql = sa_text(f"""
                        SELECT article_number, article_title, full_text, doc_title, doc_type
                        FROM articles
                        WHERE article_number = :num
                          AND (server_name = :srv OR server_name IS NULL)
                          AND ({title_conditions})
                        ORDER BY doc_title
                        LIMIT 5
                    """)
                else:
                    params["num"] = num
                    params["num_prefix"] = f"{num}.%"
                    art_sql = sa_text(f"""
                        SELECT article_number, article_title, full_text, doc_title, doc_type
                        FROM articles
                        WHERE (article_number = :num OR article_number LIKE :num_prefix)
                          AND (server_name = :srv OR server_name IS NULL)
                          AND ({title_conditions})
                        ORDER BY doc_title, article_number
                        LIMIT 10
                    """)
            else:
                # Нет alias — ищем во всех документах
                params = {"srv": server_name}
                if "." in num:
                    params["num"] = num
                    art_sql = sa_text("""
                        SELECT article_number, article_title, full_text, doc_title, doc_type
                        FROM articles
                        WHERE article_number = :num
                          AND (server_name = :srv OR server_name IS NULL)
                        ORDER BY doc_title
                        LIMIT 5
                    """)
                else:
                    params["num"] = num
                    params["num_prefix"] = f"{num}.%"
                    art_sql = sa_text("""
                        SELECT article_number, article_title, full_text, doc_title, doc_type
                        FROM articles
                        WHERE (article_number = :num OR article_number LIKE :num_prefix)
                          AND (server_name = :srv OR server_name IS NULL)
                        ORDER BY doc_title, article_number
                        LIMIT 10
                    """)

            art_result = await session.execute(art_sql, params)
            rows = art_result.fetchall()

            for row in rows:
                title_part = f" — {row.article_title}" if row.article_title else ""
                dtype = getattr(row, 'doc_type', 'LAW') or 'LAW'
                header = f"=== [{dtype}] {row.doc_title} | Статья {row.article_number}{title_part} ==="
                piece = f"{header}\n{row.full_text}"
                if direct_total_len + len(piece) > _MAX_RULES_CONTEXT_CHARS:
                    break
                direct_parts.append(piece)
                direct_total_len += len(piece)

        if direct_parts:
            logger.info(
                "Article Direct Lookup: найдено %d статей для '%s' (alias_kws=%s, ctx=%d)",
                len(direct_parts), question[:60], alias_kws, direct_total_len,
            )
            return "\n\n".join(direct_parts)

    # ── 0.5 Alias Direct Lookup (для PG/DM/RDM и др. аббревиатур) ──
    # Если алиас сработал, но номеров нет — ищем статьи по title
    if not numbers:
        matched_aliases: list[str] = []
        for word in words:
            if word in _ALIASES:
                for phrase in _ALIASES[word]:
                    # Извлекаем uppercase аббревиатуры (PG, DM, RDM, VDM, NLR...)
                    for token in phrase.split():
                        if token.isupper() and 2 <= len(token) <= 6:
                            matched_aliases.append(token)
                    # И длинные английские слова (powergaming, deathmatch...)
                    for token in phrase.split():
                        if _re.match(r'^[a-zA-Z]{6,}$', token):
                            matched_aliases.append(token)

        if matched_aliases:
            # Дедупликация
            matched_aliases = list(dict.fromkeys(matched_aliases))[:5]

            alias_conditions = " OR ".join(
                f"article_title ILIKE :alias{i}" for i in range(len(matched_aliases))
            )
            alias_params: dict = {
                f"alias{i}": f"%{alias}%" for i, alias in enumerate(matched_aliases)
            }
            alias_params["srv"] = server_name

            alias_sql = sa_text(f"""
                SELECT article_number, article_title, full_text, doc_title, doc_type
                FROM articles
                WHERE ({alias_conditions})
                  AND (server_name = :srv OR server_name IS NULL)
                ORDER BY doc_title
                LIMIT 5
            """)

            alias_result = await session.execute(alias_sql, alias_params)
            alias_rows = alias_result.fetchall()

            if alias_rows:
                alias_parts: list[str] = []
                alias_total_len = 0
                for row in alias_rows:
                    title_part = f" — {row.article_title}" if row.article_title else ""
                    dtype = getattr(row, 'doc_type', 'GLOBAL_RULE') or 'GLOBAL_RULE'
                    header = f"=== [{dtype}] {row.doc_title} | Правило {row.article_number}{title_part} ==="
                    piece = f"{header}\n{row.full_text}"
                    if alias_total_len + len(piece) > _MAX_RULES_CONTEXT_CHARS:
                        break
                    alias_parts.append(piece)
                    alias_total_len += len(piece)

                if alias_parts:
                    logger.info(
                        "Alias Direct Lookup: найдено %d статей для '%s' (aliases=%s, ctx=%d)",
                        len(alias_parts), question[:60], matched_aliases, alias_total_len,
                    )
                    return "\n\n".join(alias_parts)

    # ── Candidate pool: (score, title, content, doc_type, chunk_index, source) ──
    from models import DocumentChunk

    _PGVECTOR_TOP = 30
    _FTS_TOP = 30

    # Дедупликация по (title, chunk_index)
    seen_keys: set[tuple[str, int]] = set()
    # RRF accumulator: key → {"title", "content", "doc_type", "chunk_index", "rrf_score"}
    rrf_results: dict[tuple[str, int], dict] = {}
    _RRF_K = 60  # стандартная константа RRF

    def _add_rrf(title: str, content: str, doc_type: str, chunk_index: int,
                 rank: int, weight: float = 1.0) -> None:
        """Добавляет результат в RRF accumulator."""
        key = (title, chunk_index)
        rrf_score = weight / (_RRF_K + rank)
        if key in rrf_results:
            rrf_results[key]["rrf_score"] += rrf_score
        else:
            rrf_results[key] = {
                "title": title,
                "content": content,
                "doc_type": doc_type,
                "chunk_index": chunk_index,
                "rrf_score": rrf_score,
            }

    # ── 1. Semantic search через pgvector ──
    try:
        query_embedding = await embed_text(expanded_query)
    except Exception as e:
        logger.warning("Embedding failed: %s, fallback to FTS+keyword", e)
        query_embedding = None

    if query_embedding:
        vec_str = "[" + ",".join(str(v) for v in query_embedding) + "]"
        sql = sa_text("""
            SELECT content, title, doc_type, chunk_index,
                   1 - (chunk_vector <=> CAST(:qvec AS vector)) AS similarity
            FROM document_chunks
            WHERE chunk_vector IS NOT NULL
              AND (server_name = :srv OR server_name IS NULL)
            ORDER BY chunk_vector <=> CAST(:qvec AS vector)
            LIMIT :lim
        """)
        result = await session.execute(sql, {
            "qvec": vec_str,
            "srv": server_name,
            "lim": _PGVECTOR_TOP,
        })
        for rank, row in enumerate(result, start=1):
            _add_rrf(row.title, row.content, row.doc_type, row.chunk_index,
                     rank, weight=1.0)

    # ── 2. PostgreSQL Full-Text Search (русский стеммер) ──
    # Строим tsquery из значимых слов вопроса (+ расширения из aliases)
    fts_words = _re.findall(r'[а-яёa-z]{2,}', expanded_query.lower())
    # Фильтруем стоп-слова
    _STOP_WORDS = {
        "как", "что", "кто", "где", "когда", "какой", "какая", "какое", "какие",
        "этот", "этих", "будет", "может", "можно", "нужно", "если", "тогда",
        "очень", "такой", "более", "менее", "после", "перед", "через", "также",
        "при", "для", "или", "это", "все", "его", "они", "мне", "меня",
        "без", "был", "быть", "мой", "моя", "моё", "кем", "чем", "них",
    }
    fts_words = [w for w in fts_words if w not in _STOP_WORDS]

    if fts_words:
        # Уникальные слова, макс 8
        fts_words = list(dict.fromkeys(fts_words))[:8]

        fts_sql = sa_text("""
            SELECT content, title, doc_type, chunk_index,
                   ts_rank_cd(
                       content_tsv,
                       to_tsquery('russian', :q),
                       32
                   ) AS fts_rank
            FROM document_chunks
            WHERE content_tsv @@ to_tsquery('russian', :q)
              AND (server_name = :srv OR server_name IS NULL)
            ORDER BY fts_rank DESC
            LIMIT :lim
        """)

        try:
            # Pass 1: AND-запрос (точность) — только чанки со ВСЕМИ ключевыми словами
            # Используем только длинные слова (4+ букв) из ОРИГИНАЛЬНОГО вопроса
            and_words = [w for w in words if len(w) >= 4 and w not in _STOP_WORDS]
            and_words = list(dict.fromkeys(and_words))
            # Сортируем по длине — длинные слова более специфичные
            and_words.sort(key=len, reverse=True)
            and_words = and_words[:3]  # макс 3 самых специфичных слова
            if len(and_words) >= 2:
                and_query = " & ".join(and_words)
                fts_result = await session.execute(fts_sql, {
                    "q": and_query, "srv": server_name, "lim": _FTS_TOP,
                })
                and_count = 0
                for rank, row in enumerate(fts_result, start=1):
                    _add_rrf(row.title, row.content, row.doc_type, row.chunk_index,
                             rank, weight=1.2)  # AND-matches получают больший вес
                    and_count += 1
                logger.debug("FTS AND: %d results for '%s'", and_count, and_query[:60])

            # Pass 2: OR-запрос (полнота) — чанки с ЛЮБЫМ словом
            or_query = " | ".join(fts_words)
            fts_result = await session.execute(fts_sql, {
                "q": or_query, "srv": server_name, "lim": _FTS_TOP,
            })
            or_count = 0
            for rank, row in enumerate(fts_result, start=1):
                _add_rrf(row.title, row.content, row.doc_type, row.chunk_index,
                         rank, weight=1.0)
                or_count += 1

            logger.debug("FTS OR: %d results for '%s'", or_count, or_query[:60])
        except Exception as e:
            logger.warning("FTS search failed (GIN index missing?): %s", e)

    # ── 3. Title matching — поиск по заголовкам документов ──
    title_words = [w for w in words if len(w) >= 4 and w not in _STOP_WORDS]
    if title_words:
        for tw in title_words[:3]:
            title_sql = sa_text("""
                SELECT content, title, doc_type, chunk_index
                FROM document_chunks
                WHERE title ILIKE :pat
                  AND (server_name = :srv OR server_name IS NULL)
                LIMIT 5
            """)
            title_result = await session.execute(title_sql, {
                "pat": f"%{tw}%", "srv": server_name,
            })
            for rank, row in enumerate(title_result, start=1):
                _add_rrf(row.title, row.content, row.doc_type, row.chunk_index,
                         rank, weight=0.8)

    # ── 4. Keyword ILIKE boost по номерам статей ──
    if numbers:
        for num in numbers[:2]:
            like_patterns = [
                f"%статья {num}%", f"%ст. {num}%",
                f"%пункт {num}%", f"%п. {num}%",
            ]
            if "." not in num:
                like_patterns.append(f"%статья {num}.%")
            else:
                # Для "5.1" — ищем также как " 5.1 " (голый номер в правилах)
                like_patterns.append(f"% {num} %")

            for pat in like_patterns:
                kw_sql = sa_text("""
                    SELECT content, title, doc_type, chunk_index
                    FROM document_chunks
                    WHERE content ILIKE :pat
                      AND (server_name = :srv OR server_name IS NULL)
                    LIMIT 5
                """)
                kw_result = await session.execute(kw_sql, {"pat": pat, "srv": server_name})
                for rank, row in enumerate(kw_result, start=1):
                    _add_rrf(row.title, row.content, row.doc_type, row.chunk_index,
                             rank, weight=0.9)

    # ── 4b. Alias ILIKE — поиск RP-терминов из расширения aliases ──
    # FTS русский стеммер не находит "PG", "DM", "MG" и т.д.
    # Ищем расширенные термины напрямую через ILIKE
    matched_aliases: list[str] = []
    for word in words:
        if word in _ALIASES:
            for alias_phrase in _ALIASES[word]:
                # Каждый alias может быть фразой: "DM deathmatch убийство без причины"
                for term in alias_phrase.split():
                    if len(term) >= 2 and term.lower() not in _STOP_WORDS:
                        matched_aliases.append(term)

    if matched_aliases:
        # Уникальные, макс 6 терминов
        matched_aliases = list(dict.fromkeys(matched_aliases))[:6]
        for term in matched_aliases:
            alias_sql = sa_text("""
                SELECT content, title, doc_type, chunk_index
                FROM document_chunks
                WHERE content ILIKE :pat
                  AND (server_name = :srv OR server_name IS NULL)
                LIMIT 3
            """)
            alias_result = await session.execute(alias_sql, {
                "pat": f"% {term} %", "srv": server_name,
            })
            for rank, row in enumerate(alias_result, start=1):
                _add_rrf(row.title, row.content, row.doc_type, row.chunk_index,
                         rank, weight=0.9)

    # ── 5. Fallback: если ничего не нашли ──
    if not rrf_results:
        logger.warning("No search results, loading first 500 chunks as fallback")
        chunk_stmt = (
            select(DocumentChunk)
            .where(
                (DocumentChunk.server_name == server_name)
                | (DocumentChunk.server_name.is_(None))
            )
            .limit(500)
        )
        chunk_result = await session.execute(chunk_stmt)
        for rank, chunk in enumerate(chunk_result.scalars(), start=1):
            _add_rrf(chunk.title, chunk.content, chunk.doc_type,
                     chunk.chunk_index, rank, weight=0.1)

    # ── 6. Re-ranking: RRF score + type tie-breaker + keyword bonus ──
    _TYPE_TIEBREAKER: dict[str, float] = {
        "LAW": 0.010, "law": 0.010,
        "CHARTER": 0.008, "charter": 0.008,
        "GLOBAL_RULE": 0.006, "global_rule": 0.006,
        "SERVER_RULE": 0.004, "server_rule": 0.004,
    }

    scored: list[tuple[float, str, str, str]] = []

    for key, data in rrf_results.items():
        score = data["rrf_score"]

        # Type tie-breaker (минимальный, только для равных scores)
        score += _TYPE_TIEBREAKER.get(data["doc_type"], 0.0)

        # Keyword bonus (номера статей/пунктов)
        chunk_lower = data["content"].lower()
        for num in numbers:
            for pattern in (f"статья {num}", f"ст. {num}", f"пункт {num}", f"п. {num}"):
                if pattern in chunk_lower:
                    score += 0.05
                    break
            else:
                if num in chunk_lower:
                    score += 0.02

        chunk_title = data["title"]
        if data["chunk_index"] > 0:
            chunk_title = f"{data['title']} (часть {data['chunk_index'] + 1})"

        scored.append((score, chunk_title, data["content"], data["doc_type"]))

    scored.sort(key=lambda x: x[0], reverse=True)

    # Топ-5 самых релевантных чанков
    _MAX_CHUNKS = 5
    scored = scored[:_MAX_CHUNKS]

    parts: list[str] = []
    total_len = 0
    loaded_count = 0

    for _score, title, chunk_text, doc_type in scored:
        # Умная вырезка из большого чанка
        trimmed = _extract_relevant_window(chunk_text, question, words, numbers)
        header = f"=== [{doc_type}] {title} ==="
        piece = f"{header}\n{trimmed}"
        if total_len + len(piece) > _MAX_RULES_CONTEXT_CHARS:
            break
        parts.append(piece)
        total_len += len(piece)
        loaded_count += 1

    logger.info(
        "hybrid search: %d чанков из %d RRF candidates (top=%.4f, ctx=%d) для: '%s'",
        loaded_count, len(rrf_results),
        scored[0][0] if scored else 0,
        total_len, question[:60],
    )
    return "\n\n".join(parts)


_ad_cache_list: list[str] = []
_ad_cache_time: float = 0.0

async def _fetch_random_ad(session: AsyncSession) -> str | None:
    """
    Достаёт случайную активную рекламу из кэша (обновление на 1 час).
    """
    global _ad_cache_list, _ad_cache_time
    import random, time
    now = time.monotonic()
    
    if now - _ad_cache_time > 3600 or not _ad_cache_list:
        stmt = select(AdPool.ad_text).where(AdPool.is_active.is_(True))
        result = await session.execute(stmt)
        _ad_cache_list = list(result.scalars().all())
        _ad_cache_time = now
        logger.info("Ad cache updated: %d ads loaded.", len(_ad_cache_list))
        
    if not _ad_cache_list:
        return None
    return random.choice(_ad_cache_list)

def _reset_ad_cache():
    global _ad_cache_time
    _ad_cache_time = 0.0



# ── Cog ──────────────────────────────────────────────────────


class TicketCog(commands.Cog):
    """
    Обработка тикет-каналов (диалог + AI).

    Поток:
      1. Юзер пишет в канал бота или тикет-канал.
      2. Проверяется rate limit.
      3. Проверяется paywall (токены).
      4. Вложения: валидация формата/размера, OCR-paywall, распознавание.
      5. Из БД (Document) достаются правила сервера.
      6. Контекст → DeepSeek → AI-ответ.
      7. Рандомная реклама из AdPool.
      8. Всё сохраняется в БД (Message) и отправляется юзеру.
    """

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._warned_tickets: set[str] = set()
        self._ai = KaratelAI()
        self.ticket_timeout_check.start()
        self.daily_subscription_check.start()
        self.remove_old_tickets_check.start()  # noqa: E800

    def cog_unload(self) -> None:
        """Закрытие AI-клиента и остановка таймеров при выгрузке."""
        self.ticket_timeout_check.cancel()
        import asyncio  # noqa: PLC0415
        loop = asyncio.get_event_loop()
        if loop.is_running():
            loop.create_task(self._ai.close())

    # ── 30-мин таймаут тикетов (ТЗ §6) ────────────────────

    
    @tasks.loop(hours=24)
    async def daily_subscription_check(self) -> None:
        """Ежедневная проверка подписок: уведомление за 3 дня и снятие роли при истечении."""
        from datetime import datetime, timezone, timedelta
        from sqlalchemy import select
        import disnake
        from models import User
        
        cfg = get_settings()
        factory = get_session_factory()
        now = datetime.now(timezone.utc)
        target_warn_date_start = now + timedelta(days=2, hours=12)
        target_warn_date_end = now + timedelta(days=3, hours=12)

        async with factory() as session:
            stmt = select(User).where(User.role_level > 1, User.subscription_expires_at.is_not(None))
            res = await session.execute(stmt)
            users = res.scalars().all()
            
            for user in users:
                # Истекает
                if user.subscription_expires_at < now:
                    user.role_level = 1
                    user.subscription_expires_at = None
                    try:
                        guild = self.bot.get_guild(cfg.allowed_guild_id)
                        if guild:
                            member = guild.get_member(user.discord_id)
                            if not member:
                                member = await guild.fetch_member(user.discord_id)
                            roles_to_remove = []
                            if cfg.role_lite_id: roles_to_remove.append(guild.get_role(cfg.role_lite_id))
                            if cfg.role_pro_id: roles_to_remove.append(guild.get_role(cfg.role_pro_id))
                            roles_to_remove = [r for r in roles_to_remove if r is not None]
                            if roles_to_remove:
                                await member.remove_roles(*roles_to_remove)
                            
                            await member.send("❌ Срок действия вашей подписки истёк. Ваш тариф изменён на FREE. Вы можете продлить подписку в Личном Кабинете.")
                    except Exception as e:
                        logger.error(f"Error expiring sub for {user.discord_id}: {e}")
                        
                # Уведомление за 3 дня
                elif target_warn_date_start <= user.subscription_expires_at <= target_warn_date_end:
                    role_lbl = "LITE" if user.role_level == 2 else "PRO"
                    try:
                        discord_user = self.bot.get_user(user.discord_id)
                        if not discord_user:
                            discord_user = await self.bot.fetch_user(user.discord_id)
                        await discord_user.send(
                            f"⏰ **НАПОМИНАНИЕ**\n\n"
                            f"Ваша роль **{role_lbl}** истекает через 3 дня ({user.subscription_expires_at.strftime('%d.%m.%Y')}). "
                            f"Чтобы продлить роль, оформите покупку в личном кабинете бота."
                        )
                    except Exception as e:
                        logger.error(f"Error warning sub for {user.discord_id}: {e}")
            
            await session.commit()

    @daily_subscription_check.before_loop
    async def before_daily_subscription_check(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def remove_old_tickets_check(self) -> None:
        """Удаляет тикеты старше 14 дней"""
        from datetime import datetime, timezone, timedelta
        from sqlalchemy import delete
        from models import Ticket, Message
        
        factory = get_session_factory()
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=14)
        
        async with factory() as session:
            try:
                # cascade should delete messages, but let's be explicit if needed or let DB handle it
                # models.py has `cascade="all, delete-orphan"`? Yes for Ticket.messages
                # Let's delete tickets where created_at < cutoff
                stmt = delete(Ticket).where(Ticket.created_at < cutoff)
                await session.execute(stmt)
                await session.commit()
                logger.info(f"Удалены старые тикеты (старше 14 дней).")
            except Exception as e:
                logger.error(f"Error removing old tickets: {e}")

    @remove_old_tickets_check.before_loop
    async def before_remove_old_tickets_check(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=60)
    async def ticket_timeout_check(self) -> None:
        """Каждую минуту проверяет тикеты на неактивность."""
        now = datetime.now(timezone.utc)
        factory = get_session_factory()

        async with factory() as session:
            try:
                # Активные тикеты
                stmt = (
                    select(Ticket)
                    .where(
                        Ticket.status.in_([
                            TicketStatus.OPEN,
                            TicketStatus.IN_PROGRESS,
                        ])
                    )
                )
                result = await session.execute(stmt)
                tickets = list(result.scalars().all())

                for ticket in tickets:
                    if ticket.last_activity is None:
                        continue

                    elapsed = (now - ticket.last_activity).total_seconds()

                    # 10 мин (600 сек) — закрытие
                    if elapsed >= 600:
                        ticket.status = TicketStatus.CLOSED
                        ticket.closed_at = now

                        # Сброс current_ticket_id у юзера
                        user_stmt = select(User).where(
                            User.current_ticket_id == ticket.ticket_id,
                        )
                        user_result = await session.execute(user_stmt)
                        user = user_result.scalar_one_or_none()
                        if user:
                            user.current_ticket_id = None

                        self._warned_tickets.discard(ticket.ticket_id)

                        # Удаляем тикет-канал из Discord
                        if ticket.channel_id:
                            try:
                                ch = self.bot.get_channel(ticket.channel_id)
                                if ch is None:
                                    try:
                                        ch = await self.bot.fetch_channel(ticket.channel_id)
                                    except Exception:
                                        ch = None
                                if ch:
                                    embed = disnake.Embed(
                                        description=(
                                            f"🚔 **Тикет закрыт.**\n\n"
                                            f"Служба поддержки законов штата завершена. "
                                            f"Благодарим за сотрудничество с «КарательБот»!\n\n"
                                            f"**Чтобы открыть новый тикет, напишите "
                                            f"в основной канал бота.**\n\n"
                                            f"Помните: порядок начинается с знания законов. 📜\n\n"
                                            f"**ID обращения:** `{ticket.ticket_id}`\n"
                                            f"Всегда на связи. 👮"
                                        ),
                                        color=_SUCCESS_COLOR,
                                    )
                                    await ch.send(embed=embed)
                                    await asyncio.sleep(10)
                                    await ch.delete(reason=f"Тикет {ticket.ticket_id} закрыт по таймауту")
                                    logger.info("Канал %s удалён (тикет %s).", ch.name, ticket.ticket_id)
                                else:
                                    logger.warning("Канал %d не найден для тикета %s.", ticket.channel_id, ticket.ticket_id)
                            except Exception as del_exc:
                                logger.error("Ошибка скрытия канала %d: %s", ticket.channel_id, del_exc, exc_info=True)

                        logger.info(
                            "Тикет %s автозакрыт (таймаут 10 мин).",
                            ticket.ticket_id,
                        )

                    # 9 мин (540 сек) — предупреждение (ТЗ §8.5)
                    elif elapsed >= 540 and ticket.ticket_id not in self._warned_tickets:
                        self._warned_tickets.add(ticket.ticket_id)
                        if ticket.channel_id:
                            try:
                                ch = self.bot.get_channel(ticket.channel_id)
                                if ch:
                                    embed = disnake.Embed(
                                        description=(
                                            "⏰ Внимание! Через **1 минуту** тикет "
                                            "будет автоматически закрыт "
                                            "из-за отсутствия активности.\n\n"
                                            "Чтобы продолжить диалог, "
                                            "просто напишите сообщение."
                                        ),
                                        color=_WARN_COLOR,
                                    )
                                    await ch.send(
                                        embed=embed,
                                        view=ContinueDialogView(ticket.ticket_id),
                                    )
                            except Exception:
                                pass

                await session.commit()

            except Exception as exc:
                await session.rollback()
                logger.error("Ошибка проверки таймаутов: %s", exc, exc_info=True)

    @ticket_timeout_check.before_loop
    async def before_timeout_check(self) -> None:
        """Ждём полной загрузки бота."""
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_update(
        self, before: disnake.Member, after: disnake.Member
    ) -> None:
        """Синхронизирует роль LITE/PRO в БД при выдаче/снятии роли в Discord (ТЗ §4)."""
        cfg = get_settings()

        # Если ни одна из ролей не изменилась — выходим
        before_ids = {r.id for r in before.roles}
        after_ids = {r.id for r in after.roles}
        if before_ids == after_ids:
            return

        lite_id = cfg.role_lite_id  # может быть 0 или None
        pro_id = cfg.role_pro_id

        # Определяем новый уровень
        new_level: int
        if pro_id and pro_id in after_ids:
            new_level = 3  # PRO
        elif lite_id and lite_id in after_ids:
            new_level = 2  # LITE
        else:
            new_level = 1  # FREE (роль снята)

        # Определяем старый уровень
        old_level: int
        if pro_id and pro_id in before_ids:
            old_level = 3
        elif lite_id and lite_id in before_ids:
            old_level = 2
        else:
            old_level = 1

        if new_level == old_level:
            return  # Уровень не изменился — ничего не делаем

        factory = get_session_factory()
        async with factory() as session:
            try:
                user = await _get_or_create_user(session, after.id)
                user.role_level = new_level
                await session.commit()
                logger.info(
                    "Роль синхронизирована: user=%d %d→%d",
                    after.id, old_level, new_level,
                )
                # Уведомляем пользователя в DM
                is_upgrade = new_level > old_level
                action = "получили" if is_upgrade else "потеряли"
                shown_tier = new_level if is_upgrade else old_level
                tier_name = {3: "PRO 👑", 2: "LITE 📎", 1: "FREE 🆓"}[shown_tier]
                try:
                    dm = await after.create_dm()
                    embed = disnake.Embed(
                        title=f"{'🎉' if new_level > old_level else 'ℹ️'}  Изменение тарифа",
                        description=(
                            f"Вы {action} тариф **{tier_name}** на КарательБот.\n"
                            + (
                                "Новые возможности уже доступны. Откройте **Личный кабинет** в меню."
                                if new_level > old_level
                                else "Ваш тариф снижен до **FREE**. Для восстановления — оформите покупку."
                            )
                        ),
                        color=0x57F287 if new_level > old_level else 0xFEE75C,
                    )
                    await dm.send(embed=embed)
                except disnake.Forbidden:
                    pass  # DM закрыты — молча пропускаем
            except Exception as exc:
                await session.rollback()
                logger.error("on_member_update error: %s", exc, exc_info=True)

    # ── Anti-spam: кулдауны ──
    _dm_replied: dict[int, float] = {}      # user_id → timestamp последнего DM-ответа
    _ticket_cooldown: dict[int, float] = {}  # user_id → timestamp последнего тикета

    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message) -> None:
        """Слушает сообщения в основном канале и тикет-каналах."""
        if message.author.bot:
            return

        # ── DM Protection ──
        if message.guild is None:
            import time as _time
            now = _time.time()
            uid = message.author.id
            # Отвечаем не чаще 1 раза в 60 сек на юзера
            if now - self._dm_replied.get(uid, 0) > 60:
                self._dm_replied[uid] = now
                try:
                    await message.reply(
                        "⚠️ Бот не принимает запросы через личные сообщения.\n"
                        "Пожалуйста, используйте канал на сервере."
                    )
                except disnake.Forbidden:
                    pass
            return

        cfg = get_settings()
        is_main_channel = (message.channel.id == cfg.allowed_channel_id)
        is_ticket_channel = (
            hasattr(message.channel, 'name')
            and message.channel.name.startswith('ticket-')
        )

        if not is_main_channel and not is_ticket_channel:
            return

        user_id = message.author.id

        # ── Основной канал → автосоздание тикета ──────────────
        if is_main_channel:
            try:
                await message.delete()
            except Exception:
                pass

            # Rate limit: 30 сек между тикетами
            import time as _time
            now = _time.time()
            if now - self._ticket_cooldown.get(user_id, 0) < 30:
                try:
                    warn = await message.channel.send(
                        f"{message.author.mention} ⏳ Подождите **30 сек.** перед следующим запросом.",
                    )
                    await asyncio.sleep(5)
                    await warn.delete()
                except Exception:
                    pass
                return
            self._ticket_cooldown[user_id] = now




            factory = get_session_factory()
            async with factory() as session:
                try:
                    user = await _get_or_create_user(session, user_id)

                    if not user.current_server:
                        await session.commit()
                        # Создаём приватный канал и спрашиваем сервер там
                        try:
                            cfg_cat = get_settings()
                            guild = message.guild
                            category = guild.get_channel(cfg_cat.ticket_category_id) if cfg_cat.ticket_category_id else None
                            overwrites = {
                                guild.default_role: disnake.PermissionOverwrite(view_channel=False),
                                message.author: disnake.PermissionOverwrite(
                                    view_channel=True, send_messages=True,
                                    read_message_history=True,
                                ),
                                guild.me: disnake.PermissionOverwrite(
                                    view_channel=True, send_messages=True,
                                    manage_channels=True,
                                ),
                            }
                            temp_ch = await guild.create_text_channel(
                                name=f"setup-{message.author.name[:10]}",
                                category=category,
                                overwrites=overwrites,
                                topic=f"Настройка | {message.author}",
                            )
                            await temp_ch.send(
                                content=message.author.mention,
                                embed=disnake.Embed(
                                    title="🌐 Выберите сервер",
                                    description=(
                                        "Прежде чем задать вопрос, выберите сервер в главном меню:\n"
                                        "**🌐 Выбрать сервер** → выберите один из 18 серверов.\n\n"
                                        "После выбора сервера этот канал удалится, "
                                        "и вы сможете задавать вопросы."
                                    ),
                                    color=_WARN_COLOR,
                                ),
                            )
                            # Удалим канал через 2 минуты
                            await asyncio.sleep(120)
                            try:
                                await temp_ch.delete(reason="Настройка завершена / таймаут")
                            except Exception:
                                pass
                        except Exception:
                            pass
                        return

                    if await _check_paywall(user):
                        await session.commit()
                        try:
                            await message.delete()
                        except Exception:
                            pass
                        try:
                            dm = await message.author.create_dm()
                            await dm.send(embed=_build_paywall_embed())
                        except disnake.Forbidden:
                            await message.channel.send(
                                f"{message.author.mention}, ваш дневной лимит исчерпан. Проверьте ЛС.",
                                delete_after=10,
                            )
                        return

                    # Проверяем: есть ли уже активный тикет
                    if user.current_ticket_id:
                        stmt = select(Ticket).where(
                            Ticket.ticket_id == user.current_ticket_id,
                            Ticket.status.in_([TicketStatus.OPEN, TicketStatus.IN_PROGRESS]),
                        )
                        result = await session.execute(stmt)
                        active = result.scalar_one_or_none()
                        if active and active.channel_id:
                            ch = message.guild.get_channel(active.channel_id)
                            if ch:
                                # Канал жив — перенаправляем
                                await session.commit()
                                try:
                                    await message.author.send(
                                        embed=disnake.Embed(
                                            description=f"💬 У вас уже есть активный тикет: {ch.mention}",
                                            color=_WARN_COLOR,
                                        )
                                    )
                                except disnake.Forbidden:
                                    pass
                                return
                            else:
                                # Канал удалён — закрываем старый тикет, создаём новый
                                active.status = TicketStatus.CLOSED
                                user.current_ticket_id = None
                                await session.flush()

                    # Создаём новый тикет + канал
                    t_start = time.monotonic()
                    now = datetime.now(timezone.utc)
                    user.ticket_count += 1
                    user.tickets_opened_today += 1
                    ticket_id = _generate_ticket_id()
                    display_name = (
                        f"Обращение №{user.ticket_count} "
                        f"от {now.strftime('%d.%m.%Y')}"
                    )

                    ticket = Ticket(
                        ticket_id=ticket_id,
                        user_id=user_id,
                        server=user.current_server,
                        status=TicketStatus.IN_PROGRESS,
                        display_name=display_name,
                        last_activity=now,
                    )
                    session.add(ticket)
                    user.current_ticket_id = ticket_id
                    await session.flush()

                    # Создаём приватный канал
                    guild = message.guild
                    category = guild.get_channel(cfg.ticket_category_id) if cfg.ticket_category_id else None
                    overwrites = {
                        guild.default_role: disnake.PermissionOverwrite(view_channel=False),
                        message.author: disnake.PermissionOverwrite(
                            view_channel=True, send_messages=True,
                            attach_files=True, read_message_history=True,
                        ),
                        guild.me: disnake.PermissionOverwrite(
                            view_channel=True, send_messages=True,
                            manage_channels=True, attach_files=True,
                        ),
                    }
                    channel_name = f"ticket-{user.ticket_count:04d}"
                    ticket_channel = await guild.create_text_channel(
                        name=channel_name,
                        category=category,
                        overwrites=overwrites,
                        topic=f"Тикет {ticket_id} | {message.author} | {user.current_server}",
                        reason=f"Тикет {ticket_id} от {message.author}",
                    )
                    ticket.channel_id = ticket_channel.id
                    await session.commit()

                    # Приветственное сообщение
                    welcome = disnake.Embed(
                        title="✅  Тикет создан",
                        description=(
                            f"**{display_name}**\n"
                            f"Сервер: **{user.current_server}**\n\n"
                            "💬 Задайте свой вопрос прямо здесь.\n"
                            "Я отвечу с помощью базы знаний Majestic RP.\n\n"
                            "⏱ Тикет автоматически закроется через 10 мин бездействия."
                        ),
                        color=_SUCCESS_COLOR,
                        timestamp=now,
                    )
                    welcome.set_footer(text=f"ID: {ticket_id}")
                    await ticket_channel.send(
                        content=message.author.mention,
                        embed=welcome,
                    )

                    # Отправляем первый вопрос юзера в тикет-канал
                    user_question = message.content
                    if user_question:
                        await ticket_channel.send(
                            f"**{message.author.display_name}:** {user_question}"
                        )

                        # Intent Router — перед RAG
                        from ai.intent_router import classify_intent
                        intent_result = classify_intent(user_question)

                        if intent_result.intent == "chitchat":
                            # Заготовленный ответ, 0 токенов
                            ai_text = intent_result.response or "Задавайте вопрос по законам!"
                            total_tokens = 0
                        else:
                            # Обрабатываем вопрос — прогоняем через RAG (с релевантным поиском)
                            server_rules = await _fetch_relevant_rules(session, user.current_server, user_question)

                            async with ticket_channel.typing():
                                ai_coro = self._ai.generate_answer(
                                    user_question=user_question,
                                    server_rules=server_rules,
                                    server_name=user.current_server,
                                )
                                ai_result = await _enqueue_ai_call(
                                    user.role_level, ai_coro,
                                )

                            ai_text = ai_result.text
                            total_tokens = ai_result.total_tokens

                        if user.role_level < 3:
                            ad_text = await _fetch_random_ad(session)
                            if ad_text:
                                ai_text += f"\n\n*✨ {ad_text}*"

                        # Сохраняем сообщения
                        session2_factory = get_session_factory()
                        async with session2_factory() as s2:
                            u_msg = Message(ticket_id=ticket_id, role=MessageRole.USER, content=user_question)
                            b_msg = Message(ticket_id=ticket_id, role=MessageRole.BOT, content=ai_text)
                            s2.add(u_msg)
                            s2.add(b_msg)
                            user2 = await _get_or_create_user(s2, user_id)
                            user2.tokens_used_today += total_tokens
                            await s2.commit()

                        # Отправляем ответ
                        resp_embed = disnake.Embed(description=ai_text, color=_BRAND_COLOR)
                        _at_elapsed = time.monotonic() - t_start
                        _at_footer = f"Тикет: {ticket_id} • Токенов: {total_tokens:,} • {_at_elapsed:.1f}с"
                        resp_embed.set_footer(text=_at_footer)
                        await ticket_channel.send(embed=resp_embed)

                    logger.info(
                        "Автосоздан тикет %s + канал %s для %d",
                        ticket_id, channel_name, user_id,
                    )
                except Exception as exc:
                    await session.rollback()
                    logger.error("Auto-ticket error: %s", exc, exc_info=True)
            return

        # ── Тикет-канал → обработка вопроса ───────────────────
        # Фильтр: слишком короткие сообщения (без вложений) — игнорируем
        text_content = (message.content or "").strip()
        if len(text_content) < 3 and not message.attachments:
            return

        # Обработка в БД
        factory = get_session_factory()
        async with factory() as session:
            try:
                user = await _get_or_create_user(session, user_id)

                # Rate limit (cooldown + per-minute для FREE)
                cooldown = _check_rate_limit(user_id, role_level=user.role_level)
                if cooldown > 0:
                    await session.commit()
                    if cooldown > 10:
                        desc = f"⏳ Вы превысили лимит **{_FREE_MSG_PER_MINUTE} сообщений/мин**. Подождите **{cooldown:.0f} сек.**"
                    else:
                        desc = f"⏳ Подождите **{cooldown:.0f} сек.** перед следующим запросом."
                    embed = disnake.Embed(description=desc, color=_WARN_COLOR)
                    await message.reply(embed=embed)
                    return

                # Защита: сервер должен быть выбран
                if not user.current_server:
                    await session.commit()
                    embed = disnake.Embed(
                        title="🌐 Выберите сервер",
                        description=(
                            "Прежде чем задать вопрос, выберите сервер в главном меню:\n"
                            "**🌐 Выбрать сервер** → выберите один из 18 серверов.\n\n"
                            "Это нужно, чтобы бот знал, по правилам какого сервера вас консультировать."
                        ),
                        color=_WARN_COLOR,
                    )
                    await message.reply(embed=embed)
                    return

                # Paywall (дневной лимит токенов)
                if await _check_paywall(user):
                    await session.commit()
                    try:
                        await message.delete()
                    except Exception:
                        pass
                    try:
                        dm = await message.author.create_dm()
                        await dm.send(
                            embed=_build_paywall_embed(),
                        )
                    except disnake.Forbidden:
                        # ЛС закрыты — fallback: временное сообщение в канале
                        await message.channel.send(
                            f"{message.author.mention}, ваш дневной лимит исчерпан. Проверьте ЛС или Личный кабинет.",
                            delete_after=10,
                        )
                    return

                # Ищем тикет по channel_id текущего канала
                stmt = select(Ticket).where(
                    Ticket.channel_id == message.channel.id,
                    Ticket.status.in_([
                        TicketStatus.OPEN,
                        TicketStatus.IN_PROGRESS,
                    ]),
                )
                result = await session.execute(stmt)
                ticket = result.scalar_one_or_none()

                if ticket is None:
                    # Канал не привязан к тикету — игнорируем
                    return

                # Обновляем статус тикета
                if ticket.status == TicketStatus.OPEN:
                    ticket.status = TicketStatus.IN_PROGRESS

                # Обновляем last_activity (сброс 30-мин таймаута)
                ticket.last_activity = datetime.now(timezone.utc)
                self._warned_tickets.discard(ticket.ticket_id)

                # ── Обработка вложений (ОCR / .txt) ──────────
                ocr_text: str | None = None
                ocr_text = await self._handle_attachments(
                    message, user, ticket
                )
                if ocr_text == "__PAYWALL__":
                    await session.commit()
                    return
                elif ocr_text == "__LIMIT_EXCEEDED__":
                    await session.commit()
                    return
                elif ocr_text == "__UNSUPPORTED__":
                    await session.commit()
                    return

                # Сохраняем сообщение пользователя
                user_content = message.content or ""
                if ocr_text:
                    user_content += f"\n\n[OCR]: {ocr_text[:500]}"

                user_msg = Message(
                    ticket_id=ticket.ticket_id,
                    role=MessageRole.USER,
                    content=user_content,
                    attached_context=ocr_text,
                )
                session.add(user_msg)

                question = message.content or ""

                # Авто-OCR: если есть распознанный текст с фото, но юзер ничего не написал
                if ocr_text and not question.strip():
                    question = "Проанализируй загруженный документ/скриншот и расскажи о чём в нём говорится"

                # Пустое сообщение без вложений — игнорируем
                if not question.strip() and not ocr_text:
                    return

                # ── Intent Router ──────────────────────────────
                from ai.intent_router import classify_intent
                intent_result = classify_intent(question)
                intent = intent_result.intent

                t_start = time.monotonic()

                if intent == "chitchat":
                    # ── Заготовленный ответ, 0 токенов ──
                    ai_text = intent_result.response or "Задавайте вопрос по законам!"
                    total_tokens = 0
                    await session.commit()

                elif intent == "meta":
                    # ── Ответ из БД, 0 токенов ──
                    cfg = get_settings()
                    if user.role_level >= 3:
                        tier = "PRO"
                        _lim = cfg.daily_token_limit_pro
                    elif user.role_level == 2:
                        tier = "LITE"
                        _lim = cfg.daily_token_limit_lite
                    else:
                        tier = "FREE"
                        _lim = cfg.daily_token_limit_free

                    ai_text = (
                        f"📋 **Информация о вашей сессии:**\n\n"
                        f"🌐 Сервер: **{user.current_server or 'не выбран'}**\n"
                        f"💎 Тариф: **{tier}**\n"
                        f"📊 Токенов: **{user.tokens_used_today:,} / {_lim:,}**\n"
                        f"🎫 Тикет: `{ticket.ticket_id}`"
                    )
                    total_tokens = 0
                    await session.commit()

                elif intent == "context":
                    # ── LLM с историей, БЕЗ RAG-поиска ──
                    # Загрузка истории
                    history_stmt = (
                        select(Message)
                        .where(Message.ticket_id == ticket.ticket_id)
                        .order_by(Message.timestamp.desc())
                        .limit(5)
                    )
                    history_res = await session.execute(history_stmt)
                    history_rows = list(reversed(history_res.scalars().all()))
                    chat_history: list[dict[str, str]] = []
                    for hm in history_rows:
                        role = "user" if hm.role == MessageRole.USER else "assistant"
                        chat_history.append({"role": role, "content": hm.content[:500]})

                    # Если нет истории — отвечаем заготовкой, 0 токенов
                    if not chat_history:
                        ai_text = (
                            "📝 В текущем тикете пока нет истории обсуждений.\n"
                            "Задайте вопрос по законам или правилам — и я помогу!"
                        )
                        total_tokens = 0
                        await session.commit()
                    else:
                        # Собираем attached_context из всех сообщений тикета
                        ctx_res = await session.execute(
                            select(Message.attached_context)
                            .where(
                                Message.ticket_id == ticket.ticket_id,
                                Message.attached_context.isnot(None),
                            )
                        )
                        all_contexts = [r[0][:1000] for r in ctx_res.all() if r[0]]
                        combined_ctx = "\n---\n".join(all_contexts)[:3000]

                        async with message.channel.typing():
                            ai_coro = self._ai.generate_answer(
                                user_question=question,
                                server_rules=combined_ctx if combined_ctx else "Нет загруженных правил.",
                                ocr_text=None,
                                server_name=user.current_server,
                                chat_history=chat_history or None,
                            )
                            ai_result: AIResponse = await _enqueue_ai_call(
                                user.role_level, ai_coro,
                            )

                        ai_text = ai_result.text
                        total_tokens = ai_result.total_tokens
                        user.tokens_used_today += total_tokens

                        bot_msg = Message(
                            ticket_id=ticket.ticket_id,
                            role=MessageRole.BOT,
                            content=ai_text,
                        )
                        session.add(bot_msg)
                        await session.commit()

                else:
                    # ── LEGAL: Полный RAG-пайплайн ──

                    # RAG-запрос = только текущий вопрос.
                    # Контекст разговора передаётся через chat_history в DeepSeek.
                    server_rules = await _fetch_relevant_rules(
                        session, user.current_server, question,
                    )

                    # Загрузка истории диалога (последние 5 сообщений)
                    history_stmt = (
                        select(Message)
                        .where(Message.ticket_id == ticket.ticket_id)
                        .order_by(Message.timestamp.desc())
                        .limit(5)
                    )
                    history_res = await session.execute(history_stmt)
                    history_rows = list(reversed(history_res.scalars().all()))
                    chat_history: list[dict[str, str]] = []
                    for hm in history_rows:
                        role = "user" if hm.role == MessageRole.USER else "assistant"
                        chat_history.append({"role": role, "content": hm.content[:500]})

                    # Собираем attached_context из всех сообщений тикета
                    ctx_res = await session.execute(
                        select(Message.attached_context)
                        .where(
                            Message.ticket_id == ticket.ticket_id,
                            Message.attached_context.isnot(None),
                        )
                    )
                    all_contexts = [r[0][:1000] for r in ctx_res.all() if r[0]]
                    combined_ctx = "\n---\n".join(all_contexts)[:3000]

                    # Добавляем attached_context к правилам
                    # НО только если article index НЕ дал прямой результат
                    # (чтобы OCR-контент не перебивал настоящие статьи закона)
                    article_direct_found = server_rules.startswith("=== [LAW]")
                    if combined_ctx and not article_direct_found:
                        server_rules += f"\n\n--- ЗАГРУЖЕННЫЕ ДОКУМЕНТЫ ---\n{combined_ctx}"

                    async with message.channel.typing():
                        ai_coro = self._ai.generate_answer(
                            user_question=question,
                            server_rules=server_rules,
                            ocr_text=ocr_text,
                            server_name=user.current_server,
                            chat_history=chat_history or None,
                        )
                        ai_result: AIResponse = await _enqueue_ai_call(
                            user.role_level, ai_coro,
                        )

                    ai_text = ai_result.text
                    total_tokens = ai_result.total_tokens

                    # Реклама из AdPool (FREE / LITE)
                    if user.role_level < 3:
                        ad_text = await _fetch_random_ad(session)
                        if ad_text:
                            ai_text += f"\n\n*✨ {ad_text}*"

                    # Сохраняем ответ бота
                    bot_msg = Message(
                        ticket_id=ticket.ticket_id,
                        role=MessageRole.BOT,
                        content=ai_result.text,  # без рекламы в БД
                    )
                    session.add(bot_msg)

                    # Обновляем счётчик токенов
                    user.tokens_used_today += total_tokens

                    # §7.3 — уведомление при 50% токенов
                    cfg = get_settings()
                    if user.role_level >= 3:
                        _limit = cfg.daily_token_limit_pro
                    elif user.role_level == 2:
                        _limit = cfg.daily_token_limit_lite
                    else:
                        _limit = cfg.daily_token_limit_free
                    _used = user.tokens_used_today
                    _prev = _used - total_tokens
                    if _limit > 0 and _prev < _limit // 2 <= _used:
                        try:
                            warn_embed = disnake.Embed(
                                title="⚠️ 50% токенов использовано",
                                description=(
                                    f"Вы использовали **{_used:,} / {_limit:,}** токенов сегодня.\n"
                                    "При достижении 100% новые вопросы будут заблокированы до следующих суток."
                                ),
                                color=_WARN_COLOR,
                            )
                            await message.channel.send(embed=warn_embed)
                        except Exception:
                            pass

                    await session.commit()

                # ── Время ответа ──────────────────────────────
                elapsed = time.monotonic() - t_start

                # Проверка: если ответа нет, показываем меню загрузки вложений
                view_to_send = None
                if "Информации в базе законов не найдено" in ai_text:
                    view_to_send = AdditionalInfoView(ticket.ticket_id)

                # ── Формируем footer ──────────────────────────
                footer_text = f"Тикет: {ticket.ticket_id}"
                if total_tokens > 0:
                    footer_text += f" • Токенов: {total_tokens:,}"
                footer_text += f" • {elapsed:.1f}с"

                # ── Отправка ответа ──────────────────────────
                if len(ai_text) > 4000:
                    for i in range(0, len(ai_text), 4000):
                        chunk = ai_text[i:i + 4000]
                        embed = disnake.Embed(
                            description=chunk,
                            color=_BRAND_COLOR,
                        )
                        if i == 0:
                            embed.set_footer(text=footer_text)
                        is_last = (i + 4000 >= len(ai_text))
                        await message.reply(embed=embed, view=view_to_send if is_last else None)
                else:
                    embed = disnake.Embed(
                        description=ai_text,
                        color=_BRAND_COLOR,
                    )
                    embed.set_footer(text=footer_text)
                    await message.reply(embed=embed, view=view_to_send)

            except Exception as exc:
                await session.rollback()
                logger.error(
                    "Ошибка обработки сообщения от %d: %s",
                    user_id, exc, exc_info=True,
                )
                embed = disnake.Embed(
                    title="⚠️  Ошибка",
                    description="Произошла ошибка при обработке запроса. Попробуйте позже.",
                    color=_ERROR_COLOR,
                )
                await message.reply(embed=embed)

    async def _handle_attachments(
        self,
        message: disnake.Message,
        user: User,
        ticket: Ticket,
    ) -> str | None:
        """
        Обрабатывает вложения (.txt, .png, .jpg) с учётом лимитов тикета (до 10 док, 50k симв).

        Returns:
            - Распознанный / прочитанный текст.
            - "__PAYWALL__" если OCR заблокирован paywall'ом.
            - "__LIMIT_EXCEEDED__" если превышены лимиты загрузки.
            - None если вложений нет или они не подходят.
        """
        if not message.attachments:
            return None

        attachment = message.attachments[0]  # Берём первое вложение
        _, ext = os.path.splitext(attachment.filename.lower())
        
        is_txt = ext == '.txt'
        is_img = ext in ALLOWED_IMAGE_EXTENSIONS

        if not is_txt and not is_img:
            embed = disnake.Embed(
                description=(
                    f"⚠️ Формат `{ext}` не поддерживается.\n"
                    "Разрешены: `.txt` (текст), `.png`, `.jpg` (изображения)."
                ),
                color=_WARN_COLOR,
            )
            await message.reply(embed=embed)
            return "__UNSUPPORTED__"
            
        # Лимиты тикета
        if ticket.added_docs_count >= 10:
            embed = disnake.Embed(
                description="⚠️ Достигнут лимит в 10 дополнительных документов на тикет.",
                color=_WARN_COLOR,
            )
            await message.reply(embed=embed)
            return "__LIMIT_EXCEEDED__"


        # Проверяем размер
        if attachment.size > MAX_IMAGE_SIZE_BYTES:
            size_mb = attachment.size / (1024 * 1024)
            embed = disnake.Embed(
                description=(
                    f"⚠️ Файл слишком большой: **{size_mb:.1f} МБ**.\n"
                    "Максимум: **10 МБ**."
                ),
                color=_WARN_COLOR,
            )
            await message.reply(embed=embed)
            return None

        # ── Обработка текстового файла ───────────────────────
        if is_txt:
            # ТЗ §11: FREE — нет дозагрузки, LITE — 2000 символов, PRO — 5000
            if user.role_level < 2:
                embed = disnake.Embed(
                    title="🔒  Дозагрузка — только LITE и PRO",
                    description=(
                        "Загрузка текстовых файлов доступна "
                        "только на тарифах **LITE** и **PRO**.\n\n"
                        "Вы можете задать вопрос текстом, описав ситуацию."
                    ),
                    color=_ERROR_COLOR,
                )
                await message.reply(embed=embed)
                return "__PAYWALL__"

            # Лимит символов на 1 документ: LITE=2000, PRO=5000 (ТЗ §11)
            char_limit = 5000 if user.role_level >= 3 else 2000

            try:
                file_bytes = await attachment.read()
                # Пытаемся декодировать
                try:
                    text_content = file_bytes.decode('utf-8')
                except UnicodeDecodeError:
                    text_content = file_bytes.decode('cp1251')
                
                # Лимит на 1 документ по тарифу
                if len(text_content) > char_limit:
                    text_content = text_content[:char_limit]
                    await message.reply(
                        embed=disnake.Embed(
                            description=f"⚠️ Текст обрезан до {char_limit} символов (лимит вашего тарифа).",
                            color=_WARN_COLOR,
                        )
                    )
                
                # Проверяем суммарный лимит тикета
                if ticket.added_chars_total + len(text_content) > 50000:
                    embed = disnake.Embed(
                        description="⚠️ Достигнут лимит в 50 000 доп. символов на тикет.",
                        color=_WARN_COLOR,
                    )
                    await message.reply(embed=embed)
                    return "__LIMIT_EXCEEDED__"
                
                # Обновляем счетчики
                ticket.added_docs_count += 1
                ticket.added_chars_total += len(text_content)
                logger.info("txt файл для юзера %d: %d символов (лимит %d).", user.discord_id, len(text_content), char_limit)
                return text_content
            except Exception as exc:
                logger.error("Ошибка чтения .txt: %s", exc, exc_info=True)
                embed = disnake.Embed(
                    description="⚠️ Ошибка при чтении текстового файла.",
                    color=_ERROR_COLOR,
                )
                await message.reply(embed=embed)
                return None

        # ── Обработка изображения (OCR) ──────────────────────
        if is_img:
            # OCR Paywall: только для PRO
            if user.role_level < 3:
                embed = disnake.Embed(
                    title="🔒  OCR — только для PRO",
                    description=(
                        "Распознавание текста из скриншотов доступно "
                        "только на тарифе **PRO**.\n\n"
                        "Вы можете задать вопрос текстом, описав ситуацию."
                    ),
                    color=_ERROR_COLOR,
                )
                from bot.cogs.menu_cog import MainMenuView # fallback
                await message.reply(embed=embed)
                return "__PAYWALL__"

            try:
                image_bytes = await attachment.read()
                ocr_result = await process_image(image_bytes)

                if not ocr_result.strip():
                    embed = disnake.Embed(
                        description="⚠️ Не удалось распознать текст на изображении.",
                        color=_WARN_COLOR,
                    )
                    await message.reply(embed=embed)
                    return None
                    
                # Лимит на 1 OCR (по ТЗ: 5000)
                if len(ocr_result) > 5000:
                    ocr_result = ocr_result[:5000]

                # Проверяем суммарный лимит тикета
                if ticket.added_chars_total + len(ocr_result) > 50000:
                    embed = disnake.Embed(
                        description="⚠️ Достигнут лимит в 50 000 доп. символов на тикет.",
                        color=_WARN_COLOR,
                    )
                    await message.reply(embed=embed)
                    return "__LIMIT_EXCEEDED__"

                ticket.added_docs_count += 1
                ticket.added_chars_total += len(ocr_result)

                logger.info("OCR для юзера %d: %d символов.", user.discord_id, len(ocr_result))
                return ocr_result

            except Exception as exc:
                logger.error("Ошибка OCR: %s", exc, exc_info=True)
                embed = disnake.Embed(
                    description="⚠️ Ошибка при распознавании изображения.",
                    color=_ERROR_COLOR,
                )
                await message.reply(embed=embed)
                return None


# ── Setup ────────────────────────────────────────────────────


def setup(bot: commands.Bot) -> None:
    """Регистрация Cog в боте (вызывается через bot.load_extension)."""
    bot.add_cog(TicketCog(bot))
    logger.info("TicketCog загружен.")
