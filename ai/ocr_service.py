"""
OCR-сервис КарательБот.

Распознавание текста из изображений через pytesseract + Pillow.
КРИТИЧНО: все вызовы pytesseract обёрнуты в asyncio.to_thread(),
чтобы не блокировать Event Loop Discord-бота.
"""

from __future__ import annotations

import asyncio
import io
import logging

import pytesseract
from PIL import Image

logger = logging.getLogger("karatel.ocr")

# ── Константы ────────────────────────────────────────────────

_MAX_OCR_CHARS: int = 5000        # Лимит символов (ТЗ §5.1: 5000)
_SUPPORTED_LANGS: str = "rus+eng"  # Языки Tesseract

# Допустимые расширения/MIME
ALLOWED_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg"})
MAX_IMAGE_SIZE_BYTES: int = 7 * 1024 * 1024  # 7 МБ (ТЗ §7.2)


# ── Синхронная обёртка (запускается в thread) ────────────────


def _sync_ocr(image_bytes: bytes) -> str:
    """
    Синхронная функция OCR — вызывается ТОЛЬКО через asyncio.to_thread().

    1. Загружает изображение из байтов.
    2. Конвертирует в RGB (на случай RGBA / palette PNG).
    3. Вызывает pytesseract.image_to_string.
    4. Обрезает результат до _MAX_OCR_CHARS.
    """
    image = Image.open(io.BytesIO(image_bytes))
    image = image.convert("RGB")

    raw_text: str = pytesseract.image_to_string(
        image,
        lang=_SUPPORTED_LANGS,
        config="--psm 6",  # Uniform block of text
    )

    # Чистим whitespace
    cleaned = raw_text.strip()
    if len(cleaned) > _MAX_OCR_CHARS:
        cleaned = cleaned[:_MAX_OCR_CHARS] + "…"

    return cleaned


# ── Public async API ─────────────────────────────────────────


async def process_image(image_bytes: bytes) -> str:
    """
    Асинхронное распознавание текста из изображения.

    Вызов pytesseract полностью блокирующий, поэтому
    выполняется в отдельном потоке через asyncio.to_thread().

    Args:
        image_bytes: Сырые байты изображения (PNG/JPG).

    Returns:
        Распознанный текст (до 2000 символов).

    Raises:
        ValueError: Если изображение не удалось открыть.
        RuntimeError: Если Tesseract не установлен / не найден.
    """
    logger.info("Запуск OCR (размер: %d байт)…", len(image_bytes))

    try:
        text = await asyncio.to_thread(_sync_ocr, image_bytes)
    except Exception as exc:
        logger.error("Ошибка OCR: %s", exc)
        raise

    char_count = len(text)
    logger.info("OCR завершён: %d символов извлечено.", char_count)

    return text
