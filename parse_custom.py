"""
parse_custom.py — Парсинг кастомных URL из custom_urls.json.

Файл custom_urls.json можно редактировать вручную:
добавляете URL темы с форума, указываете doc_type и category,
запускаете этот скрипт.

Использование:
    python parse_custom.py                # Все URL из custom_urls.json
    python parse_custom.py "New York"     # Только URL для конкретного сервера + all_servers
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("parse_custom.log", encoding="utf-8"),
    ],
)
logger = logging.getLogger("karatel.parse_custom")

from database import init_db, get_session_factory
from models import DocType, Document
from parser.forum_scraper import ForumScraper

CUSTOM_URLS_FILE = Path(__file__).parent / "custom_urls.json"


def _load_custom_urls(filter_server: str | None = None) -> list[dict]:
    """Загружает кастомные URL из JSON-файла."""
    if not CUSTOM_URLS_FILE.exists():
        logger.error("Файл %s не найден!", CUSTOM_URLS_FILE)
        return []

    with open(CUSTOM_URLS_FILE, encoding="utf-8") as f:
        data = json.load(f)

    urls: list[dict] = []

    for server_key, entries in data.items():
        if server_key.startswith("_"):
            continue  # Пропускаем комментарии

        if not isinstance(entries, list):
            continue

        # Определяем server_name для БД
        if server_key == "all_servers":
            db_server = None  # Документ виден всем серверам
        else:
            db_server = server_key

        # Фильтр по серверу
        if filter_server and server_key != "all_servers" and server_key != filter_server:
            continue

        for entry in entries:
            entry["_db_server"] = db_server
            urls.append(entry)

    return urls


async def parse_single_url(
    scraper: ForumScraper,
    url: str,
    doc_type_str: str,
    category: str | None,
    server_name: str | None,
    title_override: str | None = None,
) -> bool:
    """Парсит одну тему форума и сохраняет в БД."""
    from parser.forum_scraper import TopicLink, ScrapedTopic
    from datetime import datetime, timezone
    from sqlalchemy import select, update

    doc_type = DocType(doc_type_str)

    # Создаём фейковый TopicLink для парсинга
    link = TopicLink(url=url, title=title_override or "Custom URL")

    try:
        scraped = await scraper._scrape_topic(link, doc_type)
    except Exception as exc:
        logger.error("Ошибка парсинга '%s': %s", url, exc)
        return False

    if not scraped.content:
        logger.warning("Пустой контент: %s", url)
        return False

    # Если есть title_override, используем его
    title = title_override or scraped.title

    now = datetime.now(timezone.utc)
    content_hash = hashlib.sha256(scraped.content.encode("utf-8")).hexdigest()

    factory = get_session_factory()
    async with factory() as session:
        # Проверяем, есть ли уже в БД
        stmt = select(Document).where(Document.url == url)
        result = await session.execute(stmt)
        existing = result.scalar_one_or_none()

        if existing:
            if existing.content == scraped.content:
                logger.info("Без изменений: %s", title)
                return False

            existing.title = title
            existing.content = scraped.content
            existing.last_updated = now
            await session.commit()
            logger.info("Обновлено: %s", title)
            return True

        # Новый документ
        session.add(Document(
            server_name=server_name,
            doc_type=doc_type,
            category=category,
            title=title,
            content=scraped.content,
            url=url,
        ))
        await session.commit()
        logger.info("Сохранено: %s (server=%s)", title, server_name or "ALL")
        return True


async def main() -> None:
    await init_db()

    filter_server = sys.argv[1] if len(sys.argv) > 1 else None
    urls = _load_custom_urls(filter_server)

    if not urls:
        logger.warning("Нет URL для парсинга.")
        return

    logger.info("Загружено %d кастомных URL.", len(urls))

    async with ForumScraper(server="custom", headless=True) as scraper:
        saved = 0
        for i, entry in enumerate(urls, 1):
            url = entry["url"]
            doc_type = entry.get("doc_type", "law")
            category = entry.get("category")
            server_name = entry.get("_db_server")
            title_override = entry.get("title_override")

            logger.info("[%d/%d] %s", i, len(urls), url)

            ok = await parse_single_url(
                scraper, url, doc_type, category, server_name, title_override,
            )
            if ok:
                saved += 1

            await asyncio.sleep(1.5)

    logger.info("Готово! Сохранено/обновлено: %d из %d.", saved, len(urls))


if __name__ == "__main__":
    asyncio.run(main())
