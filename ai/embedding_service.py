"""
Сервис генерации эмбеддингов для семантического поиска.

Режимы (по приоритету):
1) OpenRouter API     — если задан OPENROUTER_API_KEY (рекомендуется)
2) Docker HTTP API    — если задан EMBEDDING_API_URL  (self-hosted)
3) Локально           — sentence-transformers (BAAI/bge-m3, CPU — медленно)
"""

from __future__ import annotations

import asyncio
import logging
import os

import numpy as np

logger = logging.getLogger("karatel.embeddings")

# ── Конфигурация ─────────────────────────────────────────────

_OPENROUTER_API_KEY: str | None = os.getenv("OPENROUTER_API_KEY")
_OPENROUTER_MODEL: str = os.getenv("OPENROUTER_EMBED_MODEL", "baai/bge-m3")
_OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"

_EMBEDDING_API_URL: str | None = os.getenv("EMBEDDING_API_URL")
_EMBEDDING_DIM: int = int(os.getenv("EMBEDDING_DIM", "1024"))

# Локальная модель (fallback)
_LOCAL_MODEL_NAME = "BAAI/bge-m3"
_model = None


def _get_mode() -> str:
    """Определяет текущий режим embedding."""
    if _OPENROUTER_API_KEY:
        return "openrouter"
    elif _EMBEDDING_API_URL:
        return "docker"
    else:
        return "local"


def _get_local_model():
    """Ленивая загрузка bge-m3 модели (один раз)."""
    global _model  # noqa: PLW0603
    if _model is None:
        from sentence_transformers import SentenceTransformer
        logger.info("Загрузка embedding модели: %s ...", _LOCAL_MODEL_NAME)
        _model = SentenceTransformer(_LOCAL_MODEL_NAME)
        logger.info(
            "Embedding модель загружена (dim=%d).",
            _model.get_sentence_embedding_dimension(),
        )
    return _model


def get_embedding_dim() -> int:
    """Размерность вектора текущей модели."""
    return _EMBEDDING_DIM


# ── OpenRouter API Mode ──────────────────────────────────────

async def _embed_via_openrouter(texts: list[str]) -> list[list[float]]:
    """
    Генерирует embeddings через OpenRouter API (OpenAI-compatible).
    Endpoint: POST /api/v1/embeddings
    """
    import httpx

    headers = {
        "Authorization": f"Bearer {_OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }

    # OpenRouter принимает массив input (OpenAI-совместимый формат)
    payload = {
        "model": _OPENROUTER_MODEL,
        "input": texts,
    }

    max_retries = 3
    for attempt in range(max_retries):
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(
                    f"{_OPENROUTER_BASE_URL}/embeddings",
                    headers=headers,
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()

                # OpenAI format: data[i].embedding
                if "data" not in data:
                    raise ValueError(f"OpenRouter response missing 'data' key: {list(data.keys())}")
                embeddings = [item["embedding"] for item in data["data"]]
                return embeddings

        except (httpx.ReadTimeout, httpx.ConnectError, httpx.HTTPStatusError,
                KeyError, ValueError) as e:
            if attempt < max_retries - 1:
                wait = 2 ** attempt * 3  # 3, 6, 12 сек
                logger.warning(
                    "OpenRouter API error (attempt %d/%d), retry in %ds: %s",
                    attempt + 1, max_retries, wait, e,
                )
                await asyncio.sleep(wait)
            else:
                raise


# ── Docker HTTP API Mode ─────────────────────────────────────

async def _embed_via_docker(texts: list[str]) -> list[list[float]]:
    """Отправляет тексты в Docker embedding-сервис (с retry)."""
    import httpx

    max_retries = 5
    for attempt in range(max_retries):
        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                resp = await client.post(
                    _EMBEDDING_API_URL,
                    json={"texts": texts},
                )
                resp.raise_for_status()
                data = resp.json()
                return data["embeddings"]
        except (httpx.ReadTimeout, httpx.ConnectError, httpx.HTTPStatusError) as e:
            if attempt < max_retries - 1:
                wait = 2 ** attempt * 5  # 5, 10, 20, 40, 80 сек
                logger.warning(
                    "Embedding API timeout (attempt %d/%d), retry in %ds: %s",
                    attempt + 1, max_retries, wait, e,
                )
                await asyncio.sleep(wait)
            else:
                raise


# ── Local Mode (sentence-transformers bge-m3) ────────────────

async def _embed_local(texts: list[str]) -> list[list[float]]:
    """Генерирует embeddings локально через sentence-transformers."""
    def _sync():
        model = _get_local_model()
        embeddings = model.encode(texts, normalize_embeddings=True)
        return embeddings.tolist()
    return await asyncio.to_thread(_sync)


# ── Публичный API ────────────────────────────────────────────

async def embed_text(text: str) -> list[float]:
    """Генерирует embedding для одного текста (async-safe)."""
    result = await embed_texts([text])
    return result[0]


async def embed_texts(texts: list[str], prefix: str = "passage") -> list[list[float]]:
    """Пакетная генерация embeddings (async-safe)."""
    if not texts:
        return []

    mode = _get_mode()

    if mode == "openrouter":
        return await _embed_via_openrouter(texts)
    elif mode == "docker":
        return await _embed_via_docker(texts)
    else:
        return await _embed_local(texts)


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Cosine similarity между двумя векторами (fallback без pgvector)."""
    a = np.array(vec_a, dtype=np.float32)
    b = np.array(vec_b, dtype=np.float32)
    dot = np.dot(a, b)
    norm_a = np.linalg.norm(a)
    norm_b = np.linalg.norm(b)
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return float(dot / (norm_a * norm_b))
