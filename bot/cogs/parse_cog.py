"""
Ког для управления парсингом (Фаза 8).
Включает планировщик и меню принудительного парсинга.

Использует ДИНАМИЧЕСКОЕ ОБНАРУЖЕНИЕ URL — навигирует по форуму
вместо хардкода URL (т.к. XenForo назначает уникальные ID подфорумам).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timezone

import disnake
from disnake.ext import commands, tasks

from config import get_settings
from parser.forum_urls import (
    SERVERS, SERVERS_BY_NAME, ORGANIZATIONS, ORGS_BY_SHORT,
    GLOBAL_RULES, ADDITIONAL_RULES_URL,
    LAWS_SECTION_NAMES, LAW_SUBFORUM_NAMES,
    NAV_ORGANIZATIONS, NAV_GOV_ORGS, GOV_INNER_SECTIONS,
    ServerConfig,
)
from parser.forum_scraper import ForumScraper
from models import DocType

logger = logging.getLogger("karatel.parse_cog")


# ── Общие функции парсинга ───────────────────────────────────

def _match_org(subforum_title: str, org) -> bool:
    """Проверяет, соответствует ли название подфорума организации."""
    title_lower = subforum_title.lower()
    return any(term.lower() in title_lower for term in org.search_terms)


async def _discover_gov_orgs_url(
    scraper: ForumScraper, server: ServerConfig,
) -> str | None:
    """Обнаруживает URL 'Государственные организации' для сервера."""
    orgs_url = await scraper.find_subforum_url(server.category_url, NAV_ORGANIZATIONS)
    if not orgs_url:
        logger.warning("[%s] Раздел '%s' не найден!", server.name, NAV_ORGANIZATIONS)
        return None

    gov_orgs_url = await scraper.find_subforum_url(orgs_url, NAV_GOV_ORGS)
    if not gov_orgs_url:
        logger.warning("[%s] Раздел '%s' не найден!", server.name, NAV_GOV_ORGS)
        return None

    return gov_orgs_url


async def _scrape_charters(
    scraper: ForumScraper, gov_orgs_url: str, server_name: str,
) -> None:
    """Обнаруживает организации и парсит уставы."""
    all_subforums = await scraper.find_all_subforums(gov_orgs_url)
    if not all_subforums:
        return

    for sf_name, sf_url in all_subforums.items():
        matched_org = None
        for org in ORGANIZATIONS:
            if _match_org(sf_name, org):
                matched_org = org
                break
        if not matched_org:
            continue

        target_url = sf_url
        if matched_org.short == "WN":
            emp_url = await scraper.find_subforum_url(sf_url, "Сотрудникам")
            if emp_url:
                target_url = emp_url

        await scraper.scrape_category(
            target_url, doc_type=DocType.CHARTER,
            category=matched_org.short, title_filter="устав",
        )

    # USSS может быть вложен в Government → Исполнительная власть
    gov_url = None
    for sf_name, sf_url in all_subforums.items():
        if _match_org(sf_name, ORGS_BY_SHORT["GOV"]):
            gov_url = sf_url
            break

    if gov_url:
        usss_found = any(_match_org(sf, ORGS_BY_SHORT["USSS"]) for sf in all_subforums)
        if not usss_found:
            gov_subs = await scraper.find_all_subforums(gov_url)
            for sub_name, sub_url in gov_subs.items():
                if _match_org(sub_name, ORGS_BY_SHORT["USSS"]):
                    await scraper.scrape_category(
                        sub_url, doc_type=DocType.CHARTER,
                        category="USSS", title_filter="устав",
                    )
                    usss_found = True
                    break
            if not usss_found:
                for section_name in GOV_INNER_SECTIONS:
                    section_url = None
                    for sn, su in gov_subs.items():
                        if section_name.lower() in sn.lower():
                            section_url = su
                            break
                    if section_url:
                        inner_subs = await scraper.find_all_subforums(section_url)
                        for inn_name, inn_url in inner_subs.items():
                            if _match_org(inn_name, ORGS_BY_SHORT["USSS"]):
                                await scraper.scrape_category(
                                    inn_url, doc_type=DocType.CHARTER,
                                    category="USSS", title_filter="устав",
                                )
                                usss_found = True
                                break
                        if usss_found:
                            break


async def _scrape_laws(
    scraper: ForumScraper, gov_orgs_url: str, server_name: str,
) -> None:
    """Находит и парсит законодательную базу."""
    gov_url = await scraper.find_subforum_url(gov_orgs_url, "Government")
    if not gov_url:
        gov_url = await scraper.find_subforum_url(gov_orgs_url, "Правительство")
    if not gov_url:
        return

    laws_url: str | None = None
    for section_name in LAWS_SECTION_NAMES:
        laws_url = await scraper.find_subforum_url(gov_url, section_name)
        if laws_url:
            break
    if not laws_url:
        return

    found_any = False
    for sub_name in LAW_SUBFORUM_NAMES:
        sub_url = await scraper.find_subforum_url(laws_url, sub_name)
        if sub_url:
            await scraper.scrape_category(sub_url, doc_type=DocType.LAW)
            found_any = True

    if not found_any:
        await scraper.scrape_category(laws_url, doc_type=DocType.LAW)


async def _full_server_parse(server: ServerConfig) -> None:
    """Полный цикл парсинга одного сервера."""
    async with ForumScraper(server=server.name, headless=True) as scraper:
        # 1. Обнаружение гос. организаций
        gov_orgs_url = await _discover_gov_orgs_url(scraper, server)

        if gov_orgs_url:
            # 2. Уставы
            await _scrape_charters(scraper, gov_orgs_url, server.name)
            # 3. Законы
            await _scrape_laws(scraper, gov_orgs_url, server.name)

        # 4. Глобальные правила (server_name=NULL → видны всем)
        for rule in GLOBAL_RULES:
            await scraper.scrape_category(
                rule.url, doc_type=DocType.GLOBAL_RULE, category=rule.category,
            )

        # 5. Дополнительные серверные правила
        add_rules_url = await scraper.find_subforum_url(ADDITIONAL_RULES_URL, server.name)
        if add_rules_url:
            await scraper.scrape_category(
                add_rules_url, doc_type=DocType.SERVER_RULE, keep_images=True,
            )


# ── Discord UI ─────────────────────────────────────────────


class ParseStartModal(disnake.ui.Modal):
    def __init__(self):
        components = [
            disnake.ui.TextInput(
                label="Сервер (New York, Miami, ...)",
                placeholder="Пример: New York",
                custom_id="server_name",
                style=disnake.TextInputStyle.short,
                max_length=50,
            )
        ]
        super().__init__(title="Принудительный парсинг", custom_id="modal_parse_start", components=components)

    async def callback(self, inter: disnake.ModalInteraction):
        await inter.response.defer(ephemeral=True)
        srv_name = inter.text_values["server_name"].strip()

        server = SERVERS_BY_NAME.get(srv_name)
        if not server:
            await inter.followup.send(
                f"❌ Сервер '{srv_name}' не найден. (Проверьте, возможно нужна заглавная буква).",
                ephemeral=True,
            )
            return

        await inter.followup.send(
            f"✅ Запущен форсированный парсинг сервера **{server.name}**. "
            "Процесс пошел в фоне (см. консоль).",
            ephemeral=True,
        )

        async def background_parse():
            try:
                await _full_server_parse(server)
                logger.info("✅ Форс-парсинг %s завершён.", server.name)
            except Exception as e:
                logger.error("Ошибка форс-парсинга %s: %s", server.name, e, exc_info=True)

        asyncio.create_task(background_parse())


class ParseView(disnake.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @disnake.ui.button(label="▶️ Запуск (1 сервер)", style=disnake.ButtonStyle.danger, custom_id="parse:force_start")
    async def btn_force_start(self, button: disnake.ui.Button, inter: disnake.MessageInteraction):
        await inter.response.send_modal(ParseStartModal())

    @disnake.ui.button(label="ℹ️ Статус цикла", style=disnake.ButtonStyle.secondary, custom_id="parse:status")
    async def btn_status(self, button: disnake.ui.Button, inter: disnake.MessageInteraction):
        _SERVERS_PER_DAY = len(SERVERS)  # все 18 серверов каждую ночь
        day_of_year = datetime.now(timezone.utc).timetuple().tm_yday
        start_idx = (day_of_year * _SERVERS_PER_DAY) % len(SERVERS)
        targets = [SERVERS[(start_idx + i) % len(SERVERS)] for i in range(_SERVERS_PER_DAY)]
        names = ", ".join(s.name for s in targets)

        embed = disnake.Embed(
            title="ℹ️ Статус планировщика RAG",
            description=(
                f"Цикл (день года): **{day_of_year}**\n"
                f"Серверов за раз: **{_SERVERS_PER_DAY}**\n"
                f"Полный цикл: **{len(SERVERS) // _SERVERS_PER_DAY + 1} дн.**\n\n"
                f"Сегодня (00:00 МСК):\n**{names}**"
            ),
            color=0x2b2d31,
        )
        await inter.response.send_message(embed=embed, ephemeral=True)


class ParseCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.daily_parser.start()

    def cog_unload(self):
        self.daily_parser.cancel()

    @tasks.loop(time=time(hour=21, minute=0, tzinfo=timezone.utc))  # 21:00 UTC = 00:00 МСК
    async def daily_parser(self):
        _SERVERS_PER_DAY = len(SERVERS)  # все 18 серверов каждую ночь
        logger.info("⏰ Сработал таймер ежедневного парсинга (00:00 МСК).")
        day_of_year = datetime.now(timezone.utc).timetuple().tm_yday
        start_idx = (day_of_year * _SERVERS_PER_DAY) % len(SERVERS)
        targets = [SERVERS[(start_idx + i) % len(SERVERS)] for i in range(_SERVERS_PER_DAY)]

        logger.info(
            "Сегодня парсим %d серверов: %s",
            len(targets), ", ".join(s.name for s in targets),
        )

        for target_server in targets:
            try:
                await _full_server_parse(target_server)
                logger.info("✅ Парсинг %s завершён.", target_server.name)
            except Exception as e:
                logger.error("❌ Ошибка парсинга %s: %s", target_server.name, e, exc_info=True)
            # Пауза между серверами
            await asyncio.sleep(10)

        logger.info("✅ Дневной цикл парсинга завершён (%d серверов).", len(targets))

        # Парсинг кастомных URL
        try:
            await _parse_custom_urls()
        except Exception as e:
            logger.error("❌ Ошибка парсинга кастомных URL: %s", e, exc_info=True)

    @daily_parser.before_loop
    async def before_daily_parser(self):
        await self.bot.wait_until_ready()

    # ── Slash-команды для управления кастомными URL ────────

    @commands.slash_command(
        name="parse_add",
        description="[Admin] Добавить URL форума для парсинга в базу знаний.",
    )
    @commands.default_member_permissions(administrator=True)
    async def cmd_parse_add(
        self,
        inter: disnake.ApplicationCommandInteraction,
        url: str = commands.Param(description="URL темы на forum.majestic-rp.ru"),
        server: str = commands.Param(
            description="Сервер (all = все)",
            default="all",
        ),
        doc_type: str = commands.Param(
            description="Тип документа",
            choices=["law", "charter", "server_rule", "global_rule"],
            default="law",
        ),
        category: str = commands.Param(
            description="Категория (GOV, LSPD, EMS и т.д.)",
            default=None,
        ),
        title: str = commands.Param(
            description="Название документа",
            default=None,
        ),
    ) -> None:
        """Добавляет кастомный URL для парсинга."""
        await inter.response.defer(ephemeral=True)

        if "forum.majestic-rp.ru" not in url:
            await inter.followup.send("❌ URL должен быть с forum.majestic-rp.ru", ephemeral=True)
            return

        from database import get_session_factory
        from models import CustomParseUrl
        from sqlalchemy import select

        server_name = None if server.lower() == "all" else server

        factory = get_session_factory()
        async with factory() as session:
            # Проверяем дубликат
            existing = await session.execute(
                select(CustomParseUrl).where(CustomParseUrl.url == url)
            )
            if existing.scalar_one_or_none():
                await inter.followup.send("⚠️ Этот URL уже добавлен.", ephemeral=True)
                return

            entry = CustomParseUrl(
                url=url,
                server_name=server_name,
                doc_type=doc_type,
                category=category,
                title_override=title,
                added_by=inter.author.id,
            )
            session.add(entry)
            await session.commit()
            entry_id = entry.id

        srv_display = server_name or "Все серверы"
        await inter.followup.send(
            f"✅ **URL добавлен (ID: {entry_id})**\n"
            f"📎 `{url[:80]}...`\n"
            f"🌐 Сервер: **{srv_display}**\n"
            f"📄 Тип: **{doc_type}**\n"
            f"📁 Категория: **{category or '—'}**\n"
            f"📝 Название: **{title or 'auto'}**\n\n"
            f"_Для немедленного парсинга: `/parse_run`_",
            ephemeral=True,
        )

    @commands.slash_command(
        name="parse_list",
        description="[Admin] Показать все кастомные URL для парсинга.",
    )
    @commands.default_member_permissions(administrator=True)
    async def cmd_parse_list(
        self, inter: disnake.ApplicationCommandInteraction,
    ) -> None:
        """Список всех кастомных URL."""
        await inter.response.defer(ephemeral=True)

        from database import get_session_factory
        from models import CustomParseUrl
        from sqlalchemy import select

        factory = get_session_factory()
        async with factory() as session:
            result = await session.execute(
                select(CustomParseUrl).order_by(CustomParseUrl.id)
            )
            urls = list(result.scalars().all())

        if not urls:
            await inter.followup.send("📭 Нет кастомных URL.", ephemeral=True)
            return

        lines = []
        for u in urls:
            status = "🟢" if u.is_active else "🔴"
            srv = u.server_name or "ALL"
            parsed = u.last_parsed_at.strftime("%d.%m") if u.last_parsed_at else "—"
            short_url = u.url.split("/threads/")[-1][:40] if "/threads/" in u.url else u.url[:40]
            name = u.title_override or short_url
            lines.append(
                f"`{u.id:>2}` {status} **{name[:40]}**\n"
                f"     {srv} · {u.doc_type} · парс: {parsed}"
            )

        embed = disnake.Embed(
            title="📋 Кастомные URL для парсинга",
            description="\n\n".join(lines),
            color=0x2b2d31,
        )
        embed.set_footer(text=f"Всего: {len(urls)} | /parse_remove id:N для удаления")
        await inter.followup.send(embed=embed, ephemeral=True)

    @commands.slash_command(
        name="parse_remove",
        description="[Admin] Удалить кастомный URL по ID.",
    )
    @commands.default_member_permissions(administrator=True)
    async def cmd_parse_remove(
        self,
        inter: disnake.ApplicationCommandInteraction,
        id: int = commands.Param(description="ID записи (из /parse_list)"),
    ) -> None:
        """Удаляет кастомный URL."""
        await inter.response.defer(ephemeral=True)

        from database import get_session_factory
        from models import CustomParseUrl
        from sqlalchemy import select

        factory = get_session_factory()
        async with factory() as session:
            result = await session.execute(
                select(CustomParseUrl).where(CustomParseUrl.id == id)
            )
            entry = result.scalar_one_or_none()
            if not entry:
                await inter.followup.send(f"❌ URL с ID={id} не найден.", ephemeral=True)
                return

            url_display = entry.url[:60]
            await session.delete(entry)
            await session.commit()

        await inter.followup.send(
            f"🗑 Удалён: `{url_display}...`",
            ephemeral=True,
        )

    @commands.slash_command(
        name="parse_run",
        description="[Admin] Запустить парсинг всех кастомных URL прямо сейчас.",
    )
    @commands.default_member_permissions(administrator=True)
    async def cmd_parse_run(
        self, inter: disnake.ApplicationCommandInteraction,
    ) -> None:
        """Принудительный парсинг всех кастомных URL."""
        await inter.response.defer(ephemeral=True)

        async def bg():
            try:
                count = await _parse_custom_urls()
                logger.info("✅ Ручной парсинг: %d URL обработано.", count)
            except Exception as e:
                logger.error("Ошибка ручного парсинга: %s", e, exc_info=True)

        asyncio.create_task(bg())
        await inter.followup.send(
            "✅ Парсинг кастомных URL запущен в фоне. Результат в логах.",
            ephemeral=True,
        )


# ── Парсинг кастомных URL ────────────────────────────────────


async def _parse_custom_urls() -> int:
    """Парсит все активные кастомные URL из БД и индексирует новые."""
    from database import get_session_factory
    from models import CustomParseUrl, Document
    from sqlalchemy import select
    from parse_custom import parse_single_url

    factory = get_session_factory()
    async with factory() as session:
        result = await session.execute(
            select(CustomParseUrl).where(CustomParseUrl.is_active == True)  # noqa: E712
        )
        custom_urls = list(result.scalars().all())

    if not custom_urls:
        logger.info("Нет кастомных URL для парсинга.")
        return 0

    logger.info("Парсинг %d кастомных URL...", len(custom_urls))

    parsed_count = 0
    new_doc_ids: list[int] = []

    async with ForumScraper(server="custom", headless=True) as scraper:
        for entry in custom_urls:
            try:
                ok = await parse_single_url(
                    scraper=scraper,
                    url=entry.url,
                    doc_type_str=entry.doc_type,
                    category=entry.category,
                    server_name=entry.server_name,
                    title_override=entry.title_override,
                )
                if ok:
                    parsed_count += 1

                # Обновляем last_parsed_at
                async with factory() as session:
                    from sqlalchemy import update
                    await session.execute(
                        update(CustomParseUrl)
                        .where(CustomParseUrl.id == entry.id)
                        .values(last_parsed_at=datetime.now(timezone.utc))
                    )
                    await session.commit()

            except Exception as e:
                logger.error("Ошибка парсинга %s: %s", entry.url, e)

            await asyncio.sleep(1.5)

    # Автоиндексация новых документов
    if parsed_count > 0:
        logger.info("Запуск автоиндексации %d обновлённых документов...", parsed_count)
        try:
            await _auto_index_new_chunks()
        except Exception as e:
            logger.error("Ошибка автоиндексации: %s", e, exc_info=True)

    logger.info("✅ Кастомные URL: %d обработано, %d обновлено.", len(custom_urls), parsed_count)
    return parsed_count


async def _auto_index_new_chunks() -> None:
    """Генерирует embeddings для чанков без embedding."""
    from database import get_session_factory
    from models import DocumentChunk
    from ai.embedding_service import embed_texts
    from sqlalchemy import select, update
    import json

    factory = get_session_factory()
    async with factory() as session:
        # Находим чанки без embedding
        result = await session.execute(
            select(DocumentChunk)
            .where(DocumentChunk.embedding.is_(None))
            .limit(500)
        )
        chunks = list(result.scalars().all())

    if not chunks:
        return

    logger.info("Индексация %d новых чанков...", len(chunks))

    # Батчами по 50
    for i in range(0, len(chunks), 50):
        batch = chunks[i:i + 50]
        texts = [c.content for c in batch]

        try:
            embeddings = await embed_texts(texts)
        except Exception as e:
            logger.error("Ошибка embedding batch: %s", e)
            continue

        async with factory() as session:
            for chunk, emb in zip(batch, embeddings):
                await session.execute(
                    update(DocumentChunk)
                    .where(DocumentChunk.id == chunk.id)
                    .values(embedding=json.dumps(emb))
                )
            await session.commit()

    logger.info("✅ Проиндексировано %d чанков.", len(chunks))


def setup(bot: commands.Bot):
    bot.add_cog(ParseCog(bot))
    logger.info("ParseCog загружен.")
