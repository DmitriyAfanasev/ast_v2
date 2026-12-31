"""Совместное время жизни задач одной партии подбора."""

import asyncio
from collections.abc import Coroutine


async def gather_batch[YieldT, SendT, T](*operations: Coroutine[YieldT, SendT, T]) -> list[T]:
    """Выполняет партию параллельно и при сбое дожидается остановки остальных задач.

    :param operations: Корутины одной партии в требуемом порядке результатов.
    :returns: Результаты в порядке аргументов или пустой список для пустой партии.
    :raises asyncio.CancelledError: При отмене партии или одной из её задач.
    :raises Exception: Первое полученное исключение операции без обёртки.
    """
    tasks = [asyncio.create_task(operation) for operation in operations]
    try:
        return await asyncio.gather(*tasks)
    finally:
        if any(not task.done() for task in tasks):
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
