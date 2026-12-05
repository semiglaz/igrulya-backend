import asyncio
from app.db import SessionLocal
from app.services.rbac import seed_rbac

async def main():
    async with SessionLocal() as db:
        await seed_rbac(db)
    print("RBAC roles and permissions seeded.")

if __name__ == "__main__":
    asyncio.run(main())
