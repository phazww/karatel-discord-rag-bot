"""
Быстрая параллельная индексация через OpenRouter API.
Отправляет 5 параллельных батчей по 50 текстов = ~250 чанков за раз.
"""
from __future__ import annotations
import asyncio, json, logging, sys, time
from sqlalchemy import delete, func, select
sys.path.insert(0, ".")
from ai.embedding_service import embed_texts, get_embedding_dim, _get_mode
from database import get_session_factory, init_db
from models import Document, DocumentChunk

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("fast_indexer")

CHUNK_SIZE = 8000
CHUNK_OVERLAP = 500
API_BATCH = 50       # текстов за 1 API-запрос
PARALLEL = 5         # параллельных запросов

def split_into_chunks(text: str) -> list[str]:
    if len(text) <= CHUNK_SIZE:
        return [text]
    chunks, start = [], 0
    while start < len(text):
        end = start + CHUNK_SIZE
        if end >= len(text):
            chunks.append(text[start:])
            break
        cut = text.rfind("\n\n", start + CHUNK_SIZE // 2, end + 500)
        if cut == -1:
            cut = text.rfind("\n", start + CHUNK_SIZE // 2, end + 200)
        if cut == -1:
            cut = end
        chunks.append(text[start:cut])
        start = max(cut - CHUNK_OVERLAP, start + 1)
    return chunks


async def main():
    await init_db()
    factory = get_session_factory()
    logger.info("Режим: %s, dim=%d", _get_mode(), get_embedding_dim())

    async with factory() as session:
        docs = list((await session.execute(select(Document))).scalars().all())
        logger.info("Документов: %d", len(docs))

        # Удаляем старые чанки
        await session.execute(delete(DocumentChunk))
        await session.commit()
        logger.info("Старые чанки удалены.")

        # Создаём чанки
        all_chunks: list[tuple[Document, int, str]] = []
        for doc in docs:
            if not (doc.content or "").strip():
                continue
            for i, chunk_text in enumerate(split_into_chunks(doc.content)):
                all_chunks.append((doc, i, chunk_text))

        logger.info("Создано %d чанков.", len(all_chunks))

        # Сохраняем чанки без embeddings
        chunk_objs: list[DocumentChunk] = []
        for doc, idx, text in all_chunks:
            c = DocumentChunk(
                document_id=doc.id,
                chunk_index=idx,
                content=text,
                doc_type=doc.doc_type.value.upper(),
                server_name=doc.server_name,
                title=doc.title,
            )
            session.add(c)
            chunk_objs.append(c)
        await session.flush()
        logger.info("Чанки сохранены в БД.")

        # Генерируем embeddings параллельными батчами
        t_start = time.time()
        total = len(all_chunks)
        done = 0

        for mega_start in range(0, total, API_BATCH * PARALLEL):
            mega_end = min(mega_start + API_BATCH * PARALLEL, total)
            mega_batch = all_chunks[mega_start:mega_end]
            mega_objs = chunk_objs[mega_start:mega_end]

            # Разбиваем на sub-батчи для параллельного запуска
            tasks = []
            sub_batches = []
            for sub_start in range(0, len(mega_batch), API_BATCH):
                sub = mega_batch[sub_start:sub_start + API_BATCH]
                sub_batches.append(sub_start)
                texts = [t for _, _, t in sub]
                tasks.append(embed_texts(texts))

            # Параллельный запуск
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # Сохраняем
            offset = 0
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    logger.error("Batch %d failed: %s", i, result)
                    continue
                sub_start = sub_batches[i]
                sub_end = min(sub_start + API_BATCH, len(mega_batch))
                for j, emb in enumerate(result):
                    mega_objs[sub_start + j].embedding = json.dumps(emb)

            done += len(mega_batch)
            elapsed = time.time() - t_start
            speed = done / elapsed if elapsed > 0 else 0
            logger.info(
                "Проиндексировано %d/%d (%.1f/сек, ~%d мин осталось)",
                done, total, speed,
                (total - done) / speed / 60 if speed > 0 else 0,
            )
            await session.flush()

        await session.commit()
        elapsed = time.time() - t_start
        logger.info("✅ Готово! %d чанков за %.0f сек (%.1f/сек)", total, elapsed, total / elapsed)


asyncio.run(main())
