import asyncio
from app.db import SessionLocal
from app.services.orders import expire_reservations

async def main():
    async with SessionLocal() as db:
        count = await expire_reservations(db)
    print(f"Expired reservations released: {count}")

if __name__ == "__main__":
    asyncio.run(main())
