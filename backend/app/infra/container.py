"""Application-scoped dependencies and their lifecycle."""

import os
from collections.abc import AsyncIterator

from dishka import Provider, Scope, alias, provide
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.accounts.cabinet import Cabinet, Dialog, Mail
from app.accounts.channels import AccessHistory, Accounts
from app.accounts.management import ManagedAccounts
from app.accounts.password_recovery import PasswordRecovery
from app.accounts.ports import AccountAdministration, AccountProfiles, SessionAccounts
from app.accounts.registration import Registration
from app.core.config import OfferPricing, Settings, get_settings
from app.domain.seller_exclusions import SellerExclusions
from app.infra.auth import AuthStore
from app.infra.bot_delivery import BotDelivery
from app.infra.bot_state import BotState
from app.infra.channels import ChannelStore
from app.infra.database import create_engine
from app.infra.files import LocalFiles
from app.infra.managed_accounts import PostgresManagedAccounts
from app.infra.password_recovery import PostgresPasswordReset
from app.infra.postgres import PostgresQuotes
from app.infra.registration import PostgresRegistration
from app.infra.seller_exclusions import PostgresSellerExclusions
from app.infra.verification_mail import SmtpVerificationMail
from app.mail.history import PostgresMailHistory
from app.mail.ports import (
    MailCancellations,
    MailDecisions,
    MailHistory,
    MailListingChoices,
    MailRetries,
)
from app.mail.store import MailStore
from app.quotes.ports import Files
from app.quotes.user_ports import UserQuotes


class ApplicationProvider(Provider):
    """Связывает интерфейсы с адаптерами и задаёт время жизни ресурсов.

    :cvar session_accounts: Доступ к учётным записям сессий.
    :cvar account_administration: Управление учётными записями.
    :cvar account_profiles: Доступ к профилям.
    :cvar user_quotes: Доступ к КП пользователя.
    :cvar quote_files: Доступ к файлам КП.
    :cvar mail_decisions: Обработка решений по письмам.
    :cvar mail_listing_choices: Выбор объявлений для ответа.
    :cvar mail_retries: Повторная обработка писем.
    :cvar mail_cancellations: Отмена обработки почты.
    """

    bot_state = provide(BotState, scope=Scope.REQUEST)
    cabinet = provide(Cabinet, scope=Scope.REQUEST)
    dialog = alias(source=BotState, provides=Dialog)
    access_history = alias(source=ChannelStore, provides=AccessHistory)
    bot_accounts = alias(source=ChannelStore, provides=Accounts)
    bot_mail = alias(source=SmtpVerificationMail, provides=Mail)
    bot_delivery = provide(BotDelivery, scope=Scope.REQUEST)
    channel_mail = provide(SmtpVerificationMail, scope=Scope.REQUEST)
    session_accounts = alias(source=AuthStore, provides=SessionAccounts)
    account_administration = alias(source=AuthStore, provides=AccountAdministration)
    account_profiles = alias(source=AuthStore, provides=AccountProfiles)
    user_quotes = alias(source=PostgresQuotes, provides=UserQuotes)
    quote_files = alias(source=LocalFiles, provides=Files)
    mail_decisions = alias(source=MailStore, provides=MailDecisions)
    mail_listing_choices = alias(source=MailStore, provides=MailListingChoices)
    mail_retries = alias(source=MailStore, provides=MailRetries)
    mail_cancellations = alias(source=MailStore, provides=MailCancellations)

    @provide(scope=Scope.REQUEST)
    def channels(self, session: AsyncSession, settings: Settings) -> ChannelStore:
        """Применяет общую суточную квоту к отправке кодов привязки."""
        return ChannelStore(session, settings.auth_verification_daily_limit)

    @provide(scope=Scope.APP)
    def seller_exclusions(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> SellerExclusions:
        """Создаёт адаптер списка продавцов с отдельной сессией на операцию.

        :param session_factory: Фабрика сессий базы данных.
        :returns: Хранилище правил исключения.
        """
        return PostgresSellerExclusions(session_factory)

    @provide(scope=Scope.APP)
    async def engine(self) -> AsyncIterator[AsyncEngine]:
        """Создаёт движок БД и закрывает его при остановке приложения.

        :yields: Движок БД на время работы приложения.
        """
        engine = create_engine()
        try:
            yield engine
        finally:
            await engine.dispose()

    @provide(scope=Scope.APP)
    def session_factory(self, engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
        """Создаёт фабрику сессий с отключённым истечением после commit.

        :param engine: Движок подключения к базе данных.
        :returns: Фабрика независимых сессий БД.
        """
        return async_sessionmaker(bind=engine, expire_on_commit=False)

    @provide(scope=Scope.REQUEST)
    async def session(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> AsyncIterator[AsyncSession]:
        """Выдаёт сессию БД на время запроса или задания.

        :param session_factory: Фабрика сессий базы данных.
        :yields: Сессия на время операции.
        """
        async with session_factory() as session:
            yield session

    @provide(scope=Scope.REQUEST)
    def registration(self, session: AsyncSession, settings: Settings) -> Registration:
        """Создаёт сценарий регистрации с хранилищем PostgreSQL и отправителем SMTP.

        :param session: Сессия базы данных для текущей операции.
        :param settings: Настройки приложения.
        :returns: Сценарий регистрации.
        """
        return Registration(
            PostgresRegistration(session),
            SmtpVerificationMail(settings),
            settings.auth_verification_daily_limit,
        )

    @provide(scope=Scope.REQUEST)
    def password_recovery(self, session: AsyncSession, settings: Settings) -> PasswordRecovery:
        """Создаёт сценарий восстановления с хранилищем PostgreSQL и отправителем SMTP.

        :param session: Сессия базы данных для текущей операции.
        :param settings: Настройки приложения.
        :returns: Сценарий восстановления пароля.
        """
        return PasswordRecovery(
            PostgresPasswordReset(session),
            SmtpVerificationMail(settings),
            settings.auth_verification_daily_limit,
        )

    @provide(scope=Scope.REQUEST)
    def quotes(self, session: AsyncSession) -> PostgresQuotes:
        """Создаёт хранилище заявок в текущей сессии.

        :param session: Сессия базы данных для текущей операции.
        :returns: Репозиторий КП в PostgreSQL.
        """
        return PostgresQuotes(session=session)

    @provide(scope=Scope.REQUEST)
    def managed_accounts(self, session: AsyncSession) -> ManagedAccounts:
        """Создаёт хранилище административного просмотра пользователей.

        :param session: Сессия базы данных для текущей операции.
        :returns: Хранилище управляемых аккаунтов.
        """
        return PostgresManagedAccounts(session)

    @provide(scope=Scope.REQUEST)
    def auth(self, session: AsyncSession) -> AuthStore:
        """Создаёт адаптер учётных записей для текущей сессии БД.

        :param session: Сессия базы данных для текущей операции.
        :returns: Хранилище аутентификации.
        """
        return AuthStore(session=session)

    @provide(scope=Scope.REQUEST)
    def mail(self, session: AsyncSession, settings: Settings) -> MailStore:
        """Создаёт хранилище настроенного почтового ящика.

        :param session: Сессия базы данных для текущей операции.
        :param settings: Настройки приложения.
        :returns: Хранилище почтовых заявок.
        """
        return MailStore(
            session=session,
            mailbox=settings.mail_address,
            work_hours=settings.work_hours,
            followups=settings.followups,
            call_reminders_enabled=settings.telegram_call_reminders_enabled,
            reports_chat=settings.telegram_reports_chat_id.strip()
            if settings.telegram_bot_token.get_secret_value()
            else "",
        )

    @provide(scope=Scope.REQUEST)
    def mail_history(self, session: AsyncSession, settings: Settings) -> MailHistory:
        """Создаёт адаптер чтения истории настроенного почтового ящика.

        :param session: Сессия базы данных для текущей операции.
        :param settings: Настройки приложения.
        :returns: Доступ к истории переписки.
        """
        return PostgresMailHistory(
            session, settings.mail_address, settings.followups, settings.work_hours,
        )

    @provide(scope=Scope.APP)
    def settings(self) -> Settings:
        """Возвращает общие настройки приложения.

        :returns: Настройки приложения.
        """
        return get_settings()

    @provide(scope=Scope.APP)
    def offer_pricing(self) -> OfferPricing:
        """Загружает единые правила расчёта почтовых и веб-предложений.

        :returns: Параметры расчёта цены КП.
        """
        return OfferPricing()

    @provide(scope=Scope.APP)
    def files(self) -> LocalFiles:
        """Создаёт файловое хранилище PDF по настроенному пути.

        :returns: Локальное хранилище документов.
        """
        return LocalFiles(os.getenv("QUOTE_FILES_PATH", "/data/quotes"))
