"""
Декларативные модели SQLAlchemy 2.0 для КарательБот.
Нормализованная структура: 6 таблиц вместо 18.
"""

from __future__ import annotations

import enum
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
)


# ── Base ─────────────────────────────────────────────────────


class Base(DeclarativeBase):
    """Базовый класс для всех моделей."""

    pass


# ── Enums ────────────────────────────────────────────────────


class TicketStatus(str, enum.Enum):
    """Статус тикета поддержки."""

    OPEN = "open"
    IN_PROGRESS = "in_progress"
    CLOSED = "closed"


class MessageRole(str, enum.Enum):
    """Роль отправителя сообщения."""

    USER = "user"
    BOT = "bot"
    SYSTEM = "system"


class DocType(str, enum.Enum):
    """Тип документа в базе знаний."""

    LAW = "law"
    CHARTER = "charter"
    SERVER_RULE = "server_rule"
    GLOBAL_RULE = "global_rule"


# ── Models ───────────────────────────────────────────────────


class User(Base):
    """
    Пользователь бота.
    PK — discord_id (BigInteger, т.к. Discord snowflake > 2^53).
    """

    __tablename__ = "users"

    discord_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False,
    )
    current_server: Mapped[str | None] = mapped_column(
        String(100), nullable=True, default=None,
        comment="Сервер, с которым пользователь сейчас взаимодействует",
    )
    current_ticket_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, default=None,
        comment="Активный тикет пользователя",
    )
    role_level: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1",
        comment="Уровень доступа: 1=FREE, 2=LITE, 3=PRO, 9=admin",
    )
    tokens_used_today: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0",
        comment="Количество использованных токенов за сегодня",
    )
    last_token_reset: Mapped[date] = mapped_column(
        Date, default=date.today, server_default=func.current_date(),
        comment="Дата последнего сброса счётчика токенов",
    )
    has_agreed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false",
        comment="Принял ли пользователь соглашение (ТЗ §3.1)",
    )
    ticket_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0",
        comment="Счётчик тикетов для нумерации 'Обращение №N'",
    )
    subscription_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None,
        comment="Дата окончания платной подписки (LITE/PRO)",
    )
    tickets_opened_today: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0",
        comment="Количество открытых тикетов за сегодня (лимит 3 для FREE)",
    )

    # ── Relationships ────────────────────────────────────────
    tickets: Mapped[list[Ticket]] = relationship(
        back_populates="user",
        lazy="selectin",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<User discord_id={self.discord_id} role={self.role_level}>"


class Ticket(Base):
    """
    Тикет (сессия диалога пользователя с ботом).
    PK — строковый UUID/slug для удобства отображения.
    """

    __tablename__ = "tickets"

    ticket_id: Mapped[str] = mapped_column(
        String(64), primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.discord_id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    server: Mapped[str] = mapped_column(
        String(100), nullable=False, index=True,
        comment="Имя сервера, к которому относится тикет",
    )
    status: Mapped[TicketStatus] = mapped_column(
        Enum(TicketStatus, name="ticket_status", native_enum=False),
        default=TicketStatus.OPEN,
        server_default=TicketStatus.OPEN.value,
        index=True,
    )
    display_name: Mapped[str | None] = mapped_column(
        String(200), nullable=True, default=None,
        comment="Отображаемое имя: 'Обращение №42 от 08.04.2026'",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None,
    )
    last_activity: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="Время последней активности для 30-мин таймаута (ТЗ §6)",
    )
    added_docs_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0",
        comment="Количество загруженных доп. документов/вложений (макс 10)",
    )
    added_chars_total: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0",
        comment="Суммарный объем загруженного текста (макс 50000)",
    )
    channel_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, default=None,
        comment="ID Discord-канала тикета (тикет-каналы)",
    )

    # ── Relationships ────────────────────────────────────────
    user: Mapped[User] = relationship(back_populates="tickets")
    messages: Mapped[list[Message]] = relationship(
        back_populates="ticket",
        lazy="selectin",
        cascade="all, delete-orphan",
        order_by="Message.timestamp",
    )

    def __repr__(self) -> str:
        return f"<Ticket {self.ticket_id} status={self.status.value}>"


class Message(Base):
    """
    Сообщение внутри тикета — хранит историю диалога для RAG-контекста.
    """

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True,
    )
    ticket_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tickets.ticket_id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    role: Mapped[MessageRole] = mapped_column(
        Enum(MessageRole, name="message_role", native_enum=False),
        nullable=False,
    )
    content: Mapped[str] = mapped_column(
        Text, nullable=False,
    )
    attached_context: Mapped[str | None] = mapped_column(
        Text, nullable=True, default=None,
        comment="Дополнительный RAG-контекст, прикреплённый к сообщению",
    )
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        index=True,
    )

    # ── Relationships ────────────────────────────────────────
    ticket: Mapped[Ticket] = relationship(back_populates="messages")

    def __repr__(self) -> str:
        return f"<Message id={self.id} role={self.role.value}>"


class Document(Base):
    """
    Объединённая таблица знаний (законы, уставы, правила).
    server_name=NULL → глобальный документ.
    """

    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True,
    )
    server_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True, default=None, index=True,
        comment="NULL = глобальный документ, иначе — привязан к серверу",
    )
    doc_type: Mapped[DocType] = mapped_column(
        Enum(DocType, name="doc_type", native_enum=False),
        nullable=False, index=True,
    )
    category: Mapped[str | None] = mapped_column(
        String(200), nullable=True, default=None,
        comment="Категория (напр. для глобальных правил)",
    )
    title: Mapped[str] = mapped_column(
        String(500), nullable=False,
    )
    content: Mapped[str] = mapped_column(
        Text, nullable=False,
    )
    url: Mapped[str | None] = mapped_column(
        String(2048), nullable=True, default=None,
        comment="Источник документа",
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    def __repr__(self) -> str:
        return f"<Document id={self.id} type={self.doc_type.value} title='{self.title[:30]}'>"


class DocumentChunk(Base):
    """
    Чанк документа с embedding-вектором для семантического поиска.
    Создаётся при индексации документов.
    """

    __tablename__ = "document_chunks"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True,
    )
    document_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False, index=True,
        comment="FK к документу-источнику",
    )
    chunk_index: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0,
        comment="Порядковый номер чанка в документе",
    )
    content: Mapped[str] = mapped_column(
        Text, nullable=False,
        comment="Текст чанка",
    )
    # Embedding хранится как JSON (list[float]).
    # На продакшне с pgvector — заменить на Vector(384).
    embedding: Mapped[str | None] = mapped_column(
        Text, nullable=True,
        comment="JSON-сериализованный embedding вектор",
    )
    # Денормализованные поля для быстрой фильтрации
    doc_type: Mapped[str] = mapped_column(
        String(20), nullable=False, index=True,
        comment="Тип документа (LAW, CHARTER, ...)",
    )
    server_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True, index=True,
        comment="Сервер (NULL = глобальный)",
    )
    title: Mapped[str] = mapped_column(
        String(500), nullable=False,
        comment="Заголовок документа-источника",
    )

    def __repr__(self) -> str:
        return f"<DocumentChunk id={self.id} doc={self.document_id} idx={self.chunk_index}>"


class Article(Base):
    """
    Индекс статей — прямой lookup по номеру.
    Парсится из documents.content через regex.
    """

    __tablename__ = "articles"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True,
    )
    document_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    doc_title: Mapped[str] = mapped_column(
        String(500), nullable=False,
        comment="Название документа-источника",
    )
    doc_type: Mapped[str] = mapped_column(
        String(20), nullable=False, index=True,
    )
    server_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True, index=True,
    )
    article_number: Mapped[str] = mapped_column(
        String(20), nullable=False, index=True,
        comment="Номер статьи: '6.1', '16.3', '105' и т.д.",
    )
    article_title: Mapped[str | None] = mapped_column(
        String(500), nullable=True,
        comment="Название статьи (если есть)",
    )
    full_text: Mapped[str] = mapped_column(
        Text, nullable=False,
        comment="Полный текст статьи",
    )

    def __repr__(self) -> str:
        return f"<Article {self.article_number} '{self.doc_title[:30]}'>"


class ParsedUrl(Base):
    """
    Реестр распарсенных URL для отслеживания изменений контента.
    """

    __tablename__ = "parsed_urls"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True,
    )
    source_type: Mapped[str] = mapped_column(
        String(50), nullable=False,
        comment="Тип источника (web, google_doc, vk и т.д.)",
    )
    server: Mapped[str] = mapped_column(
        String(100), nullable=False, index=True,
    )
    url: Mapped[str] = mapped_column(
        String(2048), nullable=False, unique=True,
    )
    title: Mapped[str | None] = mapped_column(
        String(500), nullable=True, default=None,
    )
    first_parsed: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    last_parsed: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
    content_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, default=None,
        comment="SHA-256 хэш контента для детекции изменений",
    )

    def __repr__(self) -> str:
        return f"<ParsedUrl id={self.id} url='{self.url[:40]}'>"


class AdPool(Base):
    """
    Пул рекламных вставок для монетизации.
    """

    __tablename__ = "ad_pool"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True,
    )
    ad_text: Mapped[str] = mapped_column(
        String(100), nullable=False,
        comment="Текст рекламного объявления (до 100 символов)",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true",
    )

    def __repr__(self) -> str:
        return f"<AdPool id={self.id} active={self.is_active}>"


class CustomParseUrl(Base):
    """
    Кастомный URL для парсинга — управляется через Discord-команды.
    Клиент может добавлять ссылки на темы форума для включения в RAG.
    """

    __tablename__ = "custom_parse_urls"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True,
    )
    url: Mapped[str] = mapped_column(
        String(512), nullable=False, unique=True,
        comment="URL темы на форуме",
    )
    server_name: Mapped[str | None] = mapped_column(
        String(50), nullable=True, default=None,
        comment="Сервер (NULL = все серверы)",
    )
    doc_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default="law",
        comment="Тип документа: law, charter, server_rule, global_rule",
    )
    category: Mapped[str | None] = mapped_column(
        String(20), nullable=True, default=None,
        comment="Категория: GOV, LSPD, EMS и т.д.",
    )
    title_override: Mapped[str | None] = mapped_column(
        String(300), nullable=True, default=None,
        comment="Пользовательское название (если не парсить заголовок)",
    )
    added_by: Mapped[int] = mapped_column(
        BigInteger, nullable=False,
        comment="Discord ID того, кто добавил",
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(),
    )
    last_parsed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true",
    )

    def __repr__(self) -> str:
        return f"<CustomParseUrl id={self.id} url={self.url[:50]}>"
