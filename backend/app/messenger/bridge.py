"""Одноразовое подключение браузера и доставка команд без повторной отправки."""

import asyncio
from dataclasses import dataclass, field
from secrets import token_urlsafe
from time import monotonic
from uuid import UUID, uuid4

from app.domain.errors import AccessDenied, StateConflict

PAIR_SECONDS = 180
POLL_SECONDS = 12
OFFLINE_SECONDS = 50
COMMAND_SECONDS = 32


@dataclass(frozen=True)
class Job[RequestT]:
    """Содержит непрозрачный идентификатор и команду одного оператора."""

    id: UUID
    command: RequestT = field(repr=False)


@dataclass
class _Channel[RequestT, ResultT]:
    """Связывает один экземпляр браузера с одним администратором до потери связи."""

    token: str = field(repr=False)
    seen: float = field(default_factory=monotonic)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    job: Job[RequestT] | None = None
    answer: asyncio.Future[ResultT] | None = None

    def stop(self) -> None:
        """Снимает ожидание ответа и освобождает ожидающий браузер."""
        if self.answer and not self.answer.done():
            self.answer.set_exception(StateConflict("Связь с браузером прервана"))
        self.ready.set()


class BrowserBridge[RequestT, ResultT]:
    """Передаёт операции одному браузеру без хранения истории в БД или очереди."""

    def __init__(self) -> None:
        """Создаёт реестр активных подключений для одного цикла событий API."""
        self.codes: dict[str, tuple[UUID, float]] = {}
        self.channels: dict[UUID, _Channel[RequestT, ResultT]] = {}

    def connected(self, owner: UUID) -> bool:
        """Считает пропавший браузер отключённым после истечения срока ожидания."""
        channel = self.channels.get(owner)
        if channel and monotonic() - channel.seen > OFFLINE_SECONDS:
            self.disconnect(owner)
            return False
        return channel is not None

    def disconnect(self, owner: UUID) -> None:
        """Отзывает код и текущий ключ владельца, повторный вызов безопасен."""
        self.codes = {
            key: value
            for key, value in self.codes.items()
            if value[0] != owner and value[1] > monotonic()
        }
        if channel := self.channels.pop(owner, None):
            channel.stop()

    def issue(self, owner: UUID) -> str:
        """Заменяет предыдущий код привязки, не вытесняя работающий браузер."""
        if self.connected(owner):
            raise StateConflict("Сначала отключите текущий браузер")
        self.disconnect(owner)
        code = token_urlsafe(24)
        self.codes[code] = (owner, monotonic() + PAIR_SECONDS)
        return code

    def claim(self, code: str) -> tuple[UUID, str]:
        """Обменивает одноразовый код на ключ только для получения и завершения заданий."""
        pair = self.codes.pop(code, None)
        if not pair or pair[1] <= monotonic():
            raise AccessDenied("Запросите новый код в разделе «Переписка»")
        owner = pair[0]
        channel: _Channel[RequestT, ResultT] = _Channel(token_urlsafe(32))
        self.channels[owner] = channel
        return owner, channel.token

    def _authorize(self, token: str) -> _Channel[RequestT, ResultT]:
        """Проверяет действительность ключа до передачи данных."""
        for owner, channel in self.channels.items():
            if channel.token == token:
                if self.connected(owner):
                    channel.seen = monotonic()
                    return channel
                break
        raise AccessDenied("Подключение завершено")

    async def take(self, token: str) -> Job[RequestT] | None:
        """Ожидает команду ограниченное время и выдаёт её только один раз."""
        channel = self._authorize(token)
        try:
            async with asyncio.timeout(POLL_SECONDS):
                await channel.ready.wait()
        except TimeoutError:
            return None
        self._authorize(token)
        if not channel.ready.is_set():
            return None
        channel.ready.clear()
        return channel.job

    def finish(
        self,
        token: str,
        job_id: UUID,
        result: ResultT,
    ) -> None:
        """Игнорирует запоздалый результат и повтор уже принятого ответа."""
        channel = self._authorize(token)
        if channel.job and channel.job.id == job_id and channel.answer:
            if not channel.answer.done() and not channel.ready.is_set():
                channel.answer.set_result(result)

    async def execute(self, owner: UUID, command: RequestT) -> ResultT:
        """Ожидает результат операции без повтора при неясном исходе отправки."""
        if not self.connected(owner):
            raise StateConflict("Подключите браузер")
        channel = self.channels[owner]
        if channel.job:
            raise StateConflict("Дождитесь завершения текущего действия")
        channel.job = Job(uuid4(), command)
        channel.answer = asyncio.get_running_loop().create_future()
        channel.ready.set()
        try:
            async with asyncio.timeout(COMMAND_SECONDS):
                return await channel.answer
        except TimeoutError as exc:
            raise StateConflict(
                "Браузер не ответил. Проверьте переписку на площадке перед повтором.",
            ) from exc
        finally:
            channel.job = channel.answer = None
            channel.ready.clear()
