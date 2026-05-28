"""
URL-маппинг форума Majestic RP для парсера.

Структура разведана через браузер (forum.majestic-rp.ru, XenForo 2).

ВАЖНО: URL организаций НЕ хардкодятся — они обнаруживаются динамически
через навигацию по форуму, т.к. каждый подфорум имеет уникальный числовой ID.

Обновлено: 2026-04-15
"""

from __future__ import annotations

from dataclasses import dataclass, field

# ── Базовый URL ──────────────────────────────────────────────

FORUM_BASE_URL: str = "https://forum.majestic-rp.ru"


# ── 18 серверов Majestic RP ──────────────────────────────────

@dataclass(frozen=True, slots=True)
class ServerConfig:
    """Конфигурация одного сервера Majestic RP."""
    name: str           # Название (New York, Detroit, ...)
    number: int         # Порядковый номер (1-18)
    category_id: int    # ID категории на форуме
    slug: str           # slug для якоря на главной
    gov_orgs_id: int    # ID раздела «Государственные организации» (уникален для сервера!)

    @property
    def category_url(self) -> str:
        """URL главной категории сервера на форуме."""
        return f"{FORUM_BASE_URL}/categories/{self.slug}.{self.category_id}/"

    @property
    def gov_orgs_url(self) -> str:
        """URL раздела Гос. организаций КОНКРЕТНОГО сервера."""
        return f"{FORUM_BASE_URL}/categories/gosudarstvennyye-organizatsii.{self.gov_orgs_id}/"

    @property
    def suffix(self) -> str:
        """Суффикс для URL организаций: '' для сервера 1, '2' для 2-го, и т.д."""
        return "" if self.number == 1 else str(self.number)


# Все 18 серверов (gov_orgs_id получены из форума 2026-04-15)
SERVERS: tuple[ServerConfig, ...] = (
    ServerConfig("New York",      1,  62,   "majestic-rp-new-york",      9),
    ServerConfig("Detroit",       2,  125,  "majestic-rp-detroit",       126),
    ServerConfig("Chicago",       3,  214,  "majestic-rp-chicago",       215),
    ServerConfig("San Francisco", 4,  277,  "majestic-rp-san-francisco", 278),
    ServerConfig("Atlanta",       5,  457,  "majestic-rp-atlanta",       458),
    ServerConfig("San Diego",     6,  507,  "majestic-rp-san-diego",     509),
    ServerConfig("Los Angeles",   7,  649,  "majestic-rp-los-angeles",   664),
    ServerConfig("Miami",         8,  728,  "majestic-rp-miami",         732),
    ServerConfig("Las Vegas",     9,  804,  "majestic-rp-las-vegas",     811),
    ServerConfig("Washington",    10, 878,  "majestic-rp-washington",    883),
    ServerConfig("Dallas",        11, 945,  "majestic-rp-dallas",        949),
    ServerConfig("Boston",        12, 1008, "majestic-rp-boston",         1012),
    ServerConfig("Houston",       13, 1081, "majestic-rp-houston",       1095),
    ServerConfig("Seattle",       14, 1141, "majestic-rp-seattle",       1158),
    ServerConfig("Phoenix",       15, 1204, "majestic-rp-phoenix",       1208),
    ServerConfig("Denver",        16, 1267, "majestic-rp-denver",        1271),
    ServerConfig("Portland",      17, 1329, "majestic-rp-portland",      1333),
    ServerConfig("Orlando",       18, 1396, "majestic-rp-orlando",       1400),
)

# Быстрый поиск по имени
SERVERS_BY_NAME: dict[str, ServerConfig] = {s.name: s for s in SERVERS}


# ── 8 государственных организаций ────────────────────────────
# Используем для ПОИСКА по имени на странице форума.
# URL обнаруживаются динамически через ForumScraper.find_subforum_url().

@dataclass(frozen=True, slots=True)
class OrganizationConfig:
    """Государственная организация."""
    name: str       # Полное название (для поиска на форуме)
    short: str      # Короткое название для БД (category)
    search_terms: tuple[str, ...]  # Подстроки для поиска подфорума

ORGANIZATIONS: tuple[OrganizationConfig, ...] = (
    OrganizationConfig("LSPD",   "LSPD",  ("LSPD", "Los-Santos Police", "Los Santos Police")),
    OrganizationConfig("EMS",    "EMS",   ("EMS", "Emergency Medical")),
    OrganizationConfig("SHPD",   "SHPD",  ("SHPD", "Sheriff", "LSCSD")),
    OrganizationConfig("GOV",    "GOV",   ("Government", "Правительство")),
    OrganizationConfig("WN",     "WN",    ("Weazel News",)),
    OrganizationConfig("FIB",    "FIB",   ("FIB", "Federal Investigation")),
    OrganizationConfig("SANG",   "SANG",  ("SANG", "National Guard")),
    OrganizationConfig("USSS",   "USSS",  ("USSS", "Secret Service")),
)

# Маппинг short → OrganizationConfig
ORGS_BY_SHORT: dict[str, OrganizationConfig] = {o.short: o for o in ORGANIZATIONS}


# ── Глобальные правила (для всех серверов) ───────────────────

@dataclass(frozen=True, slots=True)
class GlobalRuleConfig:
    """Конфигурация глобального раздела правил."""
    name: str
    url: str
    category: str   # common / criminal / government

GLOBAL_RULES: tuple[GlobalRuleConfig, ...] = (
    GlobalRuleConfig(
        "Общие серверные правила",
        f"{FORUM_BASE_URL}/forums/general-server-rules/",
        "common",
    ),
    GlobalRuleConfig(
        "Правила криминальных организаций",
        f"{FORUM_BASE_URL}/forums/rules-of-criminal-organizations/",
        "criminal",
    ),
    GlobalRuleConfig(
        "Правила государственных организаций",
        f"{FORUM_BASE_URL}/forums/rules-of-state-organizations/",
        "government",
    ),
)

# Дополнительные серверные правила (отдельная категория)
ADDITIONAL_RULES_URL: str = (
    f"{FORUM_BASE_URL}/categories/dopolnitel-nyye-servernyye-pravila.635/"
)


# ── Законодательная база ─────────────────────────────────────
# Названия раздела законов в правительстве (разные сервера именуют по-разному)
LAWS_SECTION_NAMES: tuple[str, ...] = (
    "Законодательная база",
    "Законодательная власть",
)

# Названия подфорумов с законами ВНУТРИ раздела
LAW_SUBFORUM_NAMES: tuple[str, ...] = (
    "Одобренные законопроекты",       # SF, Atlanta и др.
    "Нормативно-правовые акты",       # San Diego и др.
    "Кодексы",                        # Detroit
    "Законы",                         # Detroit
)

# ── Навигация по форуму ──────────────────────────────────────
# Названия секций для навигации вглубь форума
NAV_ORGANIZATIONS: str = "Организации"
NAV_GOV_ORGS: str = "Государственные организации"

# Секции внутри Government, где может прятаться USSS
GOV_INNER_SECTIONS: tuple[str, ...] = (
    "Исполнительная власть",
    "Министерства",
    "Министерство безопасности",
)
