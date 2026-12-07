"""Password and session token helpers."""

import hashlib
import hmac
import secrets

SESSION_SECONDS = 12 * 60 * 60
COOKIE_NAME = "ast_session"


def normalize_email(email: str) -> str:
    """Приводит адрес электронной почты к сравнимому виду."""
    return email.strip().lower()


def hash_password(password: str) -> str:
    """Хеширует пароль для хранения."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Проверяет пароль по сохранённому хешу за постоянное время."""
    try:
        algorithm, n, r, p, salt, expected = stored.split("$")
        if (algorithm, n, r, p) != ("scrypt", "16384", "8", "1"):
            return False
        result = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32
        )
        return hmac.compare_digest(result, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def session_hash(value: str) -> str:
    """Хеширует значение cookie сессии для хранения."""
    return hashlib.sha256(value.encode()).hexdigest()


# A missing account still incurs the same password-hashing cost.
DUMMY_HASH = hash_password(secrets.token_urlsafe(24))
