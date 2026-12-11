"""Правила дневного лимита запросов на КП."""

DAILY_QUOTE_LIMIT = 25
QUOTE_QUOTA_TIMEZONE = "Europe/Samara"


class QuoteQuotaExceeded(Exception):
    """Сообщает, что дневная квота аккаунта исчерпана."""
