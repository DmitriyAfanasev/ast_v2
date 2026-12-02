"""Parse an operator-provided proxy without exposing its credentials in errors."""

from urllib.parse import unquote, urlsplit

from pydantic import SecretStr

from app.providers.base import ProviderUnavailable


def playwright_proxy(value: SecretStr | None) -> dict[str, str] | None:
    if value is None or not value.get_secret_value().strip():
        return None
    raw = value.get_secret_value()
    try:
        parts = urlsplit(raw)
        host, port = parts.hostname, parts.port
        if (
            parts.scheme not in {"http", "https", "socks5"}
            or not host
            or port is None
            or not 1 <= port <= 65535
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
            or any(char.isspace() or ord(char) < 32 for char in raw)
            or (parts.username is None) != (parts.password is None)
        ):
            raise ValueError
    except ValueError:
        raise ProviderUnavailable(
            "Некорректный AVITO_PROXY_URL: нужен HTTP(S)- или SOCKS5-прокси с портом"
        ) from None
    address = f"[{host}]" if ":" in host else host
    result = {"server": f"{parts.scheme}://{address}:{port}"}
    if parts.username is not None and parts.password is not None:
        result.update(username=unquote(parts.username), password=unquote(parts.password))
    return result
