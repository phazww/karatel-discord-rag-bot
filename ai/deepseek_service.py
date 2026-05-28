"""
AI-сервис КарательБот — интеграция с DeepSeek API.

Использует библиотеку openai (AsyncOpenAI) с переопределённым base_url
для работы с DeepSeek-совместимым API endpoint.

Включает TTL-кэш ответов для экономии API-вызовов (ТЗ §7).
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass

from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion

from config import get_settings

logger = logging.getLogger("karatel.ai")

# ── Константы ────────────────────────────────────────────────

_MAX_CONTEXT_CHARS: int = 8_000   # Лимит контекста правил (символов, ~2000 токенов)
_MAX_RESPONSE_TOKENS: int = 1000  # Максимум токенов в ответе
_TEMPERATURE: float = 0.3          # Низкая температура для юридической точности

_CACHE_TTL_SEC: int = 3600   # Время жизни записи в кэше (1 час)
_CACHE_MAX_SIZE: int = 200   # Максимум записей в кэше (LRU)

# ── СТАТИЧЕСКИЙ БЛОК (всегда первый, кэшируется DeepSeek) ──
_SYSTEM_PROMPT: str = (
    "Ты — КарательБот, AI-юрист серверов Majestic RP (GTA V RP).\n"
    "\n"
    "СТРОГИЕ ПРАВИЛА:\n"
    "1. Отвечай ТОЛЬКО на основе предоставленного КОНТЕКСТА (законы, уставы, правила).\n"
    "2. НЕ используй общие знания. НЕ придумывай законы.\n"
    "3. Если ответа в контексте нет — отвечай: '⚠️ Информации в базе законов не найдено. "
    "Пожалуйста, уточните вопрос или прикрепите скриншот ситуации'.\n"
    "4. При цитировании указывай название документа и номер статьи.\n"
    "5. Отвечай кратко, структурировано. Используй списки и заголовки.\n"
    "6. Если пользователь задаёт вопрос о предыдущем разговоре — отвечай на основе истории диалога.\n"
    "7. Если пользователь загрузил скриншот — анализируй текст с него."
)


# ── DTO ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AIResponse:
    """Результат генерации ответа."""
    text: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached: bool = False


# ── In-memory TTL-LRU кэш ───────────────────────────────────


class _ResponseCache:
    """
    Простой in-memory TTL-LRU кэш для ответов DeepSeek.

    Ключ: MD5(вопрос + первые 500 символов контекста).
    Значение: (AIResponse, timestamp).
    """

    def __init__(self, max_size: int = _CACHE_MAX_SIZE, ttl: int = _CACHE_TTL_SEC) -> None:
        self._store: OrderedDict[str, tuple[AIResponse, float]] = OrderedDict()
        self._max_size = max_size
        self._ttl = ttl

    @staticmethod
    def _make_key(question: str, server_name: str) -> str:
        """Generates cache key from normalized question + server name."""
        # Нормализация: lowercase, strip, убираем пунктуацию и лишние пробелы
        import re as _re
        q = _re.sub(r'[^\w\s]', '', question.strip().lower())
        q = " ".join(q.split())
        raw = f"{server_name or 'global'}|{q}"
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    def get(self, question: str, server_name: str) -> AIResponse | None:
        """Возвращает кэшированный ответ или None."""
        key = self._make_key(question, server_name)
        item = self._store.get(key)
        if item is None:
            return None

        response, ts = item
        if time.monotonic() - ts > self._ttl:
            del self._store[key]
            return None

        self._store.move_to_end(key)
        return response

    def put(self, question: str, server_name: str, response: AIResponse) -> None:
        """Сохраняет ответ в кэш."""
        key = self._make_key(question, server_name)
        self._store[key] = (response, time.monotonic())
        self._store.move_to_end(key)

        while len(self._store) > self._max_size:
            self._store.popitem(last=False)

    @property
    def size(self) -> int:
        return len(self._store)


# ── KaratelAI ────────────────────────────────────────────────


class KaratelAI:
    """
    Клиент для генерации RAG-ответов через DeepSeek API.

    Использование::

        ai = KaratelAI()
        response = await ai.generate_answer(
            user_question="Какой штраф за превышение скорости?",
            server_rules="... текст правил ...",
            ocr_text="... текст с скриншота ...",
        )
        print(response.text)
    """

    def __init__(self) -> None:
        cfg = get_settings()
        self._client = AsyncOpenAI(
            api_key=cfg.deepseek_api_key.get_secret_value(),
            base_url=cfg.deepseek_base_url,
        )
        self._model = cfg.deepseek_model
        self._cache = _ResponseCache()
        logger.info(
            "KaratelAI инициализирован (model=%s, base_url=%s, cache_ttl=%ds).",
            self._model,
            cfg.deepseek_base_url,
            _CACHE_TTL_SEC,
        )

    async def generate_answer(
        self,
        user_question: str,
        server_rules: str,
        ocr_text: str | None = None,
        server_name: str | None = None,
        chat_history: list[dict[str, str]] | None = None,
    ) -> AIResponse:
        """
        Генерирует RAG-ответ на вопрос пользователя.

        Args:
            user_question: Текст вопроса пользователя.
            server_rules: Склеенный текст правил из БД (Document).
            ocr_text: Распознанный текст из скриншота (если есть).
            server_name: Имя сервера.
            chat_history: Предыдущие сообщения [{role: "user"/"assistant", content: "..."}].

        Returns:
            AIResponse с текстом ответа и usage-метриками.
        """
        # Формируем контекст
        context = self._build_context(server_rules, ocr_text)

        # Проверяем кэш (ключ: question + server_name)
        # Кэш работает для любых запросов кроме OCR (скриншоты всегда уникальны)
        if not ocr_text:
            cached = self._cache.get(user_question, server_name or "")
            if cached is not None:
                logger.info(
                    "Кэш-попадание: вопрос=%d симв., сервер=%s (cache_size=%d)",
                    len(user_question), server_name, self._cache.size,
                )
                return AIResponse(
                    text=cached.text,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    cached=True,
                )

        # ── СТАТИЧЕСКИЙ БЛОК (кэшируется DeepSeek) ──
        messages: list[dict[str, str]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
        ]

        # ── ДИНАМИЧЕСКИЙ БЛОК (после статики) ──
        # Вставляем историю диалога
        if chat_history:
            messages.extend(chat_history)

        # Контекст + вопрос — в одном user-сообщении
        user_content = ""
        if context and context != "(правила не загружены)":
            user_content += f"КОНТЕКСТ ИЗ БАЗЫ ЗНАНИЙ:\n{context}\n\n---\n\n"
        user_content += f"ВОПРОС: {user_question}"
        messages.append({"role": "user", "content": user_content})

        logger.info(
            "Запрос к DeepSeek [%s]: вопрос=%d, контекст=%d, история=%d msg",
            server_name or "?",
            len(user_question),
            len(context),
            len(chat_history) if chat_history else 0,
        )

        try:
            completion: ChatCompletion = await self._client.chat.completions.create(
                model=self._model,
                messages=messages,  # type: ignore[arg-type]
                max_tokens=_MAX_RESPONSE_TOKENS,
                temperature=_TEMPERATURE,
            )

            choice = completion.choices[0]
            text = choice.message.content or ""

            usage = completion.usage
            prompt_tokens = usage.prompt_tokens if usage else 0
            completion_tokens = usage.completion_tokens if usage else 0
            total_tokens = usage.total_tokens if usage else 0

            # DeepSeek prefix cache metrics
            cache_hit = getattr(usage, "prompt_cache_hit_tokens", 0) or 0
            cache_miss = getattr(usage, "prompt_cache_miss_tokens", 0) or 0

            logger.info(
                "Ответ DeepSeek: %d симв., tokens=%d (prompt=%d, completion=%d, cache_hit=%d, cache_miss=%d).",
                len(text), total_tokens, prompt_tokens, completion_tokens, cache_hit, cache_miss,
            )

            response = AIResponse(
                text=text.strip(),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
            )

            if not ocr_text:
                self._cache.put(user_question, server_name or "", response)

            return response

        except Exception as exc:
            logger.error("Ошибка DeepSeek API: %s", exc, exc_info=True)
            raise

    @staticmethod
    def _build_context(server_rules: str, ocr_text: str | None) -> str:
        """
        Склеивает контекст для системного промпта.

        Правила обрезаются до _MAX_CONTEXT_CHARS для вписывания
        в контекстное окно модели.
        """
        parts: list[str] = []

        # Правила сервера (основной контекст)
        if server_rules:
            truncated = server_rules[:_MAX_CONTEXT_CHARS]
            if len(server_rules) > _MAX_CONTEXT_CHARS:
                truncated += "\n\n[… правила обрезаны из-за лимита контекста]"
            parts.append(truncated)

        # OCR-текст из скриншота
        if ocr_text:
            parts.append(
                f"ТЕКСТ С СКРИНШОТА ПОЛЬЗОВАТЕЛЯ:\n\n{ocr_text}"
            )

        return "\n\n---\n\n".join(parts) if parts else "(правила не загружены)"

    async def close(self) -> None:
        """Корректное закрытие HTTP-клиента."""
        await self._client.close()
        logger.info("KaratelAI клиент закрыт.")
