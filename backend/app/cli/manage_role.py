"""Grant or revoke a role: python -m app.cli.manage_role grant EMAIL admin."""

import argparse
import asyncio

from dishka import make_async_container

from app.accounts.ports import AccountAdministration
from app.infra.container import ApplicationProvider


async def update(action: str, email: str, role: str) -> None:
    """Назначает или отзывает роль через адаптер текущей сессии БД.

    :param action: Действие оператора.
    :param email: Адрес электронной почты.
    :param role: Роль пользователя.
    """
    container = make_async_container(ApplicationProvider())
    try:
        async with container() as scope:
            auth = await scope.get(AccountAdministration)
            await auth.set_role(email, role, action == "grant")
    finally:
        await container.close()


def main() -> None:
    """Обрабатывает аргументы команды управления ролями."""
    parser = argparse.ArgumentParser(description="Назначить или отозвать роль пользователя")
    parser.add_argument("action", choices=("grant", "revoke"))
    parser.add_argument("email")
    parser.add_argument("role")
    args = parser.parse_args()
    try:
        asyncio.run(update(args.action, args.email, args.role))
    except ValueError as error:
        parser.error(str(error))
    print("Роль обновлена.")


if __name__ == "__main__":
    main()
