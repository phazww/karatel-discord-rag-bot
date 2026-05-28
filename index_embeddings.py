"""
Скрипт индексации документов: разбивает на чанки и генерирует embeddings.
Запускается один раз после парсинга документов.

Использование:
    python index_embeddings.py              # индексировать все документы
    python index_embeddings.py --server Portland  # только один сервер
    python index_embeddings.py --force      # переиндексировать всё
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time

from sqlalchemy import delete, func, select

# ── Настройка путей ──────────────────────────────────────────
sys.path.insert(0, ".")

from ai.embedding_service import embed_texts, get_embedding_dim
from database import get_session_factory, init_db
from models import Document, DocumentChunk

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("indexer")

# ── Параметры чанкинга ───────────────────────────────────────
CHUNK_SIZE = 3000       # bge-m3 ONNX: быстрее PyTorch, 3k — хороший баланс
CHUNK_OVERLAP = 200     # перекрытие
BATCH_SIZE = 1          # по одному — bge-m3 на CPU очень медленный


def split_into_chunks(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Разбивает текст на чанки по параграфам."""
    if len(text) <= chunk_size:
        return [text]

    chunks: list[str] = []
    start = 0

    while start < len(text):
        end = start + chunk_size

        if end >= len(text):
            chunks.append(text[start:])
            break

        # Ищем параграф для красивого среза
        cut = text.rfind("\n\n", start + chunk_size // 2, end + 500)
        if cut == -1:
            cut = text.rfind("\n", start + chunk_size // 2, end + 200)
        if cut == -1:
            cut = end

        chunks.append(text[start:cut])
        start = max(cut - overlap, start + 1)

    return chunks


async def index_documents(server_filter: str | None = None, force: bool = False) -> None:
    """Индексирует все документы → чанки + embeddings."""
    await init_db()
    factory = get_session_factory()

    async with factory() as session:
        # Получаем документы
        stmt = select(Document)
        if server_filter:
            stmt = stmt.where(
                (Document.server_name == server_filter)
                | (Document.server_name.is_(None))
            )
        result = await session.execute(stmt)
        docs: list[Document] = list(result.scalars().all())
        logger.info("Найдено %d документов для индексации.", len(docs))

        if not docs:
            return

        if force:
            # Удаляем старые чанки
            if server_filter:
                await session.execute(
                    delete(DocumentChunk).where(
                        (DocumentChunk.server_name == server_filter)
                        | (DocumentChunk.server_name.is_(None))
                    )
                )
            else:
                await session.execute(delete(DocumentChunk))
            await session.commit()
            logger.info("Старые чанки удалены.")

        # Проверяем какие документы уже проиндексированы
        existing_stmt = select(DocumentChunk.document_id).distinct()
        existing_result = await session.execute(existing_stmt)
        existing_ids = {row[0] for row in existing_result.all()}

        # ФАЗА 1: Создаём чанки в БД (без embeddings)
        chunk_data: list[tuple[int, int, str, str, str | None, str]] = []

        for doc in docs:
            if not force and doc.id in existing_ids:
                continue

            content = doc.content or ""
            if not content.strip():
                continue

            chunks = split_into_chunks(content)
            for i, chunk_text in enumerate(chunks):
                chunk_data.append((
                    doc.id, i, chunk_text,
                    doc.doc_type.value.upper(),
                    doc.server_name,
                    doc.title,
                ))

        logger.info("Создаём %d чанков из %d документов...", len(chunk_data), len(docs))

        if not chunk_data:
            logger.info("Нет новых чанков. Проверяем неиндексированные...")

        # Сохраняем чанки в БД (без embeddings)
        if chunk_data:
            for doc_id, chunk_idx, chunk_text, doc_type, server_name, title in chunk_data:
                chunk = DocumentChunk(
                    document_id=doc_id,
                    chunk_index=chunk_idx,
                    content=chunk_text,
                    embedding=None,
                    doc_type=doc_type,
                    server_name=server_name,
                    title=title,
                )
                session.add(chunk)

            await session.commit()
            logger.info("✅ Фаза 1: %d чанков сохранены в БД.", len(chunk_data))

        # ФАЗА 2: Генерируем embeddings по одному
        from sqlalchemy import update
        all_chunk_ids_stmt = select(DocumentChunk.id, DocumentChunk.content).where(
            DocumentChunk.embedding.is_(None)
        ).order_by(DocumentChunk.id)
        result = await session.execute(all_chunk_ids_stmt)
        pending = result.all()

        logger.info("Фаза 2: Генерация embeddings для %d чанков...", len(pending))

        total_embedded = 0
        t_start = time.time()

        for chunk_id, chunk_content in pending:
            try:
                embeddings = await embed_texts([chunk_content], prefix="passage")
                embedding = embeddings[0]

                await session.execute(
                    update(DocumentChunk)
                    .where(DocumentChunk.id == chunk_id)
                    .values(embedding=json.dumps(embedding))
                )
                # Обновляем pgvector-колонку через raw SQL
                from sqlalchemy import text as sql_text
                await session.execute(
                    sql_text(
                        "UPDATE document_chunks SET chunk_vector = cast(:vec AS vector) WHERE id = :cid"
                    ),
                    {"vec": str(embedding), "cid": chunk_id},
                )

                total_embedded += 1

                if total_embedded % 10 == 0:
                    await session.commit()
                    elapsed = time.time() - t_start
                    speed = total_embedded / elapsed if elapsed > 0 else 0
                    logger.info(
                        "Проиндексировано %d/%d чанков (%.2f/сек)",
                        total_embedded, len(pending), speed,
                    )
            except Exception as e:
                logger.error("Ошибка embedding chunk_id=%d: %s", chunk_id, e)
                await session.rollback()
                continue

        await session.commit()
        elapsed = time.time() - t_start
        logger.info(
            "✅ Индексация завершена: %d/%d чанков, %.1f сек, dim=%d.",
            total_embedded, len(pending), elapsed, get_embedding_dim(),
        )



async def get_stats() -> None:
    """Показывает статистику по чанкам."""
    await init_db()
    factory = get_session_factory()

    async with factory() as session:
        total = await session.scalar(select(func.count(DocumentChunk.id)))
        by_type = await session.execute(
            select(DocumentChunk.doc_type, func.count(DocumentChunk.id))
            .group_by(DocumentChunk.doc_type)
        )
        print(f"\n📊 Всего чанков: {total}")
        for doc_type, count in by_type.all():
            print(f"   [{doc_type}] {count}")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Индексация документов для семантического поиска")
    parser.add_argument("--server", type=str, default=None, help="Фильтр по серверу")
    parser.add_argument("--force", action="store_true", help="Переиндексировать всё")
    parser.add_argument("--stats", action="store_true", help="Показать статистику")
    args = parser.parse_args()

    if args.stats:
        asyncio.run(get_stats())
    else:
        asyncio.run(index_documents(server_filter=args.server, force=args.force))
