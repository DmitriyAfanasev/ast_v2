"""Load a bounded raster photo for a proposal outside the HTML renderer."""

import ipaddress
import socket
from io import BytesIO
from time import monotonic
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageOps

from app.domain.urls import validate_public_url


def download_photo(url: str, deadline: float) -> bytes:
    """Загружает фотографию с ограничением срока и размера."""
    remote = httpx.URL(validate_public_url(url))
    addresses = socket.getaddrinfo(remote.host, 443, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(str(entry[4][0])) for entry in addresses]
    if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
        raise ValueError("Photo host must resolve to public addresses")
    # Connect to the vetted IP while verifying the original host's TLS certificate.
    target = remote.copy_with(host=str(ips[0]))
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    with httpx.Client(trust_env=False, timeout=min(3, remaining)) as client:
        with client.stream(
            "GET",
            target,
            headers={"Host": remote.netloc.decode(), "Accept-Encoding": "identity"},
            extensions={"sni_hostname": remote.host},
        ) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_raw():
                if len(data) + len(chunk) > 6_000_000 or monotonic() > deadline:
                    raise ValueError("Photo download limit exceeded")
                data.extend(chunk)
    return bytes(data)


def proposal_photo(
    urls: list[str],
) -> bytes | None:
    """Возвращает первую пригодную фотографию объявления."""
    deadline = monotonic() + 8
    for url in urls[:3]:
        if monotonic() >= deadline:
            break
        try:
            content = download_photo(url, deadline)
            with Image.open(BytesIO(content), formats=["JPEG", "PNG", "WEBP"]) as image:
                if image.width * image.height > 20_000_000:
                    continue
                # В галерее Авито миниатюры 150×110 соседствуют с полноразмерными кадрами.
                host = urlsplit(url).hostname or ""
                if host.endswith((".avito.st", ".avito.ru")) and max(image.size) < 400:
                    continue
                image.thumbnail((1400, 1000))
                jpeg = BytesIO()
                ImageOps.exif_transpose(image).convert("RGB").save(jpeg, "JPEG", quality=88)
                return jpeg.getvalue()
        except (httpx.HTTPError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            continue
    return None
