"""URL syntax guard. This does not authorize fetching or prevent DNS rebinding.
Network adapters must additionally pin their destination and disable redirects.
"""

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

from app.domain.errors import InvalidListing


def validate_public_url(value: str, allowed_hosts: set[str] | None = None) -> str:
    if not isinstance(value, str) or len(value) > 4096:
        raise InvalidListing("invalid URL")
    if re.search(r"[\s\\\x00-\x1f\x7f]", value):
        raise InvalidListing("URL contains unsafe characters")
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").encode("idna").decode("ascii").lower()
        port = parts.port
    except (ValueError, UnicodeError) as exc:
        raise InvalidListing("invalid URL") from exc
    if parts.scheme != "https" or not host or parts.username or parts.password:
        raise InvalidListing("only credential-free HTTPS URLs are permitted")
    if port not in (None, 443) or host.endswith("."):
        raise InvalidListing("nonstandard port or hostname")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise InvalidListing("host is not authorized")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or host.endswith((".localhost", ".local", ".internal", ".test")):
            raise InvalidListing("non-public hostname")
        if (
            not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p) for p in host.split(".")
            )
            or host.split(".")[-1].isdigit()
        ):
            raise InvalidListing("invalid public hostname")
    else:
        if not address.is_global:
            raise InvalidListing("non-public IP address")
    return urlunsplit(("https", parts.netloc.lower(), parts.path, parts.query, ""))
