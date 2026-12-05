import argparse
import asyncio
from sqlalchemy import select
from app.db import SessionLocal
from app.models.entities import Warehouse

def parse_args():
    parser = argparse.ArgumentParser(description="Create the initial IGRULYA warehouse")
    parser.add_argument("--name", required=True, help="Warehouse display name")
    parser.add_argument("--code", required=True, help="Unique warehouse code")
    return parser.parse_args()

async def main():
    args = parse_args()
    async with SessionLocal() as db:
        active = (await db.execute(select(Warehouse).where(Warehouse.is_active.is_(True)))).scalars().all()
        if active:
            raise SystemExit(f"Active warehouse already exists: {len(active)}. No changes made.")
        existing = await db.scalar(select(Warehouse).where(Warehouse.code == args.code))
        if existing:
            raise SystemExit("Warehouse code already exists. No changes made.")
        db.add(Warehouse(name=args.name.strip(), code=args.code.strip(), is_active=True))
        await db.commit()
    print("Initial warehouse created.")

if __name__ == "__main__":
    asyncio.run(main())
