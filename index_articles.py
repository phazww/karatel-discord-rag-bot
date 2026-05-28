"""
Скрипт для создания Article Index.
Парсит все документы (LAW, GLOBAL_RULE, SERVER_RULE) и извлекает статьи через regex.

Поддерживает два формата:
  A) «Статья 6.1. - (R/S) Описание»    – Dallas и большинство серверов
  B) «6.1 (A, CR) Описание»             – Detroit, Chicago, Las Vegas и др.

Запускать: python index_articles.py
"""

import asyncio
import re
import sys

from sqlalchemy import select, delete, text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

from config import get_settings
from models import Base, Document, Article


# ── Паттерн A: «Статья N.N Описание» (Dallas, Houston, Seattle и др.) ──
_PATTERN_A = re.compile(
    r'(?:^|\n)\s*[Сс]тать[яи]\s+'   # «Статья » / «Статьи »
    r'(\d+(?:\.\d+)?)'               # номер: 6, 6.1, 16.3
    r'\.?\s*'                         # опц. точка + пробел
    r'([^\n]*)',                       # название (до конца строки)
    re.MULTILINE,
)

# ── Паттерн B: «N.N Description» без слова «Статья» (Detroit, GLOBAL_RULE) ──
# Матчит: «6.1 (A, CR) Умышленное...», «5.1 DM (Deathmatch...», «1.1 Текст»
# НЕ матчит: «75.000$», «100.000$», даты и пр.
_PATTERN_B = re.compile(
    r'(?:^|\n)\s*'
    r'(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)'  # N.N или N.N.N (макс 2 цифры в каждой части)
    r'\.?\s+'                              # опц. точка + хотя бы один пробел
    r'(?![0-9$.,])'                        # НЕ число / $ / запятая после (фильтр сумм)
    r'([^\n]*)',                            # описание до конца строки
    re.MULTILINE,
)

# ── Паттерн для глав/разделов ──
_CHAPTER_PATTERN = re.compile(
    r'(?:^|\n)\s*(?:ГЛАВА|Глава|глава|РАЗДЕЛ|Раздел)\s+'
    r'(?:[IVXLCDM]+\.?|[0-9]+\.?)\s*'
    r'([^\n]*)',
    re.MULTILINE,
)


def extract_articles(content: str) -> list[dict]:
    """
    Извлекает статьи из текста документа.
    Использует оба паттерна (A + B), дедуплицирует по позиции.
    Возвращает список: [{article_number, article_title, full_text}, ...]
    """
    # Собираем все совпадения из обоих паттернов
    all_matches: list[tuple[re.Match, str]] = []

    for m in _PATTERN_A.finditer(content):
        all_matches.append((m, "A"))

    for m in _PATTERN_B.finditer(content):
        all_matches.append((m, "B"))

    if not all_matches:
        return []

    # Дедупликация: если оба паттерна нашли одно и то же — оставляем паттерн A
    # (он точнее, т.к. содержит «Статья»)
    seen_positions: dict[int, tuple[re.Match, str]] = {}
    for match, pat in all_matches:
        pos = match.start()
        # Позиции могут отличаться на несколько символов (отступы)
        # Ищем ближайшую уже записанную позицию
        found_near = False
        for existing_pos in list(seen_positions.keys()):
            if abs(existing_pos - pos) < 20:  # в пределах 20 символов
                # Если текущий — паттерн A, заменяем
                if pat == "A":
                    seen_positions[existing_pos] = (match, pat)
                found_near = True
                break
        if not found_near:
            seen_positions[pos] = (match, pat)

    # Сортируем по позиции в тексте
    sorted_matches = sorted(seen_positions.values(), key=lambda x: x[0].start())

    articles: list[dict] = []
    for i, (match, pat) in enumerate(sorted_matches):
        article_number = match.group(1)
        article_title = match.group(2).strip().rstrip(".")[:490]

        # Текст статьи: от начала этой статьи до начала следующей
        start = match.start()
        if i + 1 < len(sorted_matches):
            end = sorted_matches[i + 1][0].start()
        else:
            end = len(content)

        full_text = content[start:end].strip()

        # Ограничиваем длину (макс 4000 символов на статью)
        if len(full_text) > 4000:
            full_text = full_text[:4000] + "..."

        articles.append({
            "article_number": article_number,
            "article_title": article_title if article_title else None,
            "full_text": full_text,
        })

    return articles


async def main() -> None:
    cfg = get_settings()
    engine = create_async_engine(cfg.database_url, echo=False)

    # Создаём таблицу если не существует
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with async_session() as session:
        # Очищаем старые статьи
        await session.execute(delete(Article))
        await session.flush()

        # Загружаем ВСЕ документы (LAW + GLOBAL_RULE + SERVER_RULE)
        stmt = select(Document).where(
            Document.doc_type.in_(["LAW", "GLOBAL_RULE", "SERVER_RULE"])
        )
        result = await session.execute(stmt)
        docs = result.scalars().all()

        total_articles = 0
        total_docs = 0
        stats_by_server: dict[str, int] = {}

        for doc in docs:
            articles = extract_articles(doc.content)
            if not articles:
                continue

            total_docs += 1
            srv = doc.server_name or "GLOBAL"
            stats_by_server[srv] = stats_by_server.get(srv, 0)

            for art in articles:
                article = Article(
                    document_id=doc.id,
                    doc_title=doc.title[:490],
                    doc_type=doc.doc_type if isinstance(doc.doc_type, str) else doc.doc_type.value,
                    server_name=doc.server_name,
                    article_number=art["article_number"][:20],
                    article_title=(art["article_title"][:490] if art["article_title"] else None),
                    full_text=art["full_text"],
                )
                session.add(article)
                total_articles += 1
                stats_by_server[srv] += 1

            if total_docs % 50 == 0:
                print(f"  Обработано {total_docs} документов, {total_articles} статей...")

        await session.commit()

        print(f"\n{'='*60}")
        print(f"Готово!")
        print(f"  Документов обработано: {total_docs}")
        print(f"  Статей извлечено: {total_articles}")
        print(f"{'='*60}")

        # Статистика по серверам
        print("\nПо серверам:")
        for srv in sorted(stats_by_server.keys()):
            print(f"  {srv}: {stats_by_server[srv]} статей")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
