"""Адаптер IMAP и SMTP для сопровождения КП."""

import asyncio
import imaplib
import logging
from dataclasses import dataclass
from email import policy
from email.message import EmailMessage

from app.domain.followups import FollowupCandidate, FollowupIssue
from app.mail.ports import SubmissionFailure
from app.services.mailbox import ImapReadError, Mailbox, RetryableSendError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SmtpFollowup:
    """Хранит одно подготовленное письмо до подтверждения доставки или сбоя."""

    mailbox: Mailbox
    message: EmailMessage
    uid: int

    @property
    def message_id(self) -> str:
        """Возвращает Message-ID того же письма, которое будет передано SMTP."""
        return str(self.message["Message-ID"])

    async def submit(self) -> bytes | SubmissionFailure:
        """После подтверждения SMTP отдаёт копию письма для записи в Sent."""
        try:
            await asyncio.to_thread(self.mailbox.send_prepared, self.message)
        except RetryableSendError:
            return SubmissionFailure.NOT_SUBMITTED
        except OSError as error:
            log.error("Нет подтверждения касания UID %s (%s)", self.uid, type(error).__name__)
            return SubmissionFailure.UNKNOWN
        except Exception:
            log.exception("Нет подтверждения касания UID %s, повтор отключён", self.uid)
            return SubmissionFailure.UNKNOWN
        return self.message.as_bytes(policy=policy.SMTP)


@dataclass(frozen=True)
class ImapFollowupMailbox:
    """Сверяет обе папки исходного ящика до резервирования попытки SMTP."""

    mailbox: Mailbox

    async def prepare(self, item: FollowupCandidate, text: str) -> SmtpFollowup | FollowupIssue:
        """Выполняет блокирующие проверки в одном потоке без открытой транзакции БД."""
        try:
            return await asyncio.to_thread(self._verify_and_build, item, text)
        except (ImapReadError, OSError, imaplib.IMAP4.error):
            return FollowupIssue.IMAP
        except ValueError:
            return FollowupIssue.HEADERS

    def _verify_and_build(self, item: FollowupCandidate, text: str) -> SmtpFollowup | FollowupIssue:
        """Собирает письмо только после совпадения исходящих, адресата и заявки."""
        thread = item.thread
        if not self.mailbox.verified_sent_thread(thread):
            return FollowupIssue.SENT
        if not self.mailbox.verified_request(thread, item.cursor):
            return FollowupIssue.REQUEST
        return SmtpFollowup(self.mailbox, self.mailbox.build_followup(thread, text), thread.uid)
