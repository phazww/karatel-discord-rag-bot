FROM python:3.13-slim

# Системные зависимости для Playwright + Tesseract
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-rus \
    libnss3 \
    libatk-bridge2.0-0 \
    libdrm2 \
    libxkbcommon0 \
    libgbm1 \
    libasound2 \
    libpango-1.0-0 \
    libcairo2 \
    libcups2 \
    libxrandr2 \
    libxdamage1 \
    libxcomposite1 \
    fonts-liberation \
    fonts-noto \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python-зависимости (кешируются Docker-слоем)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Установка браузеров Playwright
RUN python -m playwright install chromium --with-deps

# Копируем проект
COPY . .

# Создаём пустые лог-файлы (для volumes)
RUN touch /app/karatel.log /app/parse_all.log

# Healthcheck — проверяем что процесс Python жив
HEALTHCHECK --interval=30s --timeout=10s --retries=3 \
    CMD pgrep -f "python -m bot.core" || exit 1

CMD ["python", "-m", "bot.core"]
