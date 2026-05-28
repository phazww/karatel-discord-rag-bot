"""
Cog: Главное меню, Согласие и Выбор сервера КарательБот.

Содержит (ТЗ §3):
  - AgreementView: соглашение при первом запуске (§3.1-3.2).
  - MainMenuView: 9 кнопок навигации (§3.3).
  - ServerSelectView: выбор из 18 серверов Majestic (§3.5).
  - BotInfoView: описание возможностей бота (§3.4).
  - /start slash-команда.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import disnake
from disnake.ext import commands
from sqlalchemy import select

from config import get_settings
from database import get_session_factory
from models import User

logger = logging.getLogger("karatel.menu")

# ── Константы ────────────────────────────────────────────────

_BRAND_COLOR: int = 0xDE2626
_SUCCESS_COLOR: int = 0x57F287
_WARN_COLOR: int = 0xFEE75C
_ERROR_COLOR: int = 0xED4245

# 18 серверов Majestic RP (ТЗ §11.2)
MAJESTIC_SERVERS: tuple[str, ...] = (
    "New York", "Detroit", "Chicago", "San Francisco",
    "Atlanta", "San Diego", "Los Angeles", "Miami",
    "Las Vegas", "Washington", "Dallas", "Boston",
    "Houston", "Seattle", "Phoenix", "Denver",
    "Portland", "Orlando",
)

# Текст согласия (ТЗ §3.1)
_AGREEMENT_TEXT: str = (
    "Я подтверждаю, что бот создан для консультаций по законам и правилам "
    "сервера. Я понимаю, что бот может ошибаться, и не буду предъявлять "
    "претензии, если информация окажется неточной. "
    "Бот — это помощник, а не официальный источник.\n\n"
    "Я не буду дискредитировать работу бота, специально мешать его работе "
    "или давать ложные команды. За нарушения доступ к боту может быть "
    "ограничен или полностью заблокирован без объяснения причин.\n\n"
    "Я понимаю, что бот может предложить мне загрузить дополнительную информацию в рамках тикета. "
    "Эта информация будет храниться на всём протяжении его существования(14 дней), "
    "поэтому я смогу в любое время вернуться к диалогу, и мне не придётся загружать её заново."
)

# ── Карта коротких имён организаций ──────────────────────────

_ORG_FULL_NAMES: dict[str, str] = {
    "LSPD": "LSPD",
    "EMS": "EMS",
    "SHPD": "SHPD (Sheriff)",
    "FIB": "FIB",
    "SANG": "SANG",
    "GOV": "Government",
    "WN": "Weazel News",
    "USSS": "USSS",
}


def _normalize_charter_title(title: str, category: str) -> str:
    """
    Нормализует заголовок устава для единообразного отображения.

    Например:
      «🏥EMS・Устав Emergency Medical Service» → «Устав EMS»
      «lssd.gov | Внутренний Устав»            → «Внутренний Устав SHPD (Sheriff)»
      «SA-FIB » Внутренний Устав …»            → «Внутренний Устав FIB»
    """
    import re

    # Определяем реальную организацию по содержимому заголовка
    title_lower = title.lower()
    _TITLE_ORG_HINTS: list[tuple[list[str], str]] = [
        (["lssd", "lscsd", "sheriff"], "SHPD"),
        (["lspd", "police department", "police departament"], "LSPD"),
        (["ems", "emergency medical"], "EMS"),
        (["fib", "federal investigation"], "FIB"),
        (["sang", "national guard"], "SANG"),
        (["weazel", "wn |", "wn|"], "WN"),
        (["usss", "secret service", "секретн"], "USSS"),
        (["government", "правительств"], "GOV"),
    ]
    detected_cat = category
    for hints, cat_key in _TITLE_ORG_HINTS:
        if any(h in title_lower for h in hints):
            detected_cat = cat_key
            break

    org = _ORG_FULL_NAMES.get(detected_cat, detected_cat)

    # Убираем emoji
    title = re.sub(r'[\U0001f300-\U0001f9ff\u2600-\u27bf]', '', title)
    # Нормализуем разделители: ・, →, », |, ︱ → " | "
    title = re.sub(r'\s*[・→»︱]\s*', ' | ', title)
    # Убираем лишние пробелы
    title = re.sub(r'\s+', ' ', title).strip()

    # Ищем слово "устав" (или "Устав") и берём его с контекстом
    match = re.search(
        r'((?:Внутренний|Строевой|Дисциплинарный|Караульный|Общий)\s+)?'
        r'[Уу]став(?:а|ы|ов)?\b'
        r'(?:\s+(?:внутренней|караульной|служебной)\s+службы)?',
        title,
    )
    if match:
        core = match.group(0).strip()

        # Capitalize первое слово
        core_words = core.split()
        if core_words:
            core_words[0] = core_words[0].capitalize()
        core = " ".join(core_words)

        # Если org уже в core — не дублируем
        if org.lower() not in core.lower() and detected_cat.lower() not in core.lower():
            return f"{core} {org}"
        return core

    # Fallback — убираем мусор из начала (server name, org short и т.д.)
    return title


# ── DB helpers ───────────────────────────────────────────────

async def _get_or_create_user(session, user_id: int, member: disnake.Member | None = None) -> User:
    """Находит или создаёт пользователя в БД. Синхронизирует Discord-роли → role_level."""
    stmt = select(User).where(User.discord_id == user_id)
    result = await session.execute(stmt)
    user = result.scalar_one_or_none()

    if user is None:
        user = User(discord_id=user_id)
        session.add(user)
        await session.flush()

    # Синхронизация Discord-ролей → role_level
    if member is not None:
        cfg = get_settings()
        member_role_ids = {r.id for r in member.roles}
        if cfg.role_pro_id and cfg.role_pro_id in member_role_ids:
            new_level = 3  # PRO
        elif cfg.role_lite_id and cfg.role_lite_id in member_role_ids:
            new_level = 2  # LITE
        else:
            new_level = 1  # FREE
        if user.role_level != new_level:
            user.role_level = new_level
            await session.flush()

    return user


# ── Agreement View (ТЗ §3.1-3.2) ────────────────────────────


class AgreementView(disnake.ui.View):
    """Persistent View: согласие перед использованием бота."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @disnake.ui.button(
        label="Ознакомлен!",
        style=disnake.ButtonStyle.success,
        emoji="✅",
        custom_id="agreement:accept",
    )
    async def accept_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        """Пользователь принял соглашение."""
        factory = get_session_factory()
        async with factory() as session:
            try:
                user = await _get_or_create_user(session, inter.author.id, inter.author)
                user.has_agreed = True
                await session.commit()
            except Exception as exc:
                await session.rollback()
                logger.error("Agreement error: %s", exc, exc_info=True)
                await inter.response.send_message(
                    "⚠️ Ошибка. Попробуйте позже.", ephemeral=True,
                )
                return

        # Выдаём роль FREE при первом принятии соглашения
        cfg = get_settings()
        if cfg.role_karatel_id:
            guild = inter.guild
            if guild:
                member = guild.get_member(inter.author.id)
                if not member:
                    try:
                        member = await guild.fetch_member(inter.author.id)
                    except Exception:
                        member = None
                if member:
                    role = guild.get_role(cfg.role_karatel_id)
                    if role and role not in member.roles:
                        try:
                            await member.add_roles(role, reason="Принял соглашение КарательБот")
                        except Exception as exc:
                            logger.error("Failed to add FREE role: %s", exc, exc_info=True)

        # Каждый пользователь получает СВОЁ личное эфемерное меню — никто другой не видит (TЗ §3.3)
        embeds = _build_welcome_embeds(inter.author)
        gif = _get_menu_gif()
        kwargs = {"embeds": embeds, "view": MainMenuView(inter.author.id), "ephemeral": True}
        if gif:
            kwargs["file"] = gif
        await inter.response.send_message(**kwargs)


def _build_agreement_embed() -> disnake.Embed:
    """Создаёт embed с текстом согласия."""
    embed = disnake.Embed(
        title="📋  Соглашение об использовании",
        description=_AGREEMENT_TEXT,
        color=_WARN_COLOR,
    )
    embed.set_footer(text="Нажмите кнопку ниже для продолжения")
    return embed


# ── Main Menu View (ТЗ §3.3, 9 кнопок) ──────────────────────



class ProfileView(disnake.ui.View):
    def __init__(self, user: User) -> None:
        super().__init__(timeout=None)
        self.user = user

        if user.role_level < 2 or not user.subscription_expires_at:
            self.add_item(disnake.ui.Button(label="🔥 Купить LITE", style=disnake.ButtonStyle.primary, custom_id="donate:lite"))
            self.add_item(disnake.ui.Button(label="💎 Купить PRO", style=disnake.ButtonStyle.success, custom_id="donate:pro"))
        else:
            self.add_item(disnake.ui.Button(label="💎 Продлить LITE" if user.role_level == 2 else "💎 Продлить PRO", style=disnake.ButtonStyle.success, custom_id=f"donate:{'lite' if user.role_level==2 else 'pro'}"))
        
    @disnake.ui.button(label="Главное меню", style=disnake.ButtonStyle.secondary, emoji="🔙", custom_id="profile:back")
    async def back_button(self, button: disnake.ui.Button, inter: disnake.MessageInteraction):
        embeds = _build_welcome_embeds(inter.author)
        gif = _get_menu_gif()
        kwargs = {"embeds": embeds, "view": MainMenuView(inter.author.id)}
        if gif:
            kwargs["file"] = gif
        await inter.response.edit_message(**kwargs)

class MainMenuView(disnake.ui.View):
    """
    Persistent View: главное меню с кнопками.
    Для OWNER_ID показывает доп. кнопки (реклама, парсинг).
    """

    def __init__(self, user_id: int = 0) -> None:
        super().__init__(timeout=None)
        self._user_id = user_id
        # Динамически добавляем admin-кнопки только для владельца
        cfg = get_settings()
        if user_id == cfg.owner_id:
            ads_btn = disnake.ui.Button(
                label="Управление рекламой",
                style=disnake.ButtonStyle.danger,
                emoji="📢",
                custom_id="menu:ads",
                row=2,
            )
            parse_btn = disnake.ui.Button(
                label="Парсинг",
                style=disnake.ButtonStyle.danger,
                emoji="🔄",
                custom_id="menu:parse",
                row=2,
            )
            self.add_item(ads_btn)
            self.add_item(parse_btn)

    @disnake.ui.button(
        label="Возможности бота",
        style=disnake.ButtonStyle.secondary,
        emoji="📖",
        custom_id="menu:capabilities",
        row=0,
    )
    async def capabilities_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        """Показывает описание функций бота (ТЗ §3.4)."""
        embed = _build_capabilities_embed()
        await inter.response.edit_message(embed=embed, view=BackToMenuView(), attachments=[])

    @disnake.ui.button(
        label="База знаний",
        style=disnake.ButtonStyle.secondary,
        emoji="📚",
        custom_id="menu:knowledge",
        row=0,
    )
    async def knowledge_button(self, button: disnake.ui.Button, inter: disnake.MessageInteraction) -> None:
        """Выводит все документы из БД в красивом формате code-block секций."""
        from models import Document
        from collections import defaultdict

        factory = get_session_factory()
        async with factory() as session:
            # Берём сервер пользователя
            user = await _get_or_create_user(session, inter.author.id, inter.author)
            server = user.current_server or "New York"

            stmt = (
                select(Document)
                .where(
                    (Document.server_name == server) | (Document.server_name.is_(None))
                )
                .order_by(Document.doc_type, Document.title)
            )
            result = await session.execute(stmt)
            docs = result.scalars().all()

        # ФИКС: doc.doc_type — это enum объект, берём .value для строкового ключа
        grouped: dict[str, list[str]] = defaultdict(list)
        for doc in docs:
            key = doc.doc_type.value if hasattr(doc.doc_type, 'value') else str(doc.doc_type)
            title = doc.title
            # Нормализация заголовков уставов для единообразного вида
            if key == "charter":
                title = _normalize_charter_title(title, doc.category or "")
            grouped[key].append(title)

        sections: list[str] = []

        # OOC — Правила
        ooc_items = grouped.get("global_rule", []) + grouped.get("server_rule", [])
        if ooc_items:
            block = "\n".join(f"• {t}" for t in ooc_items)
            sections.append(f"**📋 БАЗА ЗНАНИЙ OOC**\n```\n{block}\n```")

        # IC — Уставы
        charters = grouped.get("charter", [])
        if charters:
            # Убираем дубли после нормализации
            seen: set[str] = set()
            unique: list[str] = []
            for t in charters:
                if t not in seen:
                    seen.add(t)
                    unique.append(t)
            block = "\n".join(f"• {t}" for t in unique)
            sections.append(f"**🏛️ УСТАВЫ**\n```\n{block}\n```")

        # IC — Законы (отсортированные по типу: Кодексы → Конституция → Законы → Прочее)
        laws = grouped.get("law", [])
        if laws:
            def _law_sort_key(title: str) -> tuple[int, str]:
                t = title.lower()
                if "кодекс" in t:
                    return (0, title)
                elif "конституц" in t:
                    return (1, title)
                elif "закон" in t:
                    return (2, title)
                elif "регламент" in t or "подача" in t:
                    return (3, title)
                else:
                    return (4, title)
            laws_sorted = sorted(laws, key=_law_sort_key)
            block = "\n".join(f"• {t}" for t in laws_sorted)
            sections.append(f"**⚖️ ЗАКОНОДАТЕЛЬНАЯ БАЗА**\n```\n{block}\n```")

        if not sections:
            description = f"База знаний сервера **{server}** пока пуста. Запустите парсинг через меню."
        else:
            description = "\n".join(sections)

        # Discord лимит description = 4096 символов
        if len(description) > 4000:
            description = description[:3950] + "\n\n`... список обрезан из-за лимитов Discord`"

        embed = disnake.Embed(
            title=f"📚 База знаний — {server}",
            description=description,
            color=_BRAND_COLOR,
        )
        embed.set_footer(text=f"Документов: {len(docs)} | Нажмите '🔙 Главное меню' для возврата")
        await inter.response.edit_message(embed=embed, view=BackToMenuView(), attachments=[])
    @disnake.ui.button(
        label="История обращений",
        style=disnake.ButtonStyle.secondary,
        emoji="📜",
        custom_id="menu:history",
        row=0,
    )
    async def history_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        """Список прошлых тикетов пользователя (ТЗ §6.3)."""
        from models import Ticket, TicketStatus  # noqa: PLC0415

        factory = get_session_factory()
        async with factory() as session:
            stmt = (
                select(Ticket)
                .where(Ticket.user_id == inter.author.id)
                .order_by(Ticket.created_at.desc())
                .limit(10)
            )
            result = await session.execute(stmt)
            tickets = list(result.scalars().all())

        if not tickets:
            embed = disnake.Embed(
                description="📜 У вас пока нет обращений.",
                color=_WARN_COLOR,
            )
            await inter.response.edit_message(embed=embed, view=BackToMenuView(), attachments=[])
            return

        from models import User
        factory = get_session_factory()
        async with factory() as session:
            stmt = select(User).where(User.discord_id == inter.author.id)
            user_res = await session.execute(stmt)
            user = user_res.scalar_one_or_none()
            if not user:
                user = await _get_or_create_user(session, inter.author.id, inter.author)

        lines: list[str] = []
        for i, t in enumerate(tickets, 1):
            status_icon = "🟢" if t.status == TicketStatus.OPEN else ("🟡" if t.status == TicketStatus.IN_PROGRESS else "🔴")
            name = t.display_name or t.ticket_id
            date_str = t.created_at.strftime("%d.%m.%Y") if t.created_at else "?"
            lines.append(f"{i}. {status_icon} `{name}` ({date_str})")

        embed = disnake.Embed(
            title="📜  История обращений",
            description="\n".join(lines),
            color=_BRAND_COLOR,
        )
        if user.role_level == 1:
            embed.set_footer(text="На тарифе FREE историю можно только просматривать (без возобновления).")
            await inter.response.edit_message(embed=embed, view=BackToMenuView(), attachments=[])
        else:
            embed.set_footer(text="Выберите тикет из меню ниже для возобновления диалога.")
            await inter.response.edit_message(embed=embed, view=HistoryResumeView(tickets), attachments=[])

    @disnake.ui.button(
        label="Выбрать сервер",
        style=disnake.ButtonStyle.primary,
        emoji="🌍",
        custom_id="menu:server",
        row=1,
    )
    async def server_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        """Выбор сервера Majestic (ТЗ §3.5)."""
        embed = disnake.Embed(
            title="🌍  Выбор сервера Majestic RP",
            description="Выберите сервер из списка ниже:",
            color=_BRAND_COLOR,
        )
        await inter.response.edit_message(embed=embed, view=ServerSelectView(), attachments=[])

    @disnake.ui.button(
        label="Личный кабинет",
        style=disnake.ButtonStyle.secondary,
        emoji="👤",
        custom_id="menu:profile",
        row=1,
    )
    async def profile_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        factory = get_session_factory()
        async with factory() as session:
            user = await _get_or_create_user(session, inter.author.id, inter.author)

        cfg = get_settings()
        if user.role_level >= 3:
            limit = cfg.daily_token_limit_pro
            tier_label = "👑 PRO"
            ticket_limit = "Безлимит"
        elif user.role_level == 2:
            limit = cfg.daily_token_limit_lite
            tier_label = "👑 LITE"
            ticket_limit = "Безлимит"
        else:
            limit = cfg.daily_token_limit_free
            tier_label = "👑 FREE"
            ticket_limit = f"{user.tickets_opened_today} / 3"

        volume_str = f"{limit:,}".replace(",", " ") + " токенов"

        used = user.tokens_used_today
        pct = min(100, int(used / limit * 100)) if limit > 0 else 0
        bar_filled = min(10, int(pct / 10))
        progress = "█" * bar_filled + "░" * (10 - bar_filled)

        exp_line = ""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        if user.role_level >= 2:
            # Роль есть — проверяем дату
            if user.subscription_expires_at:
                if user.subscription_expires_at > now:
                    days_left = (user.subscription_expires_at - now).days
                    date_str = user.subscription_expires_at.strftime('%d.%m.%Y')
                    exp_line = f"до {date_str} ({days_left} дн.)"
                else:
                    exp_line = "⚠️ Истекла"
            else:
                # Роль выдана вручную / через Discord — без срока истечения
                exp_line = "✅ Активна"
        else:
            exp_line = "Не оформлена"

        remaining_pct = max(0, 100 - pct)
        bar_display = "▰" * (10 - bar_filled) + "▱" * bar_filled

        embed = disnake.Embed(
            title="👤  ЛИЧНЫЙ КАБИНЕТ",
            description=(
                "**━━━━━━━━━━━━━━━━━━━**\n\n"
                f"💎 Тариф · **{tier_label}**\n\n"
                f"⚡ Объём в день · **{volume_str}**\n\n"
                f"🎫 Тикетов сегодня · **{ticket_limit}**\n\n"
                f"📅 Подписка · **{exp_line}**\n\n"
                f"📊 Лимит · {bar_display} **{remaining_pct}%**\n\n"
                "**━━━━━━━━━━━━━━━━━━━**"
            ),
            color=_BRAND_COLOR,
        )
        await inter.response.edit_message(embed=embed, view=ProfileView(user), attachments=[])


# ── Server Select View (ТЗ §3.5) ────────────────────────────


class ServerSelectView(disnake.ui.View):
    """Выбор сервера из 18 серверов Majestic RP."""

    def __init__(self) -> None:
        super().__init__(timeout=300)
        self.add_item(ServerSelectDropdown())


class ServerSelectDropdown(disnake.ui.StringSelect):
    """Dropdown с 18 серверами."""

    def __init__(self) -> None:
        options = [
            disnake.SelectOption(
                label=f"{i+1}. {name}",
                value=name,
                description=f"Сервер #{i+1}",
            )
            for i, name in enumerate(MAJESTIC_SERVERS)
        ]
        super().__init__(
            placeholder="Выберите сервер...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="server:select",
        )

    async def callback(self, inter: disnake.MessageInteraction) -> None:
        """Сохраняет выбранный сервер в БД."""
        server_name = self.values[0]

        factory = get_session_factory()
        async with factory() as session:
            try:
                user = await _get_or_create_user(session, inter.author.id, inter.author)
                user.current_server = server_name
                await session.commit()
            except Exception as exc:
                await session.rollback()
                logger.error("Server select error: %s", exc, exc_info=True)
                await inter.response.send_message(
                    "⚠️ Ошибка сохранения.", ephemeral=True,
                )
                return

        embed = disnake.Embed(
            title=f"\u2705  \u0421\u0435\u0440\u0432\u0435\u0440 \u0432\u044b\u0431\u0440\u0430\u043d: {server_name}",
            description=(
                f"\u041a\u043e\u043d\u0441\u0443\u043b\u044c\u0442\u0430\u0446\u0438\u044f \u0431\u0443\u0434\u0435\u0442 \u043f\u0440\u043e\u0432\u043e\u0434\u0438\u0442\u044c\u0441\u044f \u0441 \u0438\u0441\u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u043d\u0438\u0435\u043c \u0412\u0421\u0415\u0419 \u0431\u0430\u0437\u044b \u0437\u043d\u0430\u043d\u0438\u0439 \u0441\u0435\u0440\u0432\u0435\u0440\u0430 **{server_name}**\n\n"
                "\u26a0\ufe0f \u0412\u0430\u0436\u043d\u043e: \u0432 \u0437\u0430\u0432\u0438\u0441\u0438\u043c\u043e\u0441\u0442\u0438 \u043e\u0442 \u0441\u0435\u0440\u0432\u0435\u0440\u0430 \u0431\u0430\u0437\u0430 \u0437\u043d\u0430\u043d\u0438\u0439 \u043c\u043e\u0436\u0435\u0442 \u043e\u0442\u043b\u0438\u0447\u0430\u0442\u044c\u0441\u044f"
            ),
            color=_SUCCESS_COLOR,
        )
        await inter.response.edit_message(embed=embed, view=BackToMenuView(), attachments=[])


# ── Knowledge Base View (ТЗ §3.6-3.8) ───────────────────────



class DocumentSelect(disnake.ui.Select):
    def __init__(self, docs):
        self.docs_dict = {str(d.id): d for d in docs}
        options = []
        for d in docs[:25]: # Discord limit
            title = d.title
            if len(title) > 95:
                title = title[:95] + "..."
            options.append(disnake.SelectOption(label=title, value=str(d.id)))
            
        super().__init__(
            custom_id="select_doc",
            placeholder="Выберите документ для чтения...",
            min_values=1,
            max_values=1,
            options=options
        )

    async def callback(self, inter: disnake.MessageInteraction):
        doc_id = self.values[0]
        doc = self.docs_dict.get(doc_id)
        if not doc:
            await inter.response.send_message("Ошибка: документ не найден.", ephemeral=True)
            return
            
        text = doc.content
        if len(text) > 4000:
            text = text[:3900] + f"\n\n...[Продолжение обрезано из-за лимитов Discord, читайте полную версию по ссылке: {doc.url}]"
            
        embed = disnake.Embed(
            title=doc.title,
            description=text,
            url=doc.url,
            color=0x2b2d31
        )
        embed.set_footer(text=f"Категория: {doc.doc_type.value} | Сервер: {doc.server_name or 'Глобально'}")
        await inter.response.send_message(embed=embed, ephemeral=True)

class DocumentListView(disnake.ui.View):
    def __init__(self, docs, title="Список документов"):
        super().__init__(timeout=None)
        self.add_item(DocumentSelect(docs))

class CategorySelect(disnake.ui.Select):
    def __init__(self, doc_type, categories, server_name):
        self.doc_type = doc_type
        self.server_name = server_name
        options = []
        for cat in categories:
            options.append(disnake.SelectOption(label=cat["label"], value=cat["value"], description=cat.get("desc", "")))
            
        super().__init__(
            custom_id=f"select_category_{doc_type.value}",
            placeholder="Выберите категорию...",
            min_values=1,
            max_values=1,
            options=options
        )

    async def callback(self, inter: disnake.MessageInteraction):
        from models import Document
        from database import get_session_factory
        from sqlalchemy import select
        category_value = self.values[0]
        
        factory = get_session_factory()
        async with factory() as session:
            stmt = (
                select(Document)
                .where(
                    Document.doc_type == self.doc_type,
                    Document.category == category_value,
                )
                .order_by(Document.title)
            )
            if self.doc_type != __import__("models").DocType.GLOBAL_RULE:
                stmt = stmt.where(
                    (Document.server_name == self.server_name) | (Document.server_name.is_(None))
                )
                
            result = await session.execute(stmt)
            docs = list(result.scalars().all())
            
        if not docs:
            await inter.response.send_message(f"В категории **{category_value}** пока нет загруженных документов.", ephemeral=True)
            return
            
        await inter.response.send_message(f"Документы категории **{category_value}**:", view=DocumentListView(docs), ephemeral=True)

class CategoryView(disnake.ui.View):
    def __init__(self, doc_type, categories, server_name):
        super().__init__(timeout=None)
        self.add_item(CategorySelect(doc_type, categories, server_name))

class KnowledgeBaseView(disnake.ui.View):

    """Подменю базы знаний."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @disnake.ui.button(
        label="Устав (подразделения)",
        style=disnake.ButtonStyle.secondary,
        emoji="👮",
        custom_id="kb:charters",
        row=0,
    )
    async def charters_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        from models import DocType
        from database import get_session_factory
        from bot.cogs.menu_cog import _get_or_create_user
        factory = get_session_factory()
        async with factory() as session:
            user = await _get_or_create_user(session, inter.author.id, inter.author)
            server = user.current_server
            
        categories = [
            {"label": "LSPD", "value": "LSPD", "desc": "Los-Santos Police Department"},
            {"label": "EMS", "value": "EMS", "desc": "Emergency Medical Service"},
            {"label": "SHPD", "value": "SHPD", "desc": "Sheriff Department"},
            {"label": "GOV", "value": "GOV", "desc": "Government"},
            {"label": "WN", "value": "WN", "desc": "Weazel News"},
            {"label": "FIB", "value": "FIB", "desc": "Federal Investigation Bureau"},
            {"label": "SANG", "value": "SANG", "desc": "San-Andreas National Guard"},
        ]
        await inter.response.send_message("Выберите организацию:", view=CategoryView(DocType.CHARTER, categories, server), ephemeral=True)

    @disnake.ui.button(
        label="Законодательная база",
        style=disnake.ButtonStyle.secondary,
        emoji="⚖️",
        custom_id="kb:laws",
        row=0,
    )
    async def laws_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        from models import DocType, Document
        from database import get_session_factory
        from bot.cogs.menu_cog import _get_or_create_user
        from sqlalchemy import select
        
        factory = get_session_factory()
        async with factory() as session:
            user = await _get_or_create_user(session, inter.author.id, inter.author)
            stmt = (
                select(Document)
                .where(
                    Document.doc_type == DocType.LAW,
                    (Document.server_name == user.current_server) | (Document.server_name.is_(None))
                )
                .order_by(Document.title)
            )
            result = await session.execute(stmt)
            docs = list(result.scalars().all())

        if not docs:
            await inter.response.send_message("⚖️ Законы пока не загружены.", ephemeral=True)
            return

        await inter.response.send_message("Выберите закон:", view=DocumentListView(docs), ephemeral=True)

    @disnake.ui.button(
        label="Доп. правила сервера",
        style=disnake.ButtonStyle.secondary,
        emoji="📋",
        custom_id="kb:server_rules",
        row=0,
    )
    async def server_rules_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        from models import DocType, Document
        from database import get_session_factory
        from bot.cogs.menu_cog import _get_or_create_user
        from sqlalchemy import select
        
        factory = get_session_factory()
        async with factory() as session:
            user = await _get_or_create_user(session, inter.author.id, inter.author)
            stmt = (
                select(Document)
                .where(
                    Document.doc_type == DocType.SERVER_RULE,
                    Document.server_name == user.current_server,
                )
                .order_by(Document.title)
            )
            result = await session.execute(stmt)
            docs = list(result.scalars().all())

        if not docs:
            await inter.response.send_message("📋 Дополнительные правила пока не загружены.", ephemeral=True)
            return

        await inter.response.send_message("Выберите правило:", view=DocumentListView(docs), ephemeral=True)

    @disnake.ui.button(
        label="Общие правила проекта",
        style=disnake.ButtonStyle.secondary,
        emoji="🌐",
        custom_id="kb:global_rules",
        row=1,
    )
    async def global_rules_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        from models import DocType
        categories = [
            {"label": "Общие серверные правила", "value": "common"},
            {"label": "Правила криминальных организаций", "value": "criminal"},
            {"label": "Правила государственных организаций", "value": "government"},
        ]
        await inter.response.send_message("Выберите раздел:", view=CategoryView(DocType.GLOBAL_RULE, categories, None), ephemeral=True)

    @disnake.ui.button(
        label="Свободный поиск",
        style=disnake.ButtonStyle.success,
        emoji="🔍",
        custom_id="kb:free_search",
        row=2,
    )
    async def free_search_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        """Свободный диалог — создание тикета."""
        from bot.cogs.ticket_cog import create_ticket_for_user  # noqa: PLC0415
        await create_ticket_for_user(inter)

    @disnake.ui.button(
        label="Назад",
        style=disnake.ButtonStyle.secondary,
        emoji="🔙",
        custom_id="kb:back",
        row=2,
    )
    async def back_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        """Возврат в главное меню."""
        embeds = _build_welcome_embeds(inter.author)
        gif = _get_menu_gif()
        kwargs = {"embeds": embeds, "view": MainMenuView(inter.author.id)}
        if gif:
            kwargs["file"] = gif
        await inter.response.edit_message(**kwargs)


# ── Back to Menu View ────────────────────────────────────────


class BackToMenuView(disnake.ui.View):
    """Кнопка 'Назад' в главное меню."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @disnake.ui.button(
        label="Главное меню",
        style=disnake.ButtonStyle.secondary,
        emoji="🔙",
        custom_id="nav:back_menu",
    )
    async def back_button(
        self, button: disnake.ui.Button, inter: disnake.MessageInteraction,
    ) -> None:
        embeds = _build_welcome_embeds(inter.author)
        gif = _get_menu_gif()
        kwargs = {"embeds": embeds, "view": MainMenuView(inter.author.id)}
        if gif:
            kwargs["file"] = gif
        await inter.response.edit_message(**kwargs)


# ── Embed builders ───────────────────────────────────────────


import os as _os

_MENU_GIF_PATH: str = _os.path.join(
    _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))),
    "assets", "output.gif",
)


def _get_menu_gif() -> disnake.File | None:
    """Возвращает File объект GIF-баннера для отправки."""
    if _os.path.isfile(_MENU_GIF_PATH):
        return disnake.File(_MENU_GIF_PATH, filename="banner.gif")
    return None


def _build_welcome_embeds(author: disnake.User | disnake.Member) -> list[disnake.Embed]:
    """Создаёт 2 embed'а: баннер-GIF сверху + текст снизу, одинаковой ширины."""
    # Embed 1: GIF-баннер + заголовок (GIF 800px заставляет embed тянуться на макс. ширину)
    banner = disnake.Embed(
        title="⚖️  КАРАТЕЛЬБОТ",
        color=_BRAND_COLOR,
    )
    banner.set_image(url="attachment://banner.gif")

    # Embed 2: текст навигации
    desc = (
        "```\n"
        "Ваш ИИ-ассистент по серверам Majestic RP.\n"
        "Отвечаю на вопросы по законам, кодексам,\nуставам и правилам.\n"
        "```\n"
        "**НАВИГАЦИЯ**\n"
        "```\n"
        "📖 Возможности бота — описание функций\n"
        "📚 База знаний — уставы, законы, правила\n"
        "📜 История — ваши тикеты\n"
        "🌍 Выбрать сервер — один из 18 серверов\n"
        "👤 Личный кабинет — подписка и лимиты\n"
        "```\n"
        "*💬 Напишите в чат → автоматически создастся тикет-канал*"
    )
    content = disnake.Embed(
        description=desc,
        color=_BRAND_COLOR,
    )
    content.set_footer(
        text="© 2026, Niko / Айдар (КарательБот). Все права защищены.",
    )
    return [banner, content]



def _build_capabilities_embed() -> disnake.Embed:
    """Embed: возможности бота + тарифы (дизайн по ТЗ клиента)."""
    embed = disnake.Embed(
        title="📖  ВОЗМОЖНОСТИ «КАРАТЕЛЬБОТ»",
        description=(
            "```\n"
            "✅ ИИ-консультации по всем законам, кодексам,\n"
            "   уставам, правилам Majestic RP\n"
            "✅ Автообновление базы знаний (ежедневно)\n"
            "✅ Свободный диалог — бот понимает смысл\n"
            "✅ История тикетов (14 дней)\n"
            "✅ OCR — считывание текста с фото (PRO)\n"
            "✅ Дозагрузка текста/фото в тикет (LITE и PRO)\n"
            "✅ Приоритетная обработка — очередь\n"
            "✅ Асинхронно, быстро, надёжно\n"
            "```"
        ),
        color=_BRAND_COLOR,
    )

    # Тарифы — всё в code-block для чёрного фона
    embed.add_field(
        name="🔑 Доступ",
        value=(
            "```\n"
            "                🆓 FREE      🔥 LITE      💎 PRO\n"
            "\n"
            "🎫 Токены       30 000       150 000      500 000\n"
            "🗂 Тикеты       3/день       Безлимит     Безлимит\n"
            "📜 История      чтение       +продолж.    +продолж.\n"
            "📸 OCR          ❌          ❌          до 7 МБ\n"
            "📕 Доп.база     ❌          до 2 000     до 4 000\n"
            "🚀 Приоритет    Стандарт     Средний      Высокий\n"
            "📢 Реклама      ✅          ✅          ❌\n"
            "```"
        ),
        inline=False,
    )

    embed.add_field(
        name="ℹ️ Описание:",
        value=(
            "```\n"
            "🎫 Токены — кол-во токенов в сутки для запросов\n"
            "🗂 Тикеты — допустимое кол-во диалогов в сутки\n"
            "📜 История — доступ к архиву закрытых тикетов\n"
            "📸 OCR — распознавание текста с загруженных фото\n"
            "📕 Доп. база знаний — возможность загружать\n"
            "   свой текст в тикет\n"
            "🚀 Приоритет — скорость обработки запросов\n"
            "📢 Реклама — показ рекламных сообщений в ответах\n"
            "```\n"
            "*В личном кабинете подробная информация*\n"
            "*В конце каждого запроса пишется расход токенов на сообщение*"
        ),
        inline=False,
    )

    embed.add_field(
        name="🎁 Покупки (периоды)",
        value=(
            "```\n"
            "🆓 FREE — 0 ₽/мес.\n"
            "🔥 LITE — 290 ₽/мес. |   800 ₽/3 мес. | 2 900 ₽/12 мес.\n"
            "💎 PRO  — 690 ₽/мес. | 1 900 ₽/3 мес. | 6 900 ₽/12 мес.\n"
            "```"
        ),
        inline=False,
    )

    embed.set_footer(text="Бот — помощник, не официальный источник. Может ошибаться.")
    return embed

# ── History Resume ────────────────────────────────────────────


class HistoryResumeDropdown(disnake.ui.Select):
    def __init__(self, tickets: list) -> None:
        from models import TicketStatus
        options = []
        for t in tickets:
            name = (t.display_name or t.ticket_id)[:90]
            status = "🟢" if t.status == TicketStatus.OPEN else ("🟡" if t.status == TicketStatus.IN_PROGRESS else "🔴")
            options.append(disnake.SelectOption(
                label=f"{status} {name}",
                value=t.ticket_id,
                description=t.created_at.strftime("%d.%m.%Y") if t.created_at else "",
            ))
        super().__init__(
            placeholder="Выберите тикет для продолжения...",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="history:select",
        )

    async def callback(self, inter: disnake.MessageInteraction) -> None:
        from models import Ticket, TicketStatus
        from datetime import datetime, timezone
        ticket_id = self.values[0]
        await inter.response.defer(ephemeral=True)

        factory = get_session_factory()
        async with factory() as session:
            res = await session.execute(select(User).where(User.discord_id == inter.author.id))
            user = res.scalar_one_or_none()
            if not user:
                await inter.followup.send("⚠️ Пользователь не найден.", ephemeral=True)
                return

            t_res = await session.execute(select(Ticket).where(Ticket.ticket_id == ticket_id))
            ticket = t_res.scalar_one_or_none()
            if not ticket:
                await inter.followup.send("⚠️ Тикет не найден.", ephemeral=True)
                return

            ticket.status = TicketStatus.IN_PROGRESS
            ticket.closed_at = None
            ticket.last_activity = datetime.now(timezone.utc)
            user.current_ticket_id = ticket_id

            # Создаём новый канал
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
            # Извлекаем номер из оригинального тикета (а не текущий ticket_count)
            import re
            m = re.search(r"№(\d+)", ticket.display_name or "")
            original_num = int(m.group(1)) if m else user.ticket_count
            channel_name = f"ticket-{original_num:04d}"
            ticket_channel = await guild.create_text_channel(
                name=channel_name, category=category, overwrites=overwrites,
                topic=f"Тикет {ticket_id} (возобновлён) | {inter.author} | {ticket.server}",
            )
            ticket.channel_id = ticket_channel.id

            # Загружаем последние 15 сообщений (не всю историю)
            from models import Message, MessageRole
            msg_res = await session.execute(
                select(Message)
                .where(Message.ticket_id == ticket_id)
                .order_by(Message.timestamp.desc())
                .limit(15)
            )
            history_msgs = list(reversed(msg_res.scalars().all()))

            await session.commit()

            # Отображаем историю переписки (компактно, 1-2 embed вместо N)
            if history_msgs:
                lines = []
                for msg in history_msgs:
                    text = msg.content[:300]
                    if len(msg.content) > 300:
                        text += "..."
                    from datetime import timedelta
                    msk = msg.timestamp + timedelta(hours=3) if msg.timestamp else None
                    ts = msk.strftime("%H:%M") if msk else ""
                    if msg.role == MessageRole.USER:
                        lines.append(f"**👤 {inter.author.display_name}** `{ts}`\n{text}")
                    else:
                        lines.append(f"**🤖 Карательбот** `{ts}`\n{text}")

                # Разбиваем на части по 4000 символов (лимит embed)
                full_text = "\n\n".join(lines)
                chunks = [full_text[i:i+3900] for i in range(0, len(full_text), 3900)]

                header = disnake.Embed(
                    title="📜  История диалога",
                    description=f"_Последние {len(history_msgs)} сообщений_",
                    color=0x2b2d31,
                )
                await ticket_channel.send(embed=header)

                for chunk in chunks:
                    e = disnake.Embed(description=chunk, color=0x2b2d31)
                    await ticket_channel.send(embed=e)

                sep = disnake.Embed(
                    description="**━━━━━━━━ Продолжение диалога ━━━━━━━━**",
                    color=0x2b2d31,
                )
                await ticket_channel.send(embed=sep)

            embed = disnake.Embed(
                title="🔄  Тикет возобновлён",
                description=(
                    f"**{ticket.display_name or ticket_id}**\n"
                    f"Сервер: **{ticket.server}**\n\n"
                    "💬 Продолжайте задавать вопросы здесь.\n"
                    "⏱ Тикет закроется через 10 мин бездействия."
                ),
                color=0x57F287,
            )
            await ticket_channel.send(content=inter.author.mention, embed=embed)

        await inter.followup.send(
            f"✅ Тикет возобновлён! Перейдите в {ticket_channel.mention}",
            ephemeral=True,
        )


class HistoryResumeView(disnake.ui.View):
    def __init__(self, tickets: list) -> None:
        super().__init__(timeout=None)
        self.add_item(HistoryResumeDropdown(tickets))

    @disnake.ui.button(label="Главное меню", style=disnake.ButtonStyle.secondary, emoji="🔙", custom_id="history:back")
    async def back_button(self, button: disnake.ui.Button, inter: disnake.MessageInteraction) -> None:
        embeds = _build_welcome_embeds(inter.author)
        gif = _get_menu_gif()
        kwargs = {"embeds": embeds, "view": MainMenuView(inter.author.id)}
        if gif:
            kwargs["file"] = gif
        await inter.response.edit_message(**kwargs)


# ── Donate handler ────────────────────────────────────────────


async def _handle_donate(inter: disnake.MessageInteraction) -> None:
    """Обработчик кнопок donate:lite / donate:pro."""
    plan = inter.component.custom_id.split(":")[1]
    cfg = get_settings()
    guild = inter.bot.get_guild(cfg.allowed_guild_id)
    if not guild:
        await inter.response.send_message("Ошибка: Сервер не найден.", ephemeral=True)
        return
    member = guild.get_member(inter.author.id)
    if not member:
        try:
            member = await guild.fetch_member(inter.author.id)
        except Exception:
            await inter.response.send_message("Не удалось загрузить ваш профиль.", ephemeral=True)
            return
    has_base_role = cfg.role_karatel_id and any(r.id == cfg.role_karatel_id for r in member.roles)
    if not has_base_role:
        embed = disnake.Embed(
            title="❌ ДОСТУП ЗАПРЕЩЁН",
            description='Для LITE/PRO сначала получите роль "Каратель 1 уровня". Обратитесь к администрации.',
            color=0xED4245,
        )
        await inter.response.send_message(embed=embed, view=BackToMenuView(), ephemeral=True)
        return

    import hashlib

    class _RoboView(disnake.ui.View):
        def __init__(self, plan_name: str, author_id: int) -> None:
            super().__init__(timeout=300)
            prices = {"lite": {1: 290, 3: 800, 12: 2900}, "pro": {1: 690, 3: 1900, 12: 6900}}
            for mos in [1, 3, 12]:
                cost = prices[plan_name][mos]
                self.add_item(disnake.ui.Button(
                    label=f"Оплатить {mos} мес. ({cost} ₽)",
                    style=disnake.ButtonStyle.link,
                    url=self._gen(cost, plan_name, mos, author_id),
                ))

        @disnake.ui.button(label="Главное меню", style=disnake.ButtonStyle.secondary, emoji="🔙", custom_id="robo:back3")
        async def back_btn(self, button: disnake.ui.Button, inter2: disnake.MessageInteraction) -> None:
            embeds = _build_welcome_embeds(inter2.author)
            gif = _get_menu_gif()
            kwargs = {"embeds": embeds, "view": MainMenuView(inter2.author.id)}
            if gif:
                kwargs["file"] = gif
            await inter2.response.edit_message(**kwargs)

        def _gen(self, out_sum: int, role: str, months: int, user_id: int) -> str:
            _cfg = get_settings()
            inv_id = 0
            sig = (
                f"{_cfg.robokassa_merchant_id}:{out_sum}:{inv_id}:{_cfg.robokassa_pass1}"
                f":Shp_months={months}:Shp_role={role.upper()}:Shp_user={user_id}"
            )
            crc = hashlib.md5(sig.encode()).hexdigest()
            return (
                f"https://auth.robokassa.ru/Merchant/Index.aspx"
                f"?MerchantLogin={_cfg.robokassa_merchant_id}&OutSum={out_sum}&InvId={inv_id}"
                f"&Description=Purchase&Shp_months={months}"
                f"&Shp_role={role.upper()}&Shp_user={user_id}&SignatureValue={crc}"
            )

    embed = disnake.Embed(
        title="💎 ПОКУПКА РОЛИ",
        description=(
            "Выберите период:\n\n"
            "🔹 1 месяц — 290 ₽ (🔥 **LITE**) / 690 ₽ (💎 **PRO**)\n"
            "🔹 3 месяца — 800 ₽ (🔥 **LITE**) / 1 900 ₽ (💎 **PRO**)\n"
            "🔹 12 месяцев — 2 900 ₽ (🔥 **LITE**) / 6 900 ₽ (💎 **PRO**)\n\n"
            "[Ссылка на оферту](https://docs.google.com/document/d/1v7ajHkVa7Wk0_40Z3XIv3e0Ot1p3rp-89nzMnzs_Eo8/edit)\n\n"
            "Нажимая «Перейти к оплате», вы подтверждаете согласие с офертой."
        ),
        color=0x57F287,
    )
    await inter.response.send_message(embed=embed, view=_RoboView(plan, inter.author.id), ephemeral=True)


# ── MenuCog ────────────────────────────────────────────────────


class MenuCog(commands.Cog):
    """Главный Cog: /setup_menu, !setup, donate handler."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_button_click(self, inter: disnake.MessageInteraction) -> None:
        cid = inter.component.custom_id or ""
        if cid.startswith("donate:"):
            await _handle_donate(inter)
        elif cid == "menu:ads":
            cfg = get_settings()
            if inter.author.id != cfg.owner_id:
                await inter.response.send_message(
                    "🔒 Доступно только создателю бота.", ephemeral=True,
                )
                return
            from bot.cogs.ticket_cog import AdManageView
            await inter.response.send_message(
                "⚙️ **Управление рекламой**", view=AdManageView(), ephemeral=True,
            )
        elif cid == "menu:parse":
            cfg = get_settings()
            if inter.author.id != cfg.owner_id:
                await inter.response.send_message(
                    "🔒 Доступно только создателю бота.", ephemeral=True,
                )
                return
            from bot.cogs.parse_cog import ParseView
            await inter.response.send_message(
                "⚙️ **Панель парсинга (Playwright)**", view=ParseView(), ephemeral=True,
            )

    @commands.slash_command(
        name="setup_menu",
        description="[Admin] Разместить постоянное окно Соглашения в текущем канале.",
    )
    @commands.default_member_permissions(administrator=True)
    async def cmd_setup_menu(self, inter: disnake.ApplicationCommandInteraction) -> None:
        """Публикует Embed с кнопкой Ознакомлен в канале навсегда."""
        await inter.response.send_message("✅ Окно соглашения размещено!", ephemeral=True)
        await inter.channel.send(embed=_build_agreement_embed(), view=AgreementView())

    @commands.command(name="setup")
    @commands.has_permissions(administrator=True)
    async def prefix_setup(self, ctx: commands.Context) -> None:
        """!setup — текстовый аналог /setup_menu."""
        await ctx.send(embed=_build_agreement_embed(), view=AgreementView())
        try:
            await ctx.message.delete()
        except Exception:
            pass

    @commands.slash_command(
        name="sub_set",
        description="[Admin] Выдать/изменить подписку пользователю.",
    )
    @commands.default_member_permissions(administrator=True)
    async def cmd_sub_set(
        self,
        inter: disnake.ApplicationCommandInteraction,
        user: disnake.User = commands.Param(description="Пользователь"),
        role: str = commands.Param(
            description="Тариф",
            choices=["FREE", "LITE", "PRO"],
        ),
        months: int = commands.Param(
            description="Срок подписки (мес.). 0 = бессрочно",
            default=1,
            min_value=0,
            max_value=120,
        ),
    ) -> None:
        """Ручная выдача/снятие подписки."""
        await inter.response.defer(ephemeral=True)

        try:
            from datetime import datetime, timezone
            from dateutil.relativedelta import relativedelta

            factory = get_session_factory()
            async with factory() as session:
                db_user = await _get_or_create_user(session, user.id, None)

                # Устанавливаем role_level
                role_map = {"FREE": 1, "LITE": 2, "PRO": 3}
                db_user.role_level = role_map[role]

                # Устанавливаем дату окончания
                if role == "FREE":
                    db_user.subscription_expires_at = None
                elif months == 0:
                    db_user.subscription_expires_at = None  # бессрочно
                else:
                    now = datetime.now(timezone.utc)
                    db_user.subscription_expires_at = now + relativedelta(months=months)

                await session.commit()

            # Синхронизация Discord-ролей
            cfg = get_settings()
            guild = inter.guild
            member = guild.get_member(user.id) if guild else None
            if not member and guild:
                try:
                    member = await guild.fetch_member(user.id)
                except Exception as e:
                    logger.warning("fetch_member(%s) не удался: %s", user.id, e)
                    member = None

            if member:
                roles_to_remove = []
                roles_to_add = []

                if role == "FREE":
                    if cfg.role_lite_id:
                        r = guild.get_role(cfg.role_lite_id)
                        if r: roles_to_remove.append(r)
                    if cfg.role_pro_id:
                        r = guild.get_role(cfg.role_pro_id)
                        if r: roles_to_remove.append(r)
                elif role == "LITE":
                    if cfg.role_pro_id:
                        r = guild.get_role(cfg.role_pro_id)
                        if r: roles_to_remove.append(r)
                    if cfg.role_lite_id:
                        r = guild.get_role(cfg.role_lite_id)
                        if r: roles_to_add.append(r)
                elif role == "PRO":
                    if cfg.role_lite_id:
                        r = guild.get_role(cfg.role_lite_id)
                        if r: roles_to_remove.append(r)
                    if cfg.role_pro_id:
                        r = guild.get_role(cfg.role_pro_id)
                        if r: roles_to_add.append(r)

                try:
                    if roles_to_remove:
                        await member.remove_roles(*roles_to_remove)
                    if roles_to_add:
                        await member.add_roles(*roles_to_add)
                except Exception as e:
                    logger.error("Ошибка синхронизации ролей: %s", e)

            # Формируем ответ
            if role == "FREE":
                exp_text = "—"
            elif months == 0:
                exp_text = "бессрочно"
            else:
                exp_text = db_user.subscription_expires_at.strftime('%d.%m.%Y')

            role_sync_note = "" if member else "\n⚠️ Пользователь не на сервере — роли не обновлены."
            await inter.followup.send(
                f"✅ **{user.display_name}** → **{role}**\n"
                f"Срок: **{exp_text}**\n"
                f"Discord-роли обновлены.{role_sync_note}",
                ephemeral=True,
            )
        except Exception as e:
            logger.error("Ошибка /sub_set: %s", e, exc_info=True)
            await inter.followup.send(
                f"❌ Ошибка выполнения: ```{e}```",
                ephemeral=True,
            )

    @commands.slash_command(
        name="set_avatar",
        description="[Admin] Обновить аватарку бота из assets/logo.png.",
    )
    @commands.default_member_permissions(administrator=True)
    async def cmd_set_avatar(self, inter: disnake.ApplicationCommandInteraction) -> None:
        """Одноразовая команда для смены аватарки бота."""
        await inter.response.defer(ephemeral=True)
        logo_path = _os.path.join(
            _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))),
            "assets", "logo.png",
        )
        if not _os.path.isfile(logo_path):
            await inter.followup.send("❌ Файл `assets/logo.png` не найден.", ephemeral=True)
            return
        with open(logo_path, "rb") as f:
            avatar_bytes = f.read()
        try:
            await self.bot.user.edit(avatar=avatar_bytes)
            await inter.followup.send("✅ Аватарка бота обновлена!", ephemeral=True)
        except Exception as e:
            await inter.followup.send(f"❌ Ошибка: {e}", ephemeral=True)


def setup(bot: commands.Bot) -> None:
    """Регистрация Cog."""
    bot.add_cog(MenuCog(bot))
    logger.info("MenuCog loaded.")

