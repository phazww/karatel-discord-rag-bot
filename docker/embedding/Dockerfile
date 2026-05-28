FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

# Torch CPU-only сначала (отдельный index-url)
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu

# Остальные зависимости (стандартный PyPI)
RUN pip install --no-cache-dir \
    flask \
    sentence-transformers \
    gunicorn

# Скрипт API
COPY server.py .

# Скачиваем модель при сборке (чтобы не качать при каждом запуске)
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('BAAI/bge-m3')"

EXPOSE 8080

# Healthcheck
HEALTHCHECK --interval=10s --timeout=5s --retries=3 \
    CMD curl -f http://localhost:8080/health || exit 1

# Запуск через gunicorn (1 worker — модель тяжёлая)
CMD ["gunicorn", "-w", "1", "-b", "0.0.0.0:8080", "--timeout", "600", "server:app"]
