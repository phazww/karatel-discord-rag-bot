"""
Конфигурация приложения КарательБот.
Загрузка переменных окружения через pydantic-settings.
"""

from pydantic import Field, SecretStr, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Централизованная конфигурация из .env файла."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Discord ──────────────────────────────────────────────
    discord_token: SecretStr = Field(..., description="Токен Discord-бота")
    owner_id: int = Field(..., description="Discord ID владельца бота")
    allowed_guild_id: int = Field(
        ..., description="ID разрешённого Discord-сервера",
    )
    allowed_channel_id: int = Field(
        ..., description="ID канала 'Каратель' для работы бота",
    )
    ticket_category_id: int = Field(
        default=0, description="ID категории Discord для тикет-каналов",
    )

    # ── DeepSeek API ─────────────────────────────────────────
    deepseek_api_key: SecretStr = Field(..., description="API-ключ DeepSeek")
    deepseek_base_url: str = Field(
        default="https://api.deepseek.com/v1",
        description="Базовый URL для DeepSeek-совместимого API",
    )
    deepseek_model: str = Field(
        default="deepseek-chat",
        description="Модель DeepSeek для генерации ответов",
    )

    # ── PostgreSQL ───────────────────────────────────────────
    postgres_host: str = Field(default="localhost")
    postgres_port: int = Field(default=5432)
    postgres_user: str = Field(default="karatel")
    postgres_password: SecretStr = Field(...)
    postgres_db: str = Field(default="karatel_db")

    # ── Пулинг соединений ────────────────────────────────────
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=20, ge=0, le=200)
    db_pool_timeout: int = Field(default=30, ge=5)
    db_echo: bool = Field(default=False, description="Логирование SQL-запросов")

    # ── Лимиты ───────────────────────────────────────────────
    daily_token_limit_free: int = Field(
        default=30_000,
        description="Дневной лимит токенов для FREE (30 000)",
    )
    daily_token_limit_lite: int = Field(
        default=150_000,
        description="Дневной лимит токенов для LITE (150 000)",
    )
    daily_token_limit_pro: int = Field(
        default=500_000,
        description="Дневной лимит токенов для PRO (500 000)",
    )

    # ── Робокасса ────────────────────────────────────────────
    robokassa_merchant_id: str = "your_merchant_id"
    robokassa_pass1: str = "your_pass1"
    robokassa_pass2: str = "your_pass2"
    webhook_port: int = 8080

    # ── ID Ролей Discord ─────────────────────────────────────
    role_karatel_id: int | None = None
    role_lite_id: int | None = None
    role_pro_id: int | None = None

    # ── Доп. функции ─────────────────────────────────────────
    menu_image_url: str | None = None  # GIF/баннер в главном меню

    @computed_field  # type: ignore[prop-decorator]
    @property
    def database_url(self) -> str:
        """Асинхронный DSN для asyncpg."""
        password = self.postgres_password.get_secret_value()
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def database_url_sync(self) -> str:
        """Синхронный DSN для Alembic-миграций."""
        password = self.postgres_password.get_secret_value()
        return (
            f"postgresql+psycopg2://{self.postgres_user}:{password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )


# ── Синглтон конфигурации ────────────────────────────────────
_settings: Settings | None = None


def get_settings() -> Settings:
    """Ленивая инициализация и кэширование настроек."""
    global _settings  # noqa: PLW0603
    if _settings is None:
        _settings = Settings()  # type: ignore[call-arg]
    return _settings
