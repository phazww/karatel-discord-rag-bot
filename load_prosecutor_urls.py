"""Скрипт для массовой загрузки URL прокуратуры в custom_parse_urls."""
import asyncio
import sys
sys.path.insert(0, ".")

URLS = [
    # New York
    ("https://forum.majestic-rp.ru/threads/justice-reglament-podachi-obrashchenii-v-prokuraturu-shtata-san-andreas.2969732/", "New York", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/justice-vnutrennii-ustav-ofisa-general-nogo-prokurora-shtata-san-andreas.3078419/", "New York", "charter", "GOV", "Устав прокурора"),
    # Detroit
    ("https://forum.majestic-rp.ru/threads/pravila-i-forma-podachi-obrashchenii-v-ofis-general-nogo-prokurora.3100142/", "Detroit", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-deyatel-nosti-ofisa-general-nogo-prokurora.2001165/", "Detroit", "law", "GOV", "Закон о прокуратуре"),
    # Chicago
    ("https://forum.majestic-rp.ru/threads/sistema-obrashchenii-k-general-nomu-prokuroru.508989/", "Chicago", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/konstitutsionnyi-zakon-o-prokurature-shtata-san-andreas.842552/", "Chicago", "law", "GOV", "Закон о прокуратуре"),
    # Las Vegas
    ("https://forum.majestic-rp.ru/threads/polozheniye-ob-obrashcheniyakh-v-prokuraturu-shtata-san-andreas.3098381/", "Las Vegas", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-statuse-prokuratury-shtata-san-andreas.1235504/", "Las Vegas", "law", "GOV", "Закон о прокуратуре"),
    # San Francisco
    ("https://forum.majestic-rp.ru/threads/reglament-podachi-obrashchenii-v-prokuraturu.1983984/", "San Francisco", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-statuse-prokuratury.1936277/", "San Francisco", "law", "GOV", "Закон о прокуратуре"),
    # Atlanta
    ("https://forum.majestic-rp.ru/threads/government-sistema-obrashchenii-v-prokuraturu-shtata-san-andreas.2212550/", "Atlanta", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-statuse-prokuratury-shtata-sa.2306978/", "Atlanta", "law", "GOV", "Закон о прокуратуре"),
    # San Diego
    ("https://forum.majestic-rp.ru/threads/pravila-podachi-zayavleniya-v-prokuraturu.3030048/", "San Diego", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-deyatel-nosti-ofisa-general-nogo-prokurora-ogp.2945942/", "San Diego", "law", "GOV", "Закон о прокуратуре"),
    # Los Angeles
    ("https://forum.majestic-rp.ru/threads/government-pravila-i-forma-podachi-obrashcheniya-v-ofis-general-nogo-prokurora.3052622/", "Los Angeles", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-deyatel-nosti-ofisa-general-nogo-prokurora.3063366/", "Los Angeles", "law", "GOV", "Закон о прокуратуре"),
    # Miami
    ("https://forum.majestic-rp.ru/threads/government-reglament-podachi-obrashchenii-v-ofis-general-nogo-prokurora.3141794/", "Miami", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-prokurature.2965984/", "Miami", "law", "GOV", "Закон о прокуратуре"),
    # Washington
    ("https://forum.majestic-rp.ru/threads/reglament-podachi-i-rassmotreniya-obrashchenii-i-khodataistv-v-ofis-general-nogo-prokurora-shtata-san-andreas.3070215/", "Washington", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-deyatel-nosti-ofisa-general-nogo-prokurora-shtata-san-andreas.2271854/", "Washington", "law", "GOV", "Закон о прокуратуре"),
    # Dallas
    ("https://forum.majestic-rp.ru/threads/reglament-podachi-i-poryadka-rassmotreniya-obrashchenii-i-khodataistv-v-ofis-general-nogo-prokurora.2833293/", "Dallas", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-ob-ofise-general-nogo-prokurora-shtata-san-andreas.2639451/", "Dallas", "law", "GOV", "Закон о прокуратуре"),
    # Boston
    ("https://forum.majestic-rp.ru/threads/reglament-i-forma-podachi-obrashchenii-v-prokuraturu.3157348/", "Boston", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/konstitutsionnyi-zakon-o-deyatel-nosti-ofisa-general-nogo-prokurora-shtata-san-andreas.3005239/", "Boston", "law", "GOV", "Закон о прокуратуре"),
    # Houston
    ("https://forum.majestic-rp.ru/threads/reglament-podachi-obrashchenii-v-ofis-general-nogo-prokurora-shtata-san-andreas.3055639/", "Houston", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-deyatel-nosti-ofisa-general-nogo-prokurora-shtata-san-andreas.3057601/", "Houston", "law", "GOV", "Закон о прокуратуре"),
    # Seattle
    ("https://forum.majestic-rp.ru/threads/reglament-podachi-obrashchenii-v-prokuraturu-shtata-san-andreas.2711482/", "Seattle", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-ministerstve-yustitsii-i-prokurature-shtata-san-andreas.2893674/", "Seattle", "law", "GOV", "Закон о прокуратуре"),
    # Phoenix
    ("https://forum.majestic-rp.ru/threads/reglament-podachi-obrashchenii-v-ofis-general-nogo-prokurora-shtata-san-andreas.3150597/", "Phoenix", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-deyatel-nosti-ofisa-general-nogo-prokurora-shtata-san-andreas.2922219/", "Phoenix", "law", "GOV", "Закон о прокуратуре"),
    # Denver
    ("https://forum.majestic-rp.ru/threads/reglament-podachi-obrashchenii-v-ofis-general-nogo-prokurora-shtata-san-andreas.3105263/", "Denver", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-deyatel-nosti-ofisa-general-nogo-prokurora-shtata-san-andreas.2997113/", "Denver", "law", "GOV", "Закон о прокуратуре"),
    # Portland
    ("https://forum.majestic-rp.ru/threads/reglament-podachi-obrashchenii-v-ofis-general-nogo-prokurora-shtata-san-andreas.3072387/", "Portland", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/vnutrennii-ustav-ofisa-general-nogo-prokurora-shtata-san-andreas.2901017/", "Portland", "charter", "GOV", "Устав прокурора"),
    # Orlando
    ("https://forum.majestic-rp.ru/threads/reglament-podachi-obrashchenii-v-ofis-general-nogo-prokurora-shtata-san-andreas.3036601/", "Orlando", "law", "GOV", "Регламент прокуратуры"),
    ("https://forum.majestic-rp.ru/threads/zakon-o-deyatel-nosti-ofisa-general-nogo-prokurora-shtata-san-andreas.3036034/", "Orlando", "law", "GOV", "Закон о прокуратуре"),
]


async def main():
    from database import get_session_factory, init_db
    from models import CustomParseUrl
    from sqlalchemy import select

    await init_db()
    factory = get_session_factory()

    added = 0
    skipped = 0

    async with factory() as session:
        for url, server, doc_type, category, title in URLS:
            existing = await session.execute(
                select(CustomParseUrl).where(CustomParseUrl.url == url)
            )
            if existing.scalar_one_or_none():
                skipped += 1
                continue

            entry = CustomParseUrl(
                url=url,
                server_name=server,
                doc_type=doc_type,
                category=category,
                title_override=title,
                added_by=0,  # system
            )
            session.add(entry)
            added += 1

        await session.commit()

    print(f"Добавлено: {added}, пропущено (дубли): {skipped}")


if __name__ == "__main__":
    asyncio.run(main())
