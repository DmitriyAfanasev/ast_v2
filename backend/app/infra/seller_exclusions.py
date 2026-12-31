"""Операции со списком продавцов в коротких транзакциях PostgreSQL."""

from uuid import UUID

from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.errors import EntityNotFound, StateConflict
from app.domain.seller_exclusions import SellerExclusion, SellerMatchType, seller_key
from app.infra.models.seller_exclusion import SellerExclusionRow


class PostgresSellerExclusions:
    """Открывает отдельную сессию для каждой операции со списком.

    :ivar _sessions: Фабрика сессий базы данных.
    """

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """Сохраняет фабрику короткоживущих сессий.

        :param sessions: Фабрика сессий базы данных.
        """
        self._sessions = sessions

    async def list(self) -> list[SellerExclusion]:
        """Возвращает сохранённые записи по нормализованному названию.

        :returns: Сохранённые исключения продавцов.
        """
        async with self._sessions() as session:
            rows = await session.scalars(
                select(SellerExclusionRow).order_by(SellerExclusionRow.normalized_name),
            )
            return [
                SellerExclusion(row.id, row.name, SellerMatchType(row.match_type)) for row in rows
            ]

    async def save(self, entry: SellerExclusion, *, create: bool) -> None:
        """Атомарно записывает название, сохраняя уникальность ключа.

        :param entry: Правило исключения продавца.
        :param create: Создавать ли отсутствующую запись.
        :raises EntityNotFound: Запись продавца не найдена.
        :raises StateConflict: Такой продавец уже есть в списке.
        """
        key = seller_key(entry.name)
        try:
            async with self._sessions.begin() as session:
                if create:
                    await session.execute(
                        insert(SellerExclusionRow).values(
                            id=entry.id,
                            name=entry.name,
                            normalized_name=key,
                            match_type=entry.match_type.value,
                        ),
                    )
                else:
                    found = await session.scalar(
                        update(SellerExclusionRow)
                        .where(SellerExclusionRow.id == entry.id)
                        .values(
                            name=entry.name,
                            normalized_name=key,
                            match_type=entry.match_type.value,
                        )
                        .returning(SellerExclusionRow.id),
                    )
                    if found is None:
                        raise EntityNotFound("Запись продавца не найдена")
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            raise StateConflict("Такой продавец уже есть в списке") from exc

    async def delete(self, entry_id: UUID) -> None:
        """Удаляет запись и сообщает об отсутствии указанного идентификатора.

        :param entry_id: Идентификатор элемента списка.
        :raises EntityNotFound: Запись продавца не найдена.
        """
        async with self._sessions.begin() as session:
            found = await session.scalar(
                delete(SellerExclusionRow)
                .where(SellerExclusionRow.id == entry_id)
                .returning(SellerExclusionRow.id),
            )
            if found is None:
                raise EntityNotFound("Запись продавца не найдена")
