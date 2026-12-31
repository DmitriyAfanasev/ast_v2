"""Получение и отправка писем через IMAP и SMTP."""

import imaplib
import logging
import re
import smtplib
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage, Message, MIMEPart
from email.parser import BytesHeaderParser, BytesParser
from email.utils import getaddresses, make_msgid, parsedate_to_datetime
from urllib.parse import unquote

from bs4 import BeautifulSoup

from app.core.config import Settings
from app.domain.followups import FollowupThread
from app.domain.mail_thread import EMAIL_ADDRESS as _EMAIL
from app.domain.mail_thread import EmailSearchRequest
from app.mail.messages import IncomingMail as IncomingMail

_ADDRESS_HEADERS = ("From", "Reply-To", "To", "Cc", "Resent-From", "Resent-To", "Resent-Cc")


@dataclass(frozen=True)
class MailSettings:
    """Содержит параметры подключения к почтовому ящику.

    :ivar address: Адрес для проверки.
    :ivar password: Пароль для проверки учётных данных.
    :ivar imap_host: Сервер IMAP.
    :ivar imap_port: Порт IMAP.
    :ivar smtp_host: Сервер SMTP.
    :ivar smtp_port: Порт SMTP.
    :ivar folder: Папка почтового ящика.
    :ivar sent_folder: Папка отправленных писем.
    :ivar timeout: Предельное время ожидания в секундах.
    """

    address: str
    password: str = field(repr=False)
    imap_host: str = "imap.yandex.ru"
    imap_port: int = 993
    smtp_host: str = "smtp.yandex.ru"
    smtp_port: int = 465
    folder: str = "INBOX"
    sent_folder: str = ""
    timeout: int = 30


def internal_date(parts: list) -> datetime | None:
    """Берёт время получения сервером, а не управляемый отправителем заголовок Date.

    :param parts: Части сообщения.
    :returns: Дата и время с часовым поясом, если есть, иначе None.
    """
    for part in parts:
        metadata = part[0] if isinstance(part, tuple) and part else part
        if not isinstance(metadata, bytes):
            continue
        match = re.search(rb'\bINTERNALDATE\s+"([^\"]+)"', metadata, re.IGNORECASE)
        if not match:
            continue
        try:
            value = parsedate_to_datetime(match.group(1).decode("ascii"))
            return value.astimezone(UTC) if value.tzinfo else None
        except (ValueError, TypeError, UnicodeError, OverflowError):
            return None
    return None


class ImapReadError(RuntimeError):
    """Сообщает о неудачном чтении почты без подтверждения нового курсора."""


class RetryableSendError(Exception):
    """SMTP-сообщение точно не отправлено, поэтому повтор безопасен."""


class PartialDeliveryError(smtplib.SMTPException):
    """SMTP принял письмо только для части получателей. Автоповтор создаст дубли."""


def _address_sources(message: MIMEPart, primary: MIMEPart) -> Iterator[str]:
    """Читает адресные поля, пересланные письма и дополнительные версии текста.

    :param message: Сообщение для обработки.
    :param primary: Основной вариант.
    :yields: Источники адресов.
    """
    for name in _ADDRESS_HEADERS:
        for header in message.get_all(name, []):
            for _, address in getaddresses([str(header)]):
                yield address
    if message.is_multipart():
        forwarded = message.get_content_type() == "message/rfc822"
        for part in message.iter_parts():
            if part.is_attachment() and part.get_content_type() != "message/rfc822":
                continue
            if forwarded:
                yield str(part.get("Subject", ""))
            yield from _address_sources(part, primary)
        return
    if message is primary or message.get_content_type() not in ("text/plain", "text/html"):
        return
    try:
        content = message.get_content()
    except (LookupError, UnicodeError, ValueError):
        # Нечитаемая альтернативная версия не должна мешать обработке основной.
        return
    if message.get_content_type() == "text/html":
        soup = _html_body(content)
        yield from _mailto_links(soup)
        yield soup.get_text("\n", strip=True)
    else:
        yield content


def _html_body(content: str) -> BeautifulSoup:
    """Оставляет содержимое HTML-письма без скриптов, стилей и метаданных.

    :param content: Содержимое документа.
    :returns: Разобранная HTML-часть письма.
    """
    soup = BeautifulSoup(content, "html.parser")
    for element in soup(["script", "style", "head"]):
        element.decompose()
    return soup


def _mailto_links(soup: BeautifulSoup) -> Iterator[str]:
    """Извлекает адреса ссылок без параметров темы и текста письма.

    :param soup: Дерево разобранной HTML-страницы.
    :yields: Почтовые ссылки.
    """
    for link in soup.find_all("a", href=True):
        href = str(link["href"]).strip()
        if href.lower().startswith("mailto:"):
            yield unquote(href[7:].partition("?")[0])


def _reply_copies(original: IncomingMail, mailbox: str) -> list[str]:
    """Собирает адреса из заголовков, темы и текста без дублей, отправителя и своего ящика.

    :param original: Входящее письмо с заголовками и текстом.
    :param mailbox: Почтовый ящик для операции.
    :returns: Копии ответа.
    """
    seen = {mailbox.strip().casefold(), original.sender.strip().casefold()}
    copies = []
    for address in (
        *original.participants,
        *_EMAIL.findall(original.subject),
        *_EMAIL.findall(original.text),
    ):
        # В пересылках встречаются URL с закодированным двоеточием после mailto.
        if address.casefold().startswith("mailto%3a"):
            address = address[len("mailto%3a") :]
            if not _EMAIL.fullmatch(address):
                continue
        key = address.casefold()
        if key not in seen:
            copies.append(address)
            seen.add(key)
    return copies


def _failure_references(message: EmailMessage) -> list[str]:
    """Извлекает Message-ID недоставленного письма из отчёта DSN и вложенных заголовков.

    :param message: Сообщение для обработки.
    :returns: Ссылки на недоставленные сообщения.
    """
    identifiers = []
    for part in message.walk():
        if part is not message and part.get("Message-ID"):
            identifiers.append(str(part["Message-ID"]))
        if part.get("Original-Message-ID"):
            identifiers.append(str(part["Original-Message-ID"]))
        if part.get_content_type() == "text/rfc822-headers":
            raw = part.get_payload(decode=True)
            if not isinstance(raw, bytes):
                continue
            header = BytesHeaderParser().parsebytes(raw)
            identifiers.append(str(header.get("Message-ID", "")))
    return identifiers


def parse_message(uid: int, data: bytes) -> IncomingMail:
    """Разбирает письмо, текст запроса и служебные заголовки.

    :param uid: Номер письма в текущем поколении ящика.
    :param data: Входные данные операции.
    :returns: Входящее письмо с заголовками и текстом.
    :raises ValueError: Повреждены заголовки, отсутствуют отправитель, Message-ID или текст.
    """
    message = BytesParser(_class=EmailMessage, policy=policy.default).parsebytes(data)
    addresses = getaddresses(message.get_all("From", []))
    if len(addresses) != 1 or not addresses[0][1] or not message.get("Message-ID"):
        raise ValueError("Message must have one sender and a Message-ID")
    failure = (
        message.get_content_type() == "multipart/report"
        and message.get_param("report-type") == "delivery-status"
    ) or bool(re.match(r"^(mailer-daemon|postmaster)@", addresses[0][1], re.I))
    references = " ".join(
        str(header)
        for name in ("References", "In-Reply-To")
        for header in message.get_all(name, [])
    )[:4000]
    if failure:
        references = " ".join([*_failure_references(message), references]).strip()[:4000]
    headers = (addresses[0][1], message["Message-ID"], message.get("Subject", ""), references)
    if any("\x00" in str(value) for value in headers):
        raise ValueError("Message headers contain a null character")
    body = message.get_body(preferencelist=("plain", "html"))
    if body is None and not failure:
        raise ValueError("Message has no text or HTML body")
    content = body.get_content() if body else ""
    if not isinstance(content, str):
        raise ValueError("Message body is not text")
    sources = list(_address_sources(message, body)) if body else []
    if body and body.get_content_type() == "text/html":
        soup = _html_body(content)
        sources.extend(_mailto_links(soup))
        content = soup.get_text("\n", strip=True)
    participants = dict.fromkeys(
        address for source in sources for address in _EMAIL.findall(source)
    )
    return IncomingMail(
        uid,
        addresses[0][1],
        str(message.get("Subject", "")),
        str(message["Message-ID"]),
        content.replace("\x00", "\ufffd"),
        (
            failure
            or str(message.get("Auto-Submitted", "no")).strip().lower() != "no"
            or str(message.get("Precedence", "")).strip().lower() in {"bulk", "list", "junk"}
        ),
        references=references,
        participants=tuple(participants),
        delivery_failure=failure,
        direct_recipients=tuple(a.casefold() for _, a in getaddresses(message.get_all("To", []))),
        unsafe_followup=(
            "List-ID" in message
            or "List-Unsubscribe" in message
            or "List-Post" in message
            or (
                "Reply-To" in message
                and [a.casefold() for _, a in getaddresses(message.get_all("Reply-To", []))]
                != [addresses[0][1].casefold()]
            )
        ),
    )


def _parse_fetch(parts: list, validity: int) -> dict[int, IncomingMail]:
    """Связывает литералы IMAP с UID и датой, включая метаданные после тела.

    :param parts: Части сообщения.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    :returns: Письма по номерам UID.
    :raises ImapReadError: Сервер IMAP не подтвердил операцию.
    """
    messages = {}
    for index, part in enumerate(parts):
        if not isinstance(part, tuple):
            continue
        metadata, raw = part
        if index + 1 < len(parts) and isinstance(parts[index + 1], bytes):
            metadata += b" " + parts[index + 1]
        match = re.search(rb"\bUID\s+(\d+)\b", metadata, re.I)
        if not match:
            raise ImapReadError("IMAP fetch missing UID")
        uid = int(match[1])
        date = internal_date([metadata])
        try:
            messages[uid] = replace(parse_message(uid, raw), received_at=date)
        except (ValueError, LookupError, TypeError, UnicodeError):
            messages[uid] = IncomingMail(
                uid, "", "", f"<invalid-{validity}-{uid}@ast.invalid>", "",
                parse_error=True, received_at=date,
            )
    return messages


def _fetch_groups(client: imaplib.IMAP4_SSL, uids: list[int]) -> Iterator[list[int]]:
    """Ограничивает группу пятью письмами и 10 МБ, крупные письма читает отдельно.

    :param client: Открытое соединение IMAP.
    :param uids: Номера писем в поколении ящика.
    :yields: Группы UID для пакетного чтения.
    """
    if len(uids) <= 1:
        if uids:
            yield uids
        return
    status, parts = client.uid("fetch", ",".join(map(str, uids)), "(UID RFC822.SIZE)")
    sizes: dict[int, int] = {}
    if status == "OK":
        for part in parts:
            if not isinstance(part, bytes):
                continue
            key = re.search(rb"\bUID\s+(\d+)", part, re.I)
            length = re.search(rb"\bRFC822\.SIZE\s+(\d+)", part, re.I)
            if key and length:
                sizes[int(key[1])] = int(length[1])
    batch: list[int] = []
    total = 0
    for uid in uids:
        size = sizes.get(uid, 10_000_000)
        if batch and (len(batch) == 5 or total + size > 10_000_000):
            yield batch
            batch = []
            total = 0
        total += size
        batch.append(uid)
    if batch:
        yield batch


def _fetch_messages(
    client: imaplib.IMAP4_SSL,
    uids: list[int],
    validity: int,
) -> dict[int, IncomingMail]:
    """Запрашивает одну группу писем без отметки прочтения.

    :param client: Открытое соединение IMAP.
    :param uids: Номера писем в поколении ящика.
    :param validity: Поколение ящика IMAP (UIDVALIDITY).
    :returns: Письма по номерам UID.
    :raises ImapReadError: Сервер IMAP не подтвердил операцию.
    """
    status, parts = client.uid("fetch", ",".join(map(str, uids)), "(UID INTERNALDATE BODY.PEEK[])")
    if status != "OK":
        raise ImapReadError("IMAP fetch failed")
    return _parse_fetch(parts, validity)


class Mailbox:
    """Выполняет операции IMAP и SMTP для одного ящика.

    :ivar settings: Настройки текущего процесса.
    """

    def __init__(self, settings: MailSettings) -> None:
        """Принимает параметры почтового сервера.

        :param settings: Настройки текущего процесса.
        :raises ValueError: Отсутствует адрес ящика или пароль приложения.
        """
        if not settings.address or not settings.password:
            raise ValueError("Mail address and application password are required")
        self.settings = settings

    @classmethod
    def from_settings(cls, settings: Settings) -> "Mailbox":
        """Создаёт клиент ящика из настроек приложения.

        :param settings: Настройки приложения.
        :returns: Клиент с настройками почты.
        """
        return cls(
            MailSettings(
                address=settings.mail_address,
                password=settings.mail_app_password,
                imap_host=settings.mail_imap_host,
                imap_port=settings.mail_imap_port,
                smtp_host=settings.mail_smtp_host,
                smtp_port=settings.mail_smtp_port,
                sent_folder=settings.mail_sent_folder,
            )
        )

    @contextmanager
    def _inbox(self) -> Iterator[tuple[imaplib.IMAP4_SSL, int]]:
        """Открывает входящие только для чтения и определяет поколение ящика.

        :yields: Соединение IMAP и поколение ящика.
        :raises ImapReadError: Сервер IMAP не подтвердил операцию.
        """
        s = self.settings
        with imaplib.IMAP4_SSL(
            s.imap_host, s.imap_port, timeout=s.timeout, ssl_context=ssl.create_default_context()
        ) as client:
            client.login(s.address, s.password)
            status, _ = client.select(s.folder, readonly=True)
            if status != "OK":
                raise ImapReadError("Unable to select mail folder")
            status, validity = client.response("UIDVALIDITY")
            if status != "UIDVALIDITY" or not validity or not validity[0]:
                raise ImapReadError("Missing IMAP UIDVALIDITY")
            yield client, int(validity[0])

    def current_validity(self) -> int:
        """Сверяет поколение ящика перед SMTP без загрузки писем и изменения курсора.

        :returns: Текущее поколение почтового ящика.
        """
        with self._inbox() as (_, generation):
            return generation

    def read_existing(self, validity: int, uids: list[int]) -> list[IncomingMail]:
        """Читает сохранившиеся письма по UID, запрещая подмену поколения ящика.

        :param validity: Поколение ящика IMAP (UIDVALIDITY).
        :param uids: Номера писем в поколении ящика.
        :returns: Письма, найденные по UID.
        :raises ImapReadError: Сервер IMAP не подтвердил операцию.
        """
        with self._inbox() as (client, generation):
            if generation != validity:
                raise ImapReadError("IMAP UIDVALIDITY changed")
            messages: list[IncomingMail] = []
            for group in _fetch_groups(client, uids):
                received = _fetch_messages(client, group, generation)
                messages.extend(received[uid] for uid in group if uid in received)
            return messages

    def read_after(self, last_uid: int, *, limit: int = 50) -> tuple[int, list[IncomingMail]]:
        """Читает новые письма, не меняя ящик; вызывающий сохраняет UIDVALIDITY и прогресс.

        :param last_uid: Последний обработанный UID.
        :param limit: Максимальное число элементов.
        :returns: Поколение ящика и новые письма.
        :raises ValueError: Некорректный курсор или лимит писем.
        :raises ImapReadError: Сервер IMAP не подтвердил операцию.
        """
        if last_uid < 0 or not 1 <= limit <= 500:
            raise ValueError("Invalid cursor or limit")
        with self._inbox() as (client, generation):
            status, result = client.uid("search", None, f"UID {last_uid + 1}:*")  # type: ignore[arg-type]
            if status != "OK":
                raise ImapReadError("IMAP search failed")
            uids = sorted(int(uid) for uid in (result[0] or b"").split() if int(uid) > last_uid)
            messages: list[IncomingMail] = []
            for group in _fetch_groups(client, uids[:limit]):
                try:
                    received = _fetch_messages(client, group, generation)
                    for uid in group:
                        if uid not in received:
                            raise ImapReadError("IMAP message missing")
                        messages.append(received[uid])
                except (ImapReadError, OSError, imaplib.IMAP4.error):
                    if not messages:
                        raise
                    logging.getLogger(__name__).warning(
                        "IMAP вернул неполную группу, продолжим после UID %s", messages[-1].uid,
                    )
                    break
            return generation, messages

    def latest_uid(self) -> tuple[int, int]:
        """Снимает срез ящика для первого запуска, пропускающего уже имеющиеся письма.

        :returns: Поколение ящика и последний UID.
        :raises RuntimeError: Не удалось открыть папку или получить снимок ящика.
        """
        s = self.settings
        with imaplib.IMAP4_SSL(
            s.imap_host, s.imap_port, timeout=s.timeout, ssl_context=ssl.create_default_context()
        ) as client:
            client.login(s.address, s.password)
            status, _ = client.select(s.folder, readonly=True)
            if status != "OK":
                raise RuntimeError("Unable to select mail folder")
            _, validity = client.response("UIDVALIDITY")
            status, result = client.uid("search", None, "ALL")  # type: ignore[arg-type]  # type: ignore[arg-type]
            if status != "OK" or not validity or not validity[0]:
                raise RuntimeError("IMAP snapshot failed")
            return int(validity[0]), max(
                (int(uid) for uid in (result[0] or b"").split()), default=0
            )

    def mark_read(self, uid: int, expected_validity: int) -> None:
        """Отмечает одно обработанное письмо прочитанным, защищаясь от переиспользования UID.

        :param uid: Номер письма в текущем поколении ящика.
        :param expected_validity: Ожидаемое поколение почтового ящика.
        :raises ValueError: Недопустимый UID письма.
        :raises RuntimeError: Изменилось поколение ящика или IMAP не подтвердил установку флага.
        """
        if uid < 1:
            raise ValueError("Invalid UID")
        s = self.settings
        with imaplib.IMAP4_SSL(
            s.imap_host, s.imap_port, timeout=s.timeout, ssl_context=ssl.create_default_context()
        ) as client:
            client.login(s.address, s.password)
            status, _ = client.select(s.folder, readonly=False)
            if status != "OK":
                raise RuntimeError("Unable to select mail folder for writing")
            status, validity = client.response("UIDVALIDITY")
            if status != "UIDVALIDITY" or not validity or not validity[0]:
                raise RuntimeError("Missing IMAP UIDVALIDITY")
            if int(validity[0]) != expected_validity:
                raise RuntimeError("IMAP UIDVALIDITY changed; cannot mark message as read")
            status, _ = client.uid("store", str(uid), "+FLAGS.SILENT", r"(\Seen)")
            if status != "OK":
                raise RuntimeError("Unable to mark mail as read")

    def build_reply(
        self,
        original: IncomingMail,
        text: str,
        pdf: bytes | list[bytes] | None = None,
    ) -> EmailMessage:
        """Собирает ответ участникам переписки без цитаты, сохраняя цепочку писем.

        :param original: Входящее письмо с заголовками и текстом.
        :param text: Обрабатываемый текст.
        :param pdf: Содержимое PDF в байтах.
        :returns: Письмо с заголовками для отправки.
        """
        s = self.settings
        message = EmailMessage()
        message["From"] = s.address
        message["To"] = original.sender
        copies = _reply_copies(original, s.address)
        if copies:
            message["Bcc"] = ", ".join(copies)
        message["Subject"] = (
            original.subject
            if original.subject.lower().startswith("re:")
            else f"Re: {original.subject}"
        )
        message["In-Reply-To"] = original.message_id
        message["References"] = " ".join(
            value for value in (original.references, original.message_id) if value
        )
        message["Message-ID"] = make_msgid()
        message.set_content(text)
        if isinstance(pdf, list):
            for index, content in enumerate(pdf, 1):
                message.add_attachment(
                    content, maintype="application", subtype="pdf", filename=f"offer-{index}.pdf",
                )
        elif pdf is not None:
            message.add_attachment(pdf, maintype="application", subtype="pdf", filename="offer.pdf")
        return message

    def build_followup(self, thread: FollowupThread, text: str) -> EmailMessage:
        """Отвечает единственному проверенному получателю без вложений и копий из переписки.

        :param thread: Цепочка писем для повторного обращения.
        :param text: Обрабатываемый текст.
        :returns: Письмо с заголовками для отправки.
        """
        message = EmailMessage()
        message["From"] = self.settings.address
        message["To"] = thread.recipient
        subject = thread.subject
        message["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        message["In-Reply-To"] = thread.chain[-1]
        message["References"] = " ".join(thread.chain)
        message["Message-ID"] = make_msgid()
        message.set_content(text)
        return message

    def send_prepared(self, message: EmailMessage) -> None:
        """Отправляет уже собранное письмо и различает отказ до передачи.

        :param message: Сообщение для обработки.
        :raises RetryableSendError: Отправку требуется повторить.
        :raises PartialDeliveryError: Доставлена лишь часть сообщений.
        """
        s = self.settings
        try:
            client = smtplib.SMTP_SSL(
                s.smtp_host, s.smtp_port, timeout=s.timeout, context=ssl.create_default_context()
            )
        except (OSError, smtplib.SMTPServerDisconnected) as exc:
            raise RetryableSendError("SMTP connection failed before submission") from exc
        except smtplib.SMTPResponseException as exc:
            if 400 <= exc.smtp_code < 500:
                raise RetryableSendError("Temporary SMTP connection failure") from exc
            raise
        try:
            try:
                client.login(s.address, s.password)
            except (OSError, smtplib.SMTPServerDisconnected) as exc:
                raise RetryableSendError("SMTP login connection failed before submission") from exc
            except smtplib.SMTPResponseException as exc:
                if 400 <= exc.smtp_code < 500:
                    raise RetryableSendError("Temporary SMTP login failure") from exc
                raise
            # A disconnect here may happen after the server accepted the message.
            refused = client.send_message(message)
            if refused:
                raise PartialDeliveryError(f"SMTP refused delivery to {len(refused)} recipients")
        finally:
            try:
                client.close()
            except Exception:
                pass

    @staticmethod
    def _sent_candidates(client: imaplib.IMAP4_SSL, criteria: str) -> list[bytes]:
        """Получает UID кандидатов или всей папки при отказе поиска по заголовкам.

        :param client: Открытое соединение IMAP.
        :param criteria: Критерии поиска.
        :returns: Содержимое файлов в порядке обработки.
        :raises ImapReadError: Сервер IMAP не подтвердил операцию.
        """
        try:
            status, result = client.uid("search", None, criteria)  # type: ignore[arg-type]
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            status = "BAD"
        if status != "OK":
            status, result = client.uid("search", None, "ALL")  # type: ignore[arg-type]
        if status != "OK" or not result or len(result) != 1 or not isinstance(result[0], bytes):
            raise ImapReadError("Unable to enumerate Sent folder for reply")
        if result[0] and not re.fullmatch(rb"[1-9]\d*(?: [1-9]\d*)*", result[0]):
            raise ImapReadError("Invalid UID list in Sent folder")
        return result[0].split()

    @classmethod
    def _find_sent(
        cls,
        client: imaplib.IMAP4_SSL,
        message_id: str,
        original_id: str | None = None,
    ) -> bool:
        """Сверяет точные заголовки, при неполном ответе запрещает повтор SMTP и APPEND.

        :param client: Открытое соединение IMAP.
        :param message_id: Идентификатор сообщения.
        :param original_id: Идентификатор исходного сообщения.
        :returns: True, если найдено отправленное письмо.
        """
        criteria = f"HEADER Message-ID {_quoted_id(message_id)}"
        if original_id is not None:
            criteria = f"OR {criteria} HEADER In-Reply-To {_quoted_id(original_id)}"
        for header in cls._sent_headers(client, criteria):
            if str(header.get("Message-ID", "")).strip() == message_id:
                return True
            if (
                original_id is not None
                and original_id in str(header.get("In-Reply-To", "")).split()
            ):
                return True
        return False

    @classmethod
    def _sent_headers(cls, client: imaplib.IMAP4_SSL, criteria: str) -> Iterator[Message]:
        """Выдаёт заголовки только после проверки полноты всей пачки IMAP.

        :param client: Открытое соединение IMAP.
        :param criteria: Критерии поиска.
        :yields: Заголовки отправленных писем.
        :raises ImapReadError: Сервер IMAP не подтвердил операцию.
        """
        uids = cls._sent_candidates(client, criteria)
        for offset in range(0, len(uids), 100):
            batch = uids[offset : offset + 100]
            sequence = b",".join(batch).decode("ascii")
            status, parts = client.uid(
                "fetch",
                sequence,
                "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID IN-REPLY-TO REFERENCES FROM TO CC BCC)])",
            )
            if status != "OK" or parts is None:
                raise ImapReadError("Unable to read Sent message headers")
            seen = set()
            headers = []
            for index, part in enumerate(parts):
                if not isinstance(part, tuple):
                    continue
                if (
                    len(part) != 2
                    or not isinstance(part[0], bytes)
                    or not isinstance(part[1], bytes)
                ):
                    raise ImapReadError("Invalid Sent message header response")
                metadata = part[0]
                if index + 1 < len(parts) and isinstance(parts[index + 1], bytes):
                    metadata += b" " + parts[index + 1]
                match = re.search(rb"\bUID\s+(\d+)\b", metadata, re.IGNORECASE)
                if not match or match[1] not in batch or match[1] in seen:
                    raise ImapReadError("Invalid Sent message UID response")
                seen.add(match[1])
                header = BytesHeaderParser(policy=policy.default).parsebytes(part[1])
                if header.defects or not part[1].strip():
                    raise ImapReadError("Invalid Sent message headers")
                headers.append(header)
            if seen != set(batch):
                raise ImapReadError("Incomplete Sent message header response")
            yield from headers

    def verified_sent_thread(self, thread: FollowupThread) -> bool:
        """Требует точный адрес и цепочку исходящих без дублей и ручных продолжений.

        :param thread: Цепочка писем для повторного обращения.
        :returns: True, если подтверждена цепочка отправки.
        """
        expected = dict(zip(thread.chain[1:], thread.chain[:-1], strict=True))
        criteria = [f"HEADER References {_quoted_id(thread.request_id)}"]
        criteria.extend(f"HEADER In-Reply-To {_quoted_id(mid)}" for mid in thread.chain)
        criteria.extend(f"HEADER Message-ID {_quoted_id(mid)}" for mid in expected)
        query = "OR " * (len(criteria) - 1) + " ".join(criteria)
        with self._sent_folder() as (client, _):
            for header in self._sent_headers(client, query):
                mid = str(header.get("Message-ID", "")).strip()
                parent = str(header.get("In-Reply-To", "")).strip()
                refs = str(header.get("References", "")).split()
                if (
                    mid not in thread.chain
                    and parent not in thread.chain
                    and not set(refs).intersection(thread.chain)
                ):
                    continue
                if not mid or expected.pop(mid, None) != parent or "Cc" in header:
                    return False
                recipient = thread.recipient
                if mid == thread.offer_id and thread.original_sender:
                    recipient = thread.original_sender
                    if recipient.casefold() != thread.recipient.casefold():
                        copies = getaddresses([str(b) for b in header.get_all("Bcc", [])])
                        if [a.casefold() for _, a in copies].count(thread.recipient.casefold()) != 1:
                            return False
                for key, address in (("From", self.settings.address), ("To", recipient)):
                    targets = getaddresses([str(value) for value in header.get_all(key, [])])
                    if [a.casefold() for _, a in targets] != [address.casefold()]:
                        return False
        return not expected

    def verified_request(self, thread: FollowupThread, cursor: int) -> bool:
        """Сверяет оригинал и останавливает отправку, если в INBOX есть ответ или новые UID.

        :param thread: Цепочка писем для повторного обращения.
        :param cursor: Позиция продолжения выборки.
        :returns: True, если заявка подтверждена.
        :raises ImapReadError: Сервер IMAP не подтвердил операцию.
        """
        with self._inbox() as (client, generation):
            if generation != thread.validity:
                raise ImapReadError("Изменилось поколение почтового ящика")
            original = _fetch_messages(client, [thread.uid], generation).get(thread.uid)
            sender = (thread.original_sender or thread.recipient).casefold()
            if (
                not original
                or original.parse_error
                or original.automated
                or original.unsafe_followup
                or self.settings.address.casefold() not in original.direct_recipients
                or original.sender.casefold() != sender
                or original.message_id != thread.request_id
                or original.subject != thread.subject
            ):
                return False
            if original.sender.casefold() != thread.recipient.casefold():
                request = EmailSearchRequest(original.subject, original.text)
                if request.manager_email() != thread.recipient.casefold():
                    return False
            # Не начинаем второй цикл по ответу на уже отправленное нами предложение.
            if original.references:
                parents = set(original.references.split())
                if len(parents) > 30:
                    return False
                criteria = [f"HEADER Message-ID {_quoted_id(mid)}" for mid in parents]
                query = "OR " * (len(criteria) - 1) + " ".join(criteria)
                with self._sent_folder() as (sent, _):
                    if any(
                        str(header.get("Message-ID", "")).strip() in parents
                        for header in self._sent_headers(sent, query)
                    ):
                        return False
            criteria = [
                f"HEADER {name} {_quoted_id(mid)}"
                for mid in thread.chain
                for name in ("In-Reply-To", "References", "Original-Message-ID")
            ]
            query = f"UID {cursor + 1}:*"
            status, result = client.uid("search", None, query)  # type: ignore[arg-type]
            if status != "OK" or not result or not isinstance(result[0], bytes):
                raise ImapReadError("Не удалось проверить ответы в INBOX")
            # IMAP трактует UID n:* как диапазон с последним письмом даже при n > max.
            if any(not uid.isdigit() or int(uid) > cursor for uid in result[0].split()):
                raise ImapReadError("Есть необработанные входящие")
            query = "OR " * (len(criteria) - 1) + " ".join(criteria)
            status, result = client.uid("search", None, query)  # type: ignore[arg-type]
            if status != "OK" or not result or not isinstance(result[0], bytes):
                raise ImapReadError("Не удалось проверить ветку в INBOX")
            return not result[0]

    @contextmanager
    def _sent_folder(self) -> Iterator[tuple[imaplib.IMAP4_SSL, str]]:
        """Открывает системную или заданную в настройках папку отправленных писем.

        :yields: Соединение IMAP и папка отправленных.
        :raises ValueError: Имя папки отправленных не закодировано для IMAP.
        :raises ImapReadError: Сервер IMAP не подтвердил операцию.
        """
        s = self.settings
        with imaplib.IMAP4_SSL(
            s.imap_host, s.imap_port, timeout=s.timeout, ssl_context=ssl.create_default_context()
        ) as client:
            client.login(s.address, s.password)
            folder = s.sent_folder
            if folder:
                if not folder.isascii() or any(char in folder for char in "\r\n\x00"):
                    raise ValueError("MAIL_SENT_FOLDER must use an ASCII IMAP mailbox name")
                folder = '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'
            if not folder:
                status, folders = client.list()
                if status != "OK":
                    raise ImapReadError("Unable to list IMAP folders")
                for entry in folders or []:
                    if not isinstance(entry, bytes):
                        continue
                    match = re.fullmatch(rb'\(([^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(.+)', entry)
                    if match and b"\\sent" in match[1].lower().split():
                        folder = match[2].decode("ascii")
                        break
                if not folder:
                    raise ImapReadError("Sent folder not found; configure MAIL_SENT_FOLDER")
            status, _ = client.select(folder, readonly=True)
            if status != "OK":
                raise ImapReadError("Unable to select Sent folder")
            yield client, folder

    def has_sent_reply(self, message_id: str, original_id: str) -> bool:
        """Ищет отправленное письмо или другой прямой ответ на ту же заявку без записи.

        :param message_id: Идентификатор сообщения.
        :param original_id: Идентификатор исходного сообщения.
        :returns: True, если ответ найден в отправленных.
        """
        with self._sent_folder() as (client, _):
            return self._find_sent(client, message_id, original_id)

    def archive_sent(self, message: EmailMessage) -> None:
        """Сохраняет уже отправленное письмо в папке Sent сервера ровно один раз.

        :param message: Сообщение для обработки.
        :raises RuntimeError: Сервер не сохранил копию в отправленных.
        """
        with self._sent_folder() as (client, folder):
            if self._find_sent(client, str(message["Message-ID"])):
                return
            status, _ = client.append(
                folder,
                r"(\Seen)",
                None,
                message.as_bytes(policy=policy.SMTP),
            )
            if status != "OK":
                raise RuntimeError("Unable to append reply to Sent folder")


def _quoted_id(value: str) -> str:
    """Экранирует идентификатор для IMAP SEARCH, исключая пустые и управляющие строки.

    :param value: Исходное значение для проверки.
    :returns: Идентификатор в кавычках.
    :raises ImapReadError: Сервер IMAP не подтвердил операцию.
    """
    if not value.strip() or not value.isascii() or not value.isprintable():
        raise ImapReadError("Invalid message identifier for Sent search")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
