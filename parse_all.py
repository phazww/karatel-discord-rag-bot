"""
parse_all.py — Полный парсинг форума Majestic RP.

АРХИТЕКТУРА ФОРУМА (XenForo 2):
- URL /categories/majestic-rp-detroit.125/ редиректит на главную с якорем
- На главной каждый сервер — .block--category[data-node-id=125]
- Внутри блока — СВОЙ «Организации» с уникальным URL
  (NY: organizatsii.606, Detroit: organizatsii.609, Chicago: organizatsii.612...)
- Внутри Организации → Гос. организации — СВОЙ для каждого сервера
- У каждого сервера свои LSPD, EMS, SANG и т.д. с уникальными URL

СТРАТЕГИЯ:
- Парсим каждый сервер ОТДЕЛЬНО
- Используем find_subforum_in_server_block() для навигации ВНУТРИ блока сервера
- Server_name = self._server (из контекста скрапера)

Запуск:
    python parse_all.py                        # Все 18 серверов
    python parse_all.py "New York" "Detroit"   # Конкретные серверы
"""

from __future__ import annotations

import asyncio
import logging
import sys

# ── Логирование ──────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("parse_all.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("karatel.parse_all")

# ── Импорты проекта ──────────────────────────────────────────
from database import init_db, get_session_factory
from models import DocType, Document
from parser.forum_urls import (
    SERVERS, SERVERS_BY_NAME, ORGANIZATIONS, ORGS_BY_SHORT,
    GLOBAL_RULES, ADDITIONAL_RULES_URL,
    LAWS_SECTION_NAMES, LAW_SUBFORUM_NAMES,
    NAV_ORGANIZATIONS, NAV_GOV_ORGS, GOV_INNER_SECTIONS,
    ServerConfig,
)
from parser.forum_scraper import ForumScraper


def _match_org(subforum_title: str, org) -> bool:
    title_lower = subforum_title.lower()
    return any(term.lower() in title_lower for term in org.search_terms)


async def _discover_gov_orgs_url(
    scraper: ForumScraper,
    server: ServerConfig,
) -> str | None:
    """Обнаруживает URL Гос. организаций ДЛЯ КОНКРЕТНОГО сервера."""
    # ПРЯМОЙ URL Гос. организаций этого сервера (хардкод из forum_urls.py)
    gov_orgs_url = server.gov_orgs_url
    logger.info("[%s] Гос. организации: %s", server.name, gov_orgs_url)
    return gov_orgs_url


async def _scrape_charters(
    scraper: ForumScraper,
    gov_orgs_url: str,
    server_name: str,
) -> None:
    """Парсит уставы организаций конкретного сервера."""
    all_subforums = await scraper.find_all_subforums(gov_orgs_url)
    if not all_subforums:
        logger.warning("[%s] Организации не обнаружены", server_name)
        return

    visited: set[str] = set()
    for sf_name, sf_url in all_subforums:
        if sf_url in visited:
            continue
        matched_org = None
        for org in ORGANIZATIONS:
            if _match_org(sf_name, org):
                matched_org = org
                break
        if not matched_org:
            continue

        visited.add(sf_url)
        logger.info("[%s] Орг. %s: '%s' -> %s", server_name, matched_org.short, sf_name, sf_url)

        target_url = sf_url
        if matched_org.short == "WN":
            emp_url = await scraper.find_subforum_url(sf_url, "Сотрудникам")
            if emp_url:
                target_url = emp_url
        # Фильтр: "устав" + "общая база" (не просто "база" — ловит "База пропусков")
        await scraper.scrape_category(
            target_url, doc_type=DocType.CHARTER,
            category=matched_org.short,
            title_filter=["устав", "общая база"],
        )

    # USSS — вложен в Government
    for sf_name, sf_url in all_subforums:
        if sf_url in visited:
            continue
        if not _match_org(sf_name, ORGS_BY_SHORT["GOV"]):
            continue
        gov_subs = await scraper.find_all_subforums(sf_url)
        for sub_name, sub_url in gov_subs:
            if sub_url in visited:
                continue
            if _match_org(sub_name, ORGS_BY_SHORT["USSS"]):
                visited.add(sub_url)
                logger.info("[%s] USSS: '%s' -> %s", server_name, sub_name, sub_url)
                await scraper.scrape_category(
                    sub_url, doc_type=DocType.CHARTER,
                    category="USSS", title_filter=["устав", "общая база"],
                )
            for section in GOV_INNER_SECTIONS:
                if section.lower() in sub_name.lower() and sub_url not in visited:
                    inner = await scraper.find_all_subforums(sub_url)
                    for inn_name, inn_url in inner:
                        if inn_url not in visited and _match_org(inn_name, ORGS_BY_SHORT["USSS"]):
                            visited.add(inn_url)
                            logger.info("[%s] USSS (в %s): '%s'", server_name, section, inn_name)
                            await scraper.scrape_category(
                                inn_url, doc_type=DocType.CHARTER,
                                category="USSS", title_filter=["устав", "общая база"],
                            )


async def _scrape_laws(
    scraper: ForumScraper,
    gov_orgs_url: str,
    server_name: str,
) -> None:
    """Парсит законы конкретного сервера."""
    gov_url = await scraper.find_subforum_url(gov_orgs_url, "Government")
    if not gov_url:
        gov_url = await scraper.find_subforum_url(gov_orgs_url, "Правительство")
    if not gov_url:
        logger.warning("[%s] Government не найден", server_name)
        return

    logger.info("[%s] Government: %s", server_name, gov_url)

    laws_url: str | None = None
    for name in LAWS_SECTION_NAMES:
        laws_url = await scraper.find_subforum_url(gov_url, name)
        if laws_url:
            logger.info("[%s] Законы '%s': %s", server_name, name, laws_url)
            break

    if not laws_url:
        logger.warning("[%s] Раздел законов не найден", server_name)
        return

    # Всегда парсим сам раздел (напр. темы прямо в «Законодательная база»)
    await scraper.scrape_category(laws_url, doc_type=DocType.LAW)

    # Дополнительно парсим подфорумы внутри (напр. «Нормативно-правовые акты»)
    for sub_name in LAW_SUBFORUM_NAMES:
        sub_url = await scraper.find_subforum_url(laws_url, sub_name)
        if sub_url:
            logger.info("[%s] Подфорум '%s': %s", server_name, sub_name, sub_url)
            await scraper.scrape_category(sub_url, doc_type=DocType.LAW)


async def scrape_server(server: ServerConfig) -> None:
    """Полный парсинг одного сервера."""
    name = server.name
    logger.info("=" * 60)
    logger.info("SERVER: %s (#%d)", name, server.number)
    logger.info("=" * 60)

    try:
        async with ForumScraper(server=name, headless=True) as scraper:
            # 1. Навигация к Гос. организациям ЭТОГО сервера
            gov_orgs_url = await _discover_gov_orgs_url(scraper, server)

            if gov_orgs_url:
                # 2. Уставы
                logger.info("[%s] === УСТАВЫ ===", name)
                await _scrape_charters(scraper, gov_orgs_url, name)

                # 3. Законы
                logger.info("[%s] === ЗАКОНЫ ===", name)
                await _scrape_laws(scraper, gov_orgs_url, name)
            else:
                logger.error("[%s] Навигация не удалась!", name)

            # 4. Доп. серверные правила
            logger.info("[%s] === ДОП. ПРАВИЛА ===", name)
            add_url = await scraper.find_subforum_url(ADDITIONAL_RULES_URL, name)
            if add_url:
                await scraper.scrape_category(
                    add_url, doc_type=DocType.SERVER_RULE, keep_images=True,
                )
            else:
                logger.warning("[%s] Доп. правила не найдены", name)

        logger.info("[%s] DONE\n", name)
    except Exception as exc:
        logger.error("[%s] ERROR: %s", name, exc, exc_info=True)


async def main() -> None:
    logger.info("Init DB...")
    await init_db()

    # Выбор серверов
    if len(sys.argv) > 1:
        names = sys.argv[1:]
        targets = [SERVERS_BY_NAME[n] for n in names if n in SERVERS_BY_NAME]
        unknown = [n for n in names if n not in SERVERS_BY_NAME]
        if unknown:
            logger.warning("Unknown: %s", unknown)
        if not targets:
            logger.error("No valid servers.")
            return
    else:
        targets = list(SERVERS)

    # OOC правила — общие, один раз
    logger.info("=== OOC RULES (shared) ===")
    try:
        async with ForumScraper(server="global", headless=True) as scraper:
            for rule in GLOBAL_RULES:
                await scraper.scrape_category(
                    rule.url, doc_type=DocType.GLOBAL_RULE, category=rule.category,
                )
    except Exception as exc:
        logger.error("OOC error: %s", exc, exc_info=True)

    # Серверы
    total = len(targets)
    logger.info("Parsing %d servers...\n", total)

    for i, srv in enumerate(targets, start=1):
        logger.info("[%d/%d] %s", i, total, srv.name)
        await scrape_server(srv)
        if i < total:
            await asyncio.sleep(5)

    logger.info("ALL DONE!")


if __name__ == "__main__":
    asyncio.run(main())
