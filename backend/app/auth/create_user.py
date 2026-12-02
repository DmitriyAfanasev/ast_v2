"""Create an approved account: python -m app.auth.create_user EMAIL."""

import argparse
import asyncio
import getpass

import asyncpg

from app.auth.service import AuthStore, normalize_email
from app.infra.postgres import PostgresQuotes
from app.infra.runtime import pool


async def create(email: str, password: str):
    db = await pool()
    try:
        await PostgresQuotes(db).migrate()
        await AuthStore(db).create_user(email, password)
    finally:
        await db.close()


def main():
    parser = argparse.ArgumentParser(description="Создать пользователя приложения")
    parser.add_argument("email")
    args = parser.parse_args()
    email = normalize_email(args.email)
    if len(email) > 254 or email.count("@") != 1 or any(c.isspace() for c in email):
        parser.error("Укажите корректный email")
    password = getpass.getpass("Пароль (не менее 12 символов): ")
    if len(password) < 12 or len(password) > 1024:
        parser.error("Длина пароля должна быть от 12 до 1024 символов")
    if password != getpass.getpass("Повторите пароль: "):
        parser.error("Пароли не совпадают")
    try:
        asyncio.run(create(email, password))
    except asyncpg.UniqueViolationError:
        parser.error("Пользователь с таким email уже существует")
    print("Пользователь создан.")


if __name__ == "__main__":
    main()
