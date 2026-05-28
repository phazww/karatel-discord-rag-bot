import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath('.'))

from database import get_engine, get_session_factory
from models import AdPool

async def populate():
    factory = get_session_factory()
    async with factory() as session:
        # Проверяем, есть ли уже записи
        from sqlalchemy import select
        res = await session.execute(select(AdPool))
        existing_ads = res.scalars().all()
        
        if existing_ads:
            print(f"AdPool already contains {len(existing_ads)} rows. Skipping population.")
            return

        # Добавляем 8 стартовых строк (максимум 100 символов каждая)
        starter_ads = [
            "🏆 Купи премиум подписку на месяц и играй с комфортом!",
            "🚗 Новый автосалон премиум класса открыт на сервере!",
            "👔 Вступай в мэрию — стань частью гос. аппарата!",
            "🔫 Лучшие цены на броню и патроны у байкеров!",
            "💎 Промокод KARATEL даст тебе уникальные бонусы при старте!",
            "⚖️ Проблемы с законом? Закажи лучшего адвоката в штате!",
            "🍔 Сеть закусочных BurgerShot ищет новых сотрудников!",
            "🏢 Сдаём в аренду офисные помещения в центре Los Santos."
        ]
        
        for text in starter_ads:
            session.add(AdPool(ad_text=text[:100], is_active=True))
        
        await session.commit()
        print("Successfully added 8 starter ads to AdPool.")

if __name__ == "__main__":
    asyncio.run(populate())
