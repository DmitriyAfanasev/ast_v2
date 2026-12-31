"""ORM-модели, зарегистрированные в общих метаданных для Alembic."""

from app.infra.models.access import AuthEvent, Channel, Code
from app.infra.models.base import Base
from app.infra.models.login_attempt import LoginAttempt
from app.infra.models.mail_cursor import MailCursor
from app.infra.models.mail_feedback import MailFeedback
from app.infra.models.mail_message import MailMessage
from app.infra.models.mail_pending_outgoing import MailPendingOutgoing
from app.infra.models.mail_pending_read_flag import MailPendingReadFlag
from app.infra.models.mail_pending_sent_copy import MailPendingSentCopy
from app.infra.models.permission import Permission
from app.infra.models.quote_daily_usage import QuoteDailyUsage
from app.infra.models.quote_outbox import QuoteOutbox
from app.infra.models.quote_owner import QuoteOwner
from app.infra.models.quote_record import QuoteRecord
from app.infra.models.quote_vehicle import QuoteVehicle
from app.infra.models.role import Role
from app.infra.models.role_permission import RolePermission
from app.infra.models.seller_exclusion import SellerExclusionRow
from app.infra.models.session import Session
from app.infra.models.telegram_outbox import TelegramOutbox
from app.infra.models.user import User
from app.infra.models.user_role import UserRole
from app.infra.models.verification_send import VerificationSend

__all__ = [
    "AuthEvent",
    "Base",
    "Channel",
    "Code",
    "LoginAttempt",
    "MailCursor",
    "MailFeedback",
    "MailMessage",
    "MailPendingOutgoing",
    "MailPendingReadFlag",
    "MailPendingSentCopy",
    "Permission",
    "QuoteDailyUsage",
    "QuoteOutbox",
    "QuoteOwner",
    "QuoteRecord",
    "QuoteVehicle",
    "Role",
    "RolePermission",
    "SellerExclusionRow",
    "Session",
    "TelegramOutbox",
    "User",
    "UserRole",
    "VerificationSend",
]
