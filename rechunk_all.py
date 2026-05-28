"""
Article-Aware rechunking: разбивает документы по СТАТЬЯМ, не по символам.

Каждый чанк = 1 статья (или 2-3 коротких).
Добавляет title-контекст: «[Уголовный Кодекс | Статья 6.1]».

Запуск: python rechunk_all.py
"""

import asyncio
import json
import logging
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy import select, delete, func, text as sql_text
from database import init_db, get_session_factory
from models import Document, DocumentChunk

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(message)s")
logger = logging.getLogger("rechunk")

# ── Параметры ──
MIN_CHUNK_CHARS = 150    # Минимальный чанк — объединять с соседним
MAX_CHUNK_CHARS = 2500   # Максимальный — дробить с overlap
FALLBACK_CHUNK_SIZE = 1000  # Для документов без статей
OVERLAP = 150
BATCH_SIZE = 32

# ── Regex для границ статей (те же что в index_articles.py) ──
# Паттерн A: «Статья N.N ...»
_PATTERN_A = re.compile(
    r'(?:^|\n)\s*[Сс]тать[яи]\s+'
    r'(\d+(?:\.\d+)?)'
    r'\.?\s*'
    r'([^\n]*)',
    re.MULTILINE,
)

# Паттерн B: «N.N Description» без «Статья»
_PATTERN_B = re.compile(
    r'(?:^|\n)\s*'
    r'(\d{1,2}\.\d{1,2}(?:\.\d{1,2})?)'
    r'\.?\s+'
    r'(?![0-9$.,])'
    r'([^\n]*)',
    re.MULTILINE,
)

# Паттерн секций: «5. Role Play процесс», «1. Общее положение»
_SECTION_PATTERN = re.compile(
    r'(?:^|\n)\s*'
    r'(\d{1,2})\.\s+'
    r'([А-ЯA-Z][^\n]*)',
    re.MULTILINE,
)


def _find_article_boundaries(content: str) -> list[tuple[int, str]]:
    """
    Находит позиции начала статей в тексте.
    Возвращает [(position, article_number), ...] отсортированные по позиции.
    """
    positions: dict[int, str] = {}

    for m in _PATTERN_A.finditer(content):
        positions[m.start()] = m.group(1)

    for m in _PATTERN_B.finditer(content):
        pos = m.start()
        # Не добавляем если уже есть рядом (в пределах 20 символов)
        if not any(abs(pos - p) < 20 for p in positions):
            positions[pos] = m.group(1)

    return sorted(positions.items(), key=lambda x: x[0])


def split_by_articles(content: str, doc_title: str) -> list[str]:
    """
    Разбивает документ по границам статей.
    Каждый чанк получает title-контекст в начале.
    """
    boundaries = _find_article_boundaries(content)

    if len(boundaries) < 3:
        # Слишком мало статей — fallback на фиксированный чанкинг
        return _fallback_split(content, doc_title)

    chunks: list[str] = []

    # Профиксим: текст от начала до первой статьи (вступление/оглавление)
    if boundaries[0][0] > 100:
        preamble = content[:boundaries[0][0]].strip()
        if preamble:
            header = f"[{doc_title}]\n"
            chunks.append(header + preamble)

    # Нарезаем по границам статей
    raw_article_chunks: list[tuple[str, str]] = []  # (article_num, text)

    for i, (pos, art_num) in enumerate(boundaries):
        if i + 1 < len(boundaries):
            next_pos = boundaries[i + 1][0]
        else:
            next_pos = len(content)

        article_text = content[pos:next_pos].strip()
        raw_article_chunks.append((art_num, article_text))

    # Объединяем мелкие и дробим большие
    buffer_num = ""
    buffer_text = ""

    for art_num, art_text in raw_article_chunks:
        if not buffer_text:
            buffer_num = art_num
            buffer_text = art_text
        elif len(buffer_text) + len(art_text) < MIN_CHUNK_CHARS * 2:
            # Объединяем мелкие
            buffer_text += "\n\n" + art_text
        else:
            # Записываем buffer
            _emit_chunk(chunks, buffer_text, doc_title, buffer_num)
            buffer_num = art_num
            buffer_text = art_text

    # Последний буфер
    if buffer_text:
        _emit_chunk(chunks, buffer_text, doc_title, buffer_num)

    return chunks


def _emit_chunk(chunks: list[str], text: str, doc_title: str, art_num: str) -> None:
    """Добавляет чанк (возможно разбив если слишком большой)."""
    header = f"[{doc_title} | Ст. {art_num}]\n"

    if len(text) <= MAX_CHUNK_CHARS:
        chunks.append(header + text)
    else:
        # Дробим большую статью
        sub_chunks = _fallback_split(text, doc_title, chunk_size=MAX_CHUNK_CHARS)
        for sc in sub_chunks:
            if not sc.startswith("["):
                sc = header + sc
            chunks.append(sc)


def _fallback_split(text: str, doc_title: str, chunk_size: int = FALLBACK_CHUNK_SIZE) -> list[str]:
    """Фолбэк: фиксированный чанкинг с title-контекстом."""
    if len(text) <= chunk_size:
        return [f"[{doc_title}]\n{text}"]

    chunks: list[str] = []
    start = 0

    while start < len(text):
        end = start + chunk_size

        if end >= len(text):
            chunks.append(f"[{doc_title}]\n{text[start:]}")
            break

        cut = text.rfind("\n\n", start + chunk_size // 2, end + 200)
        if cut == -1:
            cut = text.rfind("\n", start + chunk_size // 2, end + 100)
        if cut == -1:
            cut = text.rfind(". ", start + chunk_size // 2, end + 50)
            if cut != -1:
                cut += 1
        if cut == -1:
            cut = end

        chunks.append(f"[{doc_title}]\n{text[start:cut]}")
        start = max(cut - OVERLAP, start + 1)

    return chunks


async def main() -> None:
    await init_db()
    factory = get_session_factory()

    # 1. Статистика ДО
    async with factory() as session:
        old_count = await session.scalar(select(func.count()).select_from(DocumentChunk))
        old_avg = await session.scalar(select(func.avg(func.length(DocumentChunk.content))))
        doc_count = await session.scalar(select(func.count()).select_from(Document))

    logger.info("=" * 60)
    logger.info("СТАРЫЕ ЧАНКИ: %d шт, средний: %s симв.", old_count, f"{old_avg:.0f}" if old_avg else "N/A")
    logger.info("ДОКУМЕНТОВ: %d", doc_count)
    logger.info("=" * 60)

    # 2. Удаляем все старые чанки
    async with factory() as session:
        await session.execute(delete(DocumentChunk))
        await session.commit()
        logger.info("Старые чанки удалены.")

    # 3. Article-aware чанкинг
    async with factory() as session:
        result = await session.execute(select(Document).order_by(Document.id))
        docs = list(result.scalars().all())

    logger.info("Начинаю article-aware чанкинг %d документов...", len(docs))

    all_chunks: list[DocumentChunk] = []
    article_based = 0
    fallback_based = 0

    for doc in docs:
        content = doc.content or ""
        if not content.strip():
            continue

        boundaries = _find_article_boundaries(content)
        chunks_text = split_by_articles(content, doc.title)

        if len(boundaries) >= 3:
            article_based += 1
        else:
            fallback_based += 1

        for idx, chunk_text in enumerate(chunks_text):
            dc = DocumentChunk(
                document_id=doc.id,
                chunk_index=idx,
                content=chunk_text,
                doc_type=doc.doc_type.value if hasattr(doc.doc_type, 'value') else doc.doc_type,
                server_name=doc.server_name,
                title=doc.title,
            )
            all_chunks.append(dc)

    avg_size = sum(len(c.content) for c in all_chunks) // len(all_chunks) if all_chunks else 0
    logger.info("Создано %d чанков (средний: %d симв.)", len(all_chunks), avg_size)
    logger.info("  Article-based: %d документов, Fallback: %d документов", article_based, fallback_based)

    # 4. Сохраняем чанки в БД батчами
    CHUNK_BATCH = 10
    async with factory() as session:
        for i in range(0, len(all_chunks), CHUNK_BATCH):
            batch = all_chunks[i:i + CHUNK_BATCH]
            for chunk in batch:
                session.add(chunk)
            await session.flush()
            session.expunge_all()
        await session.commit()
        logger.info("Чанки записаны в БД.")

    # 5. Генерируем embeddings батчами
    from ai.embedding_service import embed_texts

    texts = [c.content for c in all_chunks]
    logger.info("Генерация embeddings для %d чанков (батчами по %d)...", len(texts), BATCH_SIZE)

    all_embeddings: list[list[float] | None] = []
    t_start = time.time()

    for i in range(0, len(texts), BATCH_SIZE):
        batch = texts[i:i + BATCH_SIZE]
        batch_num = i // BATCH_SIZE + 1
        total_batches = (len(texts) + BATCH_SIZE - 1) // BATCH_SIZE

        try:
            embeddings = await embed_texts(batch)
            all_embeddings.extend(embeddings)
            if batch_num % 5 == 0 or batch_num == total_batches:
                elapsed = time.time() - t_start
                logger.info("  Батч %d/%d ✓ (%.1f сек)", batch_num, total_batches, elapsed)
        except Exception as e:
            logger.error("  Батч %d/%d ОШИБКА: %s", batch_num, total_batches, e)
            all_embeddings.extend([None] * len(batch))

    # 6. Обновляем чанки с embeddings + chunk_vector (pgvector)
    async with factory() as session:
        # Получаем ID чанков в порядке вставки
        ids_result = await session.execute(
            select(DocumentChunk.id).order_by(DocumentChunk.id)
        )
        chunk_ids = [row[0] for row in ids_result.all()]

        for chunk_id, emb in zip(chunk_ids, all_embeddings):
            if emb is not None:
                # Обновляем JSON поле
                await session.execute(
                    sql_text("UPDATE document_chunks SET embedding = :emb WHERE id = :cid"),
                    {"emb": json.dumps(emb), "cid": chunk_id},
                )
                # Обновляем pgvector поле
                await session.execute(
                    sql_text("UPDATE document_chunks SET chunk_vector = cast(:vec AS vector) WHERE id = :cid"),
                    {"vec": str(emb), "cid": chunk_id},
                )

        await session.commit()
        logger.info("Embeddings записаны в БД.")

    # 7. Финальная статистика
    async with factory() as session:
        new_count = await session.scalar(select(func.count()).select_from(DocumentChunk))
        new_avg = await session.scalar(select(func.avg(func.length(DocumentChunk.content))))
        with_vec = await session.scalar(
            sql_text("SELECT count(*) FROM document_chunks WHERE chunk_vector IS NOT NULL")
        )

    elapsed_total = time.time() - t_start
    logger.info("=" * 60)
    logger.info("РЕЗУЛЬТАТ:")
    logger.info("  Чанков: %d → %d", old_count, new_count)
    logger.info("  Средний размер: %s → %s симв.",
                f"{old_avg:.0f}" if old_avg else "N/A",
                f"{new_avg:.0f}" if new_avg else "N/A")
    logger.info("  С pgvector: %d / %d", with_vec, new_count)
    logger.info("  Время: %.1f сек", elapsed_total)
    logger.info("=" * 60)
    logger.info("ГОТОВО! Перезапустите бота: docker compose restart bot")


if __name__ == "__main__":
    asyncio.run(main())
