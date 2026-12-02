"""FastAPI dependencies backed by the Dishka request container."""

from dishka.integrations.fastapi import FromDishka, inject

from app.infra.auth import AuthStore
from app.infra.files import LocalFiles
from app.infra.postgres import PostgresQuotes


@inject
async def get_auth(auth: FromDishka[AuthStore]) -> AuthStore:
    return auth


@inject
async def get_repo(repo: FromDishka[PostgresQuotes]) -> PostgresQuotes:
    return repo


@inject
async def get_files(files: FromDishka[LocalFiles]) -> LocalFiles:
    return files
