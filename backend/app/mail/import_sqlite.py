"""One-time import of the stopped SQLite mail worker's state into PostgreSQL."""

import argparse
import asyncio
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import get_settings
from app.infra.postgres import PostgresQuotes
from app.infra.runtime import pool


def read_snapshot(path: Path) -> dict:
    path = path.resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"cursor", "messages"} <= tables:
            raise ValueError("В SQLite не найдены таблицы состояния почты")
        cursor = db.execute("SELECT validity, uid FROM cursor WHERE id=1").fetchone()
        messages = db.execute("SELECT message_id, uid, status FROM messages").fetchall()
        outgoing = (
            db.execute(
                "SELECT message_id, uid, validity, message, state, attempts, next_attempt FROM pending_outgoing"
            ).fetchall()
            if "pending_outgoing" in tables
            else []
        )
        flags = (
            db.execute("SELECT validity, uid FROM pending_read_flags").fetchall()
            if "pending_read_flags" in tables
            else []
        )
        copies = (
            db.execute("SELECT message_id, message FROM pending_sent_copies").fetchall()
            if "pending_sent_copies" in tables
            else []
        )
        return {
            "cursor": cursor,
            "messages": messages,
            "outgoing": outgoing,
            "flags": flags,
            "copies": copies,
        }


async def import_state(db, mailbox: str, snapshot: dict) -> dict[str, int]:
    mailbox = mailbox.strip().casefold()
    if not mailbox:
        raise ValueError("Не настроен MAIL_ADDRESS")
    async with db.acquire() as connection, connection.transaction():
        locked = await connection.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
            "ast-mail-worker:" + mailbox,
        )
        if not locked:
            raise RuntimeError("Почтовый воркер PostgreSQL запущен; остановите его перед импортом")
        exists = await connection.fetchval(
            """SELECT
            EXISTS(SELECT 1 FROM mail_cursors WHERE mailbox=$1) OR
            EXISTS(SELECT 1 FROM mail_messages WHERE mailbox=$1) OR
            EXISTS(SELECT 1 FROM mail_pending_outgoing WHERE mailbox=$1) OR
            EXISTS(SELECT 1 FROM mail_pending_read_flags WHERE mailbox=$1) OR
            EXISTS(SELECT 1 FROM mail_pending_sent_copies WHERE mailbox=$1)""",
            mailbox,
        )
        if exists:
            raise RuntimeError("Состояние этого ящика в PostgreSQL уже существует; импорт отменён")
        cursor = snapshot["cursor"]
        await connection.execute(
            "INSERT INTO mail_cursors(mailbox,validity,uid) VALUES($1,$2,$3)",
            mailbox,
            cursor[0] if cursor else None,
            cursor[1] if cursor else None,
        )
        if snapshot["messages"]:
            await connection.executemany(
                "INSERT INTO mail_messages(mailbox,message_id,uid,status,category) VALUES($1,$2,$3,$4,$5)",
                [
                    (
                        mailbox,
                        message_id,
                        uid,
                        status,
                        "request"
                        if status in ("sent", "queued")
                        else "other"
                        if status == "ignored_other"
                        else "uncertain"
                        if status in ("classification_uncertain", "invalid_message")
                        else None,
                    )
                    for message_id, uid, status in snapshot["messages"]
                ],
            )
        if snapshot["outgoing"]:
            await connection.executemany(
                """INSERT INTO mail_pending_outgoing
                   (mailbox,message_id,uid,validity,message,state,attempts,next_attempt)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",
                [
                    (
                        mailbox,
                        message_id,
                        uid,
                        validity,
                        bytes(raw),
                        state,
                        attempts,
                        datetime.fromtimestamp(next_attempt, UTC),
                    )
                    for message_id, uid, validity, raw, state, attempts, next_attempt in snapshot[
                        "outgoing"
                    ]
                ],
            )
        if snapshot["flags"]:
            await connection.executemany(
                "INSERT INTO mail_pending_read_flags(mailbox,validity,uid) VALUES($1,$2,$3)",
                [(mailbox, validity, uid) for validity, uid in snapshot["flags"]],
            )
        if snapshot["copies"]:
            await connection.executemany(
                "INSERT INTO mail_pending_sent_copies(mailbox,message_id,message) VALUES($1,$2,$3)",
                [(mailbox, message_id, bytes(raw)) for message_id, raw in snapshot["copies"]],
            )
    return {key: len(snapshot[key]) for key in ("messages", "outgoing", "flags", "copies")}


async def run(path: Path) -> dict[str, int]:
    snapshot = read_snapshot(path)
    db = await pool()
    try:
        await PostgresQuotes(db).migrate()
        return await import_state(db, get_settings().mail_address, snapshot)
    finally:
        await db.close()


def main():
    parser = argparse.ArgumentParser(
        description="Импорт состояния SQLite; почтовый воркер должен быть остановлен"
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=Path(os.environ.get("LEASING_STATE_PATH", "/data/documents/leasing.sqlite3")),
    )
    args = parser.parse_args()
    try:
        counts = asyncio.run(run(args.path))
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        parser.error(str(error))
    print("Состояние перенесено:", counts)


if __name__ == "__main__":
    main()
