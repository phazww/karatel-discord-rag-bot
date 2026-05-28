import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath('.'))

from database import init_db

async def init():
    try:
        await init_db()
        print("Database initialized successfully with Base.metadata.create_all.")
    except Exception as e:
        print(f"Error: {e}")

if __name__ == "__main__":
    asyncio.run(init())
