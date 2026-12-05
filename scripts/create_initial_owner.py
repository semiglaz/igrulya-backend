import argparse
import asyncio
from getpass import getpass
from sqlalchemy import select
from app.db import SessionLocal
from app.models.entities import User
from app.services.rbac import create_initial_owner

def parse_args():
    parser = argparse.ArgumentParser(description="Create the first IGRULYA CRM owner account")
    parser.add_argument("--email", required=True)
    parser.add_argument("--phone")
    return parser.parse_args()

async def main():
    args = parse_args()
    password = getpass("Пароль владельца: ")
    confirm = getpass("Повторите пароль: ")
    if len(password) < 12:
        raise SystemExit("Пароль должен содержать не менее 12 символов")
    if password != confirm:
        raise SystemExit("Пароли не совпадают")
    async with SessionLocal() as db:
        existing = await db.scalar(select(User.id).where(User.email == args.email.lower()))
        if existing is not None:
            raise SystemExit("Пользователь с таким email уже существует. Не назначаю ему роль владельца автоматически.")
        await create_initial_owner(db, args.email, password, args.phone)
    print("Initial owner account created or already existed.")

if __name__ == "__main__":
    asyncio.run(main())
