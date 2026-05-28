"""
Миграция: добавление PostgreSQL Full-Text Search (FTS) для document_chunks.

Запускать на VPS:
    docker exec karatel-bot python migrate_fts.py

Что делает:
1) Добавляет колонку content_tsv (tsvector) — предвычисленный вектор для поиска
2) Заполняет content_tsv для всех существующих чанков (русский стеммер)
3) Создаёт GIN-индекс для быстрого FTS-поиска (~5ms vs 500ms ILIKE)
4) Добавляет триггер для автообновления content_tsv при INSERT/UPDATE

Русский стеммер PostgreSQL:
  "убивать" → "убива"  ✓ найдёт "убийство"
  "задержание" → "задержан"  ✓ найдёт "задержанный"
  "маска" → "маск"  ✓ найдёт "маску", "масок"
"""

from __future__ import annotations

import asyncio
import sys
import time

sys.path.insert(0, ".")


async def main() -> None:
    from sqlalchemy import text

    from database import get_engine

    engine = get_engine()

    async with engine.begin() as conn:
        # 1) Добавляем колонку content_tsv
        print("1) Добавление колонки content_tsv (tsvector)...")
        try:
            await conn.execute(
                text("ALTER TABLE document_chunks ADD COLUMN content_tsv tsvector;")
            )
            print("   ✅ Колонка добавлена.")
        except Exception as e:
            if "already exists" in str(e).lower():
                print("   ⏭️ Колонка уже существует, пропускаем.")
            else:
                raise

        # 2) Заполняем content_tsv для всех чанков
        print("2) Заполнение content_tsv (русский стеммер)...")
        t0 = time.time()
        result = await conn.execute(
            text(
                "UPDATE document_chunks "
                "SET content_tsv = to_tsvector('russian', content) "
                "WHERE content_tsv IS NULL;"
            )
        )
        elapsed = time.time() - t0
        print(f"   ✅ Обновлено: {result.rowcount} чанков за {elapsed:.1f}с")

        # 3) Создаём GIN-индекс
        print("3) Создание GIN-индекса idx_chunks_fts...")
        try:
            t0 = time.time()
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_chunks_fts "
                    "ON document_chunks USING gin(content_tsv);"
                )
            )
            elapsed = time.time() - t0
            print(f"   ✅ GIN-индекс создан за {elapsed:.1f}с")
        except Exception as e:
            print(f"   ⚠️ Ошибка: {e}")

        # 4) Триггер для автообновления content_tsv
        print("4) Создание триггера автообновления...")
        try:
            await conn.execute(
                text("""
                    CREATE OR REPLACE FUNCTION document_chunks_tsv_trigger()
                    RETURNS trigger AS $$
                    BEGIN
                        NEW.content_tsv := to_tsvector('russian', NEW.content);
                        RETURN NEW;
                    END
                    $$ LANGUAGE plpgsql;
                """)
            )
            await conn.execute(
                text("""
                    DROP TRIGGER IF EXISTS trg_chunks_tsv ON document_chunks;
                """)
            )
            await conn.execute(
                text("""
                    CREATE TRIGGER trg_chunks_tsv
                    BEFORE INSERT OR UPDATE OF content
                    ON document_chunks
                    FOR EACH ROW
                    EXECUTE FUNCTION document_chunks_tsv_trigger();
                """)
            )
            print("   ✅ Триггер создан.")
        except Exception as e:
            print(f"   ⚠️ Ошибка триггера: {e}")

        # 5) Проверка — тестовый FTS-запрос
        print("\n5) Тестовый FTS-запрос: 'убийство | маска'...")
        test_result = await conn.execute(
            text("""
                SELECT title, doc_type, chunk_index,
                       ts_rank_cd(content_tsv, to_tsquery('russian', 'убийство | маска'), 32) AS rank
                FROM document_chunks
                WHERE content_tsv @@ to_tsquery('russian', 'убийство | маска')
                ORDER BY rank DESC
                LIMIT 5;
            """)
        )
        rows = test_result.fetchall()
        if rows:
            print(f"   Найдено {len(rows)} результатов:")
            for row in rows:
                print(f"   [{row.doc_type}] {row.title} (chunk {row.chunk_index}) — rank={row.rank:.4f}")
        else:
            print("   ⚠️ Результатов нет — проверьте данные в document_chunks!")

    print("\n✅ Миграция FTS завершена!")
    print("   Перезапустите бот: docker compose up -d --build bot")


if __name__ == "__main__":
    asyncio.run(main())
