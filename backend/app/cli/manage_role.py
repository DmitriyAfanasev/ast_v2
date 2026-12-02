"""Grant or revoke a role: python -m app.cli.manage_role grant EMAIL admin."""

import argparse
import asyncio

from app.infra.auth import AuthStore
from app.infra.database import create_engine
from app.infra.runtime import pool


async def update(action: str, email: str, role: str):
    db = await pool()
    engine = create_engine()
    try:
        await AuthStore(db, engine).set_role(email, role, action == "grant")
    finally:
        await engine.dispose()
        await db.close()


def main():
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
