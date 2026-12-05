"""Настройки независимы от почтового процесса и его хранилища."""

import os

import asyncpg


def database_url() -> str:
    return os.getenv("QUOTE_DATABASE_URL", "postgresql://ast:ast@postgres:5432/ast")


def queue_url() -> str:
    return os.getenv("QUOTE_QUEUE_REDIS_URL", "redis://redis:6379/0")


def stream_name() -> str:
    return os.getenv("QUOTE_QUEUE_STREAM", "ast:queue:quotes")


async def pool() -> asyncpg.Pool:
    return await asyncpg.create_pool(database_url(), min_size=1, max_size=10)
