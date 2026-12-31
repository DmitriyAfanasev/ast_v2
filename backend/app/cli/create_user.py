"""Create an approved account: python -m app.cli.create_user EMAIL."""

import argparse
import asyncio
import getpass

from dishka import make_async_container

from app.accounts.errors import AccountAlreadyExists
from app.accounts.ports import AccountAdministration
from app.core.security import normalize_email
from app.infra.container import ApplicationProvider


async def create(email: str, password: str) -> None:
    """Создаёт пользователя через адаптер текущей сессии БД.

    :param email: Адрес электронной почты.
    :param password: Пароль для проверки учётных данных.
    """
    container = make_async_container(ApplicationProvider())
    try:
        async with container() as scope:
            auth = await scope.get(AccountAdministration)
            await auth.create_user(email, password)
    finally:
        await container.close()


def main() -> None:
    """Проверяет аргументы и создаёт учётную запись."""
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
    except AccountAlreadyExists:
        parser.error("Пользователь с таким email уже существует")
    print("Пользователь создан.")


if __name__ == "__main__":
    main()
