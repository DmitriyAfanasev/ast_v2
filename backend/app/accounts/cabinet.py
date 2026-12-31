"""Сценарии личного кабинета без зависимости от протокола мессенджера."""

from dataclasses import replace
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.accounts.address import InvalidAddress, verification_address
from app.accounts.bot_views import (
    CANCEL,
    FIELDS,
    HOME,
    MAIN,
    WELCOME_KEYS,
    Button,
    Connections,
    Rows,
    Screen,
    Step,
    card,
    history_view,
    identifier,
    price,
    profile_view,
)
from app.accounts.channels import WELCOME, Accounts, Chat, Member
from app.accounts.errors import VerificationSendLimit, VerificationUnavailable
from app.accounts.ports import AccountProfiles
from app.accounts.profile_fields import (
    normalize_max_contact,
    normalize_name,
    normalize_phone,
    normalize_telegram,
)
from app.domain.errors import InvalidInput, InvalidListing
from app.quotes.links import resolve_link
from app.quotes.models import Quote, QuoteBranding, Status
from app.quotes.ports import Files
from app.quotes.quota import DAILY_QUOTE_LIMIT, QuoteQuotaExceeded
from app.quotes.user_ports import UserQuotes


class Dialog(Protocol):
    """Описывает данные диалогов и способы связи."""

    async def connections(self, uid: UUID) -> Connections:
        """Возвращает подтверждённые каналы."""

    async def unlink(self, chat: Chat, uid: UUID) -> bool:
        """Отключает второй мессенджер."""

    async def wait(
        self,
        chat: Chat,
        uid: UUID | None,
        step: Step,
    ) -> None:
        """Сохраняет ожидаемый ввод."""

    async def take(self, chat: Chat, uid: UUID | None) -> Step | None:
        """Забирает шаг, если он ещё актуален."""

    async def watch(
        self,
        chat: Chat,
        uid: UUID,
        quote: UUID,
    ) -> None:
        """Подписывает чат на готовое КП."""


class Mail(Protocol):
    """Отправляет КП по подтверждённому адресу."""

    def ensure_available(self) -> None:
        """Проверяет доступность отправителя до выдачи кода."""

    async def send_channel_code(
        self,
        email: str,
        provider: str,
        token: str,
        *,
        merge: bool = False,
    ) -> None:
        """Доставляет команду подтверждения владельцу почты."""

    async def send_offer(self, email: str, screen: Screen) -> None:
        """Отправляет один PDF."""


class Cabinet:
    """Обслуживает команды и кнопки авторизованного пользователя."""

    def __init__(
        self,
        accounts: Accounts,
        state: Dialog,
        profiles: AccountProfiles,
        quotes: UserQuotes,
        files: Files,
        mail: Mail,
    ) -> None:
        """Получает хранилища и доставку из текущей области запроса."""
        self.accounts = accounts
        self.state = state
        self.profiles = profiles
        self.quotes = quotes
        self.files = files
        self.mail = mail

    async def home(self, member: Member) -> Screen:
        """Показывает имя и общий остаток за самарские сутки."""
        profile = await self.profiles.get_profile(member.id)
        name = " ".join(x for x in (profile.first_name, profile.last_name) if x) if profile else ""
        limit = "Без дневного ограничения"
        if not member.admin:
            used = await self.quotes.get_daily_usage(member.id)
            left = max(0, DAILY_QUOTE_LIMIT - used)
            limit = (
                f"Осталось сегодня: {left} из {DAILY_QUOTE_LIMIT} КП\nОбновление в 00:00 по Самаре"
            )
        return Screen(f"{name or 'Личный кабинет'} · AST Leasing\n{limit}", MAIN)

    async def send_code(
        self,
        chat: Chat,
        uid: UUID | None,
        message: str,
    ) -> Screen:
        """Не раскрывает наличие адреса в системе при запросе кода."""
        command, _, value = message.partition(" ")
        merge = command == "/merge"
        try:
            address = verification_address(value.strip())
        except InvalidAddress:
            await self.state.wait(chat, uid, Step(command))
            return Screen("Проверьте адрес электронной почты и введите его ещё раз.", CANCEL)
        try:
            self.mail.ensure_available()
            if token := await self.accounts.email(chat, address, merge=merge):
                await self.mail.send_channel_code(address, chat.provider, token, merge=merge)
        except (VerificationUnavailable, VerificationSendLimit):
            return Screen("Почта временно недоступна.")
        await self.state.wait(chat, uid, Step("/merge_confirm" if merge else "/confirm"))
        return Screen(
            "Если адрес доступен, на него придёт письмо. Вставьте код или команду "
            "из письма в этот чат в течение 5 минут.",
            CANCEL,
        )

    async def respond(self, chat: Chat, message: str) -> Screen:
        """Отменяет предыдущий шаг при переходе по меню и проверяет доступ заново."""
        message = message.strip()
        member = await self.accounts.member(chat)
        uid = member.id if member else None
        step = await self.state.take(chat, uid)
        commands = ("/email", "/merge", "/confirm", "/merge_confirm")
        if step and step.action in commands and not message.startswith("/"):
            message = f"{step.action} {message}"
        if message.startswith(("/email ", "/merge ")):
            return await self.send_code(chat, uid, message)
        if message.startswith("/merge_confirm "):
            if await self.accounts.merge(chat, message.partition(" ")[2].strip()):
                return Screen("Чат и история КП перенесены в почтовый аккаунт.")
            return Screen("Перенос невозможен. Проверьте код и привязки.")
        if message in ("/email", "/merge", "/pair"):
            await self.state.wait(chat, uid, Step(message))
            return Screen(
                "Введите код из другого бота."
                if message == "/pair"
                else "Введите адрес почты для переноса истории дубля."
                if message == "/merge"
                else "Введите адрес электронной почты.",
                CANCEL,
            )
        if step and step.action == "/pair" and not message.startswith("/"):
            message = "/confirm " + message
        if message.startswith("/confirm "):
            if not await self.accounts.confirm(chat, message.partition(" ")[2].strip()):
                return Screen("Код недействителен или канал уже занят. Аккаунты не объединены.")
            member = await self.accounts.member(chat)
        if message == "/register" and not member:
            if not await self.accounts.register(chat):
                return Screen("Доступ закрыт или канал уже зарегистрирован.")
            member = await self.accounts.member(chat)
        if not member:
            return Screen(WELCOME, WELCOME_KEYS)
        if message == "/disconnect" or message.startswith("/repeat "):
            if step != Step("confirm", message):
                return Screen("Подтверждение уже использовано или устарело.")
        if message in ("/login", "/link"):
            code = await self.accounts.issue(chat, message[1:])
            if not code:
                return Screen("Доступ закрыт.")
            target = (
                "на странице входа AST"
                if message == "/login"
                else "в другом боте AST через «Подключить через другой бот»"
            )
            return Screen(
                f"Введите код {target} в течение 5 минут. Никому его не передавайте.\n{code}",
            )
        try:
            if step and not message.startswith("/"):
                return await self.input(chat, member, step, message)
            if message.startswith(("https://", "http://")):
                return await self.create(chat, member, message, None)
            return await self.action(chat, member, message)
        except QuoteQuotaExceeded:
            return Screen("Дневной лимит КП исчерпан. Он обновится в полночь по Самаре.")

    async def action(
        self,
        chat: Chat,
        member: Member,
        message: str,
    ) -> Screen:
        """Обрабатывает навигацию и маршрутизирует действия карточек."""
        command, _, arg = message.partition(" ")
        uid = member.id
        if command == "/new":
            return Screen(
                "Как рассчитать цену?",
                ((Button("Автоматически", "/auto"), Button("Указать свою", "/manual")),) + HOME,
            )
        if command in ("/auto", "/manual"):
            await self.state.wait(chat, uid, Step(command))
            return Screen("Пришлите ссылку на объявление.", CANCEL)
        if command == "/history":
            return history_view(await self.quotes.list_for_user(uid, 6, identifier(arg)))
        if command == "/profile":
            profile = await self.profiles.get_profile(uid)
            if profile:
                return profile_view(profile, await self.state.connections(uid))
        if command == "/edit" and arg in FIELDS:
            await self.state.wait(chat, uid, Step("edit", arg))
            return Screen(f"{FIELDS[arg]} · введите новое значение или «-» для очистки.", CANCEL)
        if command == "/limits":
            if member.admin:
                return Screen("Дневной лимит для администратора не применяется.")
            used = await self.quotes.get_daily_usage(uid)
            return Screen(
                f"Сегодня использовано: {used} из {DAILY_QUOTE_LIMIT}.\n"
                f"Осталось: {max(0, DAILY_QUOTE_LIMIT - used)}.\n"
                "Лимит общий для сайта и ботов. Обновляется в 00:00 по Самаре. "
                "Новая цена и повтор после ошибки расходуют по одному запросу.",
                ((Button("Создать КП", "/new"),),) + HOME,
            )
        if command == "/unlink":
            await self.state.wait(chat, uid, Step("confirm", "/disconnect"))
            return Screen(
                "Отключить второй бот и завершить все сеансы на сайте?",
                ((Button("Отключить", "/disconnect"),),) + CANCEL,
            )
        if command == "/disconnect":
            ok = await self.state.unlink(chat, uid)
            return Screen("Второй бот отключён." if ok else "Нет другой привязки.")
        if command == "/settings":
            return await self.settings(chat, member)
        if command in ("/show", "/pdf", "/mail", "/price", "/retry", "/copy", "/repeat"):
            key = identifier(arg)
            found = await self.quotes.get_many_for_user(uid, [key]) if key else []
            if not found:
                return Screen("КП не найдено.")
            return await self.offer(chat, member, command, found[0])
        return await self.home(member)

    async def settings(self, chat: Chat, member: Member) -> Screen:
        """Показывает способы входа отдельно от контактов в профиле."""
        links = await self.state.connections(member.id)
        other = "MAX" if chat.provider == "telegram" else "Telegram"
        connected = len(links.providers) > 1
        lines = ["Способы входа", f"Почта: {links.email or 'не подключена'}"]
        for provider in ("telegram", "max"):
            lines.append(
                f"{provider}: " + ("подключён" if provider in links.providers else "не подключён"),
            )
        button = (
            Button(f"Отключить {other}", "/unlink")
            if connected
            else Button(f"Подключить {other}", "/link")
        )
        rows: Rows = ((button,),)
        if not links.email:
            rows += (
                (Button("Добавить почту", "/email"),),
                (Button("Объединить с почтовым аккаунтом", "/merge"),),
            )
        return Screen("\n".join(lines), rows + HOME)

    async def input(
        self,
        chat: Chat,
        member: Member,
        step: Step,
        value: str,
    ) -> Screen:
        """Проверяет ввод до списания квоты и позволяет исправить ошибку."""
        if step.action == "confirm":
            return Screen("Действие отменено. Выберите его заново в меню.")
        if step.action == "edit" and step.argument in FIELDS:
            field = step.argument
            normalize = {
                "phone": normalize_phone,
                "telegram": normalize_telegram,
                "max_contact": normalize_max_contact,
            }.get(field, normalize_name)
            maximum = {"phone": 32, "telegram": 160, "max_contact": 256}.get(field, 80)
            try:
                if (
                    not value
                    or len(value) > maximum
                    or any(ord(c) < 32 or ord(c) == 127 for c in value)
                ):
                    raise InvalidInput("Проверьте длину и формат поля")
                new = normalize(None if value == "-" else value)
            except InvalidInput as exc:
                await self.state.wait(chat, member.id, step)
                return Screen(f"{exc}. Попробуйте ещё раз.", CANCEL)
            profile = await self.profiles.get_profile(member.id)
            if profile and await self.profiles.save_profile(
                member.id,
                replace(profile, **{field: new}),
            ):
                return await self.action(chat, member, "/profile")
            return Screen("Профиль недоступен.")
        if step.action in ("/auto", "/manual"):
            try:
                resolve_link(value)
            except InvalidListing:
                await self.state.wait(chat, member.id, step)
                return Screen("Проверьте ссылку и отправьте ещё раз.", CANCEL)
            if step.action == "/auto":
                return await self.create(chat, member, value, None)
            await self.state.wait(chat, member.id, Step("amount", value))
            return Screen("Введите итоговую цену в рублях, например 5 800 000,50.", CANCEL)
        if step.action in ("amount", "change"):
            amount = price(value)
            if amount is None:
                await self.state.wait(chat, member.id, step)
                return Screen("Введите сумму от 0,01 до 9 999 999 999,99 ₽.", CANCEL)
            if step.action == "amount":
                return await self.create(chat, member, step.argument, amount)
            key = identifier(step.argument)
            found = await self.quotes.get_many_for_user(member.id, [key]) if key else []
            if found:
                return await self.create(chat, member, found[0].url, amount, found[0])
        return Screen("Шаг недоступен. Выберите действие заново.")

    async def create(
        self,
        chat: Chat,
        member: Member,
        url: str,
        amount: Decimal | None,
        source: Quote | None = None,
    ) -> Screen:
        """Создаёт новую заявку с сохранением настроек исходного КП."""
        try:
            platform, link = resolve_link(url)
        except InvalidListing:
            return Screen("Проверьте ссылку на объявление.")
        q = await self.quotes.create(
            link,
            platform,
            member.id,
            request_source=chat.provider,
            manual_price_rub=amount,
            equipment=source.equipment if source else None,
            branding=source.branding if source else QuoteBranding.AST,
            contacts=source.contacts if source else None,
            include_company_details=source.include_company_details if source else False,
            enforce_daily_limit=not member.admin,
        )
        await self.state.watch(chat, member.id, q.id)
        return card(q)

    async def offer(
        self,
        chat: Chat,
        member: Member,
        command: str,
        q: Quote,
    ) -> Screen:
        """Повторяет ошибку, копирует заявку или отправляет готовый документ."""
        if command == "/retry" and q.status == Status.FAILED:
            retry = await self.quotes.retry(q.id, quota_user_id=None if member.admin else member.id)
            if retry:
                await self.state.watch(chat, member.id, q.id)
                return card(retry)
            return Screen("Заявка уже изменилась. Обновите историю.")
        if command == "/price":
            await self.state.wait(chat, member.id, Step("change", str(q.id)))
            return Screen(
                "Введите новую цену в рублях. Будет создано отдельное КП с расходом лимита.",
                CANCEL,
            )
        if command == "/copy":
            await self.state.wait(chat, member.id, Step("confirm", f"/repeat {q.id}"))
            return Screen(
                "Создать ещё одно КП с теми же параметрами? Оно расходует лимит.",
                ((Button("Создать", f"/repeat {q.id}"),),) + CANCEL,
            )
        if command == "/repeat":
            return await self.create(chat, member, q.url, q.manual_price_rub, q)
        if command in ("/pdf", "/mail") and q.status == Status.READY and q.result_key:
            try:
                document = card(q, await self.files.read(q.result_key))
            except OSError:
                return Screen("Файл временно недоступен. Попробуйте позже.")
            if command == "/pdf":
                return document
            address = (await self.state.connections(member.id)).email
            if not address:
                return Screen(
                    "Сначала подключите почту.",
                    ((Button("Добавить почту", "/email"),),) + HOME,
                )
            try:
                await self.mail.send_offer(address, document)
            except VerificationUnavailable:
                return Screen("Не удалось отправить письмо. Попробуйте позже.")
            return Screen(f"КП отправлено на {address}.")
        return card(q)
