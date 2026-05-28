"""
Асинхронный парсер форума Majestic RP (XenForo).

Использует Playwright (Chromium, headless) для рендеринга страниц.
Извлекает чистый текст ПЕРВОГО поста каждой темы, фильтруя:
  — картинки (<img>, .bbImage)
  — ссылки на Google Docs / Drive

Интеграция с БД:
  - ParsedUrl  — реестр URL и content_hash для инкрементального обновления.
  - Document   — хранилище текстов документов (законы, уставы, правила).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urljoin

from playwright.async_api import (
    Browser,
    BrowserContext,
    ElementHandle,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_session_factory
from models import DocType, Document, ParsedUrl

logger = logging.getLogger("karatel.scraper")

# ── Константы ────────────────────────────────────────────────

# Паттерн Google Docs/Drive для фильтрации
_GOOGLE_LINK_RE: re.Pattern[str] = re.compile(
    r"https?://(?:docs|drive)\.google\.com\S*", re.IGNORECASE,
)

# Селекторы контента первого поста (XenForo, в порядке приоритета)
_FIRST_POST_SELECTORS: tuple[str, ...] = (
    "article.message:first-of-type .bbWrapper",
    ".message:first-of-type .message-content .bbWrapper",
    ".message:first-of-type .message-content",
    ".block-body .message:first-child .bbWrapper",
    ".bbWrapper",
)

# Селекторы для листинга тем в категории
_TOPIC_LINK_SELECTORS: tuple[str, ...] = (
    ".structItem-title a[href*='/threads/']",
    ".discussionListItem a[href*='/threads/']",
    "a.PreviewTooltip[href*='/threads/']",
)

# Пагинация
_NEXT_PAGE_SELECTOR: str = "a.pageNav-jump--next"

# Элементы для удаления из DOM перед извлечением текста
_JUNK_SELECTORS: tuple[str, ...] = (
    "img",
    ".bbImage",
    ".bbImageWrapper",
    ".bbMediaJustifier",
    ".js-unfurl",              # Превью ссылок XenForo
    "script",
    "style",
)

# Таймауты
_NAV_TIMEOUT_MS: int = 60_000
_NETWORKIDLE_TIMEOUT_MS: int = 20_000
_INTER_PAGE_DELAY_SEC: float = 1.5
_VDDOS_WAIT_SEC: float = 10.0   # Ожидание DDoS-защиты VDDOS

# Названия серверов для очистки заголовков
_SERVER_NAMES: tuple[str, ...] = (
    "New York", "Detroit", "Chicago", "San Francisco",
    "Atlanta", "San Diego", "Los Angeles", "Miami",
    "Las Vegas", "Washington", "Dallas", "Boston",
    "Houston", "Seattle", "Phoenix", "Denver",
    "Portland", "Orlando",
)


def _extract_server_from_title(title: str) -> str | None:
    """
    Извлекает название сервера из заголовка темы.
    Напр. 'Устав LSPD | New York' → 'New York'
    Напр. 'Устав LSPD' → None
    """
    for srv in _SERVER_NAMES:
        for sep in (" | ", " |", "|"):
            if f"{sep}{srv}" in title:
                return srv
    return None


def _clean_title(title: str) -> str:
    """
    Очищает заголовок документа:
    - Убирает суффикс '| ServerName' (напр. '| New York')
    - Убирает '!' в конце
    - Убирает лишние пробелы
    """
    for srv in _SERVER_NAMES:
        for sep in (" | ", " |", "|"):
            suffix = f"{sep}{srv}"
            if title.endswith(suffix):
                title = title[:-len(suffix)]
                break
    title = title.rstrip("!")
    # Автокапитализация: «устав» → «Устав»
    title = re.sub(r'\bустав\b', 'Устав', title)
    return title.strip()


# ── DTO ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TopicLink:
    """Ссылка на тему из листинга категории."""
    url: str
    title: str


@dataclass(frozen=True, slots=True)
class ScrapedTopic:
    """Результат парсинга одной темы."""
    url: str
    title: str
    content: str
    content_hash: str


@dataclass(slots=True)
class ScrapeStats:
    """Статистика прогона парсера."""
    total: int = 0
    saved: int = 0
    unchanged: int = 0
    errors: int = 0

    def summary(self) -> str:
        return (
            f"Итого: {self.total} тем | "
            f"Сохранено: {self.saved} | "
            f"Без изменений: {self.unchanged} | "
            f"Ошибок: {self.errors}"
        )


# ── ForumScraper ─────────────────────────────────────────────


class ForumScraper:
    """
    Инкрементальный скрейпер XenForo-форума.

    Извлекает текст первого поста каждой темы в указанной категории,
    сравнивает SHA-256 хэш с БД и обновляет только при изменениях.

    Использование::

        async with ForumScraper(server="srv1", doc_type=DocType.LAW) as scraper:
            stats = await scraper.scrape_category(
                "https://forum.majestic-rp.ru/forums/laws.42/"
            )
            print(stats.summary())
    """

    def __init__(
        self,
        *,
        server: str,
        headless: bool = True,
        max_pages: int = 50,
    ) -> None:
        self._server = server
        self._headless = headless
        self._max_pages = max_pages

        # Ресурсы Playwright (инициализируются в start)
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._ctx: BrowserContext | None = None

    # ── Lifecycle ────────────────────────────────────────────

    async def start(self) -> None:
        """Запускает Playwright и Chromium."""
        logger.info("Запуск Playwright (headless=%s)…", self._headless)
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=self._headless)
        self._ctx = await self._browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
            locale="ru-RU",
        )
        self._ctx.set_default_navigation_timeout(_NAV_TIMEOUT_MS)
        self._ctx.set_default_timeout(_NAV_TIMEOUT_MS)
        logger.info("Браузер запущен.")

        # Проходим VDDOS-защиту (первый заход на сайт)
        await self._bypass_vddos()

    async def stop(self) -> None:
        """Корректно освобождает ресурсы Playwright."""
        if self._ctx:
            await self._ctx.close()
            self._ctx = None
        if self._browser:
            await self._browser.close()
            self._browser = None
        if self._pw:
            await self._pw.stop()
            self._pw = None
        logger.info("Playwright остановлен.")

    async def _bypass_vddos(self) -> None:
        """
        Проходит DDoS-защиту (VDDOS) при первом визите.
        Открывает главную страницу форума и ждёт установки кук.
        """
        if self._ctx is None:
            return
            
        logger.info("Прохождение VDDOS-защиты (ожидание %s сек)…", _VDDOS_WAIT_SEC)
        page = await self._ctx.new_page()
        try:
            # Идем на главную, чтобы словить JS challenge
            await page.goto("https://forum.majestic-rp.ru/", wait_until="domcontentloaded")
            
            # Ждем прохождения защиты VDDOS (на сайте стоит таймаут 5 сек в JS + редирект)
            await asyncio.sleep(_VDDOS_WAIT_SEC)
            
            # На всякий случай дожидаемся networkidle уже на главной странцие
            try:
                await page.wait_for_load_state("networkidle", timeout=10_000)
            except Exception:
                pass
                
            logger.info("VDDOS-защита пройдена.")
        except Exception as exc:
            logger.warning("Ошибка при прохождении VDDOS (возможно защита отключена): %s", exc)
        finally:
            await page.close()

    async def __aenter__(self) -> ForumScraper:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()

    # ── Public API ───────────────────────────────────────────

    async def scrape_category(
        self, 
        category_url: str, 
        doc_type: DocType, 
        category: str | None = None,
        keep_images: bool = False,
        title_filter: str | None = None,
    ) -> ScrapeStats:
        """
        Полный цикл парсинга категории форума.

        1. Собирает ссылки на все темы (с пагинацией).
        2. Парсит первый пост каждой темы.
        3. Сохраняет / обновляет данные в БД.

        Args:
            category_url: URL страницы категории
            doc_type: Тип документа
            category: Опциональная подпапка (напр. "LSPD")
            keep_images: Если True, заменяем картинки на текстовые ссылки в контенте.
            title_filter: Если задан (строка или список строк), парсим ТОЛЬКО темы,
                          чей заголовок содержит хотя бы одну из подстрок (case-insensitive).

        Returns:
            Статистика прогона.
        """
        stats = ScrapeStats()
        logger.info("=== Начало парсинга категории: %s ===", category_url)

        # 1. Сбор ссылок
        topic_links = await self._collect_all_topic_links(category_url)

        # 1.5 Фильтрация по заголовку
        if title_filter:
            if isinstance(title_filter, str):
                needles = [title_filter.lower()]
            else:
                needles = [n.lower() for n in title_filter]
            before = len(topic_links)
            topic_links = [
                lnk for lnk in topic_links
                if any(n in lnk.title.lower() for n in needles)
            ]
            # Чёрный список: исключаем ложные срабатывания
            _BLACKLIST = ["прошу разобраться", "приложения к уставу", "нарушает устав"]
            topic_links = [
                lnk for lnk in topic_links
                if not any(bl in lnk.title.lower() for bl in _BLACKLIST)
            ]
            logger.info(
                "Фильтр %s: %d → %d тем.", needles, before, len(topic_links),
            )

        stats.total = len(topic_links)
        logger.info("Найдено тем: %d", stats.total)

        if not topic_links:
            logger.warning("Ни одной темы не найдено — проверьте URL и селекторы.")
            return stats

        # 2. Обход тем
        factory = get_session_factory()

        for idx, link in enumerate(topic_links, start=1):
            tag = f"[{idx}/{stats.total}]"
            logger.info("%s Парсинг: %s", tag, link.title)

            # 2a. Парсинг темы
            try:
                scraped = await self._scrape_topic(link, doc_type, keep_images=keep_images)
            except (PlaywrightTimeoutError, Exception) as exc:
                stats.errors += 1
                logger.error("%s Ошибка при парсинге '%s': %s", tag, link.title, exc)
                continue

            if not scraped.content:
                stats.errors += 1
                logger.warning("%s Пустой контент, пропускаю: %s", tag, link.url)
                continue

            # 2b. Сохранение в БД (одна транзакция на тему)
            async with factory() as session:
                try:
                    changed = await self._persist(session, scraped, doc_type, category)
                    await session.commit()

                    if changed:
                        stats.saved += 1
                        logger.info("%s Сохранено: %s", tag, link.title)
                    else:
                        stats.unchanged += 1
                        logger.info("%s Без изменений: %s", tag, link.title)
                except Exception as exc:
                    await session.rollback()
                    stats.errors += 1
                    logger.error(
                        "%s Ошибка БД при сохранении '%s': %s",
                        tag, link.title, exc,
                    )

            # Вежливая задержка между темами
            await asyncio.sleep(_INTER_PAGE_DELAY_SEC)

        logger.info("=== %s ===", stats.summary())
        return stats

    # ── Сбор ссылок на темы ──────────────────────────────────

    async def find_subforum_url(self, parent_url: str, subforum_name_substring: str) -> str | None:
        """
        Ищет подфорум по тексту и возвращает его абсолютный URL.
        Особо полезно для поиска разделов с динамическим ID ('Законодательная база.84').
        """
        page = await self._open_page()
        try:
            await page.goto(parent_url, wait_until="domcontentloaded")
            await self._wait_idle(page)
            
            # Ищем все ссылки на узлы форума (.node-title a или .subNodeLink)
            elements = await page.query_selector_all("h3.node-title a, h2.node-title a, h4.node-title a, a.subNodeLink")
            for el in elements:
                title = (await el.inner_text()).strip()
                if subforum_name_substring.lower() in title.lower():
                    href = await el.get_attribute("href")
                    if href:
                        return self._abs_url(page.url, href)
            return None
        except Exception as exc:
            logger.error("Ошибка поиска подфорума '%s' на '%s': %s", subforum_name_substring, parent_url, exc)
            return None
        finally:
            await page.close()

    async def find_subforum_in_server_block(
        self,
        server_category_url: str,
        subforum_name_substring: str,
    ) -> str | None:
        """
        Ищет подфорум ТОЛЬКО внутри блока конкретного сервера.
        
        XenForo: URL /categories/majestic-rp-detroit.125/ редиректит на
        /#majestic-rp-detroit.125 (главная + якорь). На главной каждый сервер
        в своём .block--category[data-node-id]. Ищем ссылку внутри нужного блока.
        """
        # Извлекаем node-id из URL: /categories/majestic-rp-detroit.125/ → 125
        import re
        m = re.search(r'\.(\d+)/?$', server_category_url)
        if not m:
            logger.warning("Не удалось извлечь node-id из %s", server_category_url)
            return await self.find_subforum_url(server_category_url, subforum_name_substring)
        node_id = m.group(1)

        page = await self._open_page()
        try:
            await page.goto(server_category_url, wait_until="domcontentloaded")
            await self._wait_idle(page)

            # Ищем блок сервера по data-node-id
            container = await page.query_selector(f'.block--category[data-node-id="{node_id}"]')
            if not container:
                logger.warning(
                    "Блок сервера [data-node-id=%s] не найден, ищем глобально", node_id,
                )
                # Fallback: обычный поиск 
                elements = await page.query_selector_all("h3.node-title a, h2.node-title a, h4.node-title a")
                for el in elements:
                    title = (await el.inner_text()).strip()
                    if subforum_name_substring.lower() in title.lower():
                        href = await el.get_attribute("href")
                        if href:
                            return self._abs_url(page.url, href)
                return None

            # Ищем ТОЛЬКО внутри блока сервера
            elements = await container.query_selector_all("h3.node-title a, h2.node-title a, h4.node-title a, a.subNodeLink")
            for el in elements:
                title = (await el.inner_text()).strip()
                if subforum_name_substring.lower() in title.lower():
                    href = await el.get_attribute("href")
                    if href:
                        url = self._abs_url(page.url, href)
                        logger.info(
                            "Найден '%s' в блоке node=%s: %s",
                            subforum_name_substring, node_id, url,
                        )
                        return url

            logger.warning(
                "'%s' не найден в блоке node=%s", subforum_name_substring, node_id,
            )
            return None
        except Exception as exc:
            logger.error("Ошибка поиска '%s' в блоке сервера: %s", subforum_name_substring, exc)
            return None
        finally:
            await page.close()

    async def find_all_subforums(self, parent_url: str) -> list[tuple[str, str]]:
        """
        Обнаруживает ВСЕ дочерние подфорумы на странице.
        Возвращает список кортежей [(title, absolute_url), ...].
        Дубликаты по имени сохраняются (разные серверы — один org name).
        """
        page = await self._open_page()
        result: list[tuple[str, str]] = []
        try:
            await page.goto(parent_url, wait_until="domcontentloaded")
            await self._wait_idle(page)

            elements = await page.query_selector_all(
                "h3.node-title a, h2.node-title a, h4.node-title a, a.subNodeLink"
            )
            for el in elements:
                title = (await el.inner_text()).strip()
                href = await el.get_attribute("href")
                if title and href:
                    result.append((title, self._abs_url(page.url, href)))

            logger.info(
                "Подфорумы '%s': найдено %d",
                parent_url, len(result),
            )
        except Exception as exc:
            logger.error("Ошибка обнаружения подфорумов '%s': %s", parent_url, exc)
        finally:
            await page.close()

        return result

    async def _collect_all_topic_links(self, category_url: str) -> list[TopicLink]:
        """
        Обходит все страницы пагинации категории,
        собирает уникальные ссылки на темы.
        """
        page = await self._open_page()
        seen: dict[str, TopicLink] = {}

        try:
            current_url: str | None = category_url
            page_num = 0

            while current_url and page_num < self._max_pages:
                page_num += 1
                logger.debug("Загрузка страницы %d: %s", page_num, current_url)

                await page.goto(current_url, wait_until="domcontentloaded")
                await self._wait_idle(page)

                links = await self._extract_links_from_listing(page)
                for lnk in links:
                    if lnk.url not in seen:
                        seen[lnk.url] = lnk

                logger.debug(
                    "Страница %d: %d ссылок (всего: %d).",
                    page_num, len(links), len(seen),
                )

                current_url = await self._next_page_url(page)
        except PlaywrightTimeoutError:
            logger.warning("Таймаут при загрузке листинга (стр. %d).", page_num)
        finally:
            await page.close()

        return list(seen.values())

    async def _extract_links_from_listing(self, page: Page) -> list[TopicLink]:
        """Извлекает ссылки на темы из текущей страницы листинга."""
        for selector in _TOPIC_LINK_SELECTORS:
            elements = await page.query_selector_all(selector)
            if not elements:
                continue

            links: list[TopicLink] = []
            for el in elements:
                href = await el.get_attribute("href")
                title = (await el.inner_text()).strip()
                if href and title:
                    links.append(TopicLink(
                        url=self._abs_url(page.url, href),
                        title=title,
                    ))
            if links:
                return links

        return []

    async def _next_page_url(self, page: Page) -> str | None:
        """URL следующей страницы пагинации или None."""
        btn = await page.query_selector(_NEXT_PAGE_SELECTOR)
        if btn is None:
            return None
        href = await btn.get_attribute("href")
        return self._abs_url(page.url, href) if href else None

    # ── Парсинг одной темы ───────────────────────────────────

    async def _scrape_topic(self, link: TopicLink, doc_type: DocType, keep_images: bool = False) -> ScrapedTopic:
        """
        Открывает тему, очищает DOM от мусора,
        извлекает текст ПЕРВОГО поста.
        """
        page = await self._open_page()

        try:
            await page.goto(link.url, wait_until="domcontentloaded")
            await self._wait_idle(page)

            title = await self._extract_title(page) or link.title

            # ── Очистка DOM перед извлечением текста ──────────
            await self._strip_junk_from_dom(page, keep_images=keep_images)

            # ── Извлечение текста ───────────────
            if doc_type == DocType.LAW:
                raw_text = await self._extract_all_posts_text(page)
            else:
                raw_text = await self._extract_first_post_text(page)

            # ── Пост-обработка: удаление Google-ссылок из текста
            clean_text = self._remove_google_links(raw_text)
            clean_text = self._normalize_whitespace(clean_text)

            content_hash = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()

            return ScrapedTopic(
                url=link.url,
                title=title,
                content=clean_text,
                content_hash=content_hash,
            )
        finally:
            await page.close()

    async def _extract_title(self, page: Page) -> str | None:
        """Извлекает заголовок темы из <h1>."""
        for sel in ("h1.p-title-value", "h1"):
            el = await page.query_selector(sel)
            if el:
                text = (await el.inner_text()).strip()
                if text:
                    return text
        return None

    async def _strip_junk_from_dom(self, page: Page, keep_images: bool = False) -> None:
        """
        Удаляет из DOM нежелательные элементы ДО извлечения текста.
        Это гарантирует, что innerText не будет содержать alt-текст
        картинок и прочий мусор.
        """
        if keep_images:
            await page.evaluate(
                """() => {
                    document.querySelectorAll('img').forEach(img => {
                        const src = img.src || img.getAttribute('data-url') || '';
                        if (src && !src.includes('clear.png') && !src.includes('data:image')) {
                            const txt = document.createTextNode(`\\n[Изображение: ${src}]\\n`);
                            img.parentNode.insertBefore(txt, img);
                        }
                    });
                }"""
            )
            
        selectors_csv = ", ".join(_JUNK_SELECTORS)
        await page.evaluate(
            """(selectorsStr) => {
                document.querySelectorAll(selectorsStr).forEach(el => el.remove());
            }""",
            selectors_csv,
        )
        # Дополнительно: удаляем ссылки на Google Docs/Drive из DOM
        await page.evaluate(
            """() => {
                document.querySelectorAll('a[href]').forEach(a => {
                    const href = a.href || '';
                    if (href.includes('docs.google.com') || href.includes('drive.google.com')) {
                        a.remove();
                    }
                });
            }"""
        )

    async def _extract_first_post_text(self, page: Page) -> str:
        """
        Извлекает innerText из первого поста темы.
        Пробует селекторы по приоритету.
        """
        for selector in _FIRST_POST_SELECTORS:
            el = await page.query_selector(selector)
            if el:
                text = (await el.inner_text()).strip()
                if text:
                    return text

        logger.warning("Не удалось найти контент поста (first_post) для %s", page.url)
        return ""

    async def _extract_all_posts_text(self, page: Page) -> str:
        """
        Извлекает innerText из ВСЕХ постов на текущей странице темы.
        Полезно для законов (DocType.LAW), которые обычно разбиты на несколько сообщений
        (напр. пост 1: картинка/вступление, пост 2+: статьи).
        """
        # Ищем все контейнеры сообщений с контентом
        selectors = [
            "article.message .message-content .bbWrapper",
            "article.message .bbWrapper",
            ".message-content .bbWrapper"
        ]
        
        elements = None
        for sel in selectors:
            els = await page.query_selector_all(sel)
            if els:
                elements = els
                break
                
        if not elements:
            # Fallback - пробуем достать хотя бы первый пост старым способом
            logger.warning("Не удалось найти множественные посты, fallback к первому: %s", page.url)
            return await self._extract_first_post_text(page)
            
        texts = []
        for el in elements:
            t = (await el.inner_text()).strip()
            if t:
                texts.append(t)
                
        if not texts:
            logger.warning("Не удалось извлечь контент ни из одного из постов для %s", page.url)
            return ""
            
        return "\n\n---\n\n".join(texts)

    # ── Сохранение в БД ──────────────────────────────────────

    async def _persist(
        self,
        session: AsyncSession,
        topic: ScrapedTopic,
        doc_type: DocType,
        category: str | None,
    ) -> bool:
        """
        Сохраняет или обновляет тему в БД.

        Returns:
            True  — данные созданы или обновлены.
            False — контент не изменился (только last_parsed обновлён).
        """
        now = datetime.now(timezone.utc)

        # Ищем существующую запись
        stmt = select(ParsedUrl).where(ParsedUrl.url == topic.url)
        result = await session.execute(stmt)
        existing: ParsedUrl | None = result.scalar_one_or_none()

        if existing is not None:
            # URL уже парсился
            if existing.content_hash == topic.content_hash:
                # Контент не изменился — обновляем только метку времени
                existing.last_parsed = now
                return False

            # Контент изменился — обновляем ParsedUrl
            existing.content_hash = topic.content_hash
            existing.title = _clean_title(topic.title)
            existing.last_parsed = now

            # Обновляем связанный Document
            await session.execute(
                update(Document)
                .where(Document.url == topic.url)
                .values(
                    title=_clean_title(topic.title),
                    content=topic.content,
                    last_updated=now,
                )
            )
            return True

        # Новый URL — создаём записи

        # Определяем server_name:
        # - GLOBAL_RULE → NULL (видны всем)
        # - Остальные → self._server (каждый сервер парсится из СВОЕГО раздела)
        effective_server = None if doc_type == DocType.GLOBAL_RULE else self._server

        # Очищаем заголовок от мусора (| ServerName, !)
        clean = _clean_title(topic.title)

        session.add(ParsedUrl(
            source_type="forum",
            server=self._server,
            url=topic.url,
            title=clean,
            content_hash=topic.content_hash,
        ))

        session.add(Document(
            server_name=effective_server,
            doc_type=doc_type,
            category=category,
            title=clean,
            content=topic.content,
            url=topic.url,
        ))

        return True

    # ── Утилиты ──────────────────────────────────────────────

    async def _open_page(self) -> Page:
        """Создаёт новую вкладку в контексте браузера."""
        if self._ctx is None:
            raise RuntimeError(
                "ForumScraper не запущен. "
                "Вызовите start() или используйте 'async with'.",
            )
        return await self._ctx.new_page()

    @staticmethod
    async def _wait_idle(page: Page) -> None:
        """
        Ожидание прогрузки динамического контента.
        Стратегия: networkidle с фоллбэком на фиксированную задержку.
        """
        try:
            await page.wait_for_load_state(
                "networkidle", timeout=_NETWORKIDLE_TIMEOUT_MS,
            )
        except PlaywrightTimeoutError:
            logger.debug("networkidle таймаут для %s, жду 3 сек.", page.url)
            await asyncio.sleep(3.0)

    @staticmethod
    def _abs_url(base: str, href: str) -> str:
        """Приводит относительный URL к абсолютному."""
        return href if href.startswith("http") else urljoin(base, href)

    @staticmethod
    def _remove_google_links(text: str) -> str:
        """Вырезает из текста все URL Google Docs / Drive."""
        return _GOOGLE_LINK_RE.sub("", text)

    @staticmethod
    def _normalize_whitespace(text: str) -> str:
        """Схлопывает множественные пустые строки до одной."""
        # Убираем trailing whitespace на каждой строке
        lines = [line.rstrip() for line in text.splitlines()]
        # Схлопываем 3+ пустые строки подряд до двух
        result: list[str] = []
        blank_count = 0
        for line in lines:
            if not line:
                blank_count += 1
                if blank_count <= 2:
                    result.append(line)
            else:
                blank_count = 0
                result.append(line)
        return "\n".join(result).strip()
